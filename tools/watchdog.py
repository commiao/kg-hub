"""
kg-hub watchdog — active monitoring (Phase 3.A.6).

Runs via launchd every ~10 min (see com.kg-hub.watchdog.plist). Polls the
server and emits EDGE-TRIGGERED alerts (only on state transitions, not while
the bad state persists). Output channels in priority order:

  1. Feishu webhook   — if KG_HUB_FEISHU_WEBHOOK env set
  2. macOS notification — fallback when no webhook
  3. Always: append to ~/.kg-hub/logs/alerts.log

State file at ~/.kg-hub/state/watchdog.json tracks the previous run's
anomaly flags so we know when transitions happen.

Anomalies tracked:
  server_down       /health not reachable
  queue_backlog     pending > BACKLOG_THRESHOLD
  stuck_jobs        oldest_pending_age > STUCK_THRESHOLD min
  recent_errors     errored_last_1h > 2（新增错误突增；持续故障时会归零，见下）
  extraction_failing  errored_total > 阈值（存量卡住，持续故障的诚实信号）
  capture_probe_stale  设备明确在线但采集探针超时
  capture_monitor_unhealthy  topology/Tailscale 监控证据源不可判
  vector_index_dirty  RELATES_TO 边向量索引墓碑比例(maxDocId/numDocuments)超阈值,该重建了

For each: emit one alert on OK→BAD, one on BAD→OK. No alert while BAD persists.

Exit codes:
  0  ran successfully (whether or not anything was alerted)
  1  fatal: state file unreadable / unwritable, etc.
"""

from __future__ import annotations

import json
import ipaddress
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

import httpx

from utils.device_liveness import (DEFAULT_CAPTURE_STALE_AFTER_S,
                                   DEFAULT_MAX_AGE_S, DEFAULT_PATH, device_state,
                                   load_config, load_status, normalize_host,
                                   positive_int)

from kg_hub_env import load_kg_hub_env

# kg-hub 自己的 .env(容器里通常不存在,配置来自 compose);绝不读 claude-mem 的私有目录
load_kg_hub_env(override=True)


KG_HUB_URL = os.environ.get("KG_HUB_URL", "http://127.0.0.1:8080")
KG_HUB_TOKEN = os.environ.get("KG_HUB_API_TOKEN", "")
FEISHU_WEBHOOK = os.environ.get("KG_HUB_FEISHU_WEBHOOK", "").strip()
MODEL_GATEWAY_URL = os.environ.get(
    "ANTHROPIC_BASE_URL", "http://model-gateway:39000"
).strip().rstrip("/")
MODEL_GATEWAY_TOKEN = os.environ.get("KG_HUB_MODEL_GATEWAY_TOKEN", "").strip()
MODEL_GATEWAY_BUSINESS_KEY = os.environ.get(
    "ANTHROPIC_MODEL", "kg_hub.entity_extract"
).strip()

STATE_DIR = Path.home() / ".kg-hub" / "state"
STATE_FILE = STATE_DIR / "watchdog.json"
ALERTS_LOG = Path.home() / ".kg-hub" / "logs" / "alerts.log"

BACKLOG_THRESHOLD = int(os.environ.get("KG_HUB_BACKLOG_THRESHOLD", "5"))
STUCK_SECONDS = int(os.environ.get("KG_HUB_STUCK_THRESHOLD_MIN", "30")) * 60
# A timed /api/search probe exercises the FalkorDB query path. If it takes longer
# than this, FalkorDB is likely overloaded (the runaway-query / pegged-CPU failure
# that started this whole effort). Tune via KG_HUB_FALKORDB_SLOW_SEC.
SLOW_SECONDS = float(os.environ.get("KG_HUB_FALKORDB_SLOW_SEC", "8"))
# 单轮超时不报，连续这么多轮都慢才报；一轮正常就立即解除。
# 门槛取自真实分布(2026-10-12 复盘 NAS alerts.log 10-05 起的 180 对 FIRE/CLEAR):
#   正常耗时稳定在 2.4~3.4s(连打 30 次实测),8s 阈值本身没问题;
#   但 180 次里绝大多数只慢 1 轮(持续中位 1.7min,约等于一轮间隔)就自愈,
#   高峰日(10-04/05/09)一天几十对 FIRE/CLEAR,看到了也没有可做的事。
#   连续 2 轮 → 剩 16 次;3 轮 → 剩 1 次(会漏掉持续 5 分钟的变慢,太松)。
# 这些毛刺与 FalkorDB 大批量写入同期(GRAPH.SLOWLOG 里 14~81s 的 MERGE),
# 不是查询跑飞;真跑飞是持续性的,连续 2 轮照样抓得到。
SLOW_CONSECUTIVE_ROUNDS = int(os.environ.get("KG_HUB_FALKORDB_SLOW_ROUNDS", "2"))

# Hot-reloadable notification config: edit this JSON file (on a mounted volume) to
# change webhook / thresholds / enable WITHOUT rebuilding the container — it is
# re-read every watchdog cycle. Keys (all optional):
#   {"enabled": true, "feishu_webhook": "...", "backlog_threshold": 20,
#    "stuck_threshold_min": 30, "falkordb_slow_sec": 8, "falkordb_slow_rounds": 2}
NOTIFY_CONFIG_PATH = Path(
    os.environ.get("KG_HUB_NOTIFY_CONFIG", "/config/notify.json")
)


def load_notify_config() -> dict:
    try:
        return json.loads(NOTIFY_CONFIG_PATH.read_text())
    except Exception:
        return {}


def _server_hostport() -> tuple[str, int]:
    from urllib.parse import urlparse
    u = urlparse(KG_HUB_URL)
    return (u.hostname or "127.0.0.1"), (u.port or 8080)


def now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {
            "anomalies": {
                "server_down": False,
                "queue_backlog": False,
                "stuck_jobs": False,
                "recent_errors": False,
                "falkordb_unreachable": False,
                "falkordb_slow": False,
            },
            "last_run": None,
        }
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {"anomalies": {}, "last_run": None}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def write_alert_log(line: str) -> None:
    ALERTS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with ALERTS_LOG.open("a") as f:
        f.write(f"{now_iso()} {line}\n")


def send_feishu(text: str) -> bool:
    """Post to Feishu group bot webhook. Returns True if sent."""
    if not FEISHU_WEBHOOK:
        return False
    try:
        r = httpx.post(
            FEISHU_WEBHOOK,
            json={"msg_type": "text", "content": {"text": text}},
            timeout=10.0,
        )
        if not 200 <= r.status_code < 300:
            return False
        payload = r.json()
        # Feishu can return HTTP 200 for a rejected webhook request.
        code = payload.get("code", payload.get("StatusCode"))
        return type(code) is int and code == 0
    except Exception:
        return False


def send_macos_notification(title: str, message: str) -> bool:
    """Fire a macOS Notification Center alert via osascript."""
    try:
        # escape double quotes / backslashes for AppleScript
        safe_title = title.replace('"', '\\"')
        safe_msg = message.replace('"', '\\"').replace("\n", " ")
        result = subprocess.run(
            [
                "osascript",
                "-e",
                f'display notification "{safe_msg}" with title "{safe_title}"',
            ],
            check=False,
            timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False


def emit_alert(severity: str, kind: str, message: str, attempt: int = 1) -> bool:
    """severity: 'fire' (BAD-state-entered) or 'clear' (BAD-state-resolved).

    alerts.log 记的是**状态变化**,不是发送次数。日志先于发送写(崩溃时宁可多不可少),
    所以投递失败、下一轮重发时,原来会再写一行一模一样的 [FIRE]/[CLEAR] —— 看上去
    就是同一条告警报了两次。2026-10-13 复盘:全量日志里这类「重复」都相隔一轮、文案
    相同,集中在凌晨 02:00 飞书不可达的那几分钟;09-15 起约 20 小时投递全失败,一条
    告警重写了 771 次。故重发单独打标,失败另记一行,统计 [FIRE]/[CLEAR] 才是真边沿。
    """
    emoji = "🔴" if severity == "fire" else "✅"
    title = f"{emoji} kg-hub {kind}"
    tag = severity.upper() if attempt <= 1 else f"{severity.upper()}·重发#{attempt}"
    line = f"[{tag}] {kind}: {message}"
    write_alert_log(line)
    body = f"{title}\n{message}"
    # A local fallback must not acknowledge an undelivered Feishu alert.
    if FEISHU_WEBHOOK:
        delivered = send_feishu(body)
        sent_via = "feishu" if delivered else "pending"
    else:
        delivered = send_macos_notification(title, message)
        sent_via = "macos" if delivered else "pending"
    print(f"{title} | {message} (via {sent_via})")
    if not delivered:
        channel = "飞书" if FEISHU_WEBHOOK else "macOS 通知"
        write_alert_log(f"[PENDING] {kind}: {channel}未送达（第 {attempt} 次），下一轮重发")
    return delivered


def deliver_alerts(state, anomalies, details, blocker_ids, hook_ids=None):
    """Persist unacknowledged deliveries separately from observed health.

    Retry once per watchdog cycle. Supersede obsolete pending messages with the
    latest state; identities, not changing row counts/ages, detect new blockers.
    """
    previous = state.get("anomalies", {})
    pending = dict(state.get("pending_alerts", {}))
    old_ids = set(state.get("capture_blocker_ids", []))
    new_ids = old_ids if blocker_ids is None else set(blocker_ids)
    # 「新阻塞点」要和**本次故障期间已报过的**比，不能只和上一轮比：一个阻塞点
    # 闪掉一轮再回来，和上一轮比就成了「新」，同一故障里反复重报。2026-10-09
    # 实测 capture_blocked 一天连报 10 次而不解除；10-10 04:16 与 04:18 阻塞点
    # 完全相同，只因 refinery 中间消失过一轮，就报了两次。
    # 故障解除（capture_blocked 为假）时清空，下一次故障从零记起。
    # 旧状态没有这个键时以上一轮集合起步，与旧行为衔接，升级当轮不会多报。
    alerted = set(state.get("capture_blocker_alerted", old_ids))
    old_hooks = set(state.get("codex_hook_ids", []))
    current_hooks = old_hooks if hook_ids is None else set(hook_ids)
    alerted_hooks = set(state.get("codex_hook_alerted", old_hooks))
    if not anomalies.get("codex_hooks_unhealthy"):
        alerted_hooks = set()
    if not anomalies.get("capture_blocked"):
        alerted = set()
    for kind, bad in anomalies.items():
        changed = bad != bool(previous.get(kind, False))
        added = bad and ((kind == "capture_blocked" and bool(new_ids - alerted))
                         or (kind == "codex_hooks_unhealthy" and bool(current_hooks - alerted_hooks)))
        if changed or added:
            pending[kind] = {
                "severity": "fire" if bad else "clear",
                "message": details.get(kind, "anomaly detected") if bad else
                           details.get(f"{kind}:clear", "resolved"),
                "attempts": 0,
            }
    if anomalies.get("capture_blocked"):
        alerted |= new_ids
    if anomalies.get("codex_hooks_unhealthy"):
        alerted_hooks |= current_hooks
    state["codex_hook_ids"] = sorted(current_hooks)
    state["codex_hook_alerted"] = sorted(alerted_hooks)
    # Checkpoint BEFORE any network call: a crash can duplicate, never lose, it.
    checkpoint = dict(state, anomalies=anomalies, pending_alerts=pending,
                      capture_blocker_ids=sorted(new_ids),
                      capture_blocker_alerted=sorted(alerted))
    save_state(checkpoint)
    for kind, event in list(pending.items()):
        # 本轮新建的条目 attempts=0；升级前留下的旧条目没有这个键，但它们一定
        # 已经发过至少一次，按 1 计，免得升级当轮把重发记成新边沿。
        attempt = int(event.get("attempts", 1)) + 1
        if emit_alert(event["severity"], kind, event["message"], attempt=attempt) is True:
            del pending[kind]
        else:
            pending[kind] = dict(event, attempts=attempt)
        save_state(dict(checkpoint, pending_alerts=pending))
    return pending, sorted(new_ids), sorted(alerted)


DISKTEMP_DIR = Path(os.environ.get("KG_HUB_DISKTEMP_DIR", "/disktemp"))
DISK_TEMP_WARN = int(os.environ.get("KG_HUB_DISK_TEMP_WARN", "59"))


def check_refinery_halt() -> dict | None:
    """服务端算好的「该干活却没干」判决；读不到就返回 None（不猜、不报警）。"""
    if not KG_HUB_URL:
        return None
    try:
        r = httpx.get(f"{KG_HUB_URL.rstrip('/')}/api/topology/latest",
                      headers={"Authorization": f"Bearer {KG_HUB_TOKEN}"} if KG_HUB_TOKEN else {},
                      timeout=5.0, follow_redirects=False, trust_env=False)
        if r.status_code != 200:
            return None
        payload = r.json()
    except Exception:  # noqa: BLE001 — 取不到判决不能把 watchdog 本身拖垮
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    halt = payload.get("refinery")
    return halt if isinstance(halt, dict) else None


def check_disk_temp() -> tuple[int | None, str]:
    """群晖盘温预警(2026-08 过热事件后加)。DSM 到 61°C 直接强制关机、且**没有任何
    通知**——8/16 就这样停了 24 小时无人知。这里在触线前一步喊人,让"开机"这个
    唯一的人工动作能及时发生。读 /run/synostorage/disks/*/temperature(免 sudo)。"""
    temps: dict[str, int] = {}
    try:
        for f in DISKTEMP_DIR.glob("*/temperature"):
            try:
                temps[f.parent.name] = int(f.read_text().strip())
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        return None, "disk temp unreadable"
    if not temps:
        return None, "no disk temp source"
    hottest = max(temps.values())
    detail = " ".join(f"{k}={v}°C" for k, v in sorted(temps.items()))
    return hottest, f"{detail}(阈值 {DISK_TEMP_WARN}°C,DSM 61°C 强制关机)"


def check_health() -> tuple[bool, str]:
    """Returns (alive, message)."""
    try:
        r = httpx.get(f"{KG_HUB_URL}/health", timeout=5.0)
        if r.status_code == 200:
            return True, "healthy"
        return False, f"HTTP {r.status_code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


# /api/queue_stats 要全表扫 IngestedKey:平时 1.8~2.1s(2026-10-13 连测 8 次)。
# 原超时 10s 在 refinery 窗口高负载时不够:10-13 01:05–01:12、01:24–01:30 两段
# server /health 每轮 200,queue_stats 却每轮超时、server 侧连一条完成记录都没有;
# 同刻搜索探针(平时 2.5s)涨到十几秒仍能返回。超时只决定 watchdog 等不等得到,
# 不增加 server 负担(请求照样在算),所以放宽到 30s。
QUEUE_STATS_TIMEOUT = float(os.environ.get("KG_HUB_QUEUE_STATS_TIMEOUT_SEC", "30"))


def check_queue() -> tuple[dict | None, str]:
    """Returns (stats_dict, message)."""
    if not KG_HUB_TOKEN:
        return None, "KG_HUB_API_TOKEN not set in env"
    try:
        r = httpx.get(
            f"{KG_HUB_URL}/api/queue_stats",
            headers={"Authorization": f"Bearer {KG_HUB_TOKEN}"},
            timeout=QUEUE_STATS_TIMEOUT,
        )
        if r.status_code == 200:
            return r.json(), "ok"
        return None, f"HTTP {r.status_code}: {r.text[:200]}"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def apply_held_checks(stats: dict, cfg: dict, anomalies: dict, details: dict) -> None:
    """待核验增长与自动断路两条告警;判据只读 /api/queue_stats。"""
    # ── 结果未知的任务在堆积(2026-10-10 补的盲区)────────────────
    # 一次模型调用发出去却拿不到答复,任务进待核验,那次调用可能已经计费。
    # 10-10 上午供应商约 15 秒空闲断开,每小时约 24 次这样的调用持续了几个
    # 小时,零告警——是用户看用量图自己发现的。总量里有几千条历史存量,
    # 看不出「正在变坏」,所以按最近一小时的增量报。
    held_gate = int(cfg.get("held_growth_per_hour", 5))
    held_1h = stats.get("needs_reconciliation_last_1h")
    if held_gate > 0 and isinstance(held_1h, int) and held_1h >= held_gate:
        anomalies["held_growth"] = True
        details["held_growth"] = (
            f"⚠️ 最近 1 小时 {held_1h} 条任务结果未知、进了待核验(阈值 {held_gate}),"
            "每条都可能白付了一次模型调用。查网关日志里的 ConnectionReset /"
            " DeadlineExceeded / reconciliation;必要时在拓扑页断开 refinery")
    details["held_growth:clear"] = "最近 1 小时进待核验的任务已回落到阈值以下"
    # 自动断路由服务端的 held 激增保护打开(utils/held_surge.py)。人工断开的
    # 操作员自己知道,不重复报;自动断开必须让人知道,恢复也要人来做。
    brk = stats.get("model_breaker") or {}
    if brk.get("tripped") and str(brk.get("by") or "").startswith("auto:"):
        anomalies["model_breaker_auto"] = True
        details["model_breaker_auto"] = (
            f"⛔ kg_hub 模型调用已自动断开:{brk.get('reason') or '(无原因)'}"
            " → 查明原因后在 /dashboard/topology 恢复")
    details["model_breaker_auto:clear"] = "kg_hub 模型调用的自动断路已解除"


# ── 边向量索引墓碑比例(T-0347)────────────────────────────────────────────
# 改边上任何属性都会让它在 RELATES_TO 索引里换一个新文档号、留下墓碑,所以
# maxDocId / numDocuments 随入图单调上涨,只有重建才回落。10-21 换模型整体重写后
# 比例 2.26,语义检索漏掉了全扫的第 2、3 名。2026-10-22 本机同版本模拟逐条更新、235 条评测
# 查询:更新分散时 1.5 起才有查询漏前 30 名,集中在少数热点边时 1.21 就漏到第 1 名。
# 取 1.3:低于所有贴近现实分布的受损点,依据见
# docs/falkor-vector-index-rollout.md「Tombstones also come from ordinary edge updates」。
VECTOR_INDEX_RATIO_DEFAULT = 1.3


def apply_vector_index_check(stats: dict, cfg: dict, anomalies: dict, details: dict,
                             prev_anomalies: dict, prev_counters: dict,
                             new_counters: dict) -> None:
    """只读 /api/queue_stats 里 server 取好的 db.indexes() 元数据,不跑任何向量查询。"""
    gate = float(cfg.get("vector_index_tombstone_ratio", VECTOR_INDEX_RATIO_DEFAULT))
    if gate <= 0:
        return
    vi = stats.get("edge_vector_index")
    ratio = vi.get("ratio") if isinstance(vi, dict) else None
    if not isinstance(ratio, (int, float)):
        # 重建中(两份索引并存)、旧 server 没有这个字段、或 db.indexes() 没取到:不可判,
        # 沿用上一轮;重建中的数是半成品,落回 False 就是一条假的「已重建」。
        streak = int(prev_counters.get("vector_index_dirty_unknown", 0)) + 1
        new_counters["vector_index_dirty_unknown"] = streak
        why = ("索引正在重建" if isinstance(vi, dict) and vi.get("status") == "building"
               else "queue_stats 没带回 edge_vector_index")
        anomalies["vector_index_dirty"] = _hold_or_release(
            "vector_index_dirty", bool(prev_anomalies.get("vector_index_dirty")),
            streak, details, "边向量索引墓碑比例", why, STATS_SLOW_HOLD_ROUNDS)
        return
    new_counters["vector_index_dirty_unknown"] = 0
    counts = f"maxDocId {vi.get('max_doc_id')} / numDocuments {vi.get('num_documents')}"
    if ratio >= gate:
        anomalies["vector_index_dirty"] = True
        details["vector_index_dirty"] = (
            f"🧹 边向量索引墓碑比例 {ratio}({counts},阈值 {gate}),语义检索可能开始漏边。"
            "→ 低峰、入图停着时按 docs/falkor-vector-index-rollout.md「Semantic search」"
            "重建,做完跑 python -m tools.vector_index_check")
    details["vector_index_dirty:clear"] = f"边向量索引墓碑比例回落到 {ratio}({counts}),多为已重建"


def active_archive() -> bool:
    return os.environ.get("KG_HUB_PLAN_B", "off").strip() == "active"


def apply_raw_sync(previous, anomalies, details, counters, current):
    """One lag sample per *completed sync round*, never per watchdog poll."""
    health, lag = "raw_sync_unhealthy", "raw_sync_lag"
    stale = "raw_source_quiet"
    anomalies[health] = anomalies[lag] = anomalies[stale] = False
    if not active_archive() or os.environ.get("KG_HUB_RAW_SYNC") != "1":
        details[health + ":clear"] = details[lag + ":clear"] = details[stale + ":clear"] = "原文同步已按配置停用"
        return
    current["raw_sync_sample"] = counters.get("raw_sync_sample", 0)
    current["raw_sync_lag_rounds"] = counters.get("raw_sync_lag_rounds", 0)
    anomalies[lag] = bool(previous.get(lag))
    anomalies[stale] = bool(previous.get(stale))
    try:
        path = Path(os.environ["KG_HUB_RAW_STATE"]) / "status.json"
        status = json.loads(path.read_text(encoding="utf-8"))
        epoch, interval = status["updated_at_epoch"], status["interval_sec"]
        last, high = status["last_id"], status["source_max_id"]
        if (status.get("component") != "raw_sync"
                or any(type(n) is not int for n in (epoch, interval, last, high))
                or not 0 <= last <= high or not 0 < interval <= 3600
                or not 0 <= time.time() - epoch <= 2 * interval + 60
                or epoch < current["raw_sync_sample"]):
            raise ValueError
        if status["status"] == "running":
            # A retry has started. Wait for its final outcome before clearing.
            anomalies[health] = bool(previous.get(health))
            return
        if status["status"] != "ok" or status.get("pending_id") is not None or status.get("error"):
            raise ValueError
    except (KeyError, OSError, TypeError, ValueError):
        anomalies[health] = True
        details[health] = "原文同步失败或状态过期，请核对只读副本、同步进程与未确认回执"
        return
    try:
        event = datetime.fromisoformat(status["source_event_at"].replace("Z", "+00:00"))
        anomalies[stale] = event.tzinfo is None or not 0 <= time.time() - event.timestamp() <= 7 * 86400
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        anomalies[stale] = True
    details[stale] = "观测源时间不可核实或已逾 7 天无新观测。请核对上游是否停用或空闲，勿自动重放。"
    if epoch != current["raw_sync_sample"]:
        current["raw_sync_sample"] = epoch
        current["raw_sync_lag_rounds"] = current["raw_sync_lag_rounds"] + 1 if high > last else 0
    anomalies[lag] = current["raw_sync_lag_rounds"] >= 2
    details[lag] = f"原文同步连续两轮未追平，已处理 ID {last}，副本最新 ID {high}"
    details[lag + ":clear"] = "原文同步已追平只读副本"
    details[health + ":clear"] = "原文同步已完成一轮，状态和回执正常"


def check_search_probe() -> tuple[str, float, str]:
    """Time one verified raw document in active mode, legacy search otherwise.

    Returns (status, latency_sec, message); status in {ok, slow, error, skip}.
    Detects FalkorDB unreachable (error) or CPU-pegged / runaway queries (slow).
    """
    raw = active_archive()
    if not KG_HUB_TOKEN:
        return ("error" if raw else "skip"), 0.0, "no token"
    try:
        t0 = time.monotonic()
        route = "/api/archive-probe" if raw else "/api/search"
        r = httpx.get(
            KG_HUB_URL.rstrip("/") + route,
            params=None if raw else {"q": "__watchdog_probe__", "num_results": 1},
            headers={"Authorization": f"Bearer {KG_HUB_TOKEN}"},
            timeout=20.0, follow_redirects=False, trust_env=False,
        )
        dt = time.monotonic() - t0
        if r.status_code != 200:
            return "error", dt, f"{route} HTTP {r.status_code}"
        if raw and r.json().get("status") != "ok":
            return "error", dt, "archive probe failed"
        if dt > SLOW_SECONDS:
            return "slow", dt, f"search took {dt:.1f}s (> {SLOW_SECONDS:.0f}s)"
        return "ok", dt, f"{dt:.2f}s"
    except Exception as exc:
        return "error", 0.0, f"{type(exc).__name__}: {exc}"


class CaptureDecision(NamedTuple):
    """业务维度三态；监控源异常单列，避免把 unknown 冒充健康。"""

    blocked: list[str] | None
    stale: list[str] | None
    source_errors: tuple[str, ...] = ()
    blocker_ids: tuple[str, ...] = ()
    codex_hooks: tuple[str, ...] | None = ()
    codex_hook_ids: tuple[str, ...] = ()


GATEWAY_ALERTS = {
    'not_ready': ('gateway_not_ready', '网关 readiness 未通过；不代表全部业务停止。'),
    'outcome_unresolved': ('gateway_outcome_unresolved', '存在结果未决记录；禁止自动重放，需操作者核实。'),
    'persistence_failed': ('gateway_persistence_failed', '网关报告实际状态写入失败；不据此断言磁盘损坏。'),
    'authentication_failed': ('gateway_authentication_failed', '当前配置最近自然业务调用鉴权失败；请核实凭据。'),
    'provider_failed': ('gateway_provider_failed', '当前配置最近自然业务调用被拒绝或供应商失败。'),
    'circuit_open': ('gateway_provider_circuit_open',
                     '某供应商/模型连续失败已被网关自动断开，正在退避重试；'
                     '期间该路请求在网关直接拒绝，不产生费用。'
                     '当前所有业务共用同一供应商，断开即全停。'),
}


def check_model_gateway_consumer_contract() -> str:
    """Reconcile the running kg-hub consumer against the central caller registry.

    This endpoint authenticates with kg-hub's existing *caller* token and only
    returns that caller's allowed logical business keys.  It does not probe a
    model, retrieve a provider credential, or echo the caller token.  Keeping
    the expected host fixed to the private Docker alias also makes a hand-edited
    public provider URL a deterministic drift alert rather than a silent route.
    """
    try:
        parsed = urlsplit(MODEL_GATEWAY_URL)
        if (parsed.scheme != "http" or parsed.hostname != "model-gateway"
                or parsed.port != 39000 or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or not re.fullmatch(r"kg_hub\.[A-Za-z0-9][A-Za-z0-9._-]{0,119}",
                                    MODEL_GATEWAY_BUSINESS_KEY)
                or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", MODEL_GATEWAY_TOKEN)):
            return "mismatch"
        response = httpx.get(
            MODEL_GATEWAY_URL + "/v1/consumer-contract",
            headers={"x-api-key": MODEL_GATEWAY_TOKEN}, timeout=5.0,
            follow_redirects=False, trust_env=False,
        )
        if response.status_code in {401, 403}:
            return "mismatch"
        if response.status_code != 200:
            return "unavailable"
        payload = response.json()
        if (not isinstance(payload, dict) or set(payload) != {
                    "version", "caller", "business_keys", "external_calls"}
                or payload.get("version") != 1
                or payload.get("caller") != "kg-hub"
                or payload.get("business_keys") != [MODEL_GATEWAY_BUSINESS_KEY]
                or payload.get("external_calls") != 0):
            return "mismatch"
        return "ok"
    except Exception:
        # Never put response bodies, exception text, URLs or headers into the
        # alert channel: a misconfigured proxy may contain a credential.
        return "unavailable"


def apply_model_gateway_consumer_contract(
        verdict: str, anomalies: dict, details: dict
) -> None:
    """Keep configuration drift distinct from an unreachable proof endpoint."""
    anomalies["gateway_consumer_config_drift"] = verdict == "mismatch"
    anomalies["gateway_consumer_contract_unhealthy"] = verdict == "unavailable"
    details["gateway_consumer_config_drift"] = (
        "kg-hub 的网关地址、业务 key 或调用方令牌与中央授权不一致；"
        "已拒绝将其误判为模型额度或供应商故障。"
    )
    details["gateway_consumer_contract_unhealthy"] = (
        "无法读取零付费的网关调用方授权契约；本轮不推断凭据失效或配置已恢复。"
    )
    details["gateway_consumer_config_drift:clear"] = (
        "kg-hub 运行时三元组已与中央调用方授权一致；未发起模型请求。"
    )
    details["gateway_consumer_contract_unhealthy:clear"] = (
        "网关调用方授权契约已恢复可读；未发起模型请求。"
    )


def check_gateway_monitor() -> dict | None:
    """Only the existing private topology GET; never /messages or a probe prompt.

    Server-side gateway health is cached for 60s. Do not consume caller-supplied
    URLs or notification config as request destinations; do not follow redirects.
    """
    try:
        url = urlsplit(KG_HUB_URL)
        if (url.scheme != 'http' or url.username or url.password or url.query or url.fragment
                or url.path not in ('', '/') or url.port not in (8080, 17171)):
            return None
        if url.hostname not in {'localhost', '127.0.0.1', '::1', 'kg_hub_server'}:
            address = ipaddress.ip_address(url.hostname or '')
            if address.version != 4 or address not in ipaddress.ip_network('100.64.0.0/10'):
                return None
        response = httpx.get(f"{KG_HUB_URL.rstrip('/')}/api/topology/latest",
            headers={"Authorization": f"Bearer {KG_HUB_TOKEN}"} if KG_HUB_TOKEN else {},
            timeout=5.0, follow_redirects=False, trust_env=False)
        if response.status_code != 200:
            return None
        payload = response.json()
        sample = payload.get('gateway_monitor') if isinstance(payload, dict) and payload.get('ok') is True else None
        if not isinstance(sample, dict) or sample.get('version') != 1 or sample.get('source_ok') is not True:
            return None
        if type(sample.get('external_calls')) is not int or sample['external_calls'] != 0:
            return None
        at = datetime.fromisoformat(sample['checked_at'].replace('Z', '+00:00'))
        age = (datetime.now(timezone.utc) - at).total_seconds()
        if not -60 <= age <= 180 or any(type(sample.get(name)) is not bool for name in GATEWAY_ALERTS):
            return None
        return {name: sample[name] for name in GATEWAY_ALERTS}
    except Exception:
        # No raw response/exception can enter the notification channel.
        return None


def apply_gateway_monitor(sample, previous, anomalies, details):
    """Unknown holds prior business verdicts; source failure is separate."""
    anomalies['gateway_monitor_unhealthy'] = sample is None
    details['gateway_monitor_unhealthy'] = '网关监控证据不可读/过期；不据此判断 Key 失效或业务已恢复。'
    for field, (kind, message) in GATEWAY_ALERTS.items():
        anomalies[kind] = bool(previous.get(kind, False)) if sample is None else sample[field]
        details[kind] = message
        details[kind + ':clear'] = '当前网关本地/自然业务证据不再报告该异常；未进行额外模型调用。'


def check_capture_chain(_notify_cfg: dict) -> CaptureDecision:
    """采集链路健康：读 kg-hub 拓扑，区分业务异常与监控证据源异常。

    返回 CaptureDecision。字段为空 list 表示明确健康；None 表示本轮未知，调用方
    必须沿用上一轮状态，不能把“读不到”解释成 resolved。

    ## 为什么只对 red 和"探针失联"告警，黄灯一概不报

    黄灯（Cursor 三天没动、Mac→NAS 落后几十条）是**被观测的常态**，不是故障。
    对黄灯告警等于每天几十条噪音，一周内人就把这个群静音了 —— 那时真的红灯
    来了也没人看。这与探针 --exit-zero 是同一个判断。

    ## 探针失联必须有独立 online 证据

    旧快照本身无法区分“Mac 睡眠”与“探针进程死亡”。只有 NAS 独立 producer 的新鲜
    Tailscale 快照明确显示设备 online，旧采集快照才是一条独立告警；offline
    明确不报。unknown 时业务告警沿用上一轮，另报 capture_monitor_unhealthy。
    """
    if not KG_HUB_URL:
        return CaptureDecision(None, None, ("未配置 kg-hub topology API",))
    try:
        r = httpx.get(f"{KG_HUB_URL.rstrip('/')}/api/topology/latest",
                      headers={"Authorization": f"Bearer {KG_HUB_TOKEN}"} if KG_HUB_TOKEN else {},
                      timeout=10.0)
        if r.status_code >= 400:
            print(f"[watchdog] topology API HTTP {r.status_code}; "
                  "not classifying as capture_probe_stale")
            return CaptureDecision(
                None, None, (f"topology API HTTP {r.status_code}，采集状态不可判",))
        payload = r.json() or {}
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            print("[watchdog] topology API returned non-ok payload; holding capture state")
            return CaptureDecision(None, None, ("topology API 返回非 ok，采集状态不可判",))
        snaps = payload.get("snapshots")
        if not isinstance(snaps, list):
            print("[watchdog] topology API snapshots is not a list; holding capture state")
            return CaptureDecision(None, None, ("topology API snapshots 格式错误",))
    except Exception as exc:  # noqa: BLE001
        print(f"[watchdog] topology API unreadable ({type(exc).__name__}: {exc}); "
              "not classifying as capture_probe_stale")
        return CaptureDecision(
            None, None, (f"topology API 不可读: {type(exc).__name__}",))

    # server/watchdog 不装 tailscale CLI。独立 producer 每分钟把状态原子写进
    # /device-liveness；两个消费者只读同一份独立设备在线信号。
    # capture host/identity/threshold 只读公开 device-liveness.json。notify.json
    # 只控制通知开关/渠道，不能覆盖阈值，否则 dashboard 与 watchdog 会分裂。
    device_cfg = load_config()
    liveness_path = device_cfg.get("device_liveness_path") or DEFAULT_PATH
    try:
        liveness_max_age_s = int(
            device_cfg.get("device_liveness_max_age_sec", DEFAULT_MAX_AGE_S))
    except (TypeError, ValueError):
        liveness_max_age_s = DEFAULT_MAX_AGE_S
    liveness = load_status(liveness_path, max_age_s=liveness_max_age_s)
    return judge_snapshots(snaps, device_cfg, liveness)


def _capture_probe_hosts(cfg: dict) -> list[str]:
    """允许静态声明“监控哪些 host”，但不允许静态声明其在线状态。"""
    raw = cfg.get("capture_probe_hosts") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list):
        return []
    return [str(host).strip() for host in raw if str(host).strip()]


def _codex_hook_problems(snapshot: dict, host: str) -> tuple[list[str], list[str]] | None:
    """Consume the native hash/trust verdict; do not infer trust from idle traffic."""
    inventories = snapshot.get("hook_inventory")
    if not isinstance(inventories, list):
        return None
    codex = next((t for t in inventories if isinstance(t, dict) and t.get("tool") == "codex"), None)
    if not codex or not isinstance(codex.get("hooks"), list):
        return None
    problems, identities = [], []
    for hook in codex["hooks"]:
        if not isinstance(hook, dict):
            return None
        if hook.get("state") != "red":
            continue
        approval = hook.get("approval", "unknown")
        key = hook.get("key") or hook.get("id") or "inspection"
        current_hash = hook.get("current_hash") or "unavailable"
        identity = f"{normalize_host(host)}:{key}:{current_hash}:{approval}"
        reason = hook.get("status_detail") or {
            "missing": "未批准", "modified": "hash 不匹配", "unknown": "无法核验",
            "not-configured": "必需插件未加载或已禁用",
        }.get(approval, "hook 异常")
        problems.append(f"{host} · {hook.get('event', '?')}：{reason}\n"
                        f"    key={key}；当前 hash={current_hash}")
        identities.append(identity)
    return problems, identities


def judge_snapshots(snaps: list[dict], cfg: dict,
                    liveness: dict | None = None) -> CaptureDecision:
    """纯判定：快照 → 每个异常维度各自的 known-bad/known-good/unknown。

    快照旧只说明“看不见了”，不能区分 Mac 睡眠与探针死亡。只有 NAS 独立采样
    新鲜且明确认为设备 online，才把旧快照判成探针失联。offline/unknown 静默；
    新鲜快照里的 red blocker 始终告警；amber（工具空闲）始终不告警。
    """
    aliases = cfg.get("capture_device_aliases")
    stale_after = positive_int(
        cfg.get("capture_stale_after_min"),
        DEFAULT_CAPTURE_STALE_AFTER_S // 60) * 60
    blocked, stale = [], []
    blocker_ids = []
    hook_problems, hook_ids = [], []
    hooks_unknown = False
    source_errors: list[str] = []
    if isinstance(liveness, dict) and liveness.get("source_state") != "fresh":
        source_errors.append(str(
            liveness.get("detail") or
            f"设备在线信号 {liveness.get('source_state') or 'unknown'}"))
    blocked_unknown = stale_unknown = False

    # 必须看“配置清单 ∪ 已有快照”：否则只要任意 host 仍在上报，另一个从未上报
    # 的 configured-online host 就会从判定里消失。
    snapshots_by_host: dict[str, dict] = {}
    host_labels: dict[str, str] = {}
    for sn in snaps:
        if not isinstance(sn, dict):
            blocked_unknown = True
            stale_unknown = True
            hooks_unknown = True
            source_errors.append("topology snapshot 不是 object")
            continue
        host = str(sn.get("_host") or "?")
        key = normalize_host(host)
        # topology API 按 received_at newest-first；规范化后重复历史 host 只保留首条。
        snapshots_by_host.setdefault(key, sn)
        host_labels.setdefault(key, host)
    for host in _capture_probe_hosts(cfg):
        key = normalize_host(host)
        host_labels.setdefault(key, host)

    if not host_labels:
        hooks_unknown = True
        blocked_unknown = stale_unknown = True
        source_errors.append("topology 没有可判定的采集 host")

    for key, host in host_labels.items():
        sn = snapshots_by_host.get(key)
        if sn is None:
            state, state_detail = device_state(liveness, host, aliases)
            if state == "online":
                hooks_unknown = True
                stale.append(f"{host} 设备在线，但从未收到采集链路快照")
            elif state == "unknown":
                blocked_unknown = True
                stale_unknown = True
                hooks_unknown = True
                source_errors.append(state_detail)
            # offline/online 都明确说明旧 blocker 不适用；仅 unknown 才 HOLD。
            continue

        age = sn.get("_age_s")
        snapshot_stale = (age > stale_after
                          if isinstance(age, (int, float)) else None)
        if snapshot_stale is None:
            blocked_unknown = True
            stale_unknown = True
            hooks_unknown = True
            source_errors.append(f"{host} topology snapshot 缺少有效年龄")
            continue
        if snapshot_stale:
            if liveness is None:
                state = str(sn.get("_device_state") or "unknown")
                state_detail = "拓扑未提供明确设备在线态"
            else:
                state, state_detail = device_state(liveness, host, aliases)
            if state == "online":
                hooks_unknown = True
                stale.append(
                    f"{host} 设备在线，但探针 {int(age or 0) // 60} 分钟未上报")
            elif state == "unknown":
                blocked_unknown = True
                stale_unknown = True
                hooks_unknown = True
                source_errors.append(state_detail)
            # known online/offline 时旧 blocker 都不再可信且应清除；只有 unknown
            # host 才 HOLD。fresh blocker 会在其它 host 分支重新把聚合态判为 BAD。
            continue
        hook_check = _codex_hook_problems(sn, host)
        if hook_check is None:
            hooks_unknown = True
            source_errors.append(f"{host} Codex hook 清单不可用，无法核验升级后的信任状态")
        else:
            hook_problems.extend(hook_check[0])
            hook_ids.extend(hook_check[1])
        for b in (sn.get("blockers") or []):
            # A dedicated incident owns Codex trust failures. Keep other capture
            # blockers independent, so an existing incident cannot hide a new hook.
            if hook_check is not None and b.get("id") in ("hook:codex", "hook-inventory:codex"):
                continue
            blocker_ids.append(f"{key}:{b.get('id') or b.get('label', '?')}")
            blocked.append(f"{host} · {b.get('label', '?')}: {b.get('detail', '')}")

    # 任一明确坏态足以 FIRE；没有坏态时，只要还有旧/不可判 host 就必须 HOLD。
    blocked_decision = blocked if blocked else (None if blocked_unknown else [])
    stale_decision = stale if stale else (None if stale_unknown else [])
    return CaptureDecision(
        blocked_decision, stale_decision,
        tuple(dict.fromkeys(error for error in source_errors if error)),
        tuple(sorted(set(blocker_ids))),
        tuple(hook_problems) if hook_problems else (None if hooks_unknown else ()),
        tuple(sorted(set(hook_ids))))


# unknown 最多沿用几轮。
# 沿用是为了防"读不到就当 resolved"的假恢复（原设计意图）；但**无限**沿用有两个
# 反效果：①故障其实已结束却永不 CLEAR ②探针每次上报失败都把旧灯拖着亮，
# 表现为抖动/粘滞（2026-09-03 实测：探针 POST kg-hub 收到 55 次 502，
# 每次都让本轮不可判 → 沿用旧 blocked）。
# 越过上限后不再断言一个无法验证的结论，"看不见"这件事本身交给
# capture_monitor_unhealthy / capture_probe_stale 表达——一个故障不报两条。
CAPTURE_UNKNOWN_HOLD_ROUNDS = int(os.environ.get("KG_HUB_CAPTURE_UNKNOWN_HOLD", "3"))


# stats 类判据全部依赖 /api/queue_stats。server 不可达或取数失败时它们**不可判**,
# 绝不能落回 False —— edge-trigger 会把 True→False 读成一条 "resolved",这正是本
# 项目反复消灭的"读不到就当修好了"。2026-09-07 实测:每次重建 kg_hub_server 都
# 发 1 条真 server_down + 4 条噪音(recent_errors / extraction_failing 各一对
# 假 CLEAR + 恢复后 re-FIRE)。故沿用与 capture_* 相同的三态:unknown 沿用上一轮,
# 但有轮数上限(CAPTURE_UNKNOWN_HOLD_ROUNDS),越限后按同一文案释放。
STATS_ANOMALY_KINDS: tuple[tuple[str, str], ...] = (
    ("queue_backlog", "摄入队列积压"),
    ("stuck_jobs", "卡住的摄入任务"),
    ("capsule_stale", "OpenClaw 胶囊管线"),
    ("recent_errors", "近 1h 新增入图错误"),
    ("extraction_failing", "抽取失败存量"),
    # 2026-10-12 补:这两条同样只读 /api/queue_stats,却漏在清单外。当晚两次发布
    # 重启 server,断路一直开着,它们仍各发了一对「resolved → 再 FIRE」。
    ("held_growth", "待核验增长"),
    ("model_breaker_auto", "模型调用自动断路"),
    ("vector_index_dirty", "边向量索引墓碑比例"),
)
STATS_SOURCE_HINT = "server_down（/api/queue_stats 取不到数）"
# server 活着、只是取数失败(高负载超时)时的沿用上限。3 轮是为 server 宕机设计的:
# 那时 server_down 会接手报警,早点释放没有信息损失。活着却取不到数时没有别的告警
# 接手,10-13 凌晨两段各卡 4 轮,刚好越过 3 轮,于是报了两对「释放 → 1~2 分钟后
# 再 FIRE」。10 轮约 17~20 分钟,覆盖负载尖峰;更久仍取不到才释放并写明原因。
STATS_SLOW_HOLD_ROUNDS = int(os.environ.get("KG_HUB_STATS_SLOW_HOLD", "10"))
# 未纳入三态的判据要么不依赖 server(盘温、网关、采集链路另有一套),要么已单独
# 处理:refinery_stalled(判决取自 /api/topology/latest)、falkordb_slow(探针)。


def _hold_or_release(kind: str, prev_bad: bool, streak: int, details: dict,
                     what: str,
                     see: str = "capture_monitor_unhealthy / capture_probe_stale",
                     limit: int | None = None) -> bool:
    """unknown 轮的沿用/释放决策。返回本轮该不该继续判 bad。"""
    if not prev_bad:
        return False
    limit = CAPTURE_UNKNOWN_HOLD_ROUNDS if limit is None else limit
    if streak <= limit:
        details[kind] = (f"{what}本轮不可判，沿用上一轮状态"
                         f"（第 {streak}/{limit} 轮）")
        return True
    # 停止沿用。CLEAR 文案必须说明这不是"已修复"，否则就是又一个撒谎的信号。
    details[f"{kind}:clear"] = (
        f"连续 {streak} 轮无法判定，停止沿用未经验证的结论 —— "
        f"**这不等于故障已修复**；证据源本身的问题见 {see}")
    return False


def apply_capture_decision(decision: CaptureDecision, prev_anomalies: dict,
                           new_anomalies: dict, details: dict,
                           prev_counters: dict | None = None,
                           new_counters: dict | None = None) -> None:
    """把三态判定并入 edge-trigger 状态。

    unknown 沿用 prev，但**有上限**（见 CAPTURE_UNKNOWN_HOLD_ROUNDS）。
    不传 counters 时退化为单轮行为（streak 恒为 1），与旧调用方兼容。
    """
    prev_counters = prev_counters if prev_counters is not None else {}
    new_counters = new_counters if new_counters is not None else {}
    if decision.blocked is None:
        streak = int(prev_counters.get("capture_blocked_unknown", 0)) + 1
        new_counters["capture_blocked_unknown"] = streak
        new_anomalies["capture_blocked"] = _hold_or_release(
            "capture_blocked", bool(prev_anomalies.get("capture_blocked", False)),
            streak, details, "采集链路状态")
    else:
        new_counters["capture_blocked_unknown"] = 0
        new_anomalies["capture_blocked"] = bool(decision.blocked)
        if decision.blocked:
            details["capture_blocked"] = (
                "采集链路有阻塞点:\n  " + "\n  ".join(decision.blocked[:6])
                + "\n看 /dashboard/topology")

    if decision.stale is None:
        streak = int(prev_counters.get("capture_probe_stale_unknown", 0)) + 1
        new_counters["capture_probe_stale_unknown"] = streak
        new_anomalies["capture_probe_stale"] = _hold_or_release(
            "capture_probe_stale",
            bool(prev_anomalies.get("capture_probe_stale", False)),
            streak, details, "设备在线/探针状态")
    else:
        new_counters["capture_probe_stale_unknown"] = 0
        new_anomalies["capture_probe_stale"] = bool(decision.stale)
        if decision.stale:
            details["capture_probe_stale"] = (
                "采集探针没在上报(设备已知在线，面板显示旧数据):\n  "
                + "\n  ".join(decision.stale[:6])
                + "\n查该机 launchctl print gui/$UID/com.kg-hub.capture-probe"
                  " 与 ~/.kg-hub/logs/capture-probe.err.log")

    if ("capture_monitor_unhealthy" in new_anomalies or decision.source_errors or
            prev_anomalies.get("capture_monitor_unhealthy")):
        new_anomalies["capture_monitor_unhealthy"] = bool(decision.source_errors)
        if decision.source_errors:
            details["capture_monitor_unhealthy"] = (
                "采集监控证据源不可用（不据此误报探针失联）:\n  "
                + "\n  ".join(decision.source_errors[:6]))


def apply_search_probe(pstatus: str, plat: float, pmsg: str, prev_anomalies: dict,
                       new_anomalies: dict, details: dict, prev_counters: dict,
                       new_counters: dict) -> None:
    """把 /api/search 探针结果落到 falkordb_unreachable / falkordb_slow。

    falkordb_slow 去抖：连续 SLOW_CONSECUTIVE_ROUNDS 轮都慢才报；已在报警中则
    慢一轮就继续保持；探针正常的一轮清零计数并解除（解除不去抖）。
    探针报错或没跑（server 不可达）= 本轮快慢不可判：沿用上一轮、计数不动，
    而不是落回 False 发假 CLEAR。
    """
    if pstatus == "error":
        new_anomalies["falkordb_unreachable"] = True
        details["falkordb_unreachable"] = pmsg
    if pstatus in ("error", "skip"):
        new_counters["falkordb_slow_streak"] = int(prev_counters.get("falkordb_slow_streak", 0))
        unknown = int(prev_counters.get("falkordb_slow_unknown", 0)) + 1
        new_counters["falkordb_slow_unknown"] = unknown
        new_anomalies["falkordb_slow"] = _hold_or_release(
            "falkordb_slow", bool(prev_anomalies.get("falkordb_slow")),
            unknown, details, "搜索耗时", "server_down / falkordb_unreachable")
        return
    new_counters["falkordb_slow_unknown"] = 0
    if pstatus != "slow":
        new_counters["falkordb_slow_streak"] = 0
        return
    streak = int(prev_counters.get("falkordb_slow_streak", 0)) + 1
    new_counters["falkordb_slow_streak"] = streak
    if prev_anomalies.get("falkordb_slow") or streak >= SLOW_CONSECUTIVE_ROUNDS:
        new_anomalies["falkordb_slow"] = True
        # 探针测的是 server 全链路(向量化 + 检索 + 合并),不只是 FalkorDB。
        if active_archive():
            details["falkordb_slow"] = (
                f"原文回读连续 {streak} 轮超过 {SLOW_SECONDS:.0f}s，本轮 {plat:.1f}s")
            return
        details["falkordb_slow"] = (
            f"kg-hub 搜索变慢：连续 {streak} 轮超过 {SLOW_SECONDS:.0f}s"
            f"（本轮 {plat:.1f}s，平时约 2.5s）—— 常见原因是 FalkorDB 正在大批量写入；"
            f"持续不退再查 GRAPH.SLOWLOG kg_hub 与 kg_hub_server 负载")


def apply_codex_hook_decision(decision, previous, anomalies, details,
                              prev_counters, counters):
    kind = "codex_hooks_unhealthy"
    if decision.codex_hooks is None or (decision.blocked is None and not decision.codex_hooks):
        streak = int(prev_counters.get(kind + "_unknown", 0)) + 1
        counters[kind + "_unknown"] = streak
        anomalies[kind] = _hold_or_release(kind, bool(previous.get(kind)), streak,
                                         details, "Codex hook 信任状态")
    else:
        counters[kind + "_unknown"] = 0
        anomalies[kind] = bool(decision.codex_hooks)
        if decision.codex_hooks:
            details[kind] = ("Codex hook 未批准、定义变化或核验失败，可能导致静默断采：\n"
                             + "\n".join(decision.codex_hooks[:6])
                             + "\n请在 Codex /hooks 审阅并批准当前定义；"
                               "不要只添加旧 key 或绕过信任校验。\n看 /dashboard/topology 的 Hook 面板。")
        else:
            details[kind + ":clear"] = (
                "当前可判定的在线设备不再报告 Codex hook 异常；"
                "离线设备不据此认定已重新批准。看 /dashboard/topology。")


def main() -> int:
    # Hot-read notification config (file on a mounted volume) — overrides env-derived
    # defaults each cycle, so rules change without a rebuild/recreate.
    global FEISHU_WEBHOOK, BACKLOG_THRESHOLD, STUCK_SECONDS, SLOW_SECONDS
    global SLOW_CONSECUTIVE_ROUNDS
    cfg = load_notify_config()
    if cfg.get("enabled") is False:
        print("[watchdog] disabled via notify config")
        return 0
    if cfg.get("feishu_webhook"):
        FEISHU_WEBHOOK = str(cfg["feishu_webhook"]).strip()
    if "backlog_threshold" in cfg:
        BACKLOG_THRESHOLD = int(cfg["backlog_threshold"])
    if "stuck_threshold_min" in cfg:
        STUCK_SECONDS = int(cfg["stuck_threshold_min"]) * 60
    if "falkordb_slow_sec" in cfg:
        SLOW_SECONDS = float(cfg["falkordb_slow_sec"])
    if "falkordb_slow_rounds" in cfg:
        SLOW_CONSECUTIVE_ROUNDS = max(1, int(cfg["falkordb_slow_rounds"]))

    state = load_state()
    prev_anomalies = state.get("anomalies", {})

    # Boot-race mitigation: on first-ever run (no last_run yet), give the
    # kg-hub server a 60s grace period to start before declaring it down.
    # This prevents spurious server_down → server_up "flicker" alerts at boot.
    if state.get("last_run") is None:
        import socket
        probe_host, probe_port = _server_hostport()
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((probe_host, probe_port), timeout=2.0):
                    break
            except OSError:
                time.sleep(2.0)
    new_anomalies = {
        "server_down": False,
        "queue_backlog": False,
        "stuck_jobs": False,
        "capsule_stale": False,
        "recent_errors": False,
        "falkordb_unreachable": False,
        "falkordb_slow": False,
        "disk_temp_high": False,
        "refinery_stalled": False,
        "capture_blocked": False,
        "capture_probe_stale": False,
        "capture_monitor_unhealthy": False,
        "extraction_failing": False,
        "held_growth": False,
        "model_breaker_auto": False,
        "vector_index_dirty": False,
    }
    details: dict[str, str] = {}

    # counters 跨轮持久化,unknown 沿用才有"连续第几轮"可数。stats 类判据(第 2 节)
    # 与采集链路(第 2c 节)共用,故在两者之前就位。
    prev_counters = state.get("counters", {}) or {}
    new_counters: dict = {}

    # 0. 盘温(优先级最高:硬件保护,且与 server 存活无关)
    # 「该干活却没干」独立于温度告警。2026-09-16 实测：盘温稳态 58°C，refinery 的
    # 歇工线 ≥58、本文件的温度告警线 ≥59，中间一度的盲区正好卡住 —— 积压 7509 条
    # **六天一条没动，零告警**。温度只是代理指标，停工才是后果，所以对后果报警。
    # 判决由服务端算好（topology.refinery_halt），这里只负责报。
    active = active_archive()
    apply_raw_sync(prev_anomalies, new_anomalies, details, prev_counters, new_counters)
    frozen = active or os.getenv("KG_HUB_BACKGROUND_FROZEN") == "1"
    halt = check_refinery_halt() if not frozen else {}
    if frozen:
        details["refinery_stalled:clear"] = "旧抽取任务已按配置停用，原文同步另行监控"
    if halt and halt.get("halted"):
        gates = "、".join(halt.get("gates") or []) or "未知原因"
        backlog = halt.get("backlog_remaining")
        temp = halt.get("disk_temp")
        extra = f"，盘温 {temp}°C" if temp is not None else ""
        new_anomalies["refinery_stalled"] = True
        details["refinery_stalled"] = (
            f"⏸ refinery 在工作窗口内停工：{gates}{extra}"
            f"｜积压 {backlog if backlog is not None else '?'} 条不再下降"
            "｜看 /dashboard/refinery")
    # 取不到判决(server 重启/不可达)≠ 恢复:沿用上一轮,有轮数上限。
    # server 可达时判决总在(窗口外也是 halted=False),None 只意味着读不到。
    if halt is None:
        streak = int(prev_counters.get("refinery_stalled_unknown", 0)) + 1
        new_counters["refinery_stalled_unknown"] = streak
        new_anomalies["refinery_stalled"] = _hold_or_release(
            "refinery_stalled", bool(prev_anomalies.get("refinery_stalled")),
            streak, details, "refinery 停工判决",
            "server_down（/api/topology/latest 取不到判决）")
    else:
        new_counters["refinery_stalled_unknown"] = 0

    hottest, temp_msg = check_disk_temp()
    if hottest is not None and hottest >= DISK_TEMP_WARN:
        new_anomalies["disk_temp_high"] = True
        details["disk_temp_high"] = f"⚠️ 硬盘温度 {hottest}°C 逼近强制关机线 · {temp_msg}"

    # 1. health probe
    alive, health_msg = check_health()
    if not alive:
        new_anomalies["server_down"] = True
        details["server_down"] = health_msg

    # 2. queue stats (only meaningful if server alive)
    stats = None
    qmsg = "server down"
    # Unlike a failed read, an intentionally deferred scan carries forward
    # the last evidence without changing any unknown streak or firing CLEAR.
    now = int(time.time())
    scanned = prev_counters.get("queue_checked_at", 0)
    due = not active or not scanned or not 0 <= now - scanned < 3600
    if active:
        new_counters["queue_checked_at"] = now if alive and due else scanned
    if alive and due:
        stats, qmsg = check_queue()
        if not stats:
            # 原先丢弃这条原因,事后只能翻 server 访问日志反推是超时。
            print(f"[watchdog] queue_stats unavailable: {qmsg}")
        if stats:
            pending = int(stats.get("pending", 0))
            oldest_age = stats.get("oldest_pending_age_seconds")
            errored_1h = int(stats.get("errored_last_1h", 0))
            if pending > BACKLOG_THRESHOLD:
                new_anomalies["queue_backlog"] = True
                details["queue_backlog"] = f"pending={pending} > threshold {BACKLOG_THRESHOLD}"
            # ── OpenClaw 直推链路:只报「卡住」,不报「没产出」 ─────────────────
            # 2026-08-24 校准:原判据是纯账龄(阈值 76h)。但实测 kb-001 的产出
            # 间隔是 2 天 / 16 天 / 9 天(7-24、7-26、8-11、8-20)——**阈值落在
            # 正常范围里面**,于是"OpenClaw 这几天没写新胶囊"这件正常事天天报警。
            # 而"没写"是内容依赖的,不是故障;kb-001 每天 04:00 都跑且返回 ok。
            #
            # 三个信号分开(混在一起就没法行动):
            #   装置存活 → 探针 sync:openclaw 读 VPS push.log 心跳(静默6h判红)
            #   内容产出 → 不告警(不规律是常态)
            #   管线卡住 → 本项:产出了但进不去图 = 隔离区积压 / 错误键 ← 可行动
            #
            # 故账龄只作**必要条件**,还须有真卡住的证据才报。
            stale_h = float(cfg.get("capsule_stale_hours", 30))
            cap_age = stats.get("openclaw_capsule_age_hours")
            if stale_h > 0:
                if isinstance(cap_age, (int, float)):
                    nq = int(stats.get("quarantined_capsules") or 0)
                    if cap_age > stale_h and nq > 0:
                        new_anomalies["capsule_stale"] = True
                        details["capsule_stale"] = (
                            f"OpenClaw 胶囊卡在门口:隔离区积压 {nq} 条,最新入图已 {cap_age}h。"
                            f"→ /dashboard/inbox ③格式异常(补来源标或丢弃)"
                        )
                else:
                    # 取数暂态失败(字段缺失/null):沿用上一轮判定,避免 30h+ 长异常
                    # 被一次抖动打成 resolved→again 的成对噪音。沿用**有上限**,
                    # 否则字段一直缺就会无限期断言一个无法验证的结论。
                    streak = int(prev_counters.get("capsule_stale_unknown", 0)) + 1
                    new_counters["capsule_stale_unknown"] = streak
                    new_anomalies["capsule_stale"] = _hold_or_release(
                        "capsule_stale", bool(prev_anomalies.get("capsule_stale")),
                        streak, details, "胶囊账龄", STATS_SOURCE_HINT)
            apply_held_checks(stats, cfg, new_anomalies, details)
            apply_vector_index_check(stats, cfg, new_anomalies, details,
                                     prev_anomalies, prev_counters, new_counters)
            if isinstance(oldest_age, (int, float)) and oldest_age > STUCK_SECONDS:
                new_anomalies["stuck_jobs"] = True
                details["stuck_jobs"] = (
                    f"oldest pending {int(oldest_age)}s old "
                    f"(threshold {STUCK_SECONDS}s)"
                )
            # ── 抽取持续失败(2026-08-25 补的盲区)────────────────────────
            # recent_errors 判据是 errored_last_1h > 0 —— 它测的是「**新增**错误」,
            # 而故障持续时新增会归零:LLM 供应商 key 到期后,重试全被 409 挡住、
            # 不再产生新 error 键 → errored_1h = 0 → **告警在故障持续期间自己
            # CLEAR 了**。实测 8/24 16:01 FIRE / 17:35 CLEAR、23:01 FIRE /
            # 00:00 CLEAR,而故障一直持续到次日 11:00 人工发现,零产出 9 小时。
            #
            # 故这里改测**存量**:error 键总数 > 阈值 = 有一批数据卡着进不了图,
            # 无论它们是刚失败的还是失败后一直没能重试。存量只有被清理(24h 过期
            # 或人工)或成功入图才会降 —— 这才是"故障是否结束"的诚实信号。
            err_total = int(stats.get("errored_total", 0))
            # 阈值 5:测试复盘发现 20 太高——事故初期(16:01)只有 7 条 error 键时
            # 抽取其实已全挂,却要等堆到 20+ 才报,白等几小时。5 条足以区分
            # "零星失败"(writer.lock 抢锁等,历史上 1-2 条)与"供应商挂了"。
            err_gate = int(cfg.get("extraction_error_threshold", 5))
            if err_total > err_gate:
                new_anomalies["extraction_failing"] = True
                samples = stats.get("recent_error_samples") or []
                why = (samples[0].get("error", "")[:120] if samples else "")
                details["extraction_failing"] = (
                    f"⚠️ {err_total} 条 obs 卡在抽取失败(阈值 {err_gate}),数据进不了图。"
                    + (f"样本原因:{why}" if why else "")
                    + " → 多为 LLM 供应商失效(key 过期/配额/限流),查 kg_hub_server 日志"
                )
            # 门槛取自真实分布(2026-09-03 复盘本机 alerts.log 的 16 次 FIRE):
            #   1 条 → 12 次(75%)  2 条 → 1 次  5/7/35 条 → 各 1 次
            # 四分之三的告警只有 1 条错误,而那正是弱模型偶发不遵守输出契约
            #   (EdgeDuplicate/ExtractedEntities 少填必填字段;实测 24h 仅 4 条、
            #   单次即自愈)。">0 就报"把这类噪音与真事故塞进同一条通道。
            # 之所以敢抬门槛:持续失败**已由 extraction_failing 独立覆盖** —— 它测
            # 存量(errored_total > 5),正是为"告警在故障持续期自己 CLEAR"补的判据。
            # 故 recent_errors 只需回答"是否突然冒出一批新错误"。门槛 2 保留了
            # 5/7/35 那三次真事故,压掉 13/16 的噪音。
            err_1h_gate = int(cfg.get("recent_error_threshold", 2))
            if errored_1h > err_1h_gate:
                new_anomalies["recent_errors"] = True
                samples = stats.get("recent_error_samples") or []
                sample_txt = "; ".join(
                    f"{s.get('sid', '?')}: {s.get('error', '')}" for s in samples[:3]
                )
                details["recent_errors"] = (
                    f"{errored_1h} errored in last hour(门槛 {err_1h_gate})"
                    + (f" — {sample_txt}" if sample_txt else "")
                )

    # ── stats 类判据的三态收口(见 STATS_ANOMALY_KINDS)──────────────────────
    # 取到数 = 上面各判据都已给出确定结论 → 清零 unknown 计数。用 setdefault 是因为
    # capsule_stale 的"字段缺失"分支可能刚记了一轮,不能被覆盖掉。
    # 取不到数(server_down / check_queue 异常)= 本轮**全部不可判** → 沿用上一轮,
    # 而不是落回 False 发假 CLEAR。
    if active:
        new_anomalies["queue_stats_unavailable"] = (
            not stats if alive and due else bool(prev_anomalies.get("queue_stats_unavailable")))
        details["queue_stats_unavailable"] = "每小时队列核对失败，保留上次判定"
    if active and not stats:
        for _kind, _what in STATS_ANOMALY_KINDS:
            new_counters[f"{_kind}_unknown"] = prev_counters.get(f"{_kind}_unknown", 0)
            new_anomalies[_kind] = bool(prev_anomalies.get(_kind, False))
    elif stats:
        for _kind, _what in STATS_ANOMALY_KINDS:
            new_counters.setdefault(f"{_kind}_unknown", 0)
    else:
        # server 活着只是取数失败:放宽上限,释放文案写明真实原因(见 STATS_SLOW_HOLD_ROUNDS)。
        if alive:
            stats_see = f"server 存活但 /api/queue_stats 取数失败（{qmsg[:120]}）"
            stats_limit = STATS_SLOW_HOLD_ROUNDS
        else:
            stats_see, stats_limit = STATS_SOURCE_HINT, None
        for _kind, _what in STATS_ANOMALY_KINDS:
            streak = int(prev_counters.get(f"{_kind}_unknown", 0)) + 1
            new_counters[f"{_kind}_unknown"] = streak
            new_anomalies[_kind] = _hold_or_release(
                _kind, bool(prev_anomalies.get(_kind, False)),
                streak, details, _what, stats_see, stats_limit)

    # 2b. FalkorDB probe — timed /api/search (only if server alive)
    if alive:
        pstatus, plat, pmsg = check_search_probe()
    else:
        pstatus, plat, pmsg = "skip", 0.0, "server down"
    apply_search_probe(pstatus, plat, pmsg, prev_anomalies, new_anomalies, details,
                       prev_counters, new_counters)

    # 2c. Capture-chain judgment and stable blocker identities.
    decision = CaptureDecision(None, None)
    if cfg.get("capture_chain_enabled", True):
        decision = check_capture_chain(cfg) if alive else CaptureDecision(None, None)
        apply_capture_decision(
            decision, prev_anomalies, new_anomalies, details, prev_counters, new_counters)
        apply_codex_hook_decision(decision, prev_anomalies, new_anomalies, details,
                                  prev_counters, new_counters)

    # Independent from capture decisions: readiness 503 must not erase capture
    # monitoring, and missing/idle business traffic is not an invalid API key.
    apply_gateway_monitor(check_gateway_monitor(), prev_anomalies, new_anomalies, details)
    apply_model_gateway_consumer_contract(
        check_model_gateway_consumer_contract(), new_anomalies, details,
    )

    pending, blocker_ids, blocker_alerted = deliver_alerts(
        state, new_anomalies, details,
        decision.blocker_ids if decision.blocked is not None else None,
        hook_ids=decision.codex_hook_ids if decision.codex_hooks is not None else None)
    # 这里是整份重写：deliver_alerts 存进 checkpoint 的键，不在这张清单上就会被
    # 冲掉。capture_blocker_alerted 漏掉的话，下一轮又退回「只和上一轮比」。
    save_state({
        "anomalies": new_anomalies,
        "pending_alerts": pending,
        "capture_blocker_ids": blocker_ids,
        "capture_blocker_alerted": blocker_alerted,
        "codex_hook_ids": state.get("codex_hook_ids", []),
        "codex_hook_alerted": state.get("codex_hook_alerted", []),
        "counters": new_counters,
        "last_run": now_iso(),
        "last_stats": state.get("last_stats") if active and not stats else stats,
    })

    # short summary on stdout (visible in plist log)
    any_bad = any(new_anomalies.values())
    if any_bad:
        bad = ",".join(k for k, v in new_anomalies.items() if v)
        print(f"[watchdog] state=BAD [{bad}]")
    else:
        print("[watchdog] state=OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
