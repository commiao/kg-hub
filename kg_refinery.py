"""kg-refinery — 统一知识摄入/提炼层,Phase A:Level-1 claude-mem 消费者。

REFINERY-DESIGN Phase A:复活休眠的 claude-mem 线。db 副本早已每 15min 同步到
NAS(sync_claude_mem_to_nas.sh),此前无消费者(4555 条积压)。本进程:

    NAS db 副本(ro) ──按项目阈值/最长等待调度──▶ ingest_filter 质量闸(复用)
        ──▶ POST /api/ingest(唯一治理写入通道:幂等键/备份/kind链/预拆分流)
             逐条 poll-drain 串行(尊重单写者,模式同 vps_push_capsules)

与退役的 claude_mem_obs 的关系:查询/正文拼装/过滤调用逐字段镜像。
该文件已于 2026-09-20 删除(它不被任何代码 import、也没有任何容器或作业执行,
16 处引用全是本文件里的血缘注释)。下面那些「镜像 claude_mem_obs.xxx」按函数名
去 git 历史找:`git log --all -- ingesters/claude_mem_obs.py`,最后一版在 d54cfde。
留着一份没人执行的副本,下一个人会以为它还在跑 —— 今天已经被这个形态骗过好几次。
(语义等价),唯一区别是写入从「直连 FalkorDB add_episode(无治理)」改为
「HTTP /api/ingest(全治理)」。旧水印(526 ingested + 2471 rejected)首轮自动迁移。

新旧数据分流:
  live    — id > boundary_id(首轮启动时的 db 最大 id):每轮全量处理,分钟级
  backlog — id ≤ boundary_id 的历史积压:按持久工作时间配置处理，
            与实时任务共用网关额度和温度保护

状态外露:/state/status.json(server 挂同卷 ro,门户「精炼层」卡读它)。

Env(compose):
  KG_HUB_URL(默认 http://kg_hub_server:8080)  KG_HUB_API_TOKEN
  KG_HUB_REFINERY_DB(默认 /data/claude-mem/claude-mem.db)
  KG_HUB_REFINERY_STATE(默认 /state)
  KG_HUB_REFINERY_INTERVAL_SEC(默认 90) KG_HUB_REFINERY_BACKLOG_PER_CYCLE(默认 50)
  KG_HUB_REFINERY_LIVE_PER_CYCLE(默认 50)
  KG_HUB_REFINERY_BACKLOG_DISPATCH_THRESHOLD(默认 200 条/项目)
  KG_HUB_REFINERY_LIVE_DISPATCH_THRESHOLD(默认 10 条/项目,历史清空后)
  KG_HUB_REFINERY_MAX_WAIT_SEC(默认 900;不足阈值时最久等待)
  KG_HUB_REFINERY_BACKLOG(默认 1;0=只处理 live,不烧积压)
"""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import logging.handlers
import os
import queue
import signal
import sqlite3
import sys
import threading
import time
import uuid
import refinery_window
import urllib.error
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from utils import refinery_recovery as recovery  # noqa: E402
from utils import release_request  # noqa: E402

import breakers  # noqa: E402
from utils.ingest_budget import ingest_ceiling_sec  # noqa: E402
from utils.ingest_filter import (  # noqa: E402
    QuotaTracker, evaluate, load_config, log_decision,
)

# 这条线调模型用的 business key —— 拓扑图上「refinery」那个节点的开关就是它。
BREAKER_KEY = "kg_hub.entity_extract"


# A Docker log driver can still stall when its sink is unavailable.  The refinery
# heartbeat shares this process with batch work, so its application logging must
# never wait for stderr.  The listener may block on stderr; producers only make
# a bounded, non-blocking queue attempt and deliberately drop excess records.
REFINERY_LOG_QUEUE_SIZE = 1_024


class DroppingQueueHandler(logging.handlers.QueueHandler):
    """Never block or synchronously report errors from a bounded log queue."""

    def __init__(self, log_queue: queue.Queue) -> None:
        super().__init__(log_queue)
        self._lock = threading.Lock()
        self._dropped = 0
        self._last_drop_at: str | None = None
        # `write_status` can be called repeatedly while this process is alive.
        # Remember which process-local drops have reached disk, so a heartbeat
        # never re-adds the same events to the persistent cumulative counter.
        self._persisted_dropped = 0
        self._persisted_total = 0

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    @property
    def last_drop_at(self) -> str | None:
        with self._lock:
            return self._last_drop_at

    def _record_drop(self) -> None:
        # This path deliberately contains no logging: it is used precisely
        # when a logging sink is unavailable or corrupt.
        try:
            timestamp = datetime.now(tz=timezone.utc).isoformat()
        except Exception:  # noqa: BLE001 - keep the producer fail-open
            timestamp = None
        with self._lock:
            self._dropped += 1
            if timestamp is not None:
                self._last_drop_at = timestamp

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except Exception:  # noqa: BLE001 - queue errors must not reach stderr
            self._record_drop()

    def emit(self, record: logging.LogRecord) -> None:
        """Override QueueHandler.emit so prepare errors cannot call handleError.

        The stdlib implementation forwards preparation/enqueue exceptions to
        ``handleError``. That may synchronously write to stderr, reintroducing
        the exact Docker-log backpressure that this queue isolates.
        """
        try:
            self.enqueue(self.prepare(record))
        except Exception:  # noqa: BLE001 - including formatter failures
            self._record_drop()

    def status_fields(self, persisted_total: object,
                      persisted_last_drop_at: object) -> tuple[int, str | None, int]:
        """Return durable log-loss fields and the snapshot used to make them."""
        try:
            prior_total = max(0, int(persisted_total or 0))
        except (TypeError, ValueError):
            prior_total = 0
        prior_last = (persisted_last_drop_at
                      if isinstance(persisted_last_drop_at, str) else None)
        with self._lock:
            total = max(prior_total, self._persisted_total)
            total += max(0, self._dropped - self._persisted_dropped)
            return total, self._last_drop_at or prior_last, self._dropped

    def mark_status_persisted(self, total: int, dropped_snapshot: int) -> None:
        """Acknowledge only fields that made it through the atomic file replace."""
        with self._lock:
            self._persisted_total = max(self._persisted_total, total)
            self._persisted_dropped = max(self._persisted_dropped, dropped_snapshot)


class NonBlockingQueueListener(logging.handlers.QueueListener):
    """Drain on clean exit, but never make shutdown wait on a stuck stderr."""

    def stop(self, timeout: float = 1.0) -> None:
        thread = self._thread
        if thread is None:
            return
        try:
            self.enqueue_sentinel()
        except queue.Full:
            # There is no value in preserving queued output during shutdown if
            # the listener cannot accept its sentinel. Drop it and retry.
            try:
                while True:
                    self.queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.enqueue_sentinel()
            except Exception:  # noqa: BLE001 - shutdown must remain fail-open
                return
        except Exception:  # noqa: BLE001 - shutdown must remain fail-open
            return
        thread.join(timeout=timeout)
        if not thread.is_alive():
            self._thread = None


def configure_refinery_logging() -> tuple[
        logging.Logger, DroppingQueueHandler, logging.handlers.QueueListener]:
    """Send refinery logs through a bounded queue before writing to stderr."""
    # Production logging must not invoke the logging module's synchronous
    # stderr diagnostics if a handler fails. DroppingQueueHandler additionally
    # overrides emit, so this is a defence-in-depth policy for listener errors.
    logging.raiseExceptions = False
    log_queue: queue.Queue = queue.Queue(maxsize=REFINERY_LOG_QUEUE_SIZE)
    queue_handler = DroppingQueueHandler(log_queue)
    stderr_handler = logging.StreamHandler()
    stderr_handler.setFormatter(logging.Formatter("%(asctime)s [refinery] %(message)s"))
    listener = NonBlockingQueueListener(log_queue, stderr_handler)

    refinery_log = logging.getLogger("refinery")
    refinery_log.setLevel(logging.INFO)
    refinery_log.handlers.clear()
    refinery_log.addHandler(queue_handler)
    refinery_log.propagate = False
    listener.start()
    return refinery_log, queue_handler, listener


log, REFINERY_LOG_HANDLER, REFINERY_LOG_LISTENER = configure_refinery_logging()


def shutdown_refinery_logging() -> None:
    """Stop the daemon listener when possible without delaying process exit."""
    try:
        REFINERY_LOG_LISTENER.stop()
    except Exception:  # noqa: BLE001 - logging cleanup must never block exit
        pass


def _handle_sigterm(signum: int, _frame: object) -> None:
    shutdown_refinery_logging()
    raise SystemExit(128 + signum)


atexit.register(shutdown_refinery_logging)

KG_HUB_URL = os.environ.get("KG_HUB_URL", "http://kg_hub_server:8080").rstrip("/")
TOKEN = os.environ.get("KG_HUB_API_TOKEN", "")
DB_PATH = Path(os.environ.get("KG_HUB_REFINERY_DB", "/data/claude-mem/claude-mem.db"))
STATE_DIR = Path(os.environ.get("KG_HUB_REFINERY_STATE", "/state"))
INTERVAL = int(os.environ.get("KG_HUB_REFINERY_INTERVAL_SEC", "90"))
DEFAULT_HEARTBEAT_INTERVAL = 60
MIN_HEARTBEAT_INTERVAL = 15
MAX_HEARTBEAT_INTERVAL = 300


def bounded_heartbeat_interval(raw: str | None) -> int:
    """心跳不能过密写盘，也不能慢到躲过 15 分钟存活告警。"""
    try:
        value = int(raw or DEFAULT_HEARTBEAT_INTERVAL)
    except (TypeError, ValueError):
        return DEFAULT_HEARTBEAT_INTERVAL
    return min(MAX_HEARTBEAT_INTERVAL, max(MIN_HEARTBEAT_INTERVAL, value))


# 这是存活信号，不是批次进度：长批次逐条 poll 时也必须持续刷新。
HEARTBEAT_INTERVAL = bounded_heartbeat_interval(
    os.environ.get("KG_HUB_REFINERY_HEARTBEAT_SEC"))
# backlog 与 live 的默认值必须一致：两条线平分每轮名额。默认值写歪了，没设环境变量的
# 部署就会悄悄回到失衡状态，而那正是 09-19 那晚的病因。
BACKLOG_PER_CYCLE = int(os.environ.get("KG_HUB_REFINERY_BACKLOG_PER_CYCLE", "50"))
# live 每轮取多少条。2026-09-20 之前这是源码里写死的 200，而 backlog 可配且线上是 8
# —— 25:1。实测后果（09-19 夜窗口）：
#
#   日配额 5000 次模型调用 ÷ 每条观测约 20 次 ≈ 250 条观测/天
#   每轮名额 8 + 200 = 208 条 ≈ 4160 次调用  →  配额只够 1.2 轮
#
# 于是 10 小时窗口里真正干活的只有**头 3 分钟**，其余时间全在暂停循环里空转；
# 积压整夜只分到 15 条（7452→7437），而 live 拿走 94%。按这个速度 7437 条要 496 晚
# —— 不是慢，是结构上到不了。
#
# 两条都可配之后，比例就是一个能被审阅、被测试钉住的决策，而不是藏在切片里的常数。
LIVE_PER_CYCLE = int(os.environ.get("KG_HUB_REFINERY_LIVE_PER_CYCLE", "50"))
# These are dispatch triggers, measured in pending observations per project. They
# do not batch observations into one model request or cap daily admissions.
BACKLOG_DISPATCH_THRESHOLD = max(1, int(os.environ.get(
    "KG_HUB_REFINERY_BACKLOG_DISPATCH_THRESHOLD", "200")))
LIVE_DISPATCH_THRESHOLD = max(1, int(os.environ.get(
    "KG_HUB_REFINERY_LIVE_DISPATCH_THRESHOLD", "10")))
MAX_WAIT_SEC = max(0, int(os.environ.get("KG_HUB_REFINERY_MAX_WAIT_SEC", "900")))
BACKLOG_ENABLED = os.environ.get("KG_HUB_REFINERY_BACKLOG", "1").lower() in ("1", "true", "yes")
# 配置文件每次准入重读；缺失时按启动环境变量回退到 22:00-08:00。
BACKLOG_START = int(os.environ.get("KG_HUB_REFINERY_WINDOW_START", "22"))
BACKLOG_END = int(os.environ.get("KG_HUB_REFINERY_WINDOW_END", "8"))
WINDOW_CONFIG = STATE_DIR / "refinery-window.json"
# 不送任务的空档(北京时间，左闭右开，可跨午夜;空串关闭)。家里路由器每天约 02:00
# 重启，NAS 出网断几分钟 —— 这段时间送出的任务会落成 URLError/超时的「结果未知」,
# 进账本后要人工对账。它不是供应商故障(之前的交接里误归过一次)。空档内 live 与
# backlog 都不提交新任务，已在飞的照常跑完;叠加在工作窗口之上，只收窄不放宽。
BLACKOUT_RAW = os.environ.get("KG_HUB_REFINERY_BLACKOUT", "01:55-02:10").strip()
BLACKOUT = refinery_window.parse_blackout(BLACKOUT_RAW)
# 旧直连线水印(526 ingested + 2471 rejected)。repo 的 data/ 被 .dockerignore 排除,
# 容器里拿不到 → 部署时必须把该 json 预置到 refinery-state 卷(见 REFINERY-DESIGN
# 部署步骤);这里两个位置都找:先 STATE 卷(生产),再 repo(Mac 本地调试)。
_LEGACY_CANDIDATES = (
    STATE_DIR / "legacy.ingested.claude_mem.json",
    Path(__file__).resolve().parent / "data" / ".ingested.claude_mem.json",
)

WATERMARK = STATE_DIR / "watermark.json"
STATUS = STATE_DIR / "status.json"
DECISIONS_LOG = STATE_DIR / "ingest_decisions.jsonl"
CST = timezone(timedelta(hours=8))  # 北京时间 / Asia/Shanghai (UTC+8),夜间窗口按此判
# 409 退避(2026-08-25 修活锁):服务端 error 键存在时 POST 必回 409。原实现把
# 409 当"下轮重试",于是 LLM 供应商失效期间每 90s 重试全部积压 —— 一夜刷了
# **6864 条 409 日志**、白烧 CPU/IO,而 backlog_remaining 一动不动、last_error
# 为 null、watchdog state=OK。**"持续失败但看起来在跑"正是本项目要消灭的失效
# 模式,我自己造了一个。** 现在同一 obs 连续 409 按指数退避,冷却期直接跳过不发请求。
# 退避序列(轮):1 → 2 → 4 → 8 → 16 → 32,上限 ~48min(服务端 error 键 24h 过期,
# 退避到上限后仍会周期性试探,不会永久放弃)。
BACKOFF_MAX_CYCLES = 32
# 单批内并发抽取上限。服务端 do_extract 用 async_writer_lock 串行化 add_episode,
# 所以这不会让抽取吞吐翻倍;它消除的是**批内队头阻塞**——此前一条慢抽取(p90 180s)
# 会把身后的快速失败条目全堵住,服务端的锁队列反而空转。2 与服务端 SEMAPHORE_LIMIT
# 对齐;锁竞争由服务端 180s 超时 ×5 次线性退避兜住,抽取 p90 远在容忍内。
INGEST_CONCURRENCY = max(1, int(os.environ.get("KG_HUB_REFINERY_INGEST_CONCURRENCY", "2")))
# 轮询节奏:先密后疏。实测决策间隔中位数 8.1s == 固定轮询周期,说明**过半条目在 1s 内
# 就有终态**(多为 409/error 快速失败),却要白等一个整周期(2026-09-07 实测)。
POLL_STEPS_S = (1, 1, 2, 4, 8)
# 网关回「配额耗尽」(日/分上限)时暂停的轮数;到期后再探一条,仍耗尽则再停。
QUOTA_PAUSE_CYCLES = int(os.environ.get("KG_HUB_REFINERY_QUOTA_PAUSE_CYCLES", "20"))
# 上游 SDK 的 RateLimitError 没有 status_code 时，服务端会把错误键按 1 小时
# 释放。多等一轮，避免刚好在阈值前探测又撞到 409 并进入指数退避。
RATE_LIMIT_PAUSE_CYCLES = int(os.environ.get(
    "KG_HUB_REFINERY_RATE_LIMIT_PAUSE_CYCLES",
    str((3600 + INTERVAL - 1) // INTERVAL + 1),
))

# 温度门控(2026-08 过热事件:空闲盘温 58/59°C,DSM 强制关机线 ~61°C,余量仅
# 2-3°C——持续写盘曾连续两周把 NAS 压关机)。群晖盘温免 sudo 直读
# /run/synostorage/disks/sata*/temperature,compose 把该目录挂到 /disktemp(ro)。
DISKTEMP_DIR = Path(os.environ.get("KG_HUB_DISKTEMP_DIR", "/disktemp"))
MAX_DISK_TEMP = int(os.environ.get("KG_HUB_REFINERY_MAX_DISK_TEMP", "52"))


# 承载 KG_HUB_DATA_ROOT 的那块盘的名字(如 "sata3")。**只用于记录,不参与判定。**
#
# 2026-09-17 实测:闸门取全盘最大值,当时 sata1=57 sata2=58(都属 /volume1)、
# 而 kg-hub 的数据根 /volume2/4T 落在 sata3=47。也就是说管线被两块自己根本不写
# 的盘停掉,白白浪费 11 度余量 —— 当天只处理了 208 条,而配额够 5000 条。
#
# 但**不能**就这么把判定换成只看这一块:同机箱有热耦合,kg-hub 自己干活会不会
# 把 sata1/2 带热是个实证问题,不是推理问题;而 DSM 强制关机线只有 ~61°C,
# 判断错的代价是整台 NAS 停机(2026-08 已经发生过一次,持续两周)。
#
# ---- 2026-09-20 决定:维持全盘最大值,不改 ----------------------------------
#
# 数据到齐了(disktemp.log 10784 条采样,跨 8 月中旬至今):
#
#     sata1   最高 61   中位 49   超 59 的采样 5.9%
#     sata2   最高 61   中位 51   超 59 的采样 0.1%
#     sata3   最高 51   中位 42   超 59 的采样 0%     ← 数据盘
#     max(全部盘) >= 59 的采样 1618 / 10784 = 15.0%
#
# 两件事同时成立:
#   1. **数据盘自己从来不热**(最高 51,离阈值 8 度)。只看它的话这道闸等于不存在。
#   2. **sata1/sata2 真的能摸到 61**,那正是 DSM 强制关机线。
#
# 所以按「保护整机」保留全盘最大值。代价是明确的、也是接受的:
# 历史上约 15% 的轮次被温度挡掉,而管线自己并不写那两块盘。
# 用「偶尔少处理一些积压」换「整台 NAS 不会被热关机」—— 2026-08 那次停了两周,
# 那个代价高出几个数量级。
#
# 这条不再是待决事项。要重新讨论,请先拿新的 disktemp.log 分布来,别凭推理。
DATA_DISK = os.environ.get("KG_HUB_REFINERY_DATA_DISK", "").strip()


def disk_temps() -> dict[str, int]:
    """每块盘各记一个,{"sata1": 57, ...}。读不到的盘跳过,读不到任何盘返回 {}。

    原来只回一个最大值,于是"是哪块盘热"这个问题在状态里根本没有答案 ——
    而它恰恰是判断闸门有没有拦错盘的唯一依据。
    """
    temps: dict[str, int] = {}
    try:
        for f in sorted(DISKTEMP_DIR.glob("*/temperature")):
            try:
                temps[f.parent.name] = int(f.read_text().strip())
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    return temps


def max_disk_temp() -> int | None:
    """全部盘温取最大。读不到(非群晖/未挂载)返回 None = 不拦,但会记进 status。"""
    temps = disk_temps()
    return max(temps.values()) if temps else None


# 当日歇工累计。歇工是"什么都没发生",在状态里和"今天很闲"长得一模一样 ——
# 不把它累计出来,就永远说不清 208 条/天里有多少是被温度挡掉的。
_thermal_today: dict[str, object] = {"day": "", "holds": 0, "seconds": 0}


# 当日配额去向累计。`live_processed` / `backlog_processed` 是**本轮**读数,每轮被
# 覆盖 —— 看板上只能看到最后一轮,看不出整天的钱烧到哪去了。2026-09-19 那晚正是
# 这样:事后靠 `watermark` 差值 + 网关日计数反推才拼出"5000 次调用换 245 条终态、
# 积压只分到 15 条"。这段把它变成实时可读的。
#
# 注意口径:这里数的是**观测条数**,网关那边数的是**模型调用次数**。两者不是一回事
# (每条观测要抽实体/关系/去重/摘要,实测约 20 次调用)。把两边并排放才说得清去向,
# 所以两个数都要如实标明单位,绝不混算。
_budget_today: dict[str, object] = {"day": "", "lines": {}}

_BUDGET_TALLIES = ("ingested", "rejected", "deferred", "backoff_skipped")
# 小时桶保留多久。窗口是 10 小时,留 48 小时能把"昨晚 vs 前晚"并排看,
# 又不会让每轮都整体重写的 status.json 无限长大。
BUDGET_HOURS = int(os.environ.get("KG_HUB_REFINERY_BUDGET_HOURS", "48"))
_budget_hourly: dict[str, dict] = {}


def cycle_budget_fields() -> dict[str, int]:
    """每轮名额,三条写状态的路径共用同一份。

    2026-09-20 实测的坑:`per_cycle` 原先只在**窗口内**那条分支写。发布把 8 改成
    50 之后,窗口是关着的,于是状态文件里 `per_cycle` 一直停在重启前的 8 —— 而
    旁边 `heartbeat_at` 是新鲜的。**新鲜时间戳盖着陈旧数字**,看的人会以为配置没生效。
    写成一处共用就不会再有"某条分支忘了写"这种事。
    """
    return {"per_cycle": BACKLOG_PER_CYCLE, "live_per_cycle": LIVE_PER_CYCLE}


def note_budget(kind: str, stats: dict) -> dict[str, object]:
    """把一轮某条线的 stats 累进当日账(UTC 日切清零),返回可写进 status 的一段。

    每轮每条线只调一次,传的是那一批的合计 —— 不要在 on_progress 里调,那是按条
    回调的,会把同一批重复累加。
    """
    today = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
    if _budget_today["day"] != today:
        _budget_today.update(day=today, lines={})
    lines = _budget_today["lines"]          # type: ignore[assignment]
    line = lines.setdefault(kind, {t: 0 for t in _BUDGET_TALLIES})
    line.setdefault("result_counts", {})
    line.setdefault("filter_counts", {})
    line.setdefault("deferred_counts", {})
    for t in _BUDGET_TALLIES:
        line[t] = int(line.get(t, 0)) + int(stats.get(t, 0) or 0)
    for bucket in ("result_counts", "filter_counts", "deferred_counts"):
        for name, n in (stats.get(bucket) or {}).items():
            line[bucket][name] = int(line[bucket].get(name, 0)) + int(n)
    # 小时桶:看板要画的是逐小时柱状图,只有当日合计画不出"什么时候烧的"。
    # 保留 BUDGET_HOURS 小时就够覆盖一个窗口加上前后各半天;无上限会让 status.json
    # 越长越大,而它每轮都要整体重写。
    hour = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H")
    bucket = _budget_hourly.setdefault(hour, {})
    hline = bucket.setdefault(kind, {t: 0 for t in _BUDGET_TALLIES})
    for t in _BUDGET_TALLIES:
        hline[t] = int(hline.get(t, 0)) + int(stats.get(t, 0) or 0)
    # 推迟原因也进小时桶：看板的推迟占比按近 24h 小时桶算，原因必须取同一批桶，
    # 否则「占比」是 24h、「原因」是当日账，两个数说的不是同一批推迟。
    reasons = hline.setdefault("deferred_counts", {})
    for name, n in (stats.get("deferred_counts") or {}).items():
        reasons[name] = int(reasons.get(name, 0)) + int(n)
    for name in sorted(_budget_hourly)[:-BUDGET_HOURS]:
        _budget_hourly.pop(name, None)

    total = sum(int(v.get("ingested", 0)) + int(v.get("rejected", 0))
                for v in lines.values())
    return {
        "day": today,
        "unit": "observations",     # 不是模型调用次数,别和网关日计数混算
        "terminal_total": total,
        "lines": {k: dict(v) for k, v in lines.items()},
        "hourly": {h: {k: dict(v) for k, v in b.items()}
                   for h, b in sorted(_budget_hourly.items())},
    }


def note_thermal(held: bool, temps: dict[str, int]) -> dict[str, object]:
    """累计当日歇工次数/秒数(UTC 日切清零),返回可直接写进 status 的一段。"""
    today = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
    if _thermal_today["day"] != today:
        _thermal_today.update(day=today, holds=0, seconds=0)
    if held:
        _thermal_today["holds"] = int(_thermal_today["holds"]) + 1
        # 歇工一轮 = 整整一个 INTERVAL 没干活。
        _thermal_today["seconds"] = int(_thermal_today["seconds"]) + INTERVAL
    out: dict[str, object] = {
        "day": today,
        "holds": _thermal_today["holds"],
        "minutes": round(int(_thermal_today["seconds"]) / 60, 1),
        "threshold": MAX_DISK_TEMP,
        "disks": dict(temps),
    }
    # 承载盘单列一栏:闸门拦的是 max(全部),这一栏是"本来只看自己那块会是多少"。
    if DATA_DISK:
        out["data_disk"] = DATA_DISK
        out["data_disk_temp"] = temps.get(DATA_DISK)
    return out


# ---------- 水印 ----------

def load_watermark() -> dict:
    if WATERMARK.exists():
        wm = json.loads(WATERMARK.read_text())
        wm["ingested"] = set(wm.get("ingested", []))
        wm["rejected"] = set(wm.get("rejected", []))
        wm["failed"] = set(wm.get("failed", []))
        wm["held"] = set(wm.get("held", []))
        wm.setdefault("live_cursor", None)
        return wm
    # 首轮:迁移旧直连线的水印(防止 526 条已入图的重复入图——旧线直连 add_episode
    # **没有** IngestedKey,服务端幂等键兜不住这批,水印是唯一防线!)
    wm = {"ingested": set(), "rejected": set(), "failed": set(),
          "held": set(),
          "boundary_id": None, "live_cursor": None}
    for cand in _LEGACY_CANDIDATES:
        if cand.exists():
            try:
                legacy = json.loads(cand.read_text())
                wm["ingested"] = set(legacy.get("ingested_obs_ids", []))
                wm["rejected"] = set(legacy.get("rejected_obs_ids", []))
                log.info("[watermark] 迁移旧水印(%s): ingested=%d rejected=%d",
                         cand, len(wm["ingested"]), len(wm["rejected"]))
                return wm
            except Exception:  # noqa: BLE001
                log.exception("[watermark] 旧水印 %s 解析失败,试下一候选", cand)
    log.error("[watermark] ⚠⚠ 未找到旧水印(%s)——旧线已入图的 ~526 条将被重复入图!"
              "部署时须把 data/.ingested.claude_mem.json 预置为 STATE 卷的 "
              "legacy.ingested.claude_mem.json", _LEGACY_CANDIDATES[0])
    return wm


def save_watermark(wm: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    out = {**wm, "ingested": sorted(wm["ingested"]), "rejected": sorted(wm["rejected"]),
           "failed": sorted(wm["failed"]), "held": sorted(wm.get("held", set()))}
    tmp = WATERMARK.with_suffix(".tmp")
    tmp.write_text(json.dumps(out))
    tmp.replace(WATERMARK)


# ---------- 读 db(镜像 ingesters/claude_mem_obs.fetch_observations) ----------

def fetch_rows(min_id_exclusive: int | None = None, max_id_inclusive: int | None = None,
               limit: int = 500) -> list[dict]:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"claude-mem db not found at {DB_PATH}")
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    where, params = [], []
    if min_id_exclusive is not None:
        where.append("o.id > ?"); params.append(min_id_exclusive)
    if max_id_inclusive is not None:
        where.append("o.id <= ?"); params.append(max_id_inclusive)
    sql = (
        "SELECT o.id, o.project, o.type, o.title, o.subtitle, o.facts, o.narrative, "
        "o.concepts, o.files_read, o.files_modified, o.created_at, o.content_hash, "
        "o.generated_by_model, o.relevance_count, s.platform_source "
        "FROM observations o "
        "LEFT JOIN sdk_sessions s ON o.memory_session_id = s.memory_session_id "
        + ("WHERE " + " AND ".join(where) if where else "")
        + f" ORDER BY o.id ASC LIMIT {int(limit)}"
    )
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    return rows


def max_db_id() -> int:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro&immutable=1", uri=True)
    v = conn.execute("SELECT coalesce(max(id), 0) FROM observations").fetchone()[0]
    conn.close()
    return int(v)


def fetch_ids(min_id_exclusive: int | None = None,
              max_id_inclusive: int | None = None) -> list[int]:
    """只取 id 列(积压/游标计算用,避免每 90s 全列拉 1.3 万行大字段)。"""
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro&immutable=1", uri=True)
    where, params = [], []
    if min_id_exclusive is not None:
        where.append("id > ?"); params.append(min_id_exclusive)
    if max_id_inclusive is not None:
        where.append("id <= ?"); params.append(max_id_inclusive)
    sql = ("SELECT id FROM observations "
           + ("WHERE " + " AND ".join(where) if where else "") + " ORDER BY id ASC")
    ids = [int(r[0]) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    return ids


def fetch_pending_metadata(min_id_exclusive: int | None = None,
                           max_id_inclusive: int | None = None) -> list[dict]:
    """Read lightweight queue metadata for all candidates before limiting dispatch.

    Fetching only the first per-cycle rows would prevent a 200-item project from
    ever reaching its threshold when the per-cycle limit is smaller than 200.
    """
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    where, params = [], []
    if min_id_exclusive is not None:
        where.append("id > ?"); params.append(min_id_exclusive)
    if max_id_inclusive is not None:
        where.append("id <= ?"); params.append(max_id_inclusive)
    sql = ("SELECT id, project, created_at FROM observations "
           + ("WHERE " + " AND ".join(where) if where else "")
           + " ORDER BY id ASC")
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    return rows


def fetch_rows_by_ids(ids: list[int]) -> list[dict]:
    if not ids:
        return []
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    ph = ",".join("?" * len(ids))
    sql = (
        "SELECT o.id, o.project, o.type, o.title, o.subtitle, o.facts, o.narrative, "
        "o.concepts, o.files_read, o.files_modified, o.created_at, o.content_hash, "
        "o.generated_by_model, o.relevance_count, s.platform_source "
        "FROM observations o "
        "LEFT JOIN sdk_sessions s ON o.memory_session_id = s.memory_session_id "
        f"WHERE o.id IN ({ph})"
    )
    by_id = {r["id"]: dict(r) for r in conn.execute(sql, ids).fetchall()}
    conn.close()
    # SQL IN does not preserve scheduler order. Keep the project round-robin
    # order even when a gateway pause stops the batch after its first calls.
    return [by_id[oid] for oid in ids if oid in by_id]


# ---------- 正文/payload(镜像 claude_mem_obs.build_episode_body / ingest_one) ----------

def _jlist(field) -> list[str]:
    if not field:
        return []
    try:
        v = json.loads(field)
        return [str(x) for x in v] if isinstance(v, list) else []
    except Exception:  # noqa: BLE001
        return []


def build_episode_body(obs: dict) -> str:
    parts = [f"[{(obs.get('type') or 'obs').upper()}] {obs.get('title') or '(untitled)'}"]
    if obs.get("subtitle"):
        parts.append(obs["subtitle"])
    parts.append("")
    if obs.get("narrative"):
        parts += ["Narrative:", obs["narrative"], ""]
    facts = _jlist(obs.get("facts"))
    if facts:
        parts += ["Key facts:"] + [f"- {f}" for f in facts] + [""]
    concepts = _jlist(obs.get("concepts"))
    if concepts:
        parts.append(f"Concepts: {', '.join(concepts)}")
    fm = _jlist(obs.get("files_modified"))
    if fm:
        parts.append(f"Files modified: {', '.join(fm[:20])}")
    fr = _jlist(obs.get("files_read"))
    if fr:
        parts.append(f"Files read: {', '.join(fr[:20])}")
    parts.append(f"Project: {obs.get('project', '?')}")
    return "\n".join(parts)


def to_payload(obs: dict) -> dict:
    ref = obs.get("created_at") or datetime.now(tz=timezone.utc).isoformat()
    return {
        "name": f"claude-mem-obs-{obs['id']}",
        "episode_body": build_episode_body(obs),
        # sd 与旧线逐字段一致(type=/project= 供 origin 正则),尾加 platform=
        "source_description": (
            f"claude-mem obs id={obs['id']} project={obs.get('project', '?')} "
            f"type={obs.get('type', '?')} platform={obs.get('platform_source') or '_default'}"
        ),
        "source_obs_id": obs.get("content_hash") or f"claude-mem-id-{obs['id']}",
        "reference_time": ref,
        "sync": False,
    }


# ---------- HTTP(镜像 vps_push_capsules 的 post + poll-drain 纪律) ----------

def _http(method: str, url: str, body: dict | None = None, timeout: int = 30,
          headers: dict[str, str] | None = None):
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
                 **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:  # noqa: BLE001
            return e.code, {}
    except Exception as e:  # noqa: BLE001 — 网络层异常:哨兵,retry-next-cycle
        return 0, {"error": f"{type(e).__name__}: {e}"}


# 轮询上限:不许比服务端自己的上限先放弃(utils/ingest_budget.py)。
# 2026-09-20 之前这里写死 600s,而服务端最坏要 2355s —— 于是 refinery 在别人还在
# 正常干活时记一次假 timeout,下一轮重推撞上自己刚建的键,换来 409 和指数退避。
POLL_MAX_WAIT_S = int(ingest_ceiling_sec())

# Last time a poll saw kg-hub report that the gateway is holding its model
# calls for a provider rate limit (credvault #67). Those tasks wait it out;
# meanwhile no batch sends anything new.
PROVIDER_WAIT_FRESH_S = 120
_provider_wait_seen = [0.0]
# Why the gateway holds them (job error code): a provider rate limit and an
# operator-disabled route look the same to the queue but not to the operator.
_provider_wait_code: list[str | None] = [None]


def provider_waiting(now: float | None = None) -> bool:
    return ((time.time() if now is None else now) - _provider_wait_seen[0]
            < PROVIDER_WAIT_FRESH_S)


def provider_wait_code(now: float | None = None) -> str | None:
    return _provider_wait_code[0] if provider_waiting(now) else None


async def poll_until_done(sd: str, sid: str, max_wait: int = POLL_MAX_WAIT_S) -> str:
    import urllib.parse
    q = urllib.parse.urlencode({"source_description": sd, "source_obs_id": sid})
    waited = 0
    step = 0
    while waited < max_wait:
        code, d = _http("GET", f"{KG_HUB_URL}/api/ingest/status?{q}")
        st = d.get("status", "")
        # 必须先看 HTTP code:服务端「键不存在」返回 **404 + {"status":"error"}**,
        # 旧实现只读正文的 status,于是把「键还没建出来 / 键被清理器删掉」当成
        # 这条观测抽取失败,日志里是一条假的 error(T-0033 记录的隐患)。
        # 2026-09-07 把首次轮询从 8s 缩到 1s 后,撞上该窗口的概率变大,所以一起修。
        if code == 404:
            return "gone"       # 键不见了:不是抽取失败,本轮 defer、下轮重试
        if code == 400:
            return "error"      # 参数问题:重试也不会变好
        if code == 200:
            if st == "error":
                kind = d.get("error_kind")
                if kind == "quota_exhausted":
                    return "quota"
                if kind == "daily_quota_exhausted":
                    return "daily_quota"
                if (kind in recovery.INFRA_FAILURES
                        or kind in {"rate_limited", recovery.ROUTE_DISABLED}):
                    return kind
            if st in ("ok", "skipped", "error", "needs_reconciliation"):
                return st
        held = code == 200 and st == "pending" and bool(d.get("provider_wait"))
        if held:
            _provider_wait_seen[0] = time.time()
            wait = d.get("provider_wait")
            code = wait.get("code") if isinstance(wait, dict) else None
            _provider_wait_code[0] = code if isinstance(code, str) else None
        # code == 0(网络层)或 5xx:瞬时故障,继续轮询直到 max_wait
        delay = POLL_STEPS_S[min(step, len(POLL_STEPS_S) - 1)]
        step += 1
        await asyncio.sleep(delay)
        # 网关因供应商限流把作业留在队列里:它迟早会执行并计费,先放弃只会让结果
        # 没人收、下一轮重推撞 409。限流多久不由我们定,所以这段时间不计入上限。
        if not held:
            waited += delay
    return "timeout"


# ---------- 与图对账：别的路径已入库的观测记为完成 ----------
GRAPH_SYNC_INTERVAL_SEC = int(os.environ.get("KG_HUB_REFINERY_GRAPH_SYNC_SEC", "600"))
GRAPH_SYNC_MAX_IDS = int(os.environ.get("KG_HUB_REFINERY_GRAPH_SYNC_MAX_IDS", "10000"))
_graph_sync_state = {"last_at": 0.0, "total": 0}


def pending_live_ids(wm: dict, boundary: int, ids: list[int]) -> list[int]:
    """live 线上还没进任何水位集合的观测 id。"""
    done = wm.get("ingested", set()) | wm.get("rejected", set()) | wm.get("failed", set()) | wm.get("held", set())
    return [i for i in ids if i > boundary and i not in done]


def apply_graph_statuses(wm: dict, statuses: dict[str, str]) -> int:
    """把图里已 ok 的 claude-mem-obs-N 记进 ingested、执行者判为空（empty）的记进 rejected，返回新记的条数。
    empty 记进 rejected 而不是 ingested：它没有进图，但已处理过，不该再挂在「剩余」里、也不该被网关再抽一遍
    （2026-10-24：会话自抽取的空观测原先服务端没有记录，对账认不出）。"""
    n = 0
    for name, st in statuses.items():
        if st not in ("ok", "empty") or not name.startswith("claude-mem-obs-"):
            continue
        try:
            oid = int(name[len("claude-mem-obs-"):])
        except ValueError:
            continue
        target = wm["ingested"] if st == "ok" else wm["rejected"]
        if oid not in target:
            target.add(oid)
            n += 1
    return n


def sync_graph_ingested(wm: dict, boundary: int, *, now: float | None = None,
                        http=None, fetch=None) -> dict | None:
    """每 GRAPH_SYNC_INTERVAL_SEC 一次：拿 live 线待处理的名字问 /api/ingest/check_names，
    status=ok 的记为 ingested。返回本次对账摘要；没到时间或没有待处理返回 None。"""
    now = time.time() if now is None else now
    if now - _graph_sync_state["last_at"] < GRAPH_SYNC_INTERVAL_SEC:
        return None
    _graph_sync_state["last_at"] = now
    http = http or _http
    fetch = fetch or (lambda: fetch_ids(min_id_exclusive=boundary))
    pending = pending_live_ids(wm, boundary, fetch())[:GRAPH_SYNC_MAX_IDS]
    if not pending:
        return None
    synced = 0
    for i in range(0, len(pending), 500):
        names = [f"claude-mem-obs-{oid}" for oid in pending[i:i + 500]]
        code, d = http("POST", f"{KG_HUB_URL}/api/ingest/check_names", {"names": names}, timeout=60)
        if code != 200:
            log.warning("[graph_sync] check_names http %s，本轮停止", code)
            break
        synced += apply_graph_statuses(wm, d.get("items") or {})
    _graph_sync_state["total"] += synced
    write_status(graph_synced={"last": synced, "total": _graph_sync_state["total"],
                               "checked": len(pending),
                               "at": datetime.now(timezone.utc).isoformat()})
    return {"checked": len(pending), "synced": synced, "total": _graph_sync_state["total"]}


async def ingest_via_api(obs: dict, scenario: str = "backlog") -> str:
    """返回终态或无内容的 HTTP 类别，供状态页诊断 deferred。"""
    p = to_payload(obs)
    code, d = _http(
        "POST", f"{KG_HUB_URL}/api/ingest", p, timeout=60,
        headers={"X-KG-HUB-Refinery-Scenario": scenario},
    )
    if code == 0:
        return "net"
    if code == 409:
        if d.get("code") == "reconciliation_required":
            return "needs_reconciliation"
        return "409"
    if code >= 400:
        # 不把响应 message 写进状态：它可能含上游细节。状态码已足够区分
        # 参数/认证/服务端失败，且与原有 generic error 一样会在下一轮重试。
        diagnostic = str(d.get("diagnostic") or "")
        if (0 < len(diagnostic) <= 80
                and all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in diagnostic)):
            if d.get("code") == "graphiti_unavailable":
                return f"graphiti_unavailable_{diagnostic}"
            return f"http_{code}_{diagnostic}"
        return f"http_{code}"
    st = d.get("status", "")
    if st in ("ok", "skipped"):
        return st
    if code == 202 or st in ("accepted", "in_progress"):
        return await poll_until_done(p["source_description"], p["source_obs_id"])
    return "error"


# ---------- 状态外露 ----------

# 描述「此刻」的字段:本轮没显式写过就必须回到默认值,不许沿用上一轮/上一个容器。
#
# write_status 是 `cur.update(kw)`,而写状态有四条路径(人工断路 / 温度歇工 /
# 窗口外 / 正常一轮),每条各带一部分字段。于是没带到的那些就被**一个新鲜的 ts
# 盖着一个旧结论**继续对外播 —— 准则 9 第三条那个形态。
#
# 2026-09-21 实测两例:
#   upstream_error_paused  昨夜窗口内因网关 5xx 置 True,窗口一关就再没人刷它,
#                          于是 refinery 明明空闲,拓扑的 gates 里仍列着「上游
#                          5xx 停发」(幸好 halted 判定另有 window_open 兜住,
#                          没变成误告警,但看板和人读到的是假的)
#   live_processed         停在上一个容器留下的 deferred=200 / halted=143,而
#                          live_per_cycle 已经是 30 —— 这组数在当前配置下不可能
#                          发生。我自己就被它误导过一次。
#
# 修法不是「记得在那三条路径上也写一遍」(per_cycle 就是这么漏的,补过一次又漏),
# 而是**把默认值集中成一份**:以后新增闸门只要进这张表,四条路径自动都对。
_MOMENTARY_DEFAULTS: dict[str, object] = {
    "quota_paused": False,
    "rate_limited": False,
    "upstream_error_paused": False,
    "gateway_route_disabled": False,
    "recovery_reason": None,
    "recovery_retry_at": None,
    "recovery_probe_attempt": 0,
    "thermal_hold": False,
    "idle_outside_window": False,
    "breaker_open": False,
    "breaker_reason": "",
    # 这两个是「本轮这条线干了什么」。本轮没跑就该是空,不是上一轮的数字。
    "live_processed": None,
    "backlog_processed": None,
}


def write_status(*, heartbeat_only: bool = False, **kw) -> None:
    """原子更新状态。heartbeat_at 是存活信号；ts 是最近一轮处理状态。

    ts 一旦前进,`_MOMENTARY_DEFAULTS` 里的字段就必须全部是本轮的结论 ——
    要么本次调用带了它,要么它回到默认值。
    """
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        cur = json.loads(STATUS.read_text()) if STATUS.exists() else {}
        now = datetime.now(tz=timezone.utc).isoformat()
        if not heartbeat_only:
            for key, default in _MOMENTARY_DEFAULTS.items():
                if key not in kw:
                    cur[key] = default
            cur.update(kw, ts=now)
        cur["heartbeat_at"] = now
        log_total, log_last_drop_at, dropped_snapshot = REFINERY_LOG_HANDLER.status_fields(
            cur.get("log_dropped_total"), cur.get("log_last_drop_at"))
        cur["log_dropped_total"] = log_total
        cur["log_last_drop_at"] = log_last_drop_at
        # 和上面两个一样:在这里注入,而不是让四条写状态的路径各自记得带。
        # 2026-09-21 刚因为"每条路径各带一部分"修过一次(见 _MOMENTARY_DEFAULTS)。
        cur["envelope_repairs"] = dict(_envelope_repairs)
        cur["offscript_responses"] = _offscript[0]
        # 空档同样在这里注入:心跳也刷新它，看板不必等主循环睡完一整轮才看到。
        cur["blackout_active"] = in_blackout()
        cur["blackout"] = BLACKOUT_RAW or None
        tmp = STATUS.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False))
        tmp.replace(STATUS)
        REFINERY_LOG_HANDLER.mark_status_persisted(log_total, dropped_snapshot)
    except Exception:  # noqa: BLE001
        log.exception("[status] write failed (non-fatal)")


# 服务端的「外壳修正」累计计数(按形态)。它产生在 kg_hub_server 的模型出口,而
# refinery 是这份状态文件的唯一写入方(server 只读挂载 refinery-state),所以由
# refinery 每轮抄一份过来 —— 让分类信息走到做展示/判断的那一侧(准则 23)。
#
# 为什么必须露出来:那两条修正规则会连带把「模型真的少答了」也放过去。看不见次数,
# 它就是一个静默修补。这是累计量,取不到时**保留上一个值**,绝不归零 —— 归零会
# 让一个真实发生过的修正看起来没发生过。
_envelope_repairs: dict[str, int] = {}
_offscript = [0]


def refresh_envelope_repairs() -> None:
    """每轮抄一次服务端计数。取不到就沿用上一份,不抛。"""
    code, d = _http("GET", f"{KG_HUB_URL}/health", timeout=10)
    if code != 200 or not isinstance(d, dict):
        return
    counts = d.get("envelope_repairs")
    if isinstance(counts, dict):
        _envelope_repairs.clear()
        _envelope_repairs.update(
            {str(k): int(v) for k, v in counts.items() if isinstance(v, int)})
    # 脱稿次数和外壳修正是两回事:前者没有任何东西被救回来,那条观测这一轮就是废的。
    # 分开数,免得"修好了几条"和"彻底废了几条"混成一个数。
    offscript = d.get("offscript_responses")
    if isinstance(offscript, int):
        _offscript[0] = offscript


def in_backlog_window() -> bool:
    """Read the persistent schedule each time; old env hours are the fallback."""
    return refinery_window.is_open(
        datetime.now(tz=CST).hour, WINDOW_CONFIG, BACKLOG_START, BACKLOG_END)


def in_blackout() -> bool:
    """与工作窗口同一时区(北京时间)，按分钟判。"""
    now = datetime.now(tz=CST)
    return refinery_window.in_blackout(now.hour * 60 + now.minute, BLACKOUT)


def submission_open() -> bool:
    """工作窗口开着且不在空档里，才允许送新任务。"""
    return in_backlog_window() and not in_blackout()


async def heartbeat_loop() -> None:
    """独立于工作窗口和长批次的 refinery liveness 心跳。"""
    while True:
        write_status(heartbeat_only=True)
        await asyncio.sleep(HEARTBEAT_INTERVAL)


async def queue_sample_loop(wm: dict) -> None:
    """Keep sampling through gate pauses; never trigger ingestion or model calls."""
    from utils import refinery_queues
    process = uuid.uuid4().hex
    while True:
        # Freeze sets on the event loop before handing them to the I/O thread.
        snapshot = {key: set(wm.get(key, ())) for key in
                    ("ingested", "rejected", "failed", "held")}
        snapshot["boundary_id"] = wm.get("boundary_id")
        try:
            await asyncio.to_thread(refinery_queues.sample, DB_PATH,
                                    STATE_DIR / "queue-remaining.sqlite3",
                                    snapshot, process, time.time())
        except Exception:
            log.exception("[queue-sample] failed (non-fatal)")
        await asyncio.sleep(refinery_queues.INTERVAL)


# ---------- 主循环 ----------

async def process_batch(rows: list[dict], wm: dict, cfg: dict,
                        quotas: QuotaTracker | None, decided: dict,
                        backoff: dict[int, list[int]], cycle: int, kind: str,
                        quota_pause: dict | None = None,
                        on_progress=None, can_submit=None) -> dict:
    """decided: 进程内决策缓存 {obs_id: accept}，每条 obs 只评一次。

    ``quotas`` is retained for older callers; refinery deliberately does not
    apply the filter's legacy daily observation admission limit.

    三段式:①过滤串行 ②抽取有界并发(消除批内队头
    阻塞) ③落账串行(水印/退避表的读改写不能交错)。

    on_progress(stats):每条落账后回调一次,用于刷新对外状态。stats 是就地更新的
    同一个字典,调用方拿到的永远是最新累计值。没有它的话,批内进度对外不可见——
    积压批 8 条要等最后一条(可能在 timeout 重试)才刷一次 status,于是
    backlog_remaining 明明已经降了却还显示旧值(2026-09-07 夜实测到这一幕)。
    """
    # 对外状态只能给出类别聚合，绝不携带 observation 文本、提示词或令牌。
    # 仅有 deferred 总数无法判断卡在本地过滤、幂等键、网络还是服务端，运维会
    # 被迫猜测；这两个小计让下一轮状态直接说明哪一层作出了决定。
    stats = {"ingested": 0, "rejected": 0, "deferred": 0, "backoff_skipped": 0,
             "filter_counts": {}, "result_counts": {}, "deferred_counts": {}}
    wm.setdefault("held", set())

    def count(bucket: str, label: str) -> None:
        values = stats[bucket]
        values[label] = values.get(label, 0) + 1

    def defer(label: str) -> None:
        # result_counts 记的是每条的全部结果（含 ok、冷却跳过）；deferred_counts 只记
        # 计入 deferred 的那些，二者之和恒等于 deferred —— 看板的「推迟原因」读它。
        stats["deferred"] += 1
        count("deferred_counts", label or "unknown")

    to_ingest: list[dict] = []
    for obs in rows:
        oid = obs["id"]
        if (oid in wm["ingested"] or oid in wm["rejected"]
                or oid in wm["failed"] or oid in wm["held"]):
            continue
        # 409 退避:冷却期内直接跳过,连请求都不发(活锁的根治点)
        bo = backoff.get(oid)
        if recovery.cooling(bo, cycle):
            stats["backoff_skipped"] += 1
            count("result_counts", "backoff")
            continue
        if oid in decided:
            accept = decided[oid]
        else:
            # Refinery's 200/10 values are queue triggers. The filter's legacy
            # daily_quota_per_project is an admission cap, so omit its tracker
            # here; the model gateway remains responsible for call limits.
            d = evaluate(obs, cfg, None)
            count("filter_counts", d.layer or "unknown")
            try:
                log_decision(d, log_path=DECISIONS_LOG)
            except Exception:  # noqa: BLE001
                pass
            accept = d.accept
            decided[oid] = accept
        if not accept:
            wm["rejected"].add(oid)
            stats["rejected"] += 1
            save_watermark(wm)
            if on_progress is not None:
                try:
                    on_progress(stats)
                except Exception:  # noqa: BLE001
                    log.exception("[%s] on_progress failed (non-fatal)", kind)
            continue
        to_ingest.append(obs)

    # ② 有界并发抽取,**每条完成即落账**。
    #
    # 第一版把落账放在 gather 之后,结果 200 条一批要全跑完(实测 ~100 分钟)才写一次
    # 水印:网关明明在被调用,而 backlog_remaining / watermark 半小时一动不动,既没有
    # 增量进度也没有崩溃后的durability。settle() 是纯同步函数,asyncio 单线程且它内部
    # 没有 await ⇒ 与其他任务不会交错,可以安全地在每个任务里就地落账。
    halt = {"stop": bool(quota_pause and quota_pause.get("reason"))}

    def stopped() -> bool:
        return (halt["stop"] or bool(quota_pause and quota_pause.get("reason"))
                or provider_waiting()
                or (can_submit is not None and not can_submit()))

    def settle(obs: dict, st: str) -> None:
        oid = obs["id"]
        count("result_counts", st or "unknown")
        if st in ("ok", "skipped"):
            wm["ingested"].add(oid)
            stats["ingested"] += 1
            decided.pop(oid, None)
            backoff.pop(oid, None)   # 成功即清退避,恢复后立刻全速
            if quota_pause is not None:
                recovery.note_success(quota_pause)
            log.info("[%s] obs-%d → %s", kind, oid, st)
        elif st == "409":
            # 指数退避:n 次连续 409 → 等 2^(n-1) 轮再试(上限 BACKOFF_MAX_CYCLES)。
            # 服务端 error 键 24h 会过期,故退避到上限后仍周期试探,不永久放弃。
            n = (backoff.get(oid, [0, 0])[0]) + 1
            wait = min(2 ** (n - 1), BACKOFF_MAX_CYCLES)
            backoff[oid] = [n, cycle + wait]
            defer(st)
            # 只在前 3 次打 warning,之后降 debug —— 日志量本身也是故障放大器
            (log.warning if n <= 3 else log.debug)(
                "[%s] obs-%d → 409(第 %d 次,退避 %d 轮≈%dmin)",
                kind, oid, n, wait, wait * INTERVAL // 60)
        elif st == "needs_reconciliation":
            # A partially persisted business result requires an operator. Keep
            # the original observation out of the automatic submission loop.
            wm["held"].add(oid)
            defer(st)
            log.warning("[%s] obs-%d → 预拆结果未完成,暂停自动提交并等待人工核实", kind, oid)
        elif st in recovery.PAUSING_FAILURES:
            # The error key can remain for an hour. Cool down this observation,
            # not every unrelated observation that is still eligible to run.
            # A gateway-side circuit break says nothing about any observation:
            # the whole queue waits, and this one is simply the next try.
            if st != recovery.ROUTE_DISABLED:
                backoff[oid] = [backoff.get(oid, [0, 0])[0] + 1,
                                cycle + RATE_LIMIT_PAUSE_CYCLES,
                                time.time() + RATE_LIMIT_PAUSE_CYCLES * INTERVAL]
            if quota_pause is not None:
                recovery.record_failure(
                    quota_pause, st, cycle=cycle, interval=INTERVAL,
                    quota_delay=QUOTA_PAUSE_CYCLES * INTERVAL)
            stats["quota_paused" if st in {"quota", "daily_quota"} else
                  "rate_limited" if st == "rate_limited" else
                  "gateway_route_disabled" if st == recovery.ROUTE_DISABLED
                  else "upstream_error"] = 1
            defer(st)
            log.warning("[%s] obs-%d → %s; observation cooling, queue awaits readiness",
                        kind, oid, st)
        else:  # error/timeout/net → 不记水印,下轮重试
            defer(st)
            log.warning("[%s] obs-%d → %s(下轮重试)", kind, oid, st)
        save_watermark(wm)
        if on_progress is not None:
            try:
                on_progress(stats)
            except Exception:  # noqa: BLE001 — 刷状态失败不该影响入图
                log.exception("[%s] on_progress failed (non-fatal)", kind)

    if to_ingest:
        gate = asyncio.Semaphore(INGEST_CONCURRENCY)

        async def run(obs: dict) -> None:
            if stopped():
                defer("halted")             # 没发出去,下轮重试
                count("result_counts", "halted")
                return
            async with gate:
                if stopped():
                    defer("halted")
                    count("result_counts", "halted")
                    return
                st = await ingest_via_api(obs, kind)
            if (st in recovery.PAUSING_FAILURES
                    or st.startswith("graphiti_unavailable_")):
                halt["stop"] = True         # 尚未拿到令牌的条目不再发
            settle(obs, st)

        await asyncio.gather(*(run(o) for o in to_ingest))
    return stats


def conflict_group(row: dict) -> str | None:
    """Top-level project: worktrees of one repo (``sd-server/<wt>``) describe
    the same entities, so their concurrent commits invalidate each other's reads."""
    project = (row.get("project") or "").split("/", 1)[0].strip()
    return project or None


def select_project_batch(rows: list[dict], terminal: set[int],
                         backoff: dict[int, list[int]], cycle: int, limit: int,
                         threshold: int, max_wait_sec: int,
                         first_seen_at: dict[int, datetime]) -> list[int]:
    """Dispatch eligible projects fairly, skipping cooling observations.

    A project is ready when it has ``threshold`` runnable observations or its
    oldest runnable observation has waited ``max_wait_sec``. The threshold is
    a scheduling trigger, not a daily cap or model request batch size.
    """
    if limit <= 0:
        return []
    now = datetime.now(tz=timezone.utc)
    groups: dict[str, deque[int]] = defaultdict(deque)
    oldest: dict[str, datetime] = {}
    for row in rows:
        oid = int(row["id"])
        if oid in terminal:
            first_seen_at.pop(oid, None)
            continue
        bo = backoff.get(oid)
        if recovery.cooling(bo, cycle):
            continue
        project = row.get("project") or "(unknown)"
        groups[project].append(oid)
        try:
            created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created > now:
                # A source clock ahead of this host must not prevent the
                # maximum-wait fallback from ever becoming eligible.
                created = first_seen_at.setdefault(oid, now)
        except (TypeError, ValueError):
            created = first_seen_at.setdefault(oid, now)
        if project not in oldest or created < oldest[project]:
            oldest[project] = created

    ready = [project for project, ids in groups.items()
             if len(ids) >= threshold
             or (now - oldest[project]).total_seconds() >= max_wait_sec]
    if not ready:
        return []
    # Rotate starting project each cycle, then take one observation per project
    # per pass. A large historical project cannot monopolize every slot.
    ready.sort()
    offset = cycle % len(ready)
    ready = ready[offset:] + ready[:offset]
    picked: list[int] = []
    while ready and len(picked) < limit:
        next_ready: list[str] = []
        for project in ready:
            picked.append(groups[project].popleft())
            if groups[project]:
                next_ready.append(project)
            if len(picked) >= limit:
                break
        ready = next_ready
    return picked


def select_backlog_batch(pending_ids: list[int], backoff: dict[int, list[int]],
                         cycle: int, limit: int = BACKLOG_PER_CYCLE) -> list[int]:
    """Legacy ID-only helper retained for callers that do not need grouping."""
    picked: list[int] = []
    for oid in pending_ids:
        bo = backoff.get(oid)
        if recovery.cooling(bo, cycle):
            continue
        picked.append(oid)
        if len(picked) >= limit:
            break
    return picked


async def main() -> int:
    if (os.environ.get("KG_HUB_PLAN_B", "off") not in ("off", "shadow")
            or os.getenv("KG_HUB_BACKGROUND_FROZEN") == "1"):
        return 78
    log.info("kg-refinery Level-1 启动 url=%s db=%s interval=%ss backlog=%s",
             KG_HUB_URL, DB_PATH, INTERVAL, BACKLOG_ENABLED)
    # 主循环的 status 只在一轮处理结束后才落盘；另起任务避免长 poll 批次把它
    # 误当成进程死亡。heartbeat_at 与处理进度 ts 是两个不同信号。
    _heartbeat_task = asyncio.create_task(heartbeat_loop())
    # 启动等待 db(首次部署卷可能还空着,15min 后 launchd 同步才到位;别崩溃循环)
    while not DB_PATH.exists():
        log.warning("[startup] %s 不存在(等 Mac 侧同步),60s 后重查", DB_PATH)
        write_status(last_error=f"waiting for db: {DB_PATH}")
        await asyncio.sleep(60)
    wm = load_watermark()
    if wm.get("boundary_id") is None:
        wm["boundary_id"] = max_db_id()
        save_watermark(wm)
        log.info("[boundary] 首轮启动,boundary_id=%d(≤此为积压,夜间窗口烧)", wm["boundary_id"])

    _queue_sample_task = asyncio.create_task(queue_sample_loop(wm))

    decided: dict[int, bool] = {}  # 进程内决策缓存
    decision_day = datetime.now(tz=CST).date()
    first_seen_at: dict[int, datetime] = {}  # created_at 无效时的最长等待起点
    backoff: dict[int, list[int]] = {}   # obs_id → [连续409次数, 下次可试的 cycle]
    backoff_path = STATE_DIR / "backoff.json"
    try:
        backoff.update(recovery.load_backoff(
            json.loads(backoff_path.read_text()) if backoff_path.exists() else {},
            cycle=0, interval=INTERVAL))
    except (OSError, ValueError, TypeError) as exc:
        # 读不到只损失冷却信息（多试几次 409），不影响入图正确性。
        log.warning("[backoff] 退避记录不可读，按空表启动：%s", exc)
    saved_backoff = {"text": None}
    recovery_path = STATE_DIR / "recovery.json"
    try:
        quota_pause = json.loads(recovery_path.read_text()) if recovery_path.exists() else {}
        if not isinstance(quota_pause, dict):
            raise ValueError("invalid recovery state")
        if quota_pause.get("reason") and not isinstance(quota_pause.get("retry_at"), (int, float)):
            raise ValueError("invalid recovery deadline")
    except (OSError, ValueError):
        quota_pause = {}
        recovery.record_failure(quota_pause, "gateway_unavailable", cycle=0,
                                interval=INTERVAL, quota_delay=QUOTA_PAUSE_CYCLES * INTERVAL)

    def save_recovery():
        tmp = recovery_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(quota_pause))
        os.replace(tmp, recovery_path)
        text = json.dumps(recovery.dump_backoff(backoff, cycle=cycle, interval=INTERVAL),
                          sort_keys=True)
        if text != saved_backoff["text"]:
            tmp = backoff_path.with_suffix(".tmp")
            tmp.write_text(text)
            os.replace(tmp, backoff_path)
            saved_backoff["text"] = text

    def can_submit():
        return submission_open() and not breakers.is_tripped(BREAKER_KEY)[0]
    breaker_held = False                 # 只在状态翻转时打日志,不每轮刷屏
    blackout_held = False
    cycle = 0

    while True:
        cycle += 1
        try:
            # 放在所有门控之前:窗口外 refinery 不干活,但 ingester / task-hub 桥
            # 仍在往服务端写,外壳修正照样会发生。门控之后取就看不到那些。
            refresh_envelope_repairs()
            # 运维放回 held:在断路器之前处理,断开期间也能放回(恢复时直接接着跑)。
            # 改的是本进程内存里的水印,不用再停容器(2026-10-10 一天停了五次)。
            released = release_request.apply(STATE_DIR, wm, save_watermark)
            if released is not None:
                log.warning("[release_request] %s", json.dumps(released, ensure_ascii=False))
            # 别的路径（会话自抽取 /api/ingest_extracted）入库的观测，水位只能靠问图才知道：
            # 断路器断开期间本进程一条都不提交，看板的「队列剩余」会一直停在旧值（2026-10-17 实测
            # 1,528 条已入库，看板仍显示 15,026 待处理）。放在断路器之前，断开期间也要对账。
            try:
                synced = await asyncio.to_thread(sync_graph_ingested, wm, wm.get("boundary_id") or 0)
                if synced:
                    save_watermark(wm)
                    log.info("[graph_sync] %s", json.dumps(synced, ensure_ascii=False))
            except Exception:  # noqa: BLE001 — 对账失败不影响本轮
                log.exception("[graph_sync] failed (non-fatal)")
            # —— 人工断路器:排在所有门控最前面 ——
            # 这是**停流**,不是拒绝。开关一关本轮一条都不选、一条都不提交,所以
            # 既不产生请求也不产生错误——不会出现"关了开关却一直撞墙报错、把
            # backoff 和 24h 错误键刷满"的局面。观测原样留在积压里,开关一开
            # 下一轮自动接着跑。
            # (model_gateway_client 里还有一层硬挡,那层是兜底,正常永不触发。)
            tripped, reason = breakers.is_tripped(BREAKER_KEY)
            if tripped:
                if not breaker_held:
                    log.warning("[breaker] %s 已人工断开,停止提交:%s",
                                BREAKER_KEY, reason or "(未填原因)")
                    breaker_held = True
                write_status(breaker_open=True, breaker_reason=reason,
                             backlog_window_open=in_backlog_window(),
                             last_error=None)
                await asyncio.sleep(INTERVAL)
                continue
            if breaker_held:
                log.info("[breaker] %s 已恢复,继续提交", BREAKER_KEY)
                breaker_held = False
            if datetime.now(tz=CST).date() != decision_day:
                decided.clear()
                decision_day = datetime.now(tz=CST).date()
            # —— 温度门控:盘温超阈值本轮完全歇工(只写状态心跳),保硬件 ——
            # 判定依据仍是 max(全部盘),一个字没改。变的只是记录:每块盘各记一格、
            # 当日歇工累计成时长。歇工在状态里跟"今天很闲"长得一模一样,不累计
            # 出来就永远说不清 208 条/天里有多少是被温度挡掉的。
            temps = disk_temps()
            dtemp = max(temps.values()) if temps else None
            held = dtemp is not None and dtemp >= MAX_DISK_TEMP
            thermal = note_thermal(held, temps)
            if held:
                log.warning("[thermal] 盘温 %d°C ≥ 阈值 %d°C,本轮歇工"
                            "(今日已歇 %s 次/%s 分钟;各盘 %s)",
                            dtemp, MAX_DISK_TEMP, thermal["holds"],
                            thermal["minutes"], temps)
                # 窗口外又过热时两件事都成立,显式带上——否则复位会把它抹成 False,
                # 那就又是一个"新鲜时间戳盖着假结论"。
                write_status(disk_temp=dtemp, thermal_hold=True, thermal=thermal,
                             backlog_window_open=in_backlog_window(),
                             idle_outside_window=not in_backlog_window(),
                             last_error=None, **cycle_budget_fields())
                await asyncio.sleep(INTERVAL)
                continue
            # —— 工作窗口门控(默认北京时间 22:00-08:00):窗口外新 obs 与
            # 积压一律不动,只留心跳。数据在 db/水印里等着,窗口一开自动追平。
            if not in_backlog_window():
                write_status(disk_temp=dtemp, thermal_hold=False, thermal=thermal,
                             backlog_window_open=False, idle_outside_window=True,
                             last_error=None,
                             **cycle_budget_fields())
                await asyncio.sleep(INTERVAL)
                continue
            # —— 空档门控(默认北京时间 01:55-02:10,路由器重启):本轮不选不送,
            # 池内由 can_submit 拦住新任务、在飞的跑完。blackout_active 由 write_status 注入。
            if in_blackout():
                if not blackout_held:
                    log.warning("[blackout] 进入空档 %s(北京时间),暂停送新任务", BLACKOUT_RAW)
                    blackout_held = True
                write_status(disk_temp=dtemp, thermal_hold=False, thermal=thermal,
                             backlog_window_open=True, last_error=None,
                             **cycle_budget_fields())
                await asyncio.sleep(INTERVAL)
                continue
            if blackout_held:
                log.info("[blackout] 空档结束,继续送任务")
                blackout_held = False
            cfg = load_config()  # 每轮重读(容器内烤的文件;换 bind-mount 后即热改)
            if quota_pause.get("reason"):
                if recovery.probe_due(quota_pause):
                    # No model request is used as a health check. A real durable
                    # terminal-write failure must remain paused until repaired.
                    code, health = await asyncio.to_thread(
                        _http, "GET", f"{KG_HUB_URL}/api/model-readiness", None,
                        recovery.READINESS_PROXY_TIMEOUT)
                    recovery.probe_result(quota_pause,
                                          code == 200 and health.get("status") == "ok")
                    save_recovery()
                if quota_pause.get("reason"):
                    write_status(**recovery.status_fields(quota_pause), last_error=None)
                    await asyncio.sleep(max(1, min(30, quota_pause["retry_at"] - time.time())))
                    continue
            boundary = wm["boundary_id"]

            def snapshot(**extra):
                """每完成一段就落一次状态。

                此前只在**整轮结束**时写一次。而 live 线一轮取 200 条、每条真抽取
                约 3 分钟 ⇒ 一轮可达 10 小时,期间 backlog_remaining /
                backlog_window_open 全是几小时前的过期值(2026-09-07 我自己被它误导
                过一次:以为 refinery 没在干活,实际正在跑)。存活有独立 heartbeat,
                但**进度**必须增量可见 —— 与今天修的"200 条一批才落一次账"同一类。
                """
                save_recovery()
                write_status(
                    disk_temp=dtemp, thermal_hold=False, thermal=thermal,
                    idle_outside_window=False,
                    boundary_id=boundary, live_cursor=wm.get("live_cursor"),
                    backlog_window_open=in_backlog_window(),
                    **cycle_budget_fields(),
                    backoff_pending=len(backoff),
                    **recovery.status_fields(quota_pause),
                    provider_wait=provider_waiting(),
                    provider_wait_code=provider_wait_code(),
                    breaker_open=False, breaker_reason="",
                    watermark={"ingested": len(wm["ingested"]),
                               "rejected": len(wm["rejected"]),
                               "failed": len(wm["failed"]),
                               "needs_reconciliation": len(wm["held"])},
                    last_error=None, **extra)

            # A completion immediately frees a shared consumer slot. The old
            # 70/30 knobs bound each metadata fetch, not an hours-long barrier.
            # The pool also outlives the cycle: see checkpoint() below.
            from utils.refinery_scheduler import consume_fairly, ProgressLedger
            ledger = ProgressLedger()
            totals = ledger.totals
            cursor = wm.get("live_cursor") or boundary
            initial_backlog = fetch_pending_metadata(max_id_inclusive=boundary) if BACKLOG_ENABLED else []
            terminal = wm["ingested"] | wm["rejected"] | wm["failed"] | wm["held"]
            backlog_remaining = sum(r["id"] not in terminal for r in initial_backlog)

            def refill(kind, attempted):
                terminal = wm["ingested"] | wm["rejected"] | wm["failed"] | wm["held"]
                excluded = terminal | attempted
                if kind == "backlog":
                    if not BACKLOG_ENABLED:
                        return []
                    metadata = fetch_pending_metadata(max_id_inclusive=boundary)
                    ids = select_project_batch(
                        metadata, excluded, backoff, cycle, BACKLOG_PER_CYCLE,
                        BACKLOG_DISPATCH_THRESHOLD, MAX_WAIT_SEC, first_seen_at)
                else:
                    metadata = fetch_pending_metadata(min_id_exclusive=cursor)
                    threshold = BACKLOG_DISPATCH_THRESHOLD if backlog_remaining else LIVE_DISPATCH_THRESHOLD
                    ids = select_project_batch(
                        metadata, excluded, backoff, cycle, LIVE_PER_CYCLE,
                        threshold, MAX_WAIT_SEC, first_seen_at)
                return fetch_rows_by_ids(ids)

            async def consume(kind, row):
                nonlocal backlog_remaining
                oid = row["id"]
                update, finish = ledger.run(kind, oid)
                def progress(stats):
                    nonlocal backlog_remaining
                    delta = update(stats)
                    budget = note_budget(kind, delta)
                    # Held tasks are excluded from the runnable queue but never
                    # counted as successful graph ingestion.
                    terminal_now = wm["ingested"] | wm["rejected"] | wm["failed"] | wm["held"]
                    backlog_remaining = sum(r["id"] not in terminal_now for r in initial_backlog)
                    snapshot(backlog_processed=totals["backlog"], live_processed=totals["live"],
                             backlog_remaining=backlog_remaining, budget_today=budget)
                try:
                    stats = await process_batch(
                        [row], wm, cfg, None, decided, backoff, cycle, kind,
                        quota_pause=quota_pause, can_submit=can_submit, on_progress=progress)
                    progress(stats)
                finally:
                    finish()

            def advance_cursor():
                nonlocal cursor
                terminal = wm["ingested"] | wm["rejected"] | wm["failed"] | wm["held"]
                for oid in first_seen_at.keys() & terminal:
                    first_seen_at.pop(oid, None)
                # 游标只推进到"连续终态"的最高 id:deferred 挡住游标,下轮重取重试
                new_cursor = cursor
                for i in fetch_ids(min_id_exclusive=cursor):
                    if i in terminal:
                        new_cursor = i
                    else:
                        break
                if new_cursor != cursor:
                    cursor = new_cursor
                    wm["live_cursor"] = new_cursor
                    save_watermark(wm)

            def checkpoint():
                # 池不再按轮排空,原本轮与轮之间做的事在这里按同一节奏做:
                # 轮次推进是 409 退避"等 N 轮"的时钟,不推进被推迟的永远不重试。
                nonlocal cycle, cfg, decision_day
                cycle += 1
                refresh_envelope_repairs()
                if datetime.now(tz=CST).date() != decision_day:
                    decided.clear()
                    decision_day = datetime.now(tz=CST).date()
                cfg = load_config()
                advance_cursor()
                snapshot(backlog_processed=totals["backlog"], live_processed=totals["live"],
                         backlog_remaining=backlog_remaining)

            def pool_can_submit():
                # 盘温门控原来只在轮首查;池跨轮运行后必须在池内查,过热即排空交回轮首歇工。
                if not can_submit() or quota_pause.get("reason"):
                    return False
                temps = disk_temps()
                return not temps or max(temps.values()) < MAX_DISK_TEMP

            await consume_fairly(
                refill, consume,
                can_submit=pool_can_submit,
                concurrency=INGEST_CONCURRENCY,
                backlog_weight=int(os.environ.get("KG_HUB_REFINERY_BACKLOG_WEIGHT", "4")),
                live_weight=int(os.environ.get("KG_HUB_REFINERY_LIVE_WEIGHT", "1")),
                active_seconds=INTERVAL, checkpoint=checkpoint,
                group_of=conflict_group)
            s_back, s_live = totals["backlog"], totals["live"]
            advance_cursor()

            # Per-item deltas were booked at completion time, including partial
            # progress, so do not count the pass a second time here.
            snapshot(live_processed=s_live, backlog_processed=s_back,
                     backlog_remaining=backlog_remaining,
                     budget_today=note_budget("live", {}))
        except Exception as exc:  # noqa: BLE001 — 单轮失败不倒进程
            log.exception("[cycle] failed")
            write_status(last_error=f"{type(exc).__name__}: {exc}")
        delay = (max(1, min(INTERVAL, quota_pause["retry_at"] - time.time()))
                 if quota_pause.get("reason") else INTERVAL)
        await asyncio.sleep(delay)


if __name__ == "__main__":
    previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        sys.exit(asyncio.run(main()))
    finally:
        shutdown_refinery_logging()
        signal.signal(signal.SIGTERM, previous_sigterm)
