#!/usr/bin/env python3
"""
capture_probe — claude-mem 采集链路的 Mac 侧探针（脱离 hooks，独立运行）。

为什么存在：2026-07-13 codex 采集静默停摆 5 周无人察觉（T-0021）；
2026-08-21 又发现 sync 脚本因 WAL 判据失效导致 kg-hub 数据冻结 11.5 小时
（T-0028）。两次都是"配置在、数据断、日志看起来正常"的静默失效。

这个探针把整条链路的**每一跳**都量化成节点/边状态，让阻塞点一眼可见：

    工具 → hook → claude-mem worker → SQLite(+WAL) → sync→NAS → ingester → FalkorDB

设计原则：
- **不依赖 hooks**：hook 本身可能就是坏的那一环，探针必须独立
- **只读**：不改任何配置、不重启任何服务
- **纯标准库**：urllib / sqlite3 / subprocess，不引新依赖
- **判据用 MAX 不用 COUNT**：见 docs/INVESTIGATION-RULES.md 规则 1
- **不打印密钥**：token 只用于请求头，从不出现在输出里

用法：
    python3 tools/capture_probe.py                 # 输出 JSON 到 stdout
    python3 tools/capture_probe.py --report        # 采集并 POST 到 kg-hub
    python3 tools/capture_probe.py --pretty        # 人眼可读的表格
    python3 tools/capture_probe.py --out FILE      # 写文件
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
CM_DB = HOME / ".claude-mem" / "claude-mem.db"
CM_ENV = HOME / ".claude-mem" / ".env"
CM_LOG_DIR = HOME / ".claude-mem" / "logs"
SYNC_STAMP = HOME / ".kg-hub" / "state" / "claude-mem-synced.obsid"
SYNC_LOG = HOME / ".kg-hub" / "logs" / "claude-mem-sync.out.log"
NAS_DB = "/volume2/4T/kg-hub-data/claude-mem/claude-mem.db"
# 双源采集（2026-09-28 起）：同步发布的是聚合库，不是旧 worker 的库。
# 此前同步判据一直拿冻结的旧库比 NAS，落差恒为负、恒为绿；10-03 起合并
# 每轮失败、NAS 冻结 5 天，没有任何告警。
DUAL_MARKER = HOME / ".kg-hub" / "state" / "claude-mem-dual-active.json"
AGGREGATE_DB = HOME / ".kg-hub" / "state" / "claude-mem-aggregate.db"
# 旧单源作业在双源启用后每轮只写这一行就退出，它不是同步机会。
LEGACY_FENCED = "legacy-only sync fenced"

# 状态枚举。green=健康 / amber=空闲但不算故障 / red=故障 / grey=未配置或不适用
GREEN, AMBER, RED, GREY = "green", "amber", "red", "grey"

# 工具层阈值：工具"没在用"不是故障，所以只有 green/amber，never red
TOOL_FRESH_S = 4 * 3600          # 4h 内有产出 = 活跃
# sync 跳阈值：这一跳是 T-0028 的现场，判据要严
# 同步健康的判据是**距上次成功同步多久**，不是落后多少条。
#
# 原来用 SYNC_LAG_ROWS_RED=50 条判故障 —— 错得很实在:实测正常单个 15 分钟
# 周期就经常新增 49/52/55/56 条，阈值直接落在正常范围里面。探针每 10 分钟
# 跑一次、与 15 分钟的同步周期错开，于是随便赶上一个活跃周期就报 red。
# 2026-08-23 真的这么误报了一次(落差 69，实际上 14 分钟前刚同步成功)。
# 条数随活跃度浮动，是**工作量**不是**健康度**；时间才是。
#
# stamp 的 mtime 只在同步**成功**时更新，所以它就是"上次成功同步"的时刻。
# 空闲期(没有新 obs，脚本报 skip)stamp 也不动，因此所有判据都加 lag>0 前置：
# 落差为 0 就是健康，跟多久没同步无关(比如笔记本睡了一夜)。
#
# ── 2026-08-24 第三轮修正:连"距上次成功同步"也是错的代理量 ──────────────
# 又误报了一次:8/23 23:42 之后整夜零 obs(人在睡)，stamp 因此 11 小时没动;
# 11:16 新 obs 一落地，lag 变 20，判据立刻撞上 age(11h) > 45min → RED，
# 而这 20 条**只等了 4 分钟**，且 11:20 就正常同步走了。
# 空闲越久 → 误报越狠，正好在最不该报警的时候报警。
#
# 正解:判"**这批未同步的 obs 等了多久**" = now - MIN(created_at) where
# id > nas_max。它直接就是"数据被卡了多久"这个要测的量本身，不受空闲期影响:
# 空闲期没有未同步行，无从计算，自然不报。
# 同一个坑的第三种壳:条数(工作量)→距上次同步(被空闲污染)→积压行等待时长(真量)。
# 同一个坑的第四种壳:上面写着"连续 3 个周期",代码却量的是墙钟分钟。二者只在
# "机器一直醒着"时等价 —— launchd 的 StartInterval 在睡眠期间根本不触发,唤醒后
# 只补跑一次。于是 45 分钟这个阈值直接落进了笔记本的正常作息分布里,必然误报:
# 2026-09-03 就因 Mac 三次入睡(10:37/10:55/11:10)报了一次 capture_blocked,而
# 那 83 分钟里总共只产出 1 条观测,根本没有"拿不到的新观察"。
# 改为按同步器**实际执行次数**判定 —— 日志里每跑一次留一行,数行数即可,
# 既不必读电源状态,也天然区分"跑了但失败"与"压根没轮到跑"。
SYNC_STALL_RED_CYCLES = 3        # 真正跑过 3 次仍未追平 = 故障
SYNC_STALL_AMBER_S = 25 * 60     # 跳过 1 个周期 = 留意
SYNC_LAG_ROWS_HUGE = 500         # 落差大到不像单周期的量，单独提示积压

# 已知工具全集 —— **无数据也要列出来**（灰色"未接入"），否则"某工具从未接入"
# 这件事本身在图上不可见，正是 T-0021 那类问题的温床。
# key = claude-mem 的 platform_source；label = 展示名；note = 没数据时的说明
KNOWN_TOOLS = [
    ("claude", "Claude Code", "IDE，hook 完整"),
    ("codex", "Codex", "IDE，hook 完整"),
    ("cursor", "Cursor", "IDE"),
    ("qoder", "Qoder", "IDE，经 muxcp"),
    ("hermes", "Hermes", "cc-switch 已知 app，未见采集接入"),
    ("opencode", "OpenCode", "cc-switch 已知 app，未见采集接入"),
    ("gemini", "Gemini CLI", "cc-switch 已知 app，未见采集接入"),
]

# OpenClaw 不走 claude-mem：它在 oc-vps 上产 markdown 胶囊，由 Mac 侧
# sync_openclaw 拉回再入图。所以它是一条独立支线，单独建模。
OPENCLAW_SYNC_LOG = HOME / ".kg-hub" / "logs" / "openclaw-sync.out.log"
OPENCLAW_SNAPSHOT = Path("/Users/mac/work-ai/kg-hub/data")

# 设备维度：来自 tailscale status。探针只能看清自己所在的那台，
# 其它设备只报可达性 —— 但"有哪些设备"这个清单必须完整。
DEVICE_ROLE = {
    # host: (框内短标签≤8字, 详情里的全称)
    "home-nas-syno": ("kg-hub", "kg-hub server + FalkorDB 图谱"),
    "oc-vps-aliyun-us": ("OpenClaw", "OpenClaw agent，产 markdown 知识胶囊"),
    "win-thinkpad": ("Win 开发机", "Windows 开发机，未接入采集"),
    "oneplus-5": ("移动端", "Android，未接入采集"),
}


def now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat(timespec="seconds")


def human_idle(seconds: float | None) -> str:
    """把空闲秒数写成人能一眼读懂的形式。"""
    if seconds is None:
        return "—"
    s = int(seconds)
    if s < 90:
        return f"{s}秒"
    if s < 5400:
        return f"{s // 60}分钟"
    if s < 172800:
        return f"{s // 3600}小时"
    return f"{s // 86400}天"


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def http_json(url: str, timeout: float = 5.0, token: str | None = None,
              method: str = "GET", payload: dict | None = None,
              retries: int = 0, retry_delay: float = 1.5) -> tuple[dict | None, str | None]:
    """带重试的 HTTP 探测。默认 retries=0，其它调用方行为不变。

    为什么要重试：笔记本从睡眠/深度空闲唤醒时，launchd 会立刻补跑睡眠期间欠下的
    StartInterval 轮次，而此刻网络栈/被探测进程可能还没恢复接受连接 ——
    2026-09-07 10:58:20 的 `URLError @ :37701` 就是探针撞上 `DarkWake to FullWake`
    的 5 秒窗口，worker 6 秒后即正常落库。单次连接失败在这类设备上不构成"不可达"的证据。
    真死的目标在 retries 次后照样判失败。只在 err 非空时重试；空 body 的 200 不算失败。
    """
    last: tuple[dict | None, str | None] = (None, "empty")
    for attempt in range(retries + 1):
        last = _http_json_once(url, timeout=timeout, token=token, method=method, payload=payload)
        if last[1] is None:
            return last
        if attempt < retries:
            time.sleep(retry_delay)
    return last


def _http_json_once(url: str, timeout: float = 5.0, token: str | None = None,
              method: str = "GET", payload: dict | None = None) -> tuple[dict | None, str | None]:
    """返回 (json, error)。任一失败都不抛，交给调用方判状态。"""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        # Infrastructure probes must reach the actual local/Tailnet service, not a system proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read().decode(errors="replace")
        return (json.loads(body) if body.strip() else {}), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}"


def sh(cmd: list[str], timeout: float = 12.0) -> tuple[str, str | None]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            return p.stdout.strip(), (p.stderr.strip() or f"exit {p.returncode}")[:120]
        return p.stdout.strip(), None
    except Exception as e:  # noqa: BLE001
        return "", f"{type(e).__name__}"


# --------------------------------------------------------------------------
# 各层采集
# --------------------------------------------------------------------------

def probe_tools() -> tuple[list[dict], dict]:
    """工具层：KNOWN_TOOLS 全量列出（无数据的也列，灰色标"未接入"）。

    判据用 MAX 不用 COUNT（规则 1）。工具"没在用"不算故障，所以
    活跃→green / 有数据但久未用→amber / 从未有数据→grey。
    """
    nodes: list[dict] = []
    seen: dict[str, dict] = {}
    stats: dict[str, tuple[int, float | None]] = {}

    db = active_capture_db()
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=8)
            for src, obs, last_ms in con.execute("""
                SELECT s.platform_source AS src,
                       COUNT(o.id)       AS obs,
                       MAX(o.created_at_epoch) AS last_ms
                FROM observations o
                JOIN sdk_sessions s ON o.memory_session_id = s.memory_session_id
                GROUP BY s.platform_source
            """).fetchall():
                stats[src or "?"] = (int(obs or 0), last_ms)
            con.close()
        except Exception as e:  # noqa: BLE001
            return [{"id": "tool:_error", "layer": "tool", "label": "工具层取数失败",
                     "state": RED, "detail": f"{type(e).__name__}"}], seen

    nowms = time.time() * 1000
    for key, label, note in KNOWN_TOOLS:
        obs, last_ms = stats.pop(key, (0, None))
        idle = (nowms - last_ms) / 1000 if last_ms else None
        if obs == 0:
            state, detail = GREY, f"从未有采集数据｜{note}"
        elif idle is not None and idle < TOOL_FRESH_S:
            state, detail = GREEN, f"{obs} 条观察，最后 {human_idle(idle)}前"
        else:
            state, detail = AMBER, f"{obs} 条观察，已空闲 {human_idle(idle)}"
        node = {"id": f"tool:{key}", "layer": "tool", "label": label, "state": state,
                "idle_seconds": None if idle is None else int(idle),
                "idle_human": human_idle(idle) if obs else "无数据",
                "metrics": {"obs": obs}, "detail": detail}
        nodes.append(node)
        if obs:
            seen[key] = node
    # 数据库里出现了 KNOWN_TOOLS 之外的来源 → 也列出来（清单要完整）
    for key, (obs, last_ms) in stats.items():
        idle = (nowms - last_ms) / 1000 if last_ms else None
        node = {"id": f"tool:{key}", "layer": "tool", "label": key,
                "state": GREEN if (idle or 1e9) < TOOL_FRESH_S else AMBER,
                "idle_seconds": None if idle is None else int(idle),
                "idle_human": human_idle(idle), "metrics": {"obs": obs},
                "detail": f"{obs} 条观察（KNOWN_TOOLS 未登记的来源）"}
        nodes.append(node)
        seen[key] = node

    # 排序：无数据的（grey）沉底，其余按 KNOWN_TOOLS 声明序 —— **不能按新鲜度排**。
    # 按新鲜度排会让每次 60s 刷新时节点上下互换位置，看板上找一个工具就得重新扫一遍，
    # 空间记忆全废。监控面板的位置稳定性 > 让最活跃的排最前。
    decl = {k: i for i, (k, *_ ) in enumerate(KNOWN_TOOLS)}
    nodes.sort(key=lambda n: (n["state"] == GREY,
                              decl.get(n["id"].split(":", 1)[-1], 1 << 20)))
    return nodes, seen


OPENCLAW_VPS = os.environ.get("KG_HUB_OPENCLAW_VPS", "admin@100.79.177.102")


def probe_openclaw(vps_host: str | None = OPENCLAW_VPS) -> list[dict]:
    """OpenClaw 支线：它在 oc-vps 上产 markdown 胶囊，不走 claude-mem。

    2026-08-24 起判据全部取自 **VPS 侧实况**（ssh 只读）：直推 push.log 心跳 +
    会话目录 mtime。此前读 Mac 本地 openclaw-sync.out.log —— 那条中转线 7/23
    就退役了，日志从此不动，于是面板长期误报"OpenClaw 29 天没动"。
    """
    nodes = []
    # VPS 会话活性（工具层用）：会话文件 mtime，与胶囊产出无关
    oc_sess_idle = None
    if vps_host:
        out, _e = sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", vps_host,
                      "date +%s; stat -c %Y $(ls -t ~/.openclaw/agents/main/sessions/*.jsonl "
                      "2>/dev/null | head -1) 2>/dev/null"], timeout=20)
        pr = out.strip().splitlines()
        if len(pr) >= 2 and pr[0].strip().isdigit() and pr[1].strip().isdigit():
            oc_sess_idle = max(0.0, int(pr[0]) - int(pr[1]))
    log_idle, last_line = None, ""
    if OPENCLAW_SYNC_LOG.exists():
        log_idle = time.time() - OPENCLAW_SYNC_LOG.stat().st_mtime
        try:
            lines = OPENCLAW_SYNC_LOG.read_text(errors="replace").splitlines()
            last_line = lines[-1] if lines else ""
        except Exception:  # noqa: BLE001
            pass
    # 快照目录的新鲜度 = 最近一次真的拉到了东西
    snap_idle = None
    if OPENCLAW_SNAPSHOT.exists():
        newest = 0.0
        for p in OPENCLAW_SNAPSHOT.glob("openclaw-snapshot-*/**/*.md"):
            try:
                newest = max(newest, p.stat().st_mtime)
            except Exception:  # noqa: BLE001
                continue
        if newest:
            snap_idle = time.time() - newest

    nodes.append({
        "id": "tool:openclaw", "layer": "tool", "label": "OpenClaw",
        # 活性看 VPS 会话文件,不看那个 7/23 退役的 Mac 中转日志(见下方注释)
        "state": GREY if oc_sess_idle is None else (
            GREEN if oc_sess_idle < TOOL_FRESH_S else AMBER),
        "idle_human": human_idle(oc_sess_idle) if oc_sess_idle is not None else "无数据",
        "idle_seconds": None if oc_sess_idle is None else int(oc_sess_idle),
        "detail": ("在 oc-vps 上产 markdown 胶囊，不走 claude-mem hook｜"
                   + (f"最近会话 {human_idle(oc_sess_idle)}前" if oc_sess_idle is not None
                      else "读不到 VPS 会话目录")),
    })
    # ── 直推链路存活:判据必须读 **VPS 侧** push.log ───────────────────────
    # 2026-08-24 修:本节点原先读 Mac 的 ~/.kg-hub/logs/openclaw-sync.out.log,
    # 那是 **7/23 就退役** 的 Mac 中转线日志(当天改成 VPS 直推)。于是面板长期
    # 显示"OpenClaw 29 天没动" —— 实际是**探针看错了文件**,直推每 30 分钟都在跑。
    # 这是「判据陷阱」的又一例:装置换了实现,监控还盯着旧痕迹。
    #
    # 分工(三个信号别混):
    #   装置存活 = push.log 心跳(每 30min 必写一行,与有没有新胶囊无关)← 本节点
    #   内容产出 = kb-001 写不写胶囊(不规律,2~16 天,**不是故障**)
    #   管线卡住 = 隔离区/错误键(watchdog capsule_stale 负责)
    push_idle = None
    push_state = ""
    retirement = ""
    if vps_host:
        # 封存后不再期待心跳。在 VPS 内核对回执、实际调度和水位，只回传时间及固定状态。
        script = Path(__file__).with_name("vps_push_health.py").read_text(encoding="utf-8")
        out, error = sh(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                         "-o", "StrictHostKeyChecking=yes", vps_host,
                         "/usr/bin/python3 -IB -c " + shlex.quote(script)], timeout=20)
        parts = out.strip().splitlines()
        if not error and len(parts) in (3, 4) and all(re.fullmatch(r"[0-9]{1,12}", p) for p in parts[:2]):
            now, stamp = map(int, parts[:2])
            push_state = parts[2]
            retirement = parts[3] if len(parts) == 4 else ""
            if 0 < stamp <= now and push_state:
                push_idle = now - stamp
    # 每 30 分钟一轮 → 静默 6h = 连丢 12 轮 = 装置死了,这才该红
    if retirement and retirement != "KG_PUSH_RETIREMENT=verified":
        oc_state, oc_note = RED, "直推停用状态异常，请核对调度、回执和水位"
    elif push_idle is None:
        oc_state, oc_note = GREY, "无法核实 VPS 直推状态"
    elif re.search(r"\[raw\] (?:stopped|unconfirmed)\b", push_state):
        # A fresh log entry can also be an unresolved receipt, never a successful push.
        oc_state, oc_note = RED, "胶囊原文同步未确认，请核对来源清单与回执"
    elif retirement:
        oc_state, oc_note = GREY, "旧直推已按计划停用，调度、回执及水位一致"
    elif push_idle > 6 * 3600:
        oc_state, oc_note = RED, f"直推日志静默 {human_idle(push_idle)}（每 30min 应写一行）= 装置已停"
    elif push_idle > 2 * 3600:
        oc_state, oc_note = AMBER, f"直推日志 {human_idle(push_idle)}前更新，慢于 30min 周期"
    else:
        oc_state, oc_note = GREEN, f"直推日志 {human_idle(push_idle)}前更新"
    nodes.append({
        "id": "sync:openclaw", "layer": "transport", "label": "OpenClaw",
        "state": oc_state,
        "idle_human": human_idle(push_idle) if push_idle is not None else "—",
        "idle_seconds": None if push_idle is None else int(push_idle),
        "metrics": {"push_log_idle_s": None if push_idle is None else int(push_idle)},
        "detail": oc_note,
    })
    return nodes


def probe_devices() -> list[dict]:
    """设备维度：清单来自 tailscale status。

    探针只能看清自己那台机；其它设备只报可达性。但"有哪些设备、
    各自什么角色、离线多久"这份清单必须完整可见。
    """
    out, err = sh(["tailscale", "status"], timeout=10)
    if err and not out:
        return [{"id": "dev:_none", "layer": "device", "label": "设备清单不可用",
                 "state": GREY, "detail": f"tailscale status 失败（{err}）"}]
    me = os.uname().nodename.split(".")[0]
    nodes = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4 or not parts[0][0].isdigit():
            continue
        ip, host, os_name = parts[0], parts[1], parts[3]
        rest = " ".join(parts[4:])
        is_self = ("-" == rest.strip()) or host.startswith(me.lower())
        short, full = DEVICE_ROLE.get(host, ("本机", "主力开发机") if is_self else ("", "未登记"))
        if "offline" in rest:
            m = re.search(r"last seen (\S+)", rest)
            state = AMBER
            badge = f"离线 {m.group(1) if m else '?'}"
            detail = f"{os_name}｜离线（最后 {m.group(1) if m else '?'}）"
        elif is_self:
            state, badge, detail = GREEN, "本机·探针", f"{os_name}｜本机，探针在此运行"
        else:
            live = "active" if "active" in rest else "idle"
            state, badge = GREEN, short or "在线"
            detail = f"{os_name}｜在线（{live}）"
        short_host = host.replace("-aliyun-us","").replace("-syno","")
        nodes.append({"id": f"dev:{host}", "layer": "device", "label": short_host,
                      "state": state, "idle_human": badge,
                      "metrics": {"ip": ip},
                      "detail": f"{detail}｜角色：{full}"
                                + ("" if is_self else "｜该机无探针，内部状态不可见")})
    return nodes


def probe_hooks(tool_seen: dict, hook_inventory: list | None = None) -> list[dict]:
    """Configuration plus native Codex trust/hash checks; inventory is shared by both views."""
    nodes: list[dict] = []

    # --- Claude Code：plugin 注册在 settings.json ---
    cc_cfg = HOME / ".claude" / "settings.json"
    cc_state, cc_detail = GREY, "settings.json 不存在"
    if cc_cfg.exists():
        txt = cc_cfg.read_text(errors="replace")
        if "claude-mem" in txt or "thedotmack" in txt:
            cc_state, cc_detail = GREEN, "plugin 已注册"
        else:
            # 也可能通过 --plugin-dir 注入，数据能说明真相
            has_data = "claude" in tool_seen
            cc_state = AMBER if has_data else RED
            cc_detail = ("settings.json 无 claude-mem，但有数据流入"
                         "（可能经 --plugin-dir 注入）" if has_data
                         else "settings.json 无 claude-mem 且无数据")
    nodes.append({"id": "hook:claude", "layer": "hook", "label": "Claude Code",
                  "state": cc_state, "detail": cc_detail})

    # Use exactly the same native trust/hash verdict as the detailed Hook panel.
    if hook_inventory is None:
        try:
            from .hook_inventory import collect as collect_hook_inventory
        except ImportError:
            from hook_inventory import collect as collect_hook_inventory
        hook_inventory = collect_hook_inventory(tool_seen)
    cx = next((t for t in hook_inventory if t["tool"] == "codex"), None)
    if cx is None:
        cx_state, cx_detail = RED, "Codex 原生 hook 清单缺失，无法核验"
    else:
        cx_state = cx["state"]
        bad = [h for h in cx["hooks"] if h["state"] == RED]
        cx_detail = ("；".join(f"{h['event']}：{h.get('status_detail') or h['approval']}"
                              for h in bad) if bad else
                     f"{cx['summary']['configured']} 个已加载 hook，信任状态与当前 hash 已核验")
        if cx.get("warnings"):
            cx_detail += "；Codex 配置有警告"
    nodes.append({"id": "hook:codex", "layer": "hook", "label": "Codex",
                  "state": cx_state, "detail": cx_detail})

    # --- Cursor / Qoder：有 hooks 配置文件即算配置在，真相看数据 ---
    for src, label, globs in (
        ("cursor", "Cursor", [".cursor/hooks.json", ".cursor/settings.json"]),
        ("qoder", "Qoder", [".qoder/settings.json", ".qoder/hooks.json"]),
    ):
        found = [g for g in globs if (HOME / g).exists()
                 and "claude-mem" in (HOME / g).read_text(errors="replace")]
        if found:
            st, dt = GREEN, f"已配置（{found[0]}）"
        elif src in tool_seen:
            st, dt = AMBER, "未见 claude-mem 配置，但历史有数据"
        else:
            st, dt = GREY, "未配置"
        nodes.append({"id": f"hook:{src}", "layer": "hook", "label": label,
                      "state": st, "detail": dt})
    return nodes


_LOG_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\]")
_QUEUE_DEPTH_RE = re.compile(r"queueDepth=(\d+)")

# 判「产出是否发生」，不枚举失败原因。
# 上游错误码会变（401 invalid_api_key → 400 anthropic-beta → 502 网关），枚举字面量
# 注定追不上：8/28 起故障形态从 401 换成 400，而判据仍锁在 401 上，于是采集静默
# 5.5 天面板全绿。批次「有没有变成 observation」这件事与失败原因无关，才是该量的量。
# outputClass=xml 成功落库、idle 无事可做；其余一律是「这批素材没了」。
# 只认 **PARSER 组件写出的结构化记录**：`[时间戳] [级别] [PARSER] … {…outputClass=X…}`。
# 不能松成"行里出现 outputClass="——claude-mem 的 hook 会把每条工具调用原文写进同一份
# 日志（`tool=Bash(grep 'outputClass=prose' …)`），任何一个正在排查它的会话都会把标记串
# 写进日志，探针随即把自己的调试命令数成"丢弃"（2026-09-07 实测：10 条假丢弃全是我的 grep）。
# 观测者的动作进了被观测的日志 —— 锚点必须落在只有 PARSER 才会写的位置。
_OUTPUT_CLASS_RE = re.compile(
    r"^\[\d{4}-\d{2}-\d{2} [^\]]+\] \[[A-Z ]+\] \[PARSER\].*\{[^}]*\boutputClass=([A-Za-z_]+)")
_GOOD_OUTPUT_CLASSES = frozenset({"xml", "idle"})
# 连续丢弃多少批才判红。1~2 批可能是弱模型偶发不遵守输出契约（实测约 4 次/天，
# 单次即自愈）；持续丢弃且期间零落库才是链路坏了。
GENERATION_STALL_DISCARDS = 5
# 从丢弃行里摘一句真实原因，避免 detail 里硬编码"401"这种会撒谎的措辞。
# 按具体度排序：带状态码的错误最有用，泛化短语只作兜底。
# re.search 取最左匹配，若把泛化短语放同一个 pattern 里，一行内同时出现时会
# 抢到不那么具体的那个（实测："SDK authentication failed; API Error: 401 …"
# 会摘出前者，丢掉真正可行动的 401）。
_STATUS_RE = re.compile(r"(?:API Error|HTTP)[: ]+(\d{3})")
# 上游把人话塞在 JSON 的 message 字段里；只报 `API Error: 400 {` 对半夜看告警的人毫无用处。
_MESSAGE_RE = re.compile(r'"message"\s*:\s*"([^"]{1,120})"')
_FALLBACK_HINT_RE = re.compile(
    r"Prompt is too long|context_length_exceeded"
    r"|SDK authentication failed|[Tt]imed? ?[Oo]ut")


def _failure_hint(line: str) -> str | None:
    """从日志行摘一句**可行动**的原因：状态码 + 上游 message。"""
    status = _STATUS_RE.search(line)
    message = _MESSAGE_RE.search(line)
    if status is not None:
        code = status.group(1)
        return f"{code} {message.group(1)}" if message else f"HTTP {code}"
    if message is not None:
        return message.group(1)
    hit = _FALLBACK_HINT_RE.search(line)
    return hit.group(0).strip() if hit else None


_WORKER_LOG_BLOCK_BYTES = 1024 * 1024


def _worker_log_lines_reverse(path: Path):
    """从末尾分块倒读日志；找到最新证据即可停，不受固定 tail 窗口挤出影响。"""
    try:
        with path.open("rb") as fh:
            pos = path.stat().st_size
            carry = b""
            while pos > 0:
                size = min(_WORKER_LOG_BLOCK_BYTES, pos)
                pos -= size
                fh.seek(pos)
                parts = (fh.read(size) + carry).split(b"\n")
                carry = parts.pop(0)
                for raw in reversed(parts):
                    if raw:
                        yield raw.decode(errors="replace")
            if carry:
                yield carry.decode(errors="replace")
    except OSError:
        return


def _epoch_seconds(value: object) -> float | None:
    try:
        epoch = float(value)
        return epoch / 1000.0 if epoch > 1e11 else epoch
    except (TypeError, ValueError, OverflowError):
        return None


def _log_epoch(line: str) -> float | None:
    stamp = _LOG_TS_RE.match(line)
    if stamp is None:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(stamp.group(1), fmt).astimezone().timestamp()
        except ValueError:
            continue
    return None


def _worker_runtime() -> tuple[str, Path, Path]:
    """Resolve health and generation evidence from the same capture instance.

    An activated generation must have readable settings; never probe an old
    worker when its current configuration is missing or inconsistent.
    """
    db, logs = CM_DB, CM_LOG_DIR
    activated = DUAL_MARKER.exists()
    if activated:
        marker = json.loads(DUAL_MARKER.read_text())
        sources = json.loads(Path(marker["source_config"]).read_text())["sources"]
        db = Path(sources[-1]["path"])
        if not db.is_absolute():
            raise ValueError("absolute capture database required")
        logs = db.parent / "logs"
    settings_path = db.parent / "settings.json"
    if not activated and not settings_path.exists():
        settings = {}
    else:
        settings = json.loads(settings_path.read_text())
    if not isinstance(settings, dict):
        raise ValueError("worker settings must be an object")
    raw_port = settings["CLAUDE_MEM_WORKER_PORT"] if activated else settings.get("CLAUDE_MEM_WORKER_PORT", 37701)
    if isinstance(raw_port, bool) or not isinstance(raw_port, (str, int)):
        raise ValueError("invalid worker port")
    port = int(raw_port)
    if not 1 <= port <= 65535:
        raise ValueError("invalid worker port")
    if "CLAUDE_MEM_DATA_DIR" in settings:
        if Path(settings["CLAUDE_MEM_DATA_DIR"]).resolve() != db.parent.resolve():
            raise ValueError("worker data directory mismatch")
    return f"http://127.0.0.1:{port}/api/health", db, logs


def _worker_generation_diagnostics(db: Path | None = None, log_dir: Path | None = None) -> dict:
    """把“进程活着”和“素材真的变成了 observation”拆成两个独立信号。

    `/api/health=ok` 只证明 worker HTTP 进程存在。真正要回答的是：**送进去的批次
    有没有变成 observation**。所以这里数的是「最新一条 observation 之后又有多少批
    被丢弃」——与失败原因无关，401 / 400 / 502 / prompt-too-long 一视同仁。

    空闲免疫：没有流量就没有丢弃，`discards_since_observation` 恒为 0，不会因为
    “夜里没人干活所以没有新 observation”而误判——那正是此前三轮误报的病根。
    """
    db = CM_DB if db is None else db
    log_dir = CM_LOG_DIR if log_dir is None else log_dir
    observation_epoch = None
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=8)
            row = con.execute("SELECT MAX(created_at_epoch) FROM observations").fetchone()
            con.close()
            observation_epoch = _epoch_seconds(row[0] if row else None)
        except Exception:  # noqa: BLE001 - DB 读失败由 storage 节点独立报告
            pass

    failure_epoch = queue_depth = queue_epoch = None
    discards = 0
    failure_hint = None
    try:
        logs = sorted(log_dir.glob("claude-mem-*.log"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        logs = []
    # worker 会同时写按启动日与按自然日命名的多个日志，不能只看 mtime 最新的一份。
    # 取最近活跃的四份，按行内时间戳合并“最新失败”“最新队列深度”“丢弃计数”。
    for path in logs[:4]:
        path_failure = path_queue_depth = path_queue_epoch = None
        for line in _worker_log_lines_reverse(path):
            line_epoch = _log_epoch(line)
            if line_epoch is None:
                # 没有时间戳前缀 = 不是一条日志记录，是上一条记录的续行（多为工具调用
                # 原文的多行 dump）。续行里出现 queueDepth= / outputClass= / Timeout 的
                # 都是被记录的**别人的命令文本**，不是 worker 的状态；一律跳过，
                # 既不计数也不作为回溯终点。
                continue
            if path_queue_depth is None and "[WORKER]" in line:
                depth = _QUEUE_DEPTH_RE.search(line)
                if depth is not None:
                    path_queue_depth = int(depth.group(1))
                    path_queue_epoch = line_epoch
            if path_failure is None and "[PARSER]" in line and "SDK authentication failed" in line:
                path_failure = line_epoch
            cls = _OUTPUT_CLASS_RE.search(line)
            is_discard = cls is not None and cls.group(1) not in _GOOD_OUTPUT_CLASSES
            newer_than_obs = observation_epoch is None or line_epoch > observation_epoch
            if is_discard:
                # 只数「比最新 observation 更新」的丢弃：更早的已被一次成功落库证明翻篇。
                if newer_than_obs:
                    discards += 1
                elif line_epoch is not None:
                    # 倒读时已越过最新 observation，本文件再往前都是旧账，停。
                    break
            # 原因提取与丢弃计数解耦：鉴权失败行不带 outputClass，但同样要如实报因。
            if (failure_hint is None and newer_than_obs
                    and ("[PARSER]" in line or "[SDK" in line)):
                failure_hint = _failure_hint(line)
            if path_failure is not None and path_queue_depth is not None and discards:
                if observation_epoch is None:
                    break
        if path_failure is not None and (
                failure_epoch is None or path_failure > failure_epoch):
            failure_epoch = path_failure
        if path_queue_epoch is not None and (
                queue_epoch is None or path_queue_epoch > queue_epoch):
            queue_epoch = path_queue_epoch
            queue_depth = path_queue_depth

    return {
        "auth_failure_epoch": failure_epoch,
        "observation_epoch": observation_epoch,
        "queue_depth": queue_depth,
        "discards_since_observation": discards,
        "failure_hint": failure_hint,
        "auth_unrecovered": bool(
            failure_epoch is not None
            and (observation_epoch is None or observation_epoch <= failure_epoch)
        ),
        "generation_stalled": discards >= GENERATION_STALL_DISCARDS,
    }


def probe_worker() -> dict:
    """claude-mem worker：HTTP 存活与 observation 产出链路都必须健康。"""
    try:
        health, db, log_dir = _worker_runtime()
    except Exception as exc:  # configuration errors must not expose settings values
        return {"id": "worker", "layer": "worker", "label": "claude-mem",
                "state": RED, "detail": f"当前采集 worker 配置不可读（{type(exc).__name__}）"}
    port = health.split(":")[-1].split("/")[0]
    data, err = http_json(health, timeout=4, retries=2)
    if err or not data:
        return {"id": "worker", "layer": "worker", "label": "claude-mem",
                "state": RED, "detail": f"health 不可达（{err or 'empty'}）@ :{port}"}
    up = int(data.get("uptime") or 0)
    diag = _worker_generation_diagnostics(db, log_dir)
    metrics = {"pid": data.get("pid"), "uptime_s": up,
               "queue_depth": diag["queue_depth"],
               "discards_since_observation": diag["discards_since_observation"]}

    if diag["auth_unrecovered"] or diag["generation_stalled"]:
        obs_age = (time.time() - diag["observation_epoch"]
                   if diag["observation_epoch"] is not None else None)
        queue = (f"；内存队列 {diag['queue_depth']}"
                 if diag["queue_depth"] is not None else "")
        # 原因取自日志实况，不硬编码。此前这里写死“401 invalid_api_key”，
        # 而 8/28 起真实故障已换成 400 anthropic-beta —— 措辞本身会撒谎。
        reason = diag["failure_hint"] or "未能从日志提取具体原因"
        if diag["generation_stalled"]:
            what = (f"观察产出停滞：最新 observation 之后已丢弃 "
                    f"{diag['discards_since_observation']} 批，无一落库")
        else:
            what = "鉴权失败尚未被新的 observation 证明恢复"
        return {
            "id": "worker", "layer": "worker", "label": "claude-mem",
            "state": RED, "metrics": metrics,
            "detail": (f"⚠️ {what}（{reason}）；"
                       f"最后落库 {human_idle(obs_age)}前{queue}"),
        }
    return {"id": "worker", "layer": "worker", "label": "claude-mem",
            "state": GREEN if data.get("status") == "ok" else RED,
            "metrics": metrics,
            "detail": (f"v{data.get('version')} pid={data.get('pid')} "
                       f"已运行 {human_idle(up)}｜{(data.get('ai') or {}).get('authMethod', '?')}")}


def probe_sqlite() -> tuple[dict, int | None]:
    """SQLite 层：WAL 模式下主库 mtime 会骗人，所以三个都量。"""
    db = active_capture_db()
    if not db.exists():
        return ({"id": "sqlite", "layer": "storage", "label": "SQLite",
                 "state": RED, "detail": f"{db} 不存在"}, None)
    wal = db.with_name(db.name + "-wal")
    now = time.time()
    main_idle = now - db.stat().st_mtime
    wal_idle = (now - wal.stat().st_mtime) if wal.exists() else None
    wal_mb = (wal.stat().st_size / 1048576) if wal.exists() else 0.0
    max_id, mode = None, "?"
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=8)
        mode = con.execute("PRAGMA journal_mode;").fetchone()[0]
        max_id = con.execute("SELECT MAX(id) FROM observations;").fetchone()[0]
        con.close()
    except Exception as e:  # noqa: BLE001
        return ({"id": "sqlite", "layer": "storage", "label": "SQLite",
                 "state": RED, "detail": f"读库失败 {type(e).__name__}"}, None)
    # 真正的新鲜度看 WAL（WAL 模式下），不看主库
    eff_idle = wal_idle if (mode == "wal" and wal_idle is not None) else main_idle
    state = GREEN if eff_idle < TOOL_FRESH_S else AMBER
    detail = (f"{db.parent.name}/{db.name}｜journal_mode={mode}｜MAX(obs.id)={max_id}｜"
              f"WAL {wal_mb:.1f}MB 更新于 {human_idle(wal_idle)}前｜"
              f"主库 mtime {human_idle(main_idle)}前")
    if mode == "wal" and wal_idle is not None and main_idle - wal_idle > 3600:
        detail += "  ⚠️ 主库 mtime 明显滞后于 WAL —— 任何用主库 mtime/sha 判变化的逻辑都会失效"
    return ({"id": "sqlite", "layer": "storage", "label": "SQLite",
             "state": state, "idle_seconds": int(eff_idle), "idle_human": human_idle(eff_idle),
             "metrics": {"max_obs_id": max_id, "wal_mb": round(wal_mb, 1), "journal_mode": mode},
             "detail": detail}, max_id)


def active_capture_db() -> Path:
    """当前一代采集写入的库。双源启用后旧库不再增长，读它会把工具判成久未使用。

    新一代库从旧库克隆了完整历史（见 claude-mem-sources.json 的 after_id），
    所以单读它就能得到各工具的完整统计。读不到配置时退回旧库。
    """
    if not DUAL_MARKER.exists():
        return CM_DB
    try:
        marker = json.loads(DUAL_MARKER.read_text())
        sources = json.loads(Path(marker["source_config"]).read_text())["sources"]
        return Path(sources[-1]["path"])
    except Exception:  # noqa: BLE001 - 同步节点会单独把读不到配置判红
        return CM_DB


def dual_capture_state() -> dict | None:
    """双源启用时，返回聚合库水位和各源尚未并入聚合库的行。未启用返回 None。

    合并这一步卡住时聚合库不再增长、NAS 与它保持一致，只看「聚合库 vs NAS」
    同样是绿的 —— 所以未合并的源行必须单独算进积压。
    """
    if not DUAL_MARKER.exists():
        return None
    state = {"aggregate_max": None, "unmerged": 0, "unmerged_oldest": None, "error": None}
    try:
        marker = json.loads(DUAL_MARKER.read_text())
        sources = json.loads(Path(marker["source_config"]).read_text())["sources"]
        con = sqlite3.connect(f"file:{AGGREGATE_DB}?mode=ro", uri=True, timeout=8)
        try:
            state["aggregate_max"] = con.execute(
                "SELECT MAX(id) FROM observations;").fetchone()[0]
            cursors = dict(con.execute("SELECT name, last_id FROM source_cursor;").fetchall())
        finally:
            con.close()
        for source in sources:
            src = sqlite3.connect(f"file:{source['path']}?mode=ro", uri=True, timeout=8)
            try:
                count, oldest = src.execute(
                    "SELECT COUNT(*), MIN(created_at_epoch) FROM observations WHERE id > ?;",
                    (cursors[source["name"]],)).fetchone()
            finally:
                src.close()
            state["unmerged"] += count or 0
            oldest = _epoch_seconds(oldest)
            if oldest is not None and (state["unmerged_oldest"] is None
                                       or oldest < state["unmerged_oldest"]):
                state["unmerged_oldest"] = oldest
    except Exception as e:  # noqa: BLE001
        state["error"] = f"{type(e).__name__}: {e}"[:120]
    return state


def probe_sync(local_max: int | None, nas_host: str | None) -> dict:
    """Mac→NAS 同步跳：T-0028 的现场。判据是两侧 MAX(obs.id) 的落差。"""
    def _sync_runs_since(lines: list[str], since_epoch: float) -> int:
        """同步器在 since_epoch 之后真正执行了几次。

        每次运行都写一行 `YYYY-MM-DD HH:MM:SS ...`。数"跑过几次"而不是"过了几
        分钟"，是因为墙钟时间在可休眠设备上根本不代表机会次数（见本文件顶部
        SYNC_STALL_RED_CYCLES 处的说明）。
        """
        runs = 0
        for line in reversed(lines):
            if dual is not None and LEGACY_FENCED in line:
                continue           # 被隔离的旧作业每轮都写一行，但它不搬数据
            stamp = line[:19]
            try:
                moment = time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                continue           # 非时间戳行(如脚本报错输出)不计入机会次数
            if moment < since_epoch:
                break              # 日志是时序的，早于窗口即可停止回溯
            runs += 1
        return runs

    dual = dual_capture_state()
    ref_db = CM_DB
    if dual is not None:
        local_max, ref_db = dual["aggregate_max"], AGGREGATE_DB
    last_line = ""
    sync_lines: list[str] = []
    if SYNC_LOG.exists():
        try:
            sync_lines = SYNC_LOG.read_text(errors="replace").splitlines()
            active = [l for l in sync_lines
                      if dual is None or LEGACY_FENCED not in l]
            last_line = active[-1] if active else ""
        except Exception:  # noqa: BLE001
            pass
    stamp_age = None
    if SYNC_STAMP.exists():
        stamp_age = time.time() - SYNC_STAMP.stat().st_mtime

    nas_max: int | None = None
    nas_integrity: str | None = None
    nas_err = None
    if nas_host:
        # 一次往返同时取完整性和 watermark。**必须查 integrity_check**：
        # 传输被截断时 NAS 上会落一个短文件，SELECT MAX(id) 直接报
        # "database disk image is malformed"、取不到数 —— 如果只看 MAX(id)
        # 拿不到就判 amber「读不到」，那么**库损坏这件事就是静默的**
        # （amber 按设计不告警）。这正是本项目要抓的失效类型，2026-08-21
        # 在探针自己身上复现了一次。
        out, nas_err = sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                           "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", nas_host,
                           f"sqlite3 -readonly '{NAS_DB}' 'PRAGMA integrity_check;' 2>&1 | head -1; "
                           f"echo '@@'; "
                           f"sqlite3 -readonly '{NAS_DB}' 'SELECT MAX(id) FROM observations;' 2>&1"],
                          timeout=25)
        if "@@" in out:
            integ_raw, max_raw = out.split("@@", 1)
            nas_integrity = integ_raw.strip()
            if max_raw.strip().isdigit():
                nas_max = int(max_raw.strip())

    node = {"id": "sync", "layer": "transport", "label": "Mac→NAS",
            "metrics": {"local_max_obs_id": local_max, "nas_max_obs_id": nas_max,
                        "nas_integrity": nas_integrity}}

    # 库损坏 = RED。它和"NAS 连不上"是两件完全不同的事：前者是数据已经坏了、
    # ingester 正在读一个坏库；后者多半是 tailscale 抖一下，下轮就好。
    if nas_integrity and nas_integrity != "ok":
        node["state"] = RED
        node["detail"] = (f"⚠️ NAS 侧 db 已损坏：{nas_integrity[:80]}"
                          f"｜ingester 正在读一个坏库，需重传全量（见 T-0033）")
        return node

    if dual is not None and dual["error"]:
        # 双源已启用却读不到源或聚合库：判据失去比对对象，必须出声。
        node["state"] = RED
        node["detail"] = f"读不到双源采集的源库/聚合库（{dual['error']}），无法判断同步是否在走"
        return node

    if nas_max is None:
        # 走到这里说明 ssh 本身没通（或输出格式不对）—— 传输层抖动，暂态。
        node["state"] = AMBER
        node["detail"] = f"读不到 NAS 侧 db（{nas_err or 'no host'}）｜最后日志：{last_line[-60:]}"
        return node

    lag = (local_max or 0) - nas_max
    unmerged = dual["unmerged"] if dual is not None else 0
    node["metrics"]["unmerged_rows"] = unmerged if dual is not None else None
    if lag < 0:
        # NAS 不可能比它的来源多：负落差说明比错了库，判据已经失效。
        node["metrics"]["lag_rows"] = lag
        node["state"] = RED
        node["detail"] = (f"落差为负（本机 {local_max} / NAS {nas_max}）：探针比对的不是"
                          f"同步实际发布的库，无法判断同步是否在走")
        return node
    lag += unmerged
    node["metrics"]["lag_rows"] = lag
    node["metrics"]["since_last_sync_s"] = int(stamp_age) if stamp_age else None

    # 积压行等了多久 = now - 最老未同步行的 created_at。这才是"数据被卡多久"
    # 本身;stamp_age 会被空闲期污染(见顶部第三轮注释)。
    backlog_age = None
    if lag > 0:
        try:
            oldest = None
            if (local_max or 0) > nas_max:
                con = sqlite3.connect(f"file:{ref_db}?mode=ro", uri=True, timeout=8)
                row = con.execute(
                    "SELECT MIN(created_at_epoch) FROM observations WHERE id > ?;",
                    (nas_max,)).fetchone()
                con.close()
                oldest = _epoch_seconds(row[0]) if row else None
            if dual is not None and dual["unmerged_oldest"] is not None:
                oldest = (dual["unmerged_oldest"] if oldest is None
                          else min(oldest, dual["unmerged_oldest"]))
            if oldest is not None:
                backlog_age = max(0.0, time.time() - oldest)
        except Exception:  # noqa: BLE001
            backlog_age = None
        # 注意:算不到时**不要**退回 stamp_age —— 那正是本轮要消除的假红来源
        # (空闲越久 stamp_age 越大)。算不出就判 amber(留意、不告警)，别猜。
    # 用 is not None:0.0 是合法值(刚产生的积压)，别被当成"算不出"
    node["metrics"]["backlog_age_s"] = (
        int(backlog_age) if backlog_age is not None else None)

    # 积压期间同步器真正跑了几次。这是"周期数"的唯一诚实来源。
    runs_since = (_sync_runs_since(sync_lines, time.time() - backlog_age)
                  if backlog_age is not None else None)
    node["metrics"]["sync_runs_since_backlog"] = runs_since

    if lag <= 0:
        node["state"] = GREEN          # 追平了就是健康，无关多久没同步
    elif backlog_age is None:
        node["state"] = AMBER          # 有落差但算不出等待时长，留意不报警
    elif runs_since is not None and runs_since >= SYNC_STALL_RED_CYCLES:
        node["state"] = RED            # 给过 3 次机会仍未追平 = 真故障
    elif backlog_age > SYNC_STALL_AMBER_S:
        # 等得久但同步器没跑够 3 次:多半是机器休眠。留意，不报警。
        # 代价说明白:若同步器本身死了(一次都不跑)，这里只会黄不会红。
        # 那种"任务没在跑"应由 launchd 任务存活性单独判定，不该混进本判据 ——
        # 混进来正是它此前用墙钟冒充周期数的原因。
        node["state"] = AMBER
    else:
        node["state"] = GREEN          # 积压刚产生，属本周期正常累积

    node["idle_seconds"] = int(stamp_age) if stamp_age else None
    node["idle_human"] = human_idle(stamp_age)
    node["detail"] = (f"落差 {lag} 条（本机 {local_max} / NAS {nas_max}"
                      + (f"，另有 {unmerged} 条未并入聚合库" if unmerged else "") + "）｜"
                      + (f"积压最久 {human_idle(backlog_age)}｜" if backlog_age else "")
                      + f"上次成功同步 {human_idle(stamp_age)}前｜最后日志：{last_line[-48:]}")
    if runs_since is not None:
        node["detail"] += f"｜期间同步器执行 {runs_since} 次"
    if node["state"] == RED:
        node["detail"] += (f"  ⚠️ 最老未同步 obs 已等 {human_idle(backlog_age)}（{lag} 条），"
                           f"同步器已跑 {runs_since} 次仍未追平，kg-hub 拿不到新观察")
    elif (node["state"] == AMBER and runs_since == 0
          and backlog_age is not None and backlog_age > SYNC_STALL_AMBER_S):
        node["detail"] += "  ｜同步器在此期间一次都没轮到执行（机器多半在休眠），不判故障"
    elif lag >= SYNC_LAG_ROWS_HUGE:
        node["detail"] += f"  ｜积压 {lag} 条偏大，留意是否在追赶"
    return node


NAS_REFINERY_STATUS = "/volume2/4T/kg-hub-data/refinery-state/status.json"
NAS_RAW_STATUS = "/volume2/4T/kg-hub-data/raw-sync-state/status.json"
REFINERY_STALE_S = 15 * 60       # heartbeat_at 超过这么久没更新 = refinery 可能死了
# A brief Docker/log sink hiccup must page someone, but a historical count must
# not hold the topology red forever after logging has recovered.
REFINERY_LOG_DROP_ALERT_S = 15 * 60


def timestamp_age(value: object) -> int | None:
    """ISO 时间戳距今秒数；支持 Docker 的 Z 后缀，未来时间一律无效。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        age = time.time() - parsed.timestamp()
        return int(age) if age >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _archive_consumers(out, enabled, container, command_ok, status, ps_error):
    """The refinery name is shared. A running legacy command is an incident."""
    rf, ig = out[1], out[2]
    weekly = {"id": "weekly_report", "layer": "consumer", "label": "图谱周报"}
    out.append(weekly)
    for node, name in ((ig, "kg-hub-ingester"), (weekly, "kg-hub-weekly-report"),
                       (rf, "kg-hub-refinery")):
        if ps_error:
            node.update(state=RED, detail="无法核实 NAS 容器启停状态")
        elif container(name) is not None:
            node.update(state=RED, detail=f"{name} 在计划停用期间运行")
        else:
            node.update(state=GREY, detail="已按方案 B 停用")
    if ps_error or enabled is False:
        return
    if enabled is not True:
        rf.update(state=RED, detail="服务未提供有效的原文同步开关")
        return
    rf["label"] = "原文同步"
    running = container("kg-hub-refinery")
    if not running or not running.startswith("Up") or "unhealthy" in running or "Paused" in running:
        rf.update(state=RED, detail="原文同步容器未正常运行")
    elif not command_ok:
        rf.update(state=RED, detail="refinery 入口与原文同步不符，请核对旧抽取循环是否重启")
    elif not isinstance(status, dict) or status.get("component") != "raw_sync":
        rf.update(state=RED, detail="原文同步状态文件不可用")
    else:
        epoch, interval = status.get("updated_at_epoch"), status.get("interval_sec")
        last, high = status.get("last_id"), status.get("source_max_id")
        if (any(type(n) is not int for n in (epoch, interval, last, high))
                or not 0 <= last <= high or not 0 < interval <= 3600
                or not 0 <= time.time() - epoch <= 2 * interval + 60):
            rf.update(state=RED, detail="原文同步状态无效或已过期")
        elif (status.get("status") not in ("running", "ok") or status.get("error")
              or (status.get("status") == "ok" and status.get("pending_id") is not None)):
            rf.update(state=RED, detail="原文同步失败，请核对未确认回执")
        else:
            phase = "正在同步" if status["status"] == "running" else "本轮完成"
            rf.update(state=GREEN if last == high else AMBER,
                      detail=f"{phase} · 已处理 ID {last} · 副本最新 ID {high}",
                      metrics={"last_id": last, "source_max_id": high,
                               "heartbeat_age_s": int(time.time() - epoch)})


def probe_nas_chain(nas_host: str | None, local_max: int | None, *,
                    health: dict | None = None) -> list[dict]:
    """NAS 侧的消费链路：副本库 → refinery / ingester 容器 → kg-hub。

    这段以前完全没在拓扑上 —— 图止于「传输 → kg-hub」，中间三跳是黑的。
    可是数据卡住最常见的位置恰恰在这里（副本损坏、refinery 被温度门控歇工、
    容器挂了），看板却什么都不显示。

    一次 ssh 取三样：副本自身状态、refinery 的 status.json、容器存活。
    """
    out = [
        {"id": "nasdb", "layer": "nasdb", "label": "claude-mem 副本",
         "state": GREY, "detail": "未探测"},
        {"id": "refinery", "layer": "consumer", "label": "refinery",
         "state": GREY, "detail": "未探测"},
        {"id": "ingester", "layer": "consumer", "label": "ingester",
         "state": GREY, "detail": "未探测"},
    ]
    active = bool(health and (health.get("plan_b") == "active" or health.get("background_frozen") is True))
    if not nas_host:
        if active:
            for node in out[1:]:
                node.update(state=RED, detail="未配置 NAS 主机，无法核实后台任务")
        return out

    dk = "sudo -n /var/packages/ContainerManager/target/usr/bin/docker"
    status_path = NAS_RAW_STATUS if active else NAS_REFINERY_STATUS
    command_check = ""
    if active:
        # Never include inspect output, environment or deployment secrets in
        # the snapshot. Return only the result of the exact command comparison.
        command_check = (
            f"rcmd=$({dk} inspect --format '{{{{json .Config.Cmd}}}}' kg-hub-refinery 2>/dev/null); "
            """[ "$rcmd" = '["python","-m","tools.raw_sync"]' ] && echo raw_command=ok; """
        )
    cmd = (
        f"echo \"size=$(wc -c < '{NAS_DB}' 2>/dev/null)\"; "
        f"echo \"integ=$(sqlite3 -readonly '{NAS_DB}' 'PRAGMA integrity_check;' 2>/dev/null | head -1)\"; "
        f"echo \"max=$(sqlite3 -readonly '{NAS_DB}' 'SELECT MAX(id) FROM observations;' 2>/dev/null)\"; "
        f"echo \"mtime=$(date -r '{NAS_DB}' +%s 2>/dev/null)\"; "
        f"echo \"status_mtime=$(date -r '{status_path}' +%s 2>/dev/null)\"; "
        f"echo \"refinery_started=$({dk} inspect --format '{{{{.State.StartedAt}}}}' kg-hub-refinery 2>/dev/null)\"; "
        f"echo 'status_begin'; cat '{status_path}' 2>/dev/null; echo; echo 'status_end'; "
        f"{command_check}"
        f"{dk} ps --format '{{{{.Names}}}}|{{{{.Status}}}}' 2>/dev/null"
    )
    raw, err = sh(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                   "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
                   nas_host, cmd], timeout=30)
    if err and not raw:
        for n in out:
            n["state"] = RED if active else AMBER
            n["detail"] = f"NAS 探测失败（{err}）"
        return out

    def field(k):
        m = re.search(rf"^{k}=(.*)$", raw, re.M)
        return (m.group(1).strip() if m else "")

    status_mtime = field("status_mtime")
    status_mtime_age = None
    if status_mtime.isdigit():
        candidate_age = int(time.time()) - int(status_mtime)
        status_mtime_age = candidate_age if candidate_age >= 0 else None
    refinery_started_age = timestamp_age(field("refinery_started"))
    in_migration_grace = (refinery_started_age is not None
                          and refinery_started_age <= REFINERY_STALE_S)

    # —— 副本库 ——
    integ, size, nmax, mtime = field("integ"), field("size"), field("max"), field("mtime")
    db = out[0]
    db["metrics"] = {"size_bytes": int(size) if size.isdigit() else None,
                     "max_obs_id": int(nmax) if nmax.isdigit() else None}
    if not size or not size.isdigit():
        db["state"] = RED
        db["detail"] = "副本文件不存在"
    elif integ != "ok":
        # 库损坏 ≠ 连不上。前者是数据已经坏了、refinery 正在读坏库。
        db["state"] = RED
        db["detail"] = f"⚠️ 副本损坏：{integ[:60]}"
    else:
        age = None
        if mtime.isdigit():
            age = int(time.time()) - int(mtime)
            db["idle_seconds"] = age
            db["idle_human"] = human_idle(age)
        lag = (local_max or 0) - int(nmax) if nmax.isdigit() else None
        db["state"] = GREEN
        db["detail"] = (f"[home-nas] {int(size)/1048576:.1f} MB · MAX(id)={nmax}"
                        + (f" · 落后本机 {lag} 条" if lag else " · 与本机一致")
                        + " · 剥离版(仅 observations+sdk_sessions)")

    # —— 容器存活 ——
    ps = dict(l.split("|", 1) for l in raw.splitlines() if "|" in l and not l.startswith("#"))
    def container(name):
        for k, v in ps.items():
            if k.strip() == name:
                return v.strip()
        return None

    # —— refinery ——
    rf = out[1]
    st_txt = ""
    m = re.search(r"status_begin\n(.*?)\nstatus_end", raw, re.S)
    if m:
        st_txt = m.group(1).strip()
    cs = container("kg-hub-refinery")
    try:
        js = json.loads(st_txt) if st_txt else {}
    except Exception:  # noqa: BLE001
        js = {}
    if active:
        _archive_consumers(out, health.get("raw_sync"), container,
                           field("raw_command") == "ok", js, err)
        return out
    if health is not None and (health.get("status") != "ok"
                               or health.get("plan_b", "off") not in ("off", "shadow")):
        for n in out[1:]:
            n.update(state=AMBER, detail="服务运行模式不可核实，暂不判断后台任务")
        return out
    if cs is None:
        rf["state"] = RED
        rf["detail"] = "容器 kg-hub-refinery 不在运行"
    elif not js:
        # 镜像升级后给 15 分钟生成首个 status；超过宽限仍无文件，不能无限黄灯。
        age = refinery_started_age if in_migration_grace else (
            status_mtime_age if status_mtime_age is not None else refinery_started_age)
        rf["idle_seconds"] = age
        rf["idle_human"] = human_idle(age)
        rf["metrics"] = {"status_mtime_age_s": status_mtime_age,
                         "container_started_age_s": refinery_started_age}
        if in_migration_grace:
            rf["state"] = AMBER
            rf["detail"] = (f"容器 {cs}，但读不到有效 status.json "
                            f"（迁移宽限 {REFINERY_STALE_S // 60} 分钟）")
        elif age is None or age > REFINERY_STALE_S:
            rf["state"] = RED
            rf["detail"] = (f"⚠️ 容器 {cs}，但 status.json 已缺失"
                            + (f" {human_idle(age)}" if age is not None else "且无可用时间戳")
                            + f"（迁移宽限 {REFINERY_STALE_S // 60} 分钟已过）")
        else:
            rf["state"] = AMBER
            rf["detail"] = (f"容器 {cs}，但读不到有效 status.json "
                            f"（迁移宽限 {REFINERY_STALE_S // 60} 分钟）")
    else:
        heartbeat_age = timestamp_age(js.get("heartbeat_at"))
        progress_age = timestamp_age(js.get("ts"))
        try:
            log_dropped_total = max(0, int(js.get("log_dropped_total") or 0))
        except (TypeError, ValueError):
            log_dropped_total = 0
        log_last_drop_at = js.get("log_last_drop_at")
        log_drop_age = timestamp_age(log_last_drop_at)
        rf["idle_seconds"] = heartbeat_age
        rf["idle_human"] = human_idle(heartbeat_age)
        rf["metrics"] = {k: js.get(k) for k in
                         ("live_cursor", "backlog_remaining", "disk_temp", "per_cycle")}
        rf["metrics"].update({"heartbeat_at": js.get("heartbeat_at"),
                              "heartbeat_age_s": heartbeat_age,
                              "progress_age_s": progress_age,
                              "status_mtime_age_s": status_mtime_age,
                              "log_dropped_total": log_dropped_total,
                              "log_last_drop_at": log_last_drop_at,
                              "log_last_drop_age_s": log_drop_age})
        bl, dt = js.get("backlog_remaining"), js.get("disk_temp")
        base = (f"心跳 {human_idle(heartbeat_age)}前 · "
                f"处理状态 {human_idle(progress_age)}前 · 游标 {js.get('live_cursor')} · "
                f"积压 {bl} · 盘温 {dt}°C")
        if log_dropped_total and log_drop_age is None:
            rf["state"] = RED
            rf["detail"] = (f"⚠️ 日志队列累计丢弃 {log_dropped_total} 条，但 "
                            f"log_last_drop_at 无效，无法确认已恢复 · {base}")
        elif log_dropped_total and log_drop_age <= REFINERY_LOG_DROP_ALERT_S:
            rf["state"] = RED
            rf["detail"] = (f"⚠️ 日志队列最近 {human_idle(log_drop_age)} 丢弃；"
                            f"累计 {log_dropped_total} 条（{REFINERY_LOG_DROP_ALERT_S // 60} 分钟"
                            f"告警窗口内）· {base}")
        elif js.get("last_error"):
            rf["state"] = RED
            rf["detail"] = f"last_error: {str(js['last_error'])[:60]} · {base}"
        elif heartbeat_age is None:
            # 老镜像仅可短暂迁移；过宽限仍无独立心跳就是存活信号缺失。
            fallback_age = (progress_age if progress_age is not None else status_mtime_age)
            if in_migration_grace:
                rf["state"] = AMBER
                rf["detail"] = (f"容器 {cs}，但 status.json 未含有效 heartbeat_at "
                                f"（迁移宽限 {REFINERY_STALE_S // 60} 分钟）· {base}")
            else:
                rf["state"] = RED
                fallback = ("ts 与文件 mtime 均不可用" if fallback_age is None
                            else f"旧状态 {human_idle(fallback_age)}前")
                rf["detail"] = (f"⚠️ status.json 未含有效 heartbeat_at，迁移宽限已过；{fallback} · "
                                f"{base}")
        elif heartbeat_age > REFINERY_STALE_S:
            # 真正的独立心跳停了才是故障；处理进度可能被长批次拖慢。
            rf["state"] = RED
            rf["detail"] = f"⚠️ 心跳 {human_idle(heartbeat_age)}没更新，refinery 可能已死 · {base}"
        elif js.get("thermal_hold"):
            rf["state"] = AMBER
            rf["detail"] = f"温度门控歇工（盘温 {dt}°C 超阈）· {base}"
        elif js.get("idle_outside_window"):
            rf["state"] = AMBER
            rf["detail"] = f"工作窗口外待命（按实时配置）· {base}"
        elif js.get("blackout_active"):
            rf["state"] = AMBER
            rf["detail"] = f"空档内不送任务（{js.get('blackout')}，路由器重启时段）· {base}"
        else:
            rf["state"] = GREEN
            rf["detail"] = f"[home-nas] 处理中 · {base}"

    # —— ingester（canonical docs 线，与 claude-mem 无关，并入 kg-hub）——
    ig = out[2]
    cs = container("kg-hub-ingester")
    if cs is None:
        ig["state"] = RED
        ig["detail"] = "容器 kg-hub-ingester 不在运行"
    else:
        ig["state"] = GREEN
        ig["detail"] = f"[home-nas] {cs} · canonical 文档线，每 600s 一轮（不读 claude-mem）"
    return out


def probe_kghub(url: str | None, token: str | None) -> list[dict]:
    """kg-hub 服务 + 图谱规模。"""
    if not url:
        return [{"id": "kghub", "layer": "kghub", "label": "kg-hub",
                 "state": GREY, "detail": "未配置 KG_HUB_URL"}]
    nodes = []
    h, err = http_json(f"{url}/health", timeout=6)
    ok = isinstance(h, dict) and h.get("status") == "ok"
    nodes.append({"id": "kghub", "layer": "kghub", "label": "kg-hub",
                  "metrics": {k: h[k] for k in ("status", "plan_b", "raw_sync", "background_frozen") if ok and k in h},
                  "state": GREEN if ok else RED,
                  "detail": (f"[home-nas] {url} 健康" if ok
                             else f"[home-nas] {url} 不可达（{err or 'bad status'}）")})
    if ok:
        st, _ = http_json(f"{url}/api/stats", timeout=8, token=token)
        if isinstance(st, dict) and st:
            ent = st.get("entities") or st.get("nodes")
            nodes.append({"id": "falkordb", "layer": "graph", "label": "FalkorDB",
                          "state": GREEN,
                          "metrics": {k: v for k, v in st.items() if isinstance(v, int)},
                          "detail": f"[home-nas] entities={ent} edges={st.get('edges')} episodes={st.get('episodes')}"})
        else:
            nodes.append({"id": "falkordb", "layer": "graph", "label": "FalkorDB",
                          "state": AMBER, "detail": "/api/stats 取数失败（可能需要 token）"})
    return nodes


# --------------------------------------------------------------------------

def build_edges(tool_seen: dict, nodes_by_id: dict) -> list[dict]:
    """链路的边。边的状态 = 下游节点是否收到了上游的东西。"""
    def st(nid: str) -> str:
        return (nodes_by_id.get(nid) or {}).get("state", GREY)

    edges = []
    # 本机设备 → 它上面跑的工具（只连本机那台，其它设备没探针连不出细节）
    me = os.uname().nodename.split(".")[0].lower()
    self_dev = next((n["id"] for n in nodes_by_id.values()
                     if n["layer"] == "device" and (
                         "本机" in (n.get("detail") or "") or me.startswith(n["label"].lower()))), None)

    for key, _, _ in KNOWN_TOOLS:
        tid, hid = f"tool:{key}", f"hook:{key}"
        if tid not in nodes_by_id:
            continue
        if self_dev:
            edges.append({"from": self_dev, "to": tid, "state": st(tid)})
        if hid not in nodes_by_id:
            continue
        edges.append({"from": tid, "to": hid,
                      "state": GREY if st(tid) == GREY else (
                          st(hid) if st(hid) != GREEN else GREEN)})
        edges.append({"from": hid, "to": "worker",
                      "state": GREY if st(tid) == GREY else (
                          GREEN if (key in tool_seen and st(hid) == GREEN) else st(hid))})

    # OpenClaw 支线：VPS 设备 → OpenClaw → 拉取 → kg-hub（绕过 claude-mem）
    oc_dev = next((n["id"] for n in nodes_by_id.values()
                   if n["layer"] == "device" and "oc-vps" in n["label"]), None)
    if "tool:openclaw" in nodes_by_id:
        if oc_dev:
            edges.append({"from": oc_dev, "to": "tool:openclaw", "state": st("tool:openclaw")})
        if "sync:openclaw" in nodes_by_id:
            edges.append({"from": "tool:openclaw", "to": "sync:openclaw",
                          "state": st("sync:openclaw")})
            edges.append({"from": "sync:openclaw", "to": "kghub",
                          "state": st("sync:openclaw") if st("sync:openclaw") != GREEN
                          else st("kghub")})
    # NAS 侧消费链:传输 → 副本库 → refinery → kg-hub；ingester 是独立的
    # canonical 文档线(不读 claude-mem),直接进 kg-hub。
    if "nasdb" in nodes_by_id:
        edges.append({"from": "sync", "to": "nasdb", "state": st("nasdb")})
        if "refinery" in nodes_by_id:
            edges.append({"from": "nasdb", "to": "refinery", "state": st("refinery")})
            edges.append({"from": "refinery", "to": "kghub",
                          "state": st("refinery") if st("refinery") != GREEN else st("kghub")})
    if "ingester" in nodes_by_id:
        edges.append({"from": "ingester", "to": "kghub",
                      "state": st("ingester") if st("ingester") != GREEN else st("kghub")})

    # NAS 设备 → kg-hub
    nas_dev = next((n["id"] for n in nodes_by_id.values()
                    if n["layer"] == "device" and "nas" in n["label"].lower()), None)
    if nas_dev and "kghub" in nodes_by_id:
        edges.append({"from": nas_dev, "to": "kghub", "state": st("kghub")})

    edges += [
        {"from": "worker", "to": "sqlite", "state": st("sqlite")},
        {"from": "sqlite", "to": "sync", "state": st("sync")},
        {"from": "sync", "to": "kghub", "state": st("sync") if st("sync") != GREEN else st("kghub")},
        {"from": "kghub", "to": "falkordb", "state": st("falkordb")},
    ]
    return [e for e in edges if e["from"] in nodes_by_id and e["to"] in nodes_by_id]


def _layer_defs():
    """层定义的唯一真源:topology.LAYERS。取不到时退回一份等价副本。"""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import topology  # noqa: PLC0415
        return topology.LAYERS
    except Exception:  # noqa: BLE001
        return [("device", "设备"), ("tool", "工具"), ("hook", "hook"),
                ("worker", "worker"), ("storage", "存储"), ("transport", "传输"),
                ("nasdb", "NAS 副本"), ("consumer", "消费容器"),
                ("kghub", "kg-hub"), ("graph", "图谱")]


def collect() -> dict:
    env = read_env(CM_ENV)
    url = (env.get("KG_HUB_URL") or "").rstrip("/") or None
    token = env.get("KG_HUB_API_TOKEN") or None
    nas_host = None
    if env.get("KG_HUB_FALKORDB_HOST"):
        nas_host = f"commiao@{env['KG_HUB_FALKORDB_HOST']}"

    device_nodes = probe_devices()
    tool_nodes, tool_seen = probe_tools()
    oc_nodes = probe_openclaw()
    tool_nodes += [n for n in oc_nodes if n["layer"] == "tool"]
    # 详细 hook 清单与职责由 config/hook_registry.json 统一维护。拓扑里的 hook
    # 节点保留作链路概览；独立 Hook 面板读取这份 inventory，区分配置/批准/执行证据。
    from hook_inventory import collect as collect_hook_inventory
    hook_inventory = collect_hook_inventory(tool_seen)
    hook_nodes = probe_hooks(tool_seen, hook_inventory)
    # hook 行序对齐工具行序，否则拓扑图上 tool→hook 的连线会交叉
    order = [n["id"].split(":", 1)[1] for n in tool_nodes]
    hook_nodes.sort(key=lambda h: (order.index(h["id"].split(":", 1)[1])
                                   if h["id"].split(":", 1)[1] in order else 99))
    from claude_mem_queue import collect as collect_queue
    try:
        queue_telemetry = collect_queue(HOME, http_json, time.time())
    except (OSError, sqlite3.Error, ValueError) as exc:
        queue_telemetry = {"current": [], "history": [], "error": type(exc).__name__}
    worker = probe_worker()
    sqlite_node, local_max = probe_sqlite()
    sync_node = probe_sync(local_max, nas_host)
    kg_nodes = probe_kghub(url, token)
    nas_nodes = probe_nas_chain(nas_host, local_max, health=kg_nodes[0].get("metrics", {}))

    nodes = (device_nodes + tool_nodes + hook_nodes + [worker, sqlite_node, sync_node]
             + [n for n in oc_nodes if n["layer"] == "transport"] + nas_nodes + kg_nodes)
    by_id = {n["id"]: n for n in nodes}
    edges = build_edges(tool_seen, by_id)

    worst = RED if any(n["state"] == RED for n in nodes) else (
        AMBER if any(n["state"] == AMBER for n in nodes) else GREEN)
    blockers = [{"id": n["id"], "label": n["label"], "detail": n.get("detail", "")}
                for n in nodes if n["state"] == RED]
    for tool in hook_inventory:
        if tool["state"] == RED and not any(
                b["id"] == f"hook-inventory:{tool['tool']}" for b in blockers):
            bad = [h for h in tool["hooks"] if h["state"] == RED]
            blockers.append({
                "id": f"hook-inventory:{tool['tool']}",
                "label": f"{tool['label']} Hook",
                "detail": "；".join(
                    f"{h['event']} {h['label']}："
                    + (h.get("status_detail") or {"missing": "未批准", "modified": "hash 不匹配",
                       "unknown": "无法核验", "not-configured": "未配置"}.get(h["approval"], h["approval"]))
                    for h in bad[:4]),
            })
            worst = RED

    return {
        "generated_at": now_iso(),
        # 稳定身份优先(KG_HUB_CAPTURE_HOST):OS 主机名会被 macOS 自动改号
        # (MacBook Pro (3)→MacBook-Pro-4),且与 Tailscale 设备名(mac-office)不符,
        # 导致 watchdog 的 device-liveness 身份匹配失配 → capture_monitor_unhealthy。
        # 显式配一个与 Tailscale DNSName 一致的稳定名,让匹配一劳永逸。
        "host": env.get("KG_HUB_CAPTURE_HOST") or os.uname().nodename.split(".")[0],
        "overall": worst,
        "blockers": blockers,
        # 唯一真源是 topology.LAYERS。这里曾经手抄一份,结果加了新层却漏改这里,
        # 节点探到了却整层不显示(device/graph 踩过一次,nasdb/consumer 又踩一次)。
        "layers": [k for k, _ in _layer_defs()],
        "nodes": nodes,
        "edges": edges,
        "hook_inventory": hook_inventory,
        "claude_mem_queue": queue_telemetry,
    }


def pretty(snap: dict) -> str:
    icon = {GREEN: "🟢", AMBER: "🟡", RED: "🔴", GREY: "⚪"}
    out = [f"采集链路拓扑  {snap['generated_at']}  host={snap['host']}  "
           f"总体={icon[snap['overall']]}{snap['overall']}", ""]
    for layer in snap["layers"]:
        group = [n for n in snap["nodes"] if n["layer"] == layer]
        if not group:
            continue
        out.append(f"[{layer}]")
        for n in group:
            idle = n.get("idle_human") or "—"
            out.append(f"  {icon[n['state']]} {n['label']:<22} 空闲 {idle:<8} {n.get('detail','')}")
        out.append("")
    if snap["blockers"]:
        out.append("阻塞点：")
        out += [f"  🔴 {b['label']}: {b['detail']}" for b in snap["blockers"]]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--report", action="store_true", help="POST 到 kg-hub /api/topology/report")
    ap.add_argument("--pretty", action="store_true", help="人眼可读输出")
    ap.add_argument("--out", type=str, default=None, help="同时写入该文件")
    ap.add_argument("--exit-zero", action="store_true",
                    help="总是返回 0。给 launchd/cron 用 —— 黄灯是被观测的常态而非"
                         "装置故障，让退出码携带健康度会把定时任务标成 errored，"
                         "淹掉真正的装置异常。健康度请从面板 / --out 的 JSON 读。")
    ap.add_argument("--html", type=str, default=None,
                    help="渲染成独立 HTML 文件（本机直接用浏览器打开，"
                         "不依赖 kg-hub 部署 —— 面板上线前的临时通道）")
    args = ap.parse_args()

    snap = collect()
    text = pretty(snap) if args.pretty else json.dumps(snap, ensure_ascii=False, indent=2)
    print(text)

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(snap, ensure_ascii=False, indent=2))

    if args.html:
        # 复用面板的同一套模板渲染，保证本机预览与 kg-hub 上线后长得一样
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        try:
            import topology  # noqa: PLC0415
            view = dict(snap)
            view.update({"_host": snap["host"], "_recv": snap["generated_at"],
                         "_age_s": 0, "_stale": False})
            html = topology._HTML.replace("__DATA__", json.dumps(
                {"snapshots": [view], "layers": topology.LAYERS,
                 "stale_after_s": topology.STALE_AFTER_S}, ensure_ascii=False))
            p = Path(args.html)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(html)
            print(f"[html] {p}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"[html] 渲染失败: {type(e).__name__}: {e}", file=sys.stderr)

    if args.report:
        env = read_env(CM_ENV)
        url = (env.get("KG_HUB_URL") or "").rstrip("/")
        if not url:
            print("[report] 跳过：未配置 KG_HUB_URL", file=sys.stderr)
            return 0
        # 与 worker 健康探测同样加重试：本任务的上报同为唤醒窗口受害者
        # （err.log 历史 3 次 `[report] 失败: URLError`）。上报失败会让 NAS 侧
        # 整轮不可判、进而沿用旧告警状态，一次抖动能拖出一段假红。
        _, err = http_json(f"{url}/api/topology/report", timeout=10,
                           token=env.get("KG_HUB_API_TOKEN"), method="POST", payload=snap,
                           retries=2)
        print(f"[report] {'失败: ' + err if err else 'ok'}", file=sys.stderr)

    # 退出码：红=2，黄=1，绿=0 —— 方便被 shell / 监控直接消费。
    # 但定时任务要用 --exit-zero：见该参数的 help。
    if args.exit_zero:
        return 0
    return {RED: 2, AMBER: 1}.get(snap["overall"], 0)


if __name__ == "__main__":
    sys.exit(main())
