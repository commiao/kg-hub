"""
kg_hub_server.py — HTTP API for kg-hub (Phase 3.A).

Routes:
  POST /api/ingest   add episode (idempotent, schema = DESIGN decision 14)
  GET  /api/search   semantic search over edge facts
  GET  /health       liveness probe (no auth)

Auth:
  Authorization: Bearer <KG_HUB_API_TOKEN> on every request except /health.
  Token persisted in kg-hub's own .env.

Concurrency:
  Writes acquire utils.writer_lock (DESIGN decision 12) — serializes against
  ingester scripts that may also write. Reads bypass the lock.

Idempotency:
  Each ingest looks up (source_description, source_obs_id) in an
  IngestedKey node. Hit → 200 OK skip; miss → write + record.

Launch:
  /Users/mac/work-ai/kg-hub/spike-graphiti/.venv/bin/python kg_hub_server.py
  # → listens on 0.0.0.0:8080
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import json
import logging
import math
import os
import re
import threading
import sys
import time
import unicodedata
import uuid as uuidlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# 线上以 `python kg_hub_server.py` 启动,模块名是 __main__。flow_dashboard / topology
# 里延迟的 `from kg_hub_server import ...` 否则会再加载一份独立模块:在飞计数恒为 0、
# 状态库驱动另起一份(2026-09-28 实测看板在飞 0,同时 /health 报 2)。
if __name__ == "__main__":
    sys.modules.setdefault("kg_hub_server", sys.modules[__name__])

from kg_hub_env import load_kg_hub_env
load_kg_hub_env(override=True)

from pydantic import BaseModel, Field, ValidationError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, HTMLResponse, RedirectResponse
from starlette.routing import Route

from graphiti_core.driver.falkordb_driver import FalkorDriver  # type: ignore
from graphiti_core.nodes import EpisodeType  # type: ignore
from falkordb import FalkorDB as SyncFalkorDB  # type: ignore

from graphiti_client import (  # noqa: E402
    FALKORDB_DATABASE,
    FALKORDB_HOST,
    FALKORDB_PORT,
    build_graphiti,
    search_edges_semantic,
)
from schema import ENTITY_TYPES, EDGE_TYPES, EDGE_TYPE_MAP  # noqa: E402
from topology import (  # noqa: E402
    breakers_set, breakers_state, dashboard_topology, topology_latest,
    topology_report,
)
from flow_dashboard import dashboard_flow, dashboard_flow_json  # noqa: E402
from monitor_topology import dashboard_monitor, monitor_status  # noqa: E402
from utils import ingest_budget  # noqa: E402
from utils import ingest_timing  # noqa: E402
from utils.writer_lock import async_writer_lock, WriterLockBusy  # noqa: E402
from utils.wait_for_dependencies import wait_for_falkordb  # noqa: E402
from utils.gateway_queue import provider_wait  # noqa: E402
import breakers  # noqa: E402
from utils.held_surge import HeldSurgeGuard, trip_if_surging  # noqa: E402

_HELD_SURGE = HeldSurgeGuard()
from utils.provenance import classify_provenance, has_recognizable_source  # noqa: E402
from utils.predigest import (  # noqa: E402
    predigest_route, PREDIGEST_PROMPT, parse_observations, obs_to_episode_body, MAX_OBS,
)
from tools.search_terms import (  # noqa: E402
    IDENT_DF_MAX, IDENT_MIN_COVERAGE, all_terms_clause, bounded_terms, contains_all_terms,
    ident_coverage, ident_fulltext_query, ident_units, ident_weights, literal_fulltext_query,
)
from tools.retrieval_aliases import query_aliases  # noqa: E402
from utils import token_auth, plan_b  # noqa: E402
from utils.batch_answer import batch_fallbacks_total  # noqa: E402
from utils.extracted_ingest import (  # noqa: E402
    ExtractedEntity, ExtractedEdge, EXTRACTOR_MODEL_PATTERN, normalize_extraction,
    write_extraction, check_keys, check_names,
)
from utils.extraction_quality import requires_quality, validate_payload_quality  # noqa: E402
from utils import extraction_repair  # noqa: E402
from utils import graph_governance  # noqa: E402
from utils.gateway_post_normalize import post_ingest_normalize  # noqa: E402
from utils.single_pass_extract import (  # noqa: E402
    EXTRACTION_MODE as SINGLE_PASS_EXTRACTION_MODE, INGEST_MODE_SINGLE_PASS,
    extract_single_pass, ingest_mode_from_env, load_prompt as load_single_pass_prompt,
)
from model_gateway_client import (  # noqa: E402
    MIN_CLIENT_TIMEOUT_SEC, envelope_repairs_total, gateway_base_url, gateway_token,
    model_business_task, model_operation, model_usage_scenario, model_manual_resume,
    offscript_total, stable_operation_id)
from utils.model_attempt_journal import (
    AttemptStatusPacer, NeedsReconciliation, journal_from_backup_env,
    query_gateway_attempt_status, summarize_attempts,
)
from utils.reconciliation_mailbox import BUSINESS_KEY, MailboxStore
from utils.reconciliation_worker import RefreshSchedule, run_mailbox_cycle, _task_report_data
from utils.graphiti_episode_checkpoint import add_episode_with_context_checkpoint

# provenance 合法值(IngestBody.provenance 覆写 + 待办补标入图共用)
PROV_VALUES = ("firsthand", "external-article", "external-community")
# kind 置信度阈值:低于此值(含确定性派生的弱信号)标 unclassified,进人工待办。
KIND_CONF_THRESHOLD = 0.7


# ---------- Config from env ----------
API_TOKEN = os.environ.get("KG_HUB_API_TOKEN")
if not API_TOKEN:
    raise RuntimeError(
        "KG_HUB_API_TOKEN missing from kg-hub's own .env — generate with "
        "`python -c 'import secrets; print(secrets.token_urlsafe(32))'`"
    )
GROUP_ID = "kg_hub"
HOST = os.environ.get("KG_HUB_BIND_HOST", "0.0.0.0")
PORT = int(os.environ.get("KG_HUB_BIND_PORT", "8080"))

# Append every incoming episode (raw body + metadata) to a local jsonl BEFORE
# extraction, so content added via kg_add_episode / curl survives even if the
# FalkorDB graph is later lost. This is the durable source-of-truth backup for
# the otherwise-sourceless /api/ingest writes. Empty = disabled.
INGEST_BACKUP_PATH = os.environ.get("KG_HUB_INGEST_BACKUP_PATH", "").strip()

# Stuck job cleanup: any IngestedKey with status='pending' older than this many
# minutes is considered orphaned (worker died / server restarted mid-extract) and
# DELETED so the same source_obs_id can be retried fresh. 30 min = 2.7x worst-case
# observed (rich-content add_episode ~196s + lock wait ~180s + 429 retries ~150s
# ≈ 9 min worst). Configurable for tuning.
STUCK_THRESHOLD_MIN = int(os.environ.get("KG_HUB_STUCK_THRESHOLD_MIN", "30"))
# /api/queue_stats 里取边向量索引元数据的限时(秒),见 queue_stats。
VECTOR_INDEX_STATS_TIMEOUT = 3.0
QUALITY_SUMMARY_TTL_SECONDS = max(
    30, int(os.environ.get("KG_HUB_QUALITY_SUMMARY_TTL_SECONDS", "300"))
)
RECONCILIATION_MAILBOX_POLL_SECONDS = max(
    5.0, float(os.environ.get("KG_HUB_RECONCILIATION_POLL_SECONDS", "10"))
)
RECONCILIATION_MAILBOX_ENABLED = os.environ.get(
    "KG_HUB_RECONCILIATION_MAILBOX_ENABLED", "1"
).strip().lower() not in {"0", "false", "no", "off"}
# Keep replay closed until the gateway's task-attempt cap is keyed to a stable
# per-call identity. Graphiti can perform several distinct model steps during
# one ingest. Human commands alone authorize recovery; polling cannot grant it.
MANUAL_RECONCILIATION_REPLAY_ENABLED = os.environ.get(
    "KG_HUB_MANUAL_RECONCILIATION_REPLAY_ENABLED", "1"
).strip().lower() in {"1", "true", "yes", "on"}
GRAPHITI_STAGE_CONTINUATION_AVAILABLE = True

# logger for ingest lifecycle events ([ingest:start] / [ingest:done] / [ingest:error])
logger = logging.getLogger("kg_hub.server")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)


# ---------- Graphiti lazy singleton ----------
_graphiti = None
_init_lock = asyncio.Lock()
_status_driver = None
_quality_summary_lock = asyncio.Lock()
_quality_summary_cache: dict[str, object] = {}


async def get_graphiti():
    global _graphiti
    async with _init_lock:
        if _graphiti is None:
            _graphiti = await build_graphiti(fresh=False)
    return _graphiti


class ArchiveDriver(FalkorDriver):
    """The upstream constructor otherwise schedules index DDL on the running loop."""

    async def build_indices_and_constraints(self, delete_existing=False):
        if delete_existing:
            raise RuntimeError("schema changes are not supported on the archive driver")


def get_status_driver():
    """Lightweight FalkorDB driver for status/queue reads that do not need embeddings."""
    global _status_driver
    if _status_driver is None:
        driver_type = FalkorDriver if plan_b.MODE == "off" else ArchiveDriver
        _status_driver = driver_type(
            host=FALKORDB_HOST,
            port=FALKORDB_PORT,
            password=os.environ.get("KG_HUB_FALKORDB_PASSWORD") or None,
            database=FALKORDB_DATABASE,
        )
    return _status_driver


# ---------- Auth middleware ----------
class BearerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if (plan_b.frozen() and request.method == "POST"
                and path.rstrip("/") in plan_b.BLOCKED):
            # Old VPS clients permanently advance their watermark for any 409.
            return plan_b.error("automatic_graph_writes_disabled", 403)
        # Public, read-only, tailnet-only surfaces: health + the report portal /
        # dashboards. They render server-side (data baked in), so no client token
        # is needed; 17171 is bound to NAS loopback + tailscale, never public LAN.
        if path == "/health" or path == "/" or path.startswith("/portal") or path.startswith("/dashboard"):
            return await call_next(request)
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            return JSONResponse(
                {"status": "error", "code": "unauthorized", "message": "missing Bearer token"},
                status_code=401,
            )
        token = header[len("Bearer "):].strip()
        if path.startswith("/api/raw/"):
            if not plan_b.authorize(path[len("/api/raw/"):], token, API_TOKEN):
                return plan_b.error("forbidden_scope", 403)
            return await call_next(request)
        # Administrator access covers the legacy routes only.
        if hmac.compare_digest(token.encode("utf-8"), (API_TOKEN or "").encode("utf-8")):
            return await call_next(request)
        # Revocable scopes cover /api/* only. See utils/token_auth.py.
        principal = token_auth.principal_for(token)
        if principal is None:
            return JSONResponse(
                {"status": "error", "code": "unauthorized", "message": "invalid token"},
                status_code=401,
            )
        if not token_auth.allows(principal, request.method, path):
            # 401 是"你是谁我不认",403 是"认得你,但这件事不归你"——对面要据此
            # 决定是换 token 还是别再试了,混成一个码它就只能猜(准则 23)。
            logger.warning("[auth:denied] principal=%s method=%s path=%s",
                           principal.get("name"), request.method, path)
            return JSONResponse(
                {"status": "error", "code": "forbidden_scope",
                 "message": "this token is not allowed on this endpoint"},
                status_code=403,
            )
        request.state.kg_hub_principal = principal
        return await call_next(request)


# ---------- Idempotency + status helpers ----------
#
# IngestedKey schema:
#   source_description (str)     part of unique key
#   source_obs_id      (str)     part of unique key
#   episode_uuid       (str)     UUID assigned by THIS server (pre-extract)
#   status             (str)     'pending' | 'ok' | 'error'
#   created_at         (ISO)     when first MERGEd
#   updated_at         (ISO)     last status change
#   created_by_request (str)     request_id of the call that created this row
#                                  used to detect "did THIS call newly create it"
#   nodes / edges      (int?)    populated on success
#   error_message      (str?)    populated on error


async def cleanup_stuck_jobs(graphiti) -> int:
    """Reconcile stale claims before considering them safe to remove.

    A parent/child episode or a model request intent means extraction may have
    reached the provider. Keep that task for an operator; never let cleanup
    silently create a fresh paid operation for it.
    """
    threshold = (
        datetime.now(tz=timezone.utc) - timedelta(minutes=STUCK_THRESHOLD_MIN)
    ).isoformat()
    stale, _, _ = await graphiti.driver.execute_query(
        "MATCH (k:IngestedKey) "
        "WHERE k.status = 'pending' AND k.created_at < $threshold "
        "RETURN k.source_description AS sd, k.source_obs_id AS sid, "
        "       k.name AS name, k.created_at AS epoch, k.stage AS stage",
        threshold=threshold,
    )
    cleaned = 0
    from utils.model_attempt_journal import journal_from_backup_env
    try:
        journal = await asyncio.to_thread(journal_from_backup_env)
    except Exception:
        logger.exception("[ingest:cleanup] model journal unavailable; preserving stale claims")
        journal = None
        journal_unavailable = True
    else:
        journal_unavailable = False
    for claim in stale:
        sd, sid, name, epoch = (claim.get("sd"), claim.get("sid"),
                                claim.get("name"), claim.get("epoch"))
        if not sd or not sid or not epoch:
            continue
        try:
            graph_rows, _, _ = await graphiti.driver.execute_query(
                "MATCH (e:Episodic) "
                "WHERE (e.name = $name AND e.source_description = $sd) "
                "   OR (e.name STARTS WITH $child_prefix "
                "       AND e.source_description STARTS WITH $sd) "
                "RETURN count(e) AS c",
                name=name or "\x00", child_prefix=f"{name}--obs-" if name else "\x00",
                sd=sd,
            )
            # Legacy claims lack the episode name, so this graph query cannot
            # prove absence for them. Preserve those claims for manual review.
            graph_exists = not name or bool(graph_rows and int(graph_rows[0].get("c") or 0))
            attempts = await asyncio.to_thread(journal.find_task, sd, sid) if journal else []
            model_evidence = bool(claim.get("stage")) or any(
                a["provider_call_started"] != 0 for a in attempts)
        except Exception:
            logger.exception("[ingest:cleanup] evidence check failed; preserving %s/%s", sd, sid)
            graph_exists, model_evidence = True, True
        if graph_exists or model_evidence or journal_unavailable:
            rows, _, _ = await graphiti.driver.execute_query(
                "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
                "WHERE k.status = 'pending' AND k.created_at = $epoch "
                "SET k.status = 'needs_reconciliation', k.updated_at = $now, "
                "    k.worker_state = null, "
                "    k.error_kind = 'stale_pending_with_evidence', "
                "    k.error_message = 'pending task interrupted after model or graph activity' "
                "RETURN count(k) AS c",
                sd=sd, sid=sid, epoch=epoch,
                now=datetime.now(tz=timezone.utc).isoformat(),
            )
            if rows and int(rows[0].get("c") or 0):
                logger.warning("[ingest:cleanup] held stale task %s/%s for reconciliation", sd, sid)
            continue
        rows, _, _ = await graphiti.driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            "WHERE k.status = 'pending' AND k.created_at = $epoch "
            "DELETE k RETURN count(*) AS c",
            sd=sd, sid=sid, epoch=epoch,
        )
        cleaned += int(rows[0].get("c") or 0) if rows else 0
    if cleaned:
        logger.warning("[ingest:cleanup] removed %d pending claims with no model/graph evidence",
                       cleaned)
    # error 键 24h 后自动清理(REFINERY-DESIGN Phase C 项,2026-07-28 提前):
    # 此前 error 键永驻 → 重推方永远撞 409 → 瞬时抽取失败(LLM限频/图抖动)被
    # 永久化。清掉后下一次重推可正常重试;24h 窗口内 409 仍挡住无脑快速重试。
    err_threshold = (datetime.now(tz=timezone.utc) - timedelta(hours=24)).isoformat()
    erows, _, _ = await graphiti.driver.execute_query(
        "MATCH (k:IngestedKey) "
        "WHERE k.status = 'error' AND k.created_at < $t "
        "WITH k, k.source_description AS sd, k.source_obs_id AS sid DELETE k "
        "RETURN count(*) AS c, collect({sd:sd, sid:sid}) AS removed",
        t=err_threshold,
    )
    ecleaned = int(erows[0].get("c", 0)) if erows else 0
    if ecleaned:
        logger.warning("[ingest:cleanup] removed %d error keys (>24h, 允许重试): %s",
                       ecleaned, erows[0].get("removed", []))
    # 限流类 error 键 1h 即清:网关日/分上限或上游限流都在抽取前拒绝,
    # 失败不属于观测本身;
    # refinery 已按 error_kind 整窗停发,不需要 24h 防抖。按原文兜住新版之前留下的键
    # (2026-09-06 夜一次打满上限留下 208 个,否则要白等 24h)。
    quota_threshold = (datetime.now(tz=timezone.utc) - timedelta(hours=1)).isoformat()
    qrows, _, _ = await graphiti.driver.execute_query(
        "MATCH (k:IngestedKey) "
        "WHERE k.status = 'error' AND k.created_at < $t "
        # breaker_open 同属"没到供应商、与观测内容无关"这一类:人工断开期间万一
        # 有键漏下来,不该让观测为一次运维动作白锁 24h。
        "  AND (k.error_kind IN ['quota_exhausted', 'rate_limited', "
        "                        'gateway_unavailable', 'breaker_open', "
        # business_route_disabled:网关那一侧的人工断路(credvault 看板切路由
        # enabled=false),与 breaker_open 同一类,只是开关在网关。
        "                        'business_route_disabled', "
        "                        'provider_circuit_open', 'terminal_write_unavailable', "
        "                        'daily_quota_exhausted', "
        # upstream_error:网关/供应商回的 5xx。同属"与观测内容无关",没有理由比
        # 连不上网关多锁 23 小时。
        "                        'upstream_error', 'model_offscript'] "
        "       OR k.error_message CONTAINS '每日请求数已达到回滚见证上限' "
        "       OR k.error_message CONTAINS '网关本地配置不可用' "
        "       OR k.error_message STARTS WITH 'RateLimitError' "
        "       OR k.error_message STARTS WITH 'APIConnectionError' "
        "       OR k.error_message STARTS WITH 'ConnectError') "
        "WITH k DELETE k RETURN count(*) AS c",
        t=quota_threshold,
    )
    qcleaned = int(qrows[0].get("c", 0)) if qrows else 0
    if qcleaned:
        logger.warning("[ingest:cleanup] removed %d gateway-side error keys (>1h, 配额/网关状态拒绝不属于观测)",
                       qcleaned)
    return cleaned + ecleaned + qcleaned


async def merge_or_get_ingested_key(
    graphiti,
    source_description: str,
    source_obs_id: str,
    request_id: str,
    name: str | None = None,
) -> dict:
    """
    Atomic check-and-insert: if (sd, sid) doesn't exist, create with 'pending'.
    If it exists, return existing state.

    Returns: {status, episode_uuid, newly_created, error_message}
      newly_created=True   we own this row; should launch extraction
      newly_created=False  another request already created it; check status

    Note: episode_uuid is NOT pre-assigned — graphiti generates it during
    add_episode. The IngestedKey row exists first as a "claim" tied to
    (sd, sid); episode_uuid is filled in after successful extraction.
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    rows, _, _ = await graphiti.driver.execute_query(
        "MERGE (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
        "ON CREATE SET "
        "  k.status = 'pending', "
        "  k.created_at = $now, k.execution_epoch = $now, "
        "  k.updated_at = $now, "
        "  k.name = $name, "
        "  k.created_by_request = $request_id "
        "RETURN k.status AS status, k.episode_uuid AS episode_uuid, "
        "       k.error_message AS error_message, k.created_at AS created_at, k.execution_epoch AS execution_epoch, "
        "       k.created_by_request AS created_by_request, "
        "       k.created_by_request = $request_id AS newly_created",
        sd=source_description,
        sid=source_obs_id,
        now=now,
        request_id=request_id,
        name=name,
    )
    if not rows:
        raise RuntimeError("MERGE returned no rows — should never happen")
    return {
        "status": rows[0].get("status"),
        "episode_uuid": rows[0].get("episode_uuid"),  # may be None for newly_created
        "error_message": rows[0].get("error_message"),
        "created_at": rows[0].get("created_at"),
        "execution_epoch": rows[0].get("execution_epoch"),
        "created_by_request": rows[0].get("created_by_request"),
        "newly_created": bool(rows[0].get("newly_created")),
    }


def classify_extract_error(exc: BaseException, *, offscript: bool = False) -> str | None:
    """机器可读的失败类别。

    网关配额和上游限流都会在抽取前拒绝；两者都与观察内容无关，但保持不同
    error_kind 以便运行状态如实说明限流来自哪里。"""
    # 人工断路器:这是运维**主动**切断,不是故障。它必须先于所有判断,而且绝不能
    # 落成一次"抽取失败"——否则关开关就等于给每条观测记一次失败、扣一次重试、
    # 留一个 24h 错误键,开关一开还得人工捞回来。停流的主闸在 refinery 循环开头
    # (根本不提交);走到这里说明有别的路径漏过来了,兜底挡住并如实归类。
    if type(exc).__name__ == "BreakerOpen":
        return "breaker_open"
    if isinstance(exc, NeedsReconciliation):
        return "model_outcome_unknown"
    # A gateway provider circuit refusal occurs before any provider call.  The
    # Anthropic error body carries the gateway's machine code; do not infer this
    # from a 503 or localized message, because other 503s may follow paid work.
    if getattr(exc, "status_code", None) == 503:
        body = getattr(exc, "body", None)
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            if error.get("code") == "provider_circuit_open":
                return "provider_circuit_open"
            # 网关侧按业务 key 断路(credvault 2790c59):路由 enabled=false,在任何
            # 计费动作之前拒绝。和上面的人工断路器同一回事,只是开关在网关、归
            # credvault 看板管。不归进来就落到下面的 5xx 兜底成 upstream_error:
            # 任务执行记一次 failed(占掉 3 次重试里的一次),预拆路径还会把观测
            # 推进 needs_reconciliation 等人工。
            if error.get("code") == "business_route_disabled":
                return "business_route_disabled"
            if error.get("code") == "idempotency_terminal_write_unavailable":
                return "terminal_write_unavailable"
    if getattr(exc, "status_code", None) == 429:
        body = getattr(exc, "body", None)
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if code in {"daily_quota_exhausted", "package_quota_exhausted"}:
            return "daily_quota_exhausted"
        # provider_rate_limited: the provider answered 429 (a queue job's
        # failed/provider_error/429, or credvault #67 holding the route). The
        # body does not say quota vs. rate; both end the same way here.
        if code in {"rate_limit_exceeded", "concurrency_limit_exceeded",
                    "provider_rate_limited"}:
            return "rate_limited"
        return "quota_exhausted"
    # Some Anthropic SDK versions expose a 429 as RateLimitError without a
    # status_code attribute. It is still a transient pre-extraction rejection,
    # so refinery must pause and retry rather than preserve a 24-hour failure.
    if type(exc).__name__ == "RateLimitError":
        return "rate_limited"
    text = str(exc)
    if "网关本地配置不可用" in text:
        return "gateway_unavailable"
    # 连不上网关(网关重启/崩溃循环/网络掉线)同样没到供应商。2026-09-07 下午一次
    # 提速验证把网关压进崩溃循环,一次就留下 193 个这种键——若按 24h 处理,193 条
    # 观测要为一次基础设施故障白锁一天。
    if type(exc).__name__ in {"APIConnectionError", "ConnectError", "ConnectTimeout",
                              "RemoteProtocolError"} or "Connection error" in text:
        return "gateway_unavailable"
    # 兜底:任何 5xx 都是调用链上游的失败,与这条观测的内容无关。
    #
    # 2026-09-20 夜实测,这是**同一个病的第三次发作**。前两次的修法都是往上面那些
    # 字符串匹配里再加一条(「网关本地配置不可用」、几个连接异常类名),于是网关换一句
    # 新文案就又漏下来:这次是 503「幂等终态写入尚未恢复,已拒绝付费请求」。漏下来的
    # 后果不是少一个标签——error_kind 为空就不满足上面那条「网关侧错误 1h 即清」,
    # 于是落进 24h 通用清理,被当成「这条观测本身有毛病」,重推一律 409 + 指数退避。
    # 一次网关抖动因此停用了 74 条观测整整一天(图里 82 条 error 键有 74 条是它)。
    #
    # 所以这里改判据:不再问「它说了什么」,而是问「它回了几」。状态码是协议里定死的,
    # 不跟着文案漂(准则 22)。5xx 一律归上游,重试节奏由 1h 清理接管。
    status = getattr(exc, "status_code", None)
    if status is None:
        # Queue HTTP calls use httpx, whose status lives on the response.
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int) and 500 <= status <= 599:
        # 与 gateway_unavailable 分开:那个是「够不着网关」,这个是「网关活着并回了
        # 一个 5xx」。两者的运维动作不同——把后者报成前者,值班的第一反应会是去重启
        # 网关,而那恰恰是准则 29 说的、会制造孤儿付费记录的那个动作。
        return "upstream_error"
    # 脱稿:强制调工具却回了一段文本(判据在 model_gateway_client,按 tool_choice +
    # 有没有 tool_use 块,不 match 第三方库的报错文案)。graphiti 随后会落到
    # `_extract_json_from_text` 并抛 ValueError —— 那个 ValueError 本身区分不出
    # "模型脱稿"和"这条观测真有问题",所以判据只能来自上游那一层。
    # 归 1h 释放而不是 24h:84 条观测提到 HANDOVER.md、只有一两条踩到,是采样噪声,
    # 不是这条观测的毛病。
    if offscript:
        return "model_offscript"
    return None


async def update_ingested_key_status(
    graphiti,
    source_description: str,
    source_obs_id: str,
    status: str,
    episode_uuid: str | None = None,
    nodes: int = 0,
    edges: int = 0,
    error_message: str | None = None,
    error_kind: str | None = None,
) -> None:
    """Update an existing IngestedKey row after extraction succeeds or fails.

    error_kind: machine-readable class of the failure for callers that must react
    differently (today only "quota_exhausted" — the gateway refused before any
    provider call, so the failure says nothing about this observation).
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    await graphiti.driver.execute_query(
        "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
        "SET k.status = $status, k.updated_at = $now, "
        "    k.episode_uuid = $episode_uuid, "
        "    k.nodes = $nodes, k.edges = $edges, "
        "    k.error_message = $error_message, k.error_kind = $error_kind, "
        "    k.worker_state = null",
        sd=source_description,
        sid=source_obs_id,
        status=status,
        now=now,
        episode_uuid=episode_uuid,
        nodes=int(nodes),
        edges=int(edges),
        error_message=error_message,
        error_kind=error_kind,
    )
    # 入图成功 → 顺手清掉同 source_obs_id 的隔离记录。
    # 2026-08-24:格式门在 09:06 拦下 5 条 taskhub 胶囊,补标后 13:05 已成功入图,
    # 但 QuarantinedCapsule 节点没人删 → 隔离区计数长期虚高 5 条 →
    # watchdog capsule_stale 一直报"胶囊卡在门口",而它们早就在图里了。
    # 三条入图路径(整篇/预拆/catalog)都经过本函数,所以清理放这里一处覆盖全部;
    # requeue/discard 各自的删除保留不动(它们是人工路径,可能没走到 extract)。
    if status == "ok":
        try:
            await graphiti.driver.execute_query(
                "MATCH (q:QuarantinedCapsule {source_obs_id: $sid}) DELETE q",
                sid=source_obs_id)
        except Exception:  # noqa: BLE001 — 清不掉不影响入图本身
            logger.warning("[ingest] 隔离记录清理失败 sid=%s(非致命)", source_obs_id)
    # 结果未知(可能已计费)成批出现 = 上游出了问题:自动断开 kg_hub 这一路。
    # 判定只在这里做一次,三条入图路径都经过本函数。
    if status == "needs_reconciliation" and error_kind == "model_outcome_unknown":
        try:
            tripped = trip_if_surging(_HELD_SURGE, breakers, "kg_hub.entity_extract")
            if tripped:
                logger.error("[breaker:auto] kg_hub.entity_extract 已自动断开:%s",
                             tripped["reason"])
        except Exception:  # noqa: BLE001 — 保护失灵不能拖垮状态落库
            logger.exception("[breaker:auto] held surge guard failed (non-fatal)")


def _model_breaker_view() -> dict:
    try:
        state = breakers.read_state()
        entry = dict(state["breakers"].get("kg_hub.entity_extract") or {})
        entry["corrupt"] = bool(state.get("corrupt"))
        return entry
    except Exception as exc:  # noqa: BLE001 — 读不到就如实报,不让 stats 整体失败
        return {"error": type(exc).__name__}


async def lookup_status_by_uuid(graphiti, episode_uuid: str) -> dict | None:
    """Look up an IngestedKey by episode_uuid (for the status endpoint)."""
    driver = graphiti if hasattr(graphiti, "execute_query") else graphiti.driver
    rows, _, _ = await driver.execute_query(
        "MATCH (k:IngestedKey {episode_uuid: $uuid}) "
        "RETURN k.status AS status, k.episode_uuid AS episode_uuid, "
        "       k.source_description AS source_description, "
        "       k.source_obs_id AS source_obs_id, "
        "       k.created_at AS created_at, k.execution_epoch AS execution_epoch, k.updated_at AS updated_at, "
        "       k.nodes AS nodes, k.edges AS edges, "
        "       k.error_message AS error_message, k.error_kind AS error_kind, "
        "       k.predigest_children AS predigest_children, "
        "       k.failed_children AS failed_children "
        "LIMIT 1",
        uuid=episode_uuid,
    )
    return rows[0] if rows else None


# ---------- Request body ----------
class IngestBody(BaseModel):
    name: str
    episode_body: str
    source_description: str
    reference_time: str
    source_obs_id: str
    sync: bool = False  # default async; old callers can request sync=true to keep blocking behavior
    # 可选 provenance 覆写(firsthand/external-article/external-community)。
    # 仅对 openclaw-capsule-* 生效:待办"格式异常"人工补标入图时使用;
    # 未提供时由 utils.provenance 按内容自动分类。
    provenance: str | None = None
    # 一等来源/内容元数据(北极星 §9 契约)。全部可选:未提供则由
    # utils.origin 确定性派生 + kind 走 LLM 分类器 pass。摄入方可显式覆写。
    origin_device: str | None = None
    origin_tool: str | None = None
    origin_project: str | None = None
    kind: str | None = None
    durability: str | None = None
    # Assigned only from the bounded refinery header below. It is reporting
    # telemetry, never a model-operation identity or route selector.
    model_usage_scenario: str | None = None


REFINERY_MODEL_SCENARIOS = frozenset({"live", "backlog", "reconciliation"})


# ---------- Route handlers ----------
# 正在跑的抽取数。发布要**排空**：直接 `compose up -d` 会把在飞的抽取连容器一起
# 换掉，而流式请求中途断开会在网关留下 `unknown` 记录——那种记录永远不会过期
# （网关只删 completed/error，因为过期不能证明供应商没扣过钱），每一条都挡住下一次
# 发布。2026-09-10 六小时攒了 171 条就是这么来的。没有这个数，发布只能盲等；
# 有了它，release.sh 能等到真的归零再换。
_active_extractions = 0
_active_extractions_lock = threading.Lock()


# 排空态：发布期间拒收**新的**写入，让 _active_extractions 有机会真的归零。
#
# 为什么需要它（2026-09-21 实测，T-0117）：release.sh 停的是 refinery 和 ingester，
# 也就是「自己的生产者」。但 `/api/ingest` 还有别的写入方 —— NAS 上的 task-hub 容器
# 会把 done 任务结晶入图（`KGHUB_INGEST=http://kg-hub-server:8080/api/ingest`），
# 任何用 kg_hub MCP 的会话也能直写。于是排空的终点**可能永远到不了**：
# 12:16 那次发布等了约 1260s 才归零，期间一直有新条目进来。
#
# 预算再大也解决不了 —— 只要到达率不为零，计数就可能一直不为零，最后一律落到
# 「排空不掉就别发」的中止上。也就是说：**有人在干活的时候就发不了版**，
# 而那恰恰是最想发版的时候。
#
# 为什么拒收是安全的（读了调用方的重试路径才敢这么做，不是假设）：
# task-hub 的 reconciler 只在 POST 返回 2xx 之后才落 `reconciler_marks`，
# 失败就不落、下一轮（`TASKHUB_RECONCILE_SECONDS=300`）重来，且按任务 id 幂等。
# 所以 503 不会丢数据，只会晚 5 分钟入图。
#
# **必须带截止时间。** 发布中途崩掉、ssh 断掉、人按了 Ctrl-C —— 任何一种都会留下
# 一个再也没人来清的排空态，那就成了永久拒写。到期自动解除，代价上限是可算的。
_drain_until = 0.0
_drain_lock = threading.Lock()
# 本次排空窗口内挡下了多少次写入。这正是 T-0117 想量而量不到的那个数：
# 12:16 那次窗口的日志随容器重建消失了，事后没有第二次机会。
# 计数随**进入**排空态清零，所以它只描述这一次窗口。
_drain_refused = 0


def set_drain(seconds: float) -> float:
    """进入/延长排空态，返回剩余秒数。`seconds <= 0` 立即解除。

    上限取自 `utils.ingest_budget` —— 和排空预算同源。不另写一个数：
    2026-09-20 同一件事上有三个互不相同的常数，谁也不知道另外两个存在。
    """
    global _drain_until, _drain_refused
    try:
        from utils.ingest_budget import ingest_ceiling_sec
        cap = float(ingest_ceiling_sec())
    except Exception:            # noqa: BLE001 —— 算不出上限时给一个保守的小值，
        cap = 600.0              # 宁可提前解除也不要无界拒写
    with _drain_lock:
        if seconds > 0:
            # 每次进入窗口都从零开始数：跨窗口累加的话，发布方读到的是
            # 「开机以来挡了多少」，那回答不了「这次窗口进来多少外部写入」。
            _drain_refused = 0
        _drain_until = 0.0 if seconds <= 0 else time.time() + min(float(seconds), cap)
        return max(0.0, _drain_until - time.time())


def drain_seconds_left() -> float:
    with _drain_lock:
        return max(0.0, _drain_until - time.time())


def note_drain_refusal() -> int:
    global _drain_refused
    with _drain_lock:
        _drain_refused += 1
        return _drain_refused


def drain_refused() -> int:
    with _drain_lock:
        return _drain_refused


def _extraction_started() -> None:
    global _active_extractions
    with _active_extractions_lock:
        _active_extractions += 1


def _extraction_finished() -> None:
    global _active_extractions
    with _active_extractions_lock:
        _active_extractions = max(0, _active_extractions - 1)


def active_extractions() -> int:
    with _active_extractions_lock:
        return _active_extractions


def _embed_model_name() -> str:
    try:
        from utils.embedding_profile import active_model
        return active_model()
    except Exception as exc:  # noqa: BLE001 —— 配置坏了也要让 /health 说出来，而不是 500
        return f"invalid: {exc}"


async def raw_request(request: Request) -> JSONResponse:
    return await plan_b.handle(request, IngestBody, get_status_driver, INGEST_BACKUP_PATH,
                               drain_seconds_left, _extraction_started, _extraction_finished)


async def archive_probe(request: Request) -> JSONResponse:
    """Watchdog reads one private row without returning any identity or content."""
    if plan_b.MODE == "off":
        return plan_b.error("inactive", 409)
    try:
        docs = await plan_b.trusted(get_status_driver(), "kg-hub", INGEST_BACKUP_PATH, probe=True)
        if not docs:
            return plan_b.error("no_canonical_canary", 503)
    except Exception:
        return plan_b.error("probe_failed", 503)
    return JSONResponse({"status": "ok"})


async def health(request: Request) -> JSONResponse:
    left = drain_seconds_left()
    # envelope_repairs:模型结构化输出的外壳被就地修正过多少次(按形态)。
    # 放在 /health 而不是 /api/queue_stats,因为后者要全表扫 IngestedKey,而这个数
    # 是进程内计数器、取它零成本;refinery 每轮抄一份进 status.json。
    # **必须对外可见**:那两条修正规则会连带把「模型真的少答了」也放过去,看不见
    # 次数的话,它就是一个静默修补(本项目反复消灭的东西)。只有计数,没有内容。
    return JSONResponse({"status": "ok", "service": "kg_hub_server",
                         # 当前 /api/ingest 抽取方式（graphiti | single_pass），切换后发布方据此确认生效。
                         "plan_b": plan_b.MODE,
                         "background_frozen": plan_b.frozen(),
                         "raw_sync": os.environ.get("KG_HUB_RAW_SYNC") == "1" and plan_b.MODE == "active",
                         "ingest_mode": INGEST_MODE,
                         # 本进程算向量用的模型（utils/embedding_profile）；换模型发布后据此确认生效。
                         # 与图里向量来源不一致的进程起不来（build_graphiti 里拦），所以这里不再查图。
                         "embed_model": _embed_model_name(),
                         "active_extractions": active_extractions(),
                         # 发布方要能看出「计数不降是因为还有人在写」还是「真的在排空」。
                         "draining": left > 0,
                         "drain_seconds_left": int(left),
                         "drain_refused": drain_refused(),
                         "envelope_repairs": envelope_repairs_total(),
                         # 合批答案不合格、退回逐条付费请求的次数(按阶段)。
                         "batch_fallbacks": batch_fallbacks_total(),
                         "offscript_responses": offscript_total()})


async def model_readiness(request: Request) -> JSONResponse:
    """Authenticated, no-charge availability probe for refinery recovery."""
    import httpx
    from utils.refinery_recovery import GATEWAY_READINESS_TIMEOUT
    try:
        async with httpx.AsyncClient(timeout=GATEWAY_READINESS_TIMEOUT, follow_redirects=False) as client:
            response = await client.get(f"{gateway_base_url()}/health/ready")
            ready = response.status_code == 200 and response.json().get("status") == "ok"
    except Exception:  # no upstream content or credentials in the response
        ready = False
    return JSONResponse({"status": "ok" if ready else "unavailable"},
                        status_code=200 if ready else 503)


async def drain(request: Request) -> JSONResponse:
    """POST /api/drain {"seconds": N} —— 进入排空态，拒收新的写入。

    走 Bearer 中间件鉴权（除 /health 外全局生效），所以不用再自己判一遍。
    `seconds<=0` 立即解除；上限由 utils.ingest_budget 兜住，到期自动解除。
    """
    try:
        body = await request.json()
    except Exception:            # noqa: BLE001 —— 空 body 视为按上限排空
        body = {}
    try:
        seconds = float(body.get("seconds", 0))
    except (TypeError, ValueError):
        return JSONResponse({"status": "error", "code": "bad_seconds"},
                            status_code=400)
    left = set_drain(seconds)
    logger.info("[drain] %s，剩余 %.0fs", "进入排空态" if left > 0 else "解除排空态", left)
    return JSONResponse({"status": "ok", "draining": left > 0,
                         "drain_seconds_left": int(left),
                         "drain_refused": drain_refused()})


def bounded_search_episode_uuids(candidate: dict, limit: int = 8) -> list[str]:
    """Expose only validated, bounded story-boundary identifiers from search internals."""
    values: set[str] = set()
    for raw in candidate.get("_eps_live") or []:
        try:
            values.add(str(uuidlib.UUID(str(raw))))
        except (ValueError, AttributeError, TypeError):
            continue
    return sorted(values)[:max(0, min(int(limit), 8))]


def quality_summary_payload(metrics: dict, generated_at: str, cache_age_seconds: int) -> dict:
    """Return the bounded, read-only quality contract consumed by operator UIs."""
    return {
        "status": "ok",
        "mode": "read_only",
        "generated_at": generated_at,
        "cache_age_seconds": max(0, int(cache_age_seconds)),
        "cache_ttl_seconds": QUALITY_SUMMARY_TTL_SECONDS,
        "metrics": metrics,
        "interpretation": {
            "injected_ever_rate_pct": "只表示曾进入 canonical_context，不等同于完整使用率。",
            "dup_clusters_approx": "按项目和标题的近重复代理指标，只用于趋势观察。",
            "ops_noise": "运维自指内容的数量与占比，优先通过入口过滤和显式归档治理。",
        },
    }


async def quality_summary(request: Request) -> JSONResponse:
    """GET /api/quality-summary — cached graph hygiene metrics, never writes graph data."""
    del request
    now = time.monotonic()
    cached_at = float(_quality_summary_cache.get("monotonic_at") or 0)
    cached_metrics = _quality_summary_cache.get("metrics")
    if isinstance(cached_metrics, dict) and now - cached_at < QUALITY_SUMMARY_TTL_SECONDS:
        return JSONResponse(
            quality_summary_payload(
                cached_metrics,
                str(_quality_summary_cache.get("generated_at") or ""),
                int(now - cached_at),
            )
        )

    async with _quality_summary_lock:
        now = time.monotonic()
        cached_at = float(_quality_summary_cache.get("monotonic_at") or 0)
        cached_metrics = _quality_summary_cache.get("metrics")
        if isinstance(cached_metrics, dict) and now - cached_at < QUALITY_SUMMARY_TTL_SECONDS:
            return JSONResponse(
                quality_summary_payload(
                    cached_metrics,
                    str(_quality_summary_cache.get("generated_at") or ""),
                    int(now - cached_at),
                )
            )
        try:
            from tools.health_check import collect as collect_health_metrics

            metrics = await collect_health_metrics()
        except Exception as exc:  # noqa: BLE001 - status endpoint must not hide a failed audit
            logger.exception("[quality-summary] collection failed")
            return JSONResponse(
                {
                    "status": "error",
                    "mode": "read_only",
                    "message": f"quality summary unavailable: {type(exc).__name__}",
                },
                status_code=503,
            )
        generated_at = datetime.now(tz=timezone.utc).isoformat()
        _quality_summary_cache.update(
            {
                "monotonic_at": now,
                "generated_at": generated_at,
                "metrics": metrics,
            }
        )
        return JSONResponse(quality_summary_payload(metrics, generated_at, 0))


def _backup_episode(body: "IngestBody", ref_time: datetime,
                    request_id: str | None = None) -> None:
    """Append the raw episode to KG_HUB_INGEST_BACKUP_PATH (jsonl) before extraction.

    A server that has acknowledged a recoverable task must retain its input.
    The caller writes this before claiming the task, so backup failures leave
    the task eligible for a later submission without starting model work.
    """
    if not INGEST_BACKUP_PATH:
        return
    try:
        snapshot = (body.model_dump(mode="json") if hasattr(body, "model_dump") else {
            field: getattr(body, field, None) for field in (
                "name", "episode_body", "source_description", "reference_time",
                "source_obs_id", "sync", "provenance", "origin_device",
                "origin_tool", "origin_project", "kind", "durability",
                "model_usage_scenario",
            )
        })
        rec = {
            "schema_version": 2,
            "ts": datetime.now(tz=timezone.utc).isoformat(),
            "request_id": request_id,
            "source_description": body.source_description,
            "source_obs_id": body.source_obs_id,
            "name": body.name,
            "reference_time": ref_time.isoformat(),
            "episode_body": body.episode_body,
            # Preserve every accepted business field for a future exact
            # continuation. Historical records without this snapshot must be
            # treated as unrecoverable rather than reconstructed from guesses.
            "input_snapshot": snapshot,
        }
        p = Path(INGEST_BACKUP_PATH)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        logger.exception("[ingest:backup] refusing task without durable input")
        raise


def _load_original_ingest_snapshot(source_description: str, source_obs_id: str,
                                   request_id: str) -> dict:
    """Load only the exact request that created this IngestedKey claim."""
    if not INGEST_BACKUP_PATH or not request_id:
        raise RuntimeError("original ingest snapshot identity unavailable")
    found = []
    with Path(INGEST_BACKUP_PATH).open("r", encoding="utf-8") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except (TypeError, ValueError):
                continue
            if (record.get("request_id") == request_id
                    and record.get("source_description") == source_description
                    and record.get("source_obs_id") == source_obs_id):
                found.append(record)
    if len(found) != 1:
        raise RuntimeError("original ingest snapshot missing or ambiguous")
    snapshot = found[0].get("input_snapshot")
    if not isinstance(snapshot, dict) or found[0].get("schema_version") != 2:
        raise RuntimeError("original ingest snapshot predates exact replay metadata")
    for field in ("name", "episode_body", "source_description", "source_obs_id"):
        if snapshot.get(field) != found[0].get(field):
            raise RuntimeError("original ingest snapshot identity drift")
    if snapshot.get("source_description") != source_description:
        raise RuntimeError("original ingest source description changed")
    if snapshot.get("source_obs_id") != source_obs_id:
        raise RuntimeError("original ingest source observation id changed")
    return snapshot


# Writer-lock contention handling (see 2026-06-13 incident): instead of dropping
# an ingest to 'error' the first time it can't grab the writer.lock, retry with
# linear backoff. Concurrent batch ingests then serialize cleanly behind whichever
# writer currently holds the lock, instead of all timing out and silently erroring.
# 这三个数同时决定了**等待方**（refinery 的轮询、发布脚本的排空）该等多久，
# 所以它们和派生公式一起住在 utils/ingest_budget.py —— 三处从同一个源取
# （2026-09-20：此前三处各写一个数，600/300 都短于真实上限 2355s，详见该文件）。
INGEST_LOCK_TIMEOUT_SEC = ingest_budget.INGEST_LOCK_TIMEOUT_SEC
INGEST_LOCK_RETRIES = ingest_budget.INGEST_LOCK_RETRIES
INGEST_LOCK_BACKOFF_SEC = ingest_budget.INGEST_LOCK_BACKOFF_SEC
# Phase B' 长文档预拆开关(REFINERY-DESIGN §3')。默认关,灰度经 compose env 打开。
PREDIGEST_ENABLED = os.environ.get("KG_HUB_PREDIGEST", "0").lower() in ("1", "true", "yes")
# 网关路径入图后的硬约束归一（默认开；KG_HUB_POST_NORMALIZE=0 关）。来源标记用路由标签而不是真实模型名：
# kg-hub 不知道网关后面是谁，标签由部署方按路由表填（如 gateway:qianfan/deepseek-v4-flash-0731）。
POST_NORMALIZE_ENABLED = os.environ.get("KG_HUB_POST_NORMALIZE", "1").lower() in ("1", "true", "yes")


def _load_custom_extraction_instructions() -> str:
    """config/gateway_extraction_instructions.md 的全文；KG_HUB_CUSTOM_EXTRACTION=0 关闭。
    让网关后面的任何模型在抽取时就看到 schema 纪律，而不是只靠入图后归一兜底。"""
    if os.environ.get("KG_HUB_CUSTOM_EXTRACTION", "1").lower() not in ("1", "true", "yes"):
        return ""
    path = Path(__file__).resolve().parent / "config" / "gateway_extraction_instructions.md"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text if len(text) <= 6000 else text[:6000]


CUSTOM_EXTRACTION_INSTRUCTIONS = _load_custom_extraction_instructions()
GATEWAY_MODEL_LABEL = os.environ.get("KG_HUB_GATEWAY_MODEL_LABEL", "gateway:kg_hub.entity_extract").strip()
# /api/ingest 的抽取方式（docs/GATEWAY-EXTRACTION-OPTIMIZATION.md §6）：
#   graphiti     —— graphiti 0.29 add_episode 多阶段抽取（默认，线上现状，随时可切回）
#   single_pass  —— utils/single_pass_extract：agent 提示词一次调用出实体+关系，走 extracted_ingest 落图
# 非法值在这里就报错起不来，而不是静默回到某一种。切换只改这一个环境变量并重启服务端。
INGEST_MODE = ingest_mode_from_env()
# 单次模式下提示词与版本号在启动时读一次（文件缺失要在启动时暴露，不能等到第一条观测）。
SINGLE_PASS_PROMPT = load_single_pass_prompt() if INGEST_MODE == INGEST_MODE_SINGLE_PASS else None


async def _bare_episode_node(graphiti, body: IngestBody, ref_time: datetime,
                             kind: str | None = None, prov: str | None = None,
                             predigested: bool = False) -> str:
    """仅存 Episodic 节点,**不走 graphiti 抽取**(不产 fact/实体)。
    正文进 fulltext 索引 → episode_search 全文可搜(中文洞察承重路径)。
    用于:catalog 类文档、预拆后的父文档(fact 由子 observation 供给)。"""
    from utils.ingest_workflow import current_workflow
    workflow = current_workflow()
    u = (workflow["plan"].get("parent_uuid") if workflow else None) or str(uuidlib.uuid4())
    now = datetime.now(tz=timezone.utc).isoformat()
    # entity_edges: [] 不可省——bare 节点带 source='text'+valid_at 会进 graphiti
    # retrieve_episodes 的"最近10条"抽取上下文,缺该字段 EpisodicNode 校验直接抛
    # ValidationError,毒化**所有后续** add_episode(2026-07-28 审查 F1,venv 实测)。
    cy = ("CREATE (e:Episodic {uuid: $u, name: $n, content: $c, "
          "source_description: $sd, source: 'text', group_id: $g, "
          "created_at: $now, valid_at: $vt, entity_edges: []")
    if kind:
        cy += ", kind: $k, kind_confidence: 1.0"
    if prov:
        cy += ", provenance: $prov"
        if prov.startswith("external"):
            cy += ", verified: false"
    if predigested:
        cy += ", predigested: true"
    cy += "})"
    if workflow and workflow["plan"].get("parent_uuid"):
        cy = cy.replace("CREATE (e:Episodic {",
                        "MERGE (e:Episodic {uuid: $u}) ON CREATE SET e += {", 1)[:-1]
    await graphiti.driver.execute_query(
        cy, u=u, n=body.name, c=body.episode_body, sd=body.source_description,
        g=GROUP_ID, now=now, vt=ref_time.isoformat(), k=kind, prov=prov)
    return u


_parallel_ingest_slots = asyncio.Semaphore(max(1, min(8, int(
    os.environ.get("KG_HUB_PARALLEL_TASKS", "4")))))


def _parallel_ingest_enabled():
    from utils.ingest_workflow import current_workflow
    return (os.environ.get("KG_HUB_PARALLEL_EXTRACTION", "0") == "1"
            and current_workflow() is not None)


@asynccontextmanager
async def _ingest_execution_lock(*, owner, timeout_seconds):
    if _parallel_ingest_enabled():
        # The stage adapter validates its durable read footprint and takes the
        # shared writer lock only for commit. Legacy continuations lock there.
        async with _parallel_ingest_slots:
            yield
    else:
        async with async_writer_lock(owner=owner, timeout_seconds=timeout_seconds):
            yield


async def _locked_add_episode(graphiti, name: str, episode_body: str,
                              sd: str, ref_time: datetime,
                              attempt_epoch: str | None = None,
                              usage_scenario: str | None = None,
                              task_sd: str | None = None,
                              task_sid: str | None = None):
    """单条 episode 的 加锁→抽取,锁竞争重试策略与整篇路径一致。耗尽则 raise。"""
    attempt = 0
    while True:
        try:
            async with _ingest_execution_lock(
                owner=f"api_ingest_predigest({name})",
                timeout_seconds=INGEST_LOCK_TIMEOUT_SEC,
            ):
                operation_id = stable_operation_id(name, sd, episode_body, attempt_epoch)
                with model_usage_scenario(usage_scenario):
                    with model_operation("ingest.predigest-child", operation_id):
                        return await _optional_checkpointed_add_episode(
                            graphiti, name, episode_body, sd, ref_time, operation_id,
                            task_sd or sd, task_sid or name)
        except WriterLockBusy:
            attempt += 1
            if attempt > INGEST_LOCK_RETRIES:
                raise
            await asyncio.sleep(INGEST_LOCK_BACKOFF_SEC * attempt)


async def _optional_checkpointed_add_episode(graphiti, name: str,
                                             episode_body: str, sd: str,
                                             ref_time: datetime, operation_id: str,
                                             task_sd: str, task_sid: str):
    """Use pinned Graphiti context only when explicitly enabled after canary."""
    kwargs = dict(name=name, episode_body=episode_body, source=EpisodeType.text,
                  source_description=sd, reference_time=ref_time, group_id=GROUP_ID,
                  entity_types=ENTITY_TYPES, edge_types=EDGE_TYPES,
                  edge_type_map=EDGE_TYPE_MAP)
    if CUSTOM_EXTRACTION_INSTRUCTIONS:
        # graphiti 0.29 把它注入节点与边两个抽取提示词（docs/GATEWAY-EXTRACTION-OPTIMIZATION.md 建议 6）。
        # 它参与 stage checkpoint 的 digest，所以改指令文件会让在途任务的断点失效、从头重抽——按设计。
        kwargs["custom_extraction_instructions"] = CUSTOM_EXTRACTION_INSTRUCTIONS
    from utils.ingest_workflow import current_workflow
    workflow = current_workflow()
    if workflow is not None:
        from utils.graphiti_stage_adapter import add_episode_with_stage_checkpoint
        from graphiti_core.search.search_utils import RELEVANT_SCHEMA_LIMIT
        if workflow["plan"]["route"] == "episode":
            await asyncio.to_thread(
                workflow["store"].save_or_load,
                task_sd, task_sid, workflow["operation"], workflow["digest"],
                "episode_operation", {"operation_id": operation_id})
        return await add_episode_with_stage_checkpoint(
            graphiti, store=workflow["store"], task_sd=task_sd, task_sid=task_sid,
            operation_id=operation_id, relevant_schema_limit=RELEVANT_SCHEMA_LIMIT,
            parallel=_parallel_ingest_enabled(), **kwargs)
    if os.environ.get("KG_HUB_GRAPHITI_CONTEXT_CHECKPOINT") != "1":
        return await graphiti.add_episode(**kwargs)
    journal = journal_from_backup_env()
    if journal is None:
        raise RuntimeError("Graphiti checkpoint requires a durable model journal")
    from graphiti_core.search.search_utils import RELEVANT_SCHEMA_LIMIT
    return await add_episode_with_context_checkpoint(
        graphiti, journal, task_sd=task_sd, task_sid=task_sid,
        operation_id=operation_id, relevant_schema_limit=RELEVANT_SCHEMA_LIMIT,
        **kwargs)


async def _predigest_extract(graphiti, body: IngestBody, ref_time: datetime,
                             route: str, started: datetime,
                             attempt_epoch: str | None = None) -> bool:
    """Phase B' 预拆路径(REFINERY-DESIGN §3')。返回 True=已完整处理(含状态回写);
    返回 False=调用方落回整篇路径(**任何失败都不丢数据**)。

    catalog → 仅存节点(kind=registry,不抽取,全文可搜)。
    split   → LLM 拆原子 observation(锁外,慢操作不占写锁)→ 父文档仅存节点 +
              子 observation 逐条进 graphiti(好 fact 从这来,粒度对齐 claude-mem)。"""
    sd, sid = body.source_description, body.source_obs_id
    prov = body.provenance or classify_provenance(body.episode_body)
    if route == "catalog":
        try:
            u = await _bare_episode_node(graphiti, body, ref_time,
                                         kind="registry", prov=prov)
        except Exception:  # noqa: BLE001 — 节点没建成,回退整篇是干净的
            logger.exception("[ingest:catalog_failed] name=%s → 回退整篇", body.name)
            return False
        # 节点已建成后**绝不 return False**(回退会双写);状态回写失败单独兜底。
        try:
            await update_ingested_key_status(graphiti, sd, sid, "ok",
                                             episode_uuid=u, nodes=1, edges=0)
        except Exception:  # noqa: BLE001
            logger.exception("[ingest:catalog_status_failed] name=%s(节点已建,键留pending由清理器接管)", body.name)
        logger.info("[ingest:catalog] name=%s → 仅存不抽取(kind=registry)", body.name)
        return True

    # Reuse the original split plan; one human command resumes that task.
    from utils.ingest_workflow import current_workflow, split_observations
    from model_gateway_client import (
        model_stage, collect_model_steps)
    workflow = current_workflow()
    try:
        obs_list = split_observations()
        if obs_list is None:
            prompt = PREDIGEST_PROMPT.format(max_obs=MAX_OBS, body=body.episode_body[:16000])
            with model_stage("predigest_split"), collect_model_steps() as used_steps:
                raw = await _llm_complete(prompt, max_tokens=3200)
            obs_list = parse_observations(raw)
            if obs_list:
                obs_list = split_observations(obs_list, step_ids=used_steps)
    except NeedsReconciliation as exc:
        await update_ingested_key_status(
            graphiti, sd, sid, "needs_reconciliation",
            error_kind="model_outcome_unknown", error_message=str(exc))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.exception("[ingest:predigest_llm_failed] name=%s", body.name)
        # Nothing is written to the graph before the split, so a refusal that
        # says nothing about this observation is an ordinary retryable error.
        from utils.task_execution import REFUSED_BEFORE_RESULT
        refused = classify_extract_error(exc) in REFUSED_BEFORE_RESULT
        await update_ingested_key_status(
            graphiti, sd, sid, "error" if refused else "needs_reconciliation",
            error_kind=(classify_extract_error(exc) if refused
                        else "predigest_model_failed"),
            error_message=str(exc))
        return True
    if not obs_list:
        await update_ingested_key_status(
            graphiti, sd, sid, "needs_reconciliation",
            error_kind="predigest_empty", error_message="No usable split result")
        return True

    # The split model call has completed. Persist the next stage before any
    # graph write so a process crash cannot make the parent an invisible orphan.
    await graphiti.driver.execute_query(
        "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
        "SET k.stage = 'predigest_parent_started', k.updated_at = $now",
        sd=sd, sid=sid, now=datetime.now(tz=timezone.utc).isoformat())
    try:
        parent_uuid = await _bare_episode_node(graphiti, body, ref_time,
                                               prov=prov, predigested=True)
    except Exception:  # noqa: BLE001
        logger.exception("[ingest:predigest_parent_failed] name=%s → 回退整篇", body.name)
        return False
    try:
        await _tag_schema_fields(graphiti, parent_uuid, body)
    except Exception:  # noqa: BLE001
        logger.exception("[ingest:schema_tag_failed] uuid=%s (non-fatal)", parent_uuid)

    total_nodes, total_edges, ok_children = 1, 0, 0
    failed_children: list[str] = []
    for i, obs in enumerate(obs_list, 1):
        child_name = f"{body.name}--obs-{i:02d}"
        try:
            # 幂等:重放(stuck 清理后重推)时按名跳过已入图的子片段,防重复
            drows, _, _ = await graphiti.driver.execute_query(
                "MATCH (e:Episodic {name: $n}) RETURN count(e) AS c", n=child_name)
            if not workflow and drows and int(drows[0].get("c") or 0):
                ok_children += 1
                logger.info("[ingest:predigest_child_dup] %s 已在图,跳过", child_name)
                continue
        except Exception:  # noqa: BLE001 — 查重失败不阻塞,最坏重复一条
            pass
        try:
            await graphiti.driver.execute_query(
                "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
                "SET k.stage = 'predigest_child_started', k.active_child = $child, "
                "    k.updated_at = $now",
                sd=sd, sid=sid, child=child_name,
                now=datetime.now(tz=timezone.utc).isoformat())
            result = await _locked_add_episode(
                graphiti, child_name, obs_to_episode_body(obs, body.name),
                f"{sd} · predigest type={obs['type']}", ref_time, attempt_epoch,
                usage_scenario=body.model_usage_scenario, task_sd=sd, task_sid=sid)
        except Exception:  # noqa: BLE001
            logger.exception("[ingest:predigest_child_failed] %s (等待人工核对)", child_name)
            failed_children.append(child_name)
            break
        ok_children += 1
        # 键保活:预拆串行跑 N 个片段可超 30min stuck 阈值,刷 created_at 防清理器
        # 在半路删键(删了→轮询方 not_found→重推→双份)。
        try:
            await graphiti.driver.execute_query(
                "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
                "SET k.created_at = $now",
                sd=sd, sid=sid, now=datetime.now(tz=timezone.utc).isoformat())
        except Exception:  # noqa: BLE001
            pass
        total_nodes += len(result.nodes)
        total_edges += len(result.edges)
        try:
            cu = str(result.episode.uuid)  # type: ignore[attr-defined]
            cy = ("MATCH (e:Episodic {uuid: $u}) SET e.derived_from = $p, "
                  "e.predigest = true, e.provenance = $prov")
            if prov.startswith("external"):
                cy += ", e.verified = coalesce(e.verified, false)"
            await graphiti.driver.execute_query(cy, u=cu, p=body.name, prov=prov)
        except Exception:  # noqa: BLE001
            logger.exception("[ingest:predigest_child_tag_failed] %s (non-fatal)", child_name)

    # 父节点+子片段已写入,此后**绝不 return False / 绝不外抛**(do_extract 的
    # never-raise 契约;抛出→键卡pending→清理器删键→重推双份。2026-07-28 审查 F2)。
    try:
        complete = not failed_children and ok_children == len(obs_list)
        await update_ingested_key_status(
            graphiti, sd, sid, "ok" if complete else "needs_reconciliation",
            episode_uuid=parent_uuid, nodes=total_nodes, edges=total_edges,
            error_kind=None if complete else "predigest_incomplete",
            error_message=None if complete else (
                f"predigest children {ok_children}/{len(obs_list)}; "
                f"failed: {', '.join(failed_children)}"
            ),
        )
        # 降级可观测:子片段成功率写上键,精炼层看板/排障可见(审查 F5)
        await graphiti.driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
                "SET k.predigest_children = $pc, k.failed_children = $failed",
            sd=sd, sid=sid, pc=f"{ok_children}/{len(obs_list)}",
            failed=failed_children)
    except Exception:  # noqa: BLE001
        logger.exception("[ingest:predigest_status_failed] name=%s(内容已入图,键留pending)", body.name)
    elapsed = (datetime.now(tz=timezone.utc) - started).total_seconds()
    logger.info("[ingest:predigest_done] name=%s children=%d/%d elapsed=%.1fs "
                "nodes=%d edges=%d%s",
                body.name, ok_children, len(obs_list), elapsed, total_nodes, total_edges,
                "" if not failed_children else " ⚠ 子片段未全部完成,需人工核实")
    return True


def _record_ingest_timing(started: datetime, lock_acquired: datetime | None,
                          extract_finished: datetime | None, outcome: str) -> None:
    now = datetime.now(tz=timezone.utc)
    try:
        ingest_timing.record(
            waited_s=((lock_acquired or now) - started).total_seconds(),
            extract_s=(((extract_finished or now) - lock_acquired).total_seconds()
                       if lock_acquired is not None else None),
            outcome=outcome, parallel=_parallel_ingest_enabled())
    except Exception:  # noqa: BLE001 — 计时只供看板，绝不影响抽取结果
        pass


async def _post_ingest_tags(graphiti, body: IngestBody, episode_uuid: str | None) -> None:
    """抽取写图之后的两道打标，graphiti 与 single_pass 两种模式共用；每道失败都不阻塞入图。"""
    # openclaw 知识胶囊:进图即打 provenance(直推链路的 NAS 侧自动打标,
    # 取代原 Mac 侧 tools/tag_provenance 的每轮补标)。覆写优先,失败不阻塞。
    if body.name.startswith("openclaw-capsule-") and episode_uuid:
        try:
            prov = body.provenance or classify_provenance(body.episode_body)
            cy = "MATCH (e:Episodic {uuid: $u}) SET e.provenance = $p"
            if prov.startswith("external"):
                cy += ", e.verified = coalesce(e.verified, false)"
            await graphiti.driver.execute_query(cy, u=episode_uuid, p=prov)
        except Exception:
            logger.exception("[ingest:provenance_tag_failed] uuid=%s (non-fatal)", episode_uuid)
    # 一等来源/内容元数据(北极星 §9):覆写优先,否则确定性派生;
    # kind 派生不出(unclassified/低置信)且是胶囊时,走 LLM 分类器 pass。失败不阻塞。
    if episode_uuid:
        try:
            await _tag_schema_fields(graphiti, episode_uuid, body)
        except Exception:
            logger.exception("[ingest:schema_tag_failed] uuid=%s (non-fatal)", episode_uuid)


def _use_single_pass(body: IngestBody) -> bool:
    """这条观测是否走单次抽取。开关为 single_pass 且不属于 predigest 分流（catalog 仅存 /
    长文预拆）的整篇观测才走；预拆与 catalog 路由处理的是胶囊和长文档，与 refinery 的
    claude-mem 观测不是一回事，保持原逻辑。"""
    if INGEST_MODE != INGEST_MODE_SINGLE_PASS:
        return False
    return not (PREDIGEST_ENABLED and predigest_route(body.name, body.episode_body))


async def _single_pass_extract_inner(
    graphiti,
    body: IngestBody,
    ref_time: datetime,
    attempt_epoch: str | None = None,
) -> None:
    """KG_HUB_INGEST_MODE=single_pass 时的抽取主体，契约与 _do_extract_inner 一致（never raise，
    终态落在 IngestedKey）。差别只在中间那一段：

    - 模型只调一次（utils/single_pass_extract，stage=single_pass，同一业务键与幂等账本），
      而且在**拿写锁之前**调——它不读图，没必要让别的写入方等一次 30 s 的模型调用；
    - 结果经 normalize_extraction 归一后由 write_extraction 落图（与 /api/ingest_extracted 同一段
      消解/写图逻辑），episode 带 extraction_mode='gateway_single'、extractor_model=GATEWAY_MODEL_LABEL、
      prompt_version=提示词文件版本号；
    - 不走 predigest 与 stage checkpoint：一次调用没有可断点续跑的中间态，重试靠账本按幂等钥匙重放。
    断路器（网关出口 assert_closed）、needs_reconciliation + held 守卫、error_kind 分类、
    nodes/edges 计数与状态写法都与 graphiti 模式同一套。
    """
    sd = body.source_description
    sid = body.source_obs_id
    started = datetime.now(tz=timezone.utc)
    epoch = attempt_epoch or started.isoformat()
    logger.info("[ingest:start] mode=single_pass source=%s sobsid=%s body_len=%d",
                sd, sid, len(body.episode_body))
    model_tally: dict[str, int] = {}
    lock_acquired: datetime | None = None
    try:
        operation_id = stable_operation_id(sd, sid, body.name, body.episode_body, epoch)
        with model_usage_scenario(body.model_usage_scenario):
            with model_operation("ingest.episode", operation_id) as op_tally:
                model_tally = op_tally
                extracted = await extract_single_pass(
                    graphiti.llm_client, name=body.name, episode_body=body.episode_body,
                    source_description=sd, reference_time=ref_time,
                    prompt=SINGLE_PASS_PROMPT or load_single_pass_prompt())
        extraction = normalize_extraction(extracted.entities, extracted.edges,
                                          set(ENTITY_TYPES), set(EDGE_TYPES))
        attempt = 0
        while True:
            try:
                async with _ingest_execution_lock(
                    owner=f"api_ingest({sd})", timeout_seconds=INGEST_LOCK_TIMEOUT_SEC
                ):
                    lock_acquired = datetime.now(tz=timezone.utc)
                    result = await write_extraction(
                        graphiti.driver, graphiti.embedder, extraction,
                        name=body.name, episode_body=body.episode_body, source_description=sd,
                        reference_time=ref_time, extractor_model=GATEWAY_MODEL_LABEL,
                        group_id=GROUP_ID, prompt_version=extracted.prompt_version,
                        extraction_mode=SINGLE_PASS_EXTRACTION_MODE)
                break
            except WriterLockBusy:
                attempt += 1
                if attempt > INGEST_LOCK_RETRIES:
                    await update_ingested_key_status(
                        graphiti, sd, sid, "error",
                        error_message=(
                            f"writer.lock busy after {INGEST_LOCK_RETRIES} retries "
                            f"(~{int(ingest_budget.lock_wait_ceiling_sec())}s) — "
                            "contention too high"))
                    logger.error("[ingest:error] mode=single_pass sd=%s sid=%s "
                                 "reason=lock_timeout_exhausted attempts=%d", sd, sid, attempt)
                    _record_ingest_timing(started, None, None, "lock_timeout")
                    return
                backoff = INGEST_LOCK_BACKOFF_SEC * attempt
                logger.warning("[ingest:lock_retry] mode=single_pass sd=%s sid=%s attempt=%d/%d backoff=%.1fs",
                               sd, sid, attempt, INGEST_LOCK_RETRIES, backoff)
                await asyncio.sleep(backoff)
        finished = datetime.now(tz=timezone.utc)
        episode_uuid = result.episode_uuid
        nodes = result.nodes_new + result.nodes_reused
        edges = result.edges_new + result.edges_reused
        await _post_ingest_tags(graphiti, body, episode_uuid)
        await update_ingested_key_status(
            graphiti, sd, sid, "ok", episode_uuid=episode_uuid, nodes=nodes, edges=edges)
        # 计时口径：模型调用在锁外，所以「抽取耗时」记整段（模型 + 消解 + 写图），等待记 0。
        _record_ingest_timing(started, started, finished, "ok")
        logger.info(
            "[ingest:done] mode=single_pass sd=%s sid=%s uuid=%s elapsed=%.1fs "
            "nodes=%d+%d edges=%d+%d stats=%s",
            sd, sid, episode_uuid, (finished - started).total_seconds(),
            result.nodes_new, result.nodes_reused, result.edges_new, result.edges_reused,
            extraction.stats)
    except Exception as exc:  # noqa: BLE001
        _record_ingest_timing(started, lock_acquired, None, "error")
        try:
            await update_ingested_key_status(
                graphiti, sd, sid,
                "needs_reconciliation" if isinstance(exc, NeedsReconciliation) else "error",
                error_message=f"{type(exc).__name__}: {exc}",
                error_kind=classify_extract_error(
                    exc, offscript=bool(model_tally.get("offscript"))),
            )
        except Exception:
            pass
        elapsed = (datetime.now(tz=timezone.utc) - started).total_seconds()
        logger.exception("[ingest:error] mode=single_pass sd=%s sid=%s elapsed=%.1fs", sd, sid, elapsed)


async def _do_extract_inner(
    graphiti,
    body: IngestBody,
    ref_time: datetime,
    attempt_epoch: str | None = None,
) -> None:
    """
    The actual heavy work: acquire writer.lock, call graphiti.add_episode,
    record final status (including graphiti-assigned episode_uuid) onto
    IngestedKey. Called either inline (sync path) or via asyncio.create_task
    (async path). Never raises — all errors are captured and written to
    IngestedKey.status='error' for caller polling.

    Tracking key is (source_description, source_obs_id); episode_uuid is
    populated post-extraction from graphiti's assigned UUID.

    attempt_epoch: the IngestedKey row's created_at for this claim. It scopes
    every paid model call's Idempotency-Key to *this* attempt (see below).
    """
    if _use_single_pass(body):
        await _single_pass_extract_inner(graphiti, body, ref_time, attempt_epoch)
        return
    sd = body.source_description
    sid = body.source_obs_id
    started = datetime.now(tz=timezone.utc)
    # 付费操作身份带上"本次尝试"的纪元。此前只由 (sd, sid, name, body) 决定 →
    # 跨天重试算出同一把幂等钥匙 → 网关回滚见证永不忘记 → 任何一次抽取中途失败过
    # 的观测,24h 后永久 425(2026-09-05 一夜 73 条;积压队头 8 条由此卡死三天)。
    # 同一次尝试内钥匙仍稳定(在飞合并/网关缓存重放不受影响);error 键清理后的
    # 下一次尝试是新操作、新钥匙、重新计费——上次那次的结果确实没有拿到。
    epoch = attempt_epoch or started.isoformat()
    # The request handler durably saved the input before claiming this task.
    logger.info(
        "[ingest:start] source=%s sobsid=%s body_len=%d",
        sd, sid, len(body.episode_body),
    )
    # —— Phase B' 分流(REFINERY-DESIGN §3',fact 层粒度治理):长文档预拆 /
    # catalog 仅存。预拆路径内部任何失败都返回 False 落回下方整篇路径,不丢数据;
    # 外层再兜一道 never-raise(与 do_extract 契约一致,审查 F2):意外异常时
    # 把键置 error(可重试),**不**落整篇路径——预拆可能已写入部分内容,回退会双写。
    if PREDIGEST_ENABLED:
        route = predigest_route(body.name, body.episode_body)
        if route:
            try:
                if await _predigest_extract(graphiti, body, ref_time, route, started, epoch):
                    return
            except Exception as exc:  # noqa: BLE001
                logger.exception("[ingest:predigest_unexpected] sd=%s sid=%s", sd, sid)
                try:
                    await update_ingested_key_status(
                        graphiti, sd, sid, "needs_reconciliation",
                        error_message=f"predigest: {type(exc).__name__}: {exc}",
                        error_kind=classify_extract_error(exc))
                except Exception:  # noqa: BLE001
                    pass
                return
    # 本次抽取的模型契约计数。`with model_operation(...) as t` 进块即绑定,所以哪怕
    # add_episode 抛出去了,外层 except 仍拿得到这一份(准则 23:分类信息要跟着数据
    # 走到做判断的那一侧)。
    model_tally: dict[str, int] = {}
    lock_acquired: datetime | None = None
    extract_finished: datetime | None = None
    try:
        result = None
        attempt = 0
        while True:
            try:
                async with _ingest_execution_lock(
                    owner=f"api_ingest({sd})", timeout_seconds=INGEST_LOCK_TIMEOUT_SEC
                ):
                    lock_acquired = datetime.now(tz=timezone.utc)
                    logger.info(
                        "[ingest:%s] sd=%s sid=%s waited=%.1fs attempt=%d",
                        "dispatch" if _parallel_ingest_enabled() else "lock_acquired", sd, sid, (lock_acquired - started).total_seconds(), attempt + 1,
                    )
                    operation_id = stable_operation_id(
                        sd, sid, body.name, body.episode_body, epoch
                    )
                    with model_usage_scenario(body.model_usage_scenario):
                        with model_operation("ingest.episode", operation_id) as op_tally:
                            model_tally = op_tally
                            result = await _optional_checkpointed_add_episode(
                                graphiti, body.name, body.episode_body, sd, ref_time,
                                operation_id, sd, sid)
                            extract_finished = datetime.now(tz=timezone.utc)
                break  # lock acquired + extraction completed
            except WriterLockBusy:
                attempt += 1
                if attempt > INGEST_LOCK_RETRIES:
                    await update_ingested_key_status(
                        graphiti, sd, sid, "error",
                        error_message=(
                            f"writer.lock busy after {INGEST_LOCK_RETRIES} retries "
                            # 原先这里自己算 RETRIES × TIMEOUT，少算了第一次尝试
                            # （attempt 从 0 起），把 1155s 报成 900s。数字也要从
                            # 唯一来源取，否则报错文案自己就是第四个不一致的数。
                            f"(~{int(ingest_budget.lock_wait_ceiling_sec())}s) — "
                            "contention too high"
                        ),
                    )
                    elapsed = (datetime.now(tz=timezone.utc) - started).total_seconds()
                    logger.error(
                        "[ingest:error] sd=%s sid=%s elapsed=%.1fs "
                        "reason=lock_timeout_exhausted attempts=%d",
                        sd, sid, elapsed, attempt,
                    )
                    _record_ingest_timing(started, None, None, "lock_timeout")
                    return
                backoff = INGEST_LOCK_BACKOFF_SEC * attempt  # linear backoff
                logger.warning(
                    "[ingest:lock_retry] sd=%s sid=%s attempt=%d/%d backoff=%.1fs "
                    "(another writer holds the lock; will retry, not dropping)",
                    sd, sid, attempt, INGEST_LOCK_RETRIES, backoff,
                )
                await asyncio.sleep(backoff)
        nodes = len(result.nodes)
        edges = len(result.edges)
        episode_uuid = None
        try:
            episode_uuid = str(result.episode.uuid)  # type: ignore[attr-defined]
        except Exception:
            pass
        # 网关路径的硬约束归一（docs/GATEWAY-EXTRACTION-OPTIMIZATION.md 第 1 节）：边名归 schema、
        # 无类型兜底、脏命名降级、来源标记。确定性、零模型调用、失败不影响入图。
        if POST_NORMALIZE_ENABLED and episode_uuid:
            try:
                norm = await post_ingest_normalize(
                    graphiti.driver, episode_uuid=episode_uuid,
                    edges=[{"uuid": e.uuid, "name": e.name} for e in result.edges],
                    nodes=[{"uuid": n.uuid, "name": n.name, "labels": list(n.labels or []),
                            "created_at": n.created_at} for n in result.nodes],
                    edge_types=set(EDGE_TYPES), entity_types=set(ENTITY_TYPES), since=started,
                    extractor_label=GATEWAY_MODEL_LABEL)
                nodes -= norm["dirty_removed"]
                edges -= norm["edges_unlinked"]
                logger.info("[ingest:normalize] sd=%s sid=%s %s", sd, sid, norm)
            except Exception:  # noqa: BLE001
                logger.exception("[ingest:normalize_failed] uuid=%s (non-fatal)", episode_uuid)
        await _post_ingest_tags(graphiti, body, episode_uuid)
        await update_ingested_key_status(
            graphiti, sd, sid, "ok",
            episode_uuid=episode_uuid, nodes=nodes, edges=edges,
        )
        _record_ingest_timing(started, lock_acquired, extract_finished, "ok")
        elapsed = (datetime.now(tz=timezone.utc) - started).total_seconds()
        logger.info(
            "[ingest:done] sd=%s sid=%s uuid=%s elapsed=%.1fs nodes=%d edges=%d",
            sd, sid, episode_uuid, elapsed, nodes, edges,
        )
    except Exception as exc:  # noqa: BLE001
        _record_ingest_timing(started, lock_acquired, extract_finished, "error")
        try:
            await update_ingested_key_status(
                graphiti, sd, sid,
                "needs_reconciliation" if isinstance(exc, NeedsReconciliation) else "error",
                error_message=f"{type(exc).__name__}: {exc}",
                error_kind=classify_extract_error(
                    exc, offscript=bool(model_tally.get("offscript"))),
            )
        except Exception:
            pass
        elapsed = (datetime.now(tz=timezone.utc) - started).total_seconds()
        logger.exception("[ingest:error] sd=%s sid=%s elapsed=%.1fs", sd, sid, elapsed)


async def do_extract(*args, **kwargs) -> None:
    """Keep deployment drain accounting around every original-worker exit."""
    _extraction_started()
    try:
        return await _run_recorded_extract(*args, **kwargs)
    finally:
        _extraction_finished()


async def _run_recorded_extract(*args, **kwargs):
    from utils.task_execution import run_task_execution

    manual_command_id = kwargs.pop("manual_command_id", None)
    body = args[1] if len(args) > 1 else kwargs["body"]
    graphiti = args[0] if args else kwargs["graphiti"]

    async def original_worker():
        from utils.ingest_workflow import bind_workflow, open_workflow
        ref_time = args[2] if len(args) > 2 else kwargs["ref_time"]
        epoch = args[3] if len(args) > 3 else kwargs.get("attempt_epoch")
        route = (predigest_route(body.name, body.episode_body)
                 if PREDIGEST_ENABLED else None) or "episode"
        with model_business_task(body.source_description, body.source_obs_id):
            if _use_single_pass(body):
                # 单次抽取没有 stage checkpoint，也就不登记 task_plan：业务结果校验
                # （_persisted_business_result）走「episode 按 uuid+name+sd 存在」那条老口径；
                # 同时 current_workflow() 为 None，写图阶段拿的是真正的 writer.lock 而不是并行槽位。
                with bind_workflow(None):
                    return await _do_extract_inner(*args, **kwargs)
            workflow = await asyncio.to_thread(
                open_workflow, body, ref_time, epoch, route, journal_from_backup_env)
            with bind_workflow(workflow):
                return await _do_extract_inner(*args, **kwargs)

    return await run_task_execution(
        driver=graphiti.driver, sd=body.source_description, sid=body.source_obs_id,
        worker=original_worker, journal_factory=journal_from_backup_env,
        business_result_persisted=_persisted_business_result,
        deadline_seconds=MIN_CLIENT_TIMEOUT_SEC, manual_command_id=manual_command_id)


async def ingest(request: Request) -> JSONResponse:
    """
    POST /api/ingest — accepts an episode for the central KG.

    Default behavior is ASYNC: returns 202 immediately with the pre-assigned
    episode_uuid; background task does graphiti extraction (~10-200s).

    For backwards compat, pass {"sync": true} in the body to block until
    extraction completes (returns 200 with nodes/edges count).

    Idempotency: (source_description, source_obs_id) is a unique key.
    Repeated calls with the same pair return the existing episode_uuid
    (with status='skipped' if already done, 'in_progress' if still extracting).

    See DESIGN decision 14 (schema) + decision 16 (write-path policy).
    """
    # 排空态只拦**新的写入**，而且只拦在这里：`/api/ingest/status` 必须照常可查，
    # 否则已经在飞的那些反倒问不到终态，调用方会以为自己超时了而重推 ——
    # 那正是 utils/ingest_budget 那份文档里记的「假 timeout 造出真 409」。
    left = drain_seconds_left()
    if left > 0:
        refused = note_drain_refusal()
        logger.info("[drain] 挡下第 %d 次写入，剩余 %.0fs", refused, left)
        return JSONResponse(
            {"status": "error", "code": "draining",
             "message": f"kg-hub 正在为发布排空，{int(left)}s 后恢复；请稍后重试",
             "retry_after_seconds": int(left) + 1},
            status_code=503,
            headers={"Retry-After": str(int(left) + 1)},
        )
    try:
        raw = await request.json()
    except Exception as exc:
        return JSONResponse(
            {"status": "error", "code": "bad_json", "message": str(exc)},
            status_code=400,
        )

    try:
        body = IngestBody.model_validate(raw)
    except ValidationError as exc:
        return JSONResponse(
            {"status": "error", "code": "bad_schema", "message": exc.errors()},
            status_code=400,
        )

    # This header affects telemetry only.  In particular, it does not alter the
    # durable model-operation namespace or idempotency key used for paid calls.
    requested_scenario = request.headers.get("x-kg-hub-refinery-scenario", "").strip()
    body.model_usage_scenario = (
        requested_scenario if requested_scenario in REFINERY_MODEL_SCENARIOS else None
    )

    # Validate reference_time eagerly
    try:
        ref_time = datetime.fromisoformat(body.reference_time.replace("Z", "+00:00"))
    except Exception:
        return JSONResponse(
            {"status": "error", "code": "bad_reference_time",
             "message": "reference_time must be ISO 8601 (e.g. '2026-05-18T12:34:56Z')"},
            status_code=400,
        )

    if body.provenance and body.provenance not in PROV_VALUES:
        return JSONResponse(
            {"status": "error", "code": "bad_provenance",
             "message": f"provenance must be one of {PROV_VALUES}"},
            status_code=400,
        )

    try:
        g = await get_graphiti()
    except Exception as exc:  # noqa: BLE001 — readiness must not become opaque 500
        # Graphiti construction also ensures FalkorDB indices/constraints.  Keep
        # that write-path readiness distinct from the liveness-only /health,
        # and expose only an exception class — never driver message/details.
        return JSONResponse(
            {"status": "error", "code": "graphiti_unavailable",
             "diagnostic": type(exc).__name__},
            status_code=503,
        )

    # 0. 格式门(仅 openclaw 知识胶囊):没有可识别的 **来源** 元数据 → 不入图,
    #    进隔离区,由「反馈待办」人工补标或丢弃。把 fail-open 变 fail-closed:
    #    kb-001 的 LLM 再怎么漂移格式,不合规内容进不了共享图。
    if (body.name.startswith("openclaw-capsule-") and not body.provenance
            and not has_recognizable_source(body.episode_body)):
        # 已入图/在抽取中的重放(state 丢失后的重推)不该再进隔离区——先查幂等键
        try:
            krows, _, _ = await g.driver.execute_query(
                "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
                "RETURN k.status AS status, k.episode_uuid AS u",
                sd=body.source_description, sid=body.source_obs_id)
            if krows:
                st = krows[0].get("status")
                if st == "ok":
                    return JSONResponse({"status": "skipped", "reason": "duplicate",
                                         "episode_uuid": krows[0].get("u"),
                                         "source_description": body.source_description,
                                         "source_obs_id": body.source_obs_id})
                if st == "pending":
                    return JSONResponse({"status": "in_progress",
                                         "source_description": body.source_description,
                                         "source_obs_id": body.source_obs_id}, status_code=202)
                # status=error → 落隔离区给人一个可操作的把手(requeue 会清错误键重试)
        except Exception:  # noqa: BLE001 — 预检失败就按未见处理,走隔离
            pass
        try:
            content = body.episode_body
            if len(content) > 20000:  # 防超大节点;真实胶囊 <6K,截断带标记不静默
                content = content[:20000] + f"\n\n[隔离区截断: 原文 {len(body.episode_body)} 字符,完整原文在 VPS notes/]"
            await g.driver.execute_query(
                "MERGE (q:QuarantinedCapsule {source_obs_id: $sid}) "
                "ON CREATE SET q.name = $name, q.content = $content, "
                "q.source_description = $sd, q.reason = $reason, q.created_at = $now",
                sid=body.source_obs_id, name=body.name,
                content=content, sd=body.source_description,
                reason="缺少可识别的 **来源** 元数据行/段",
                now=datetime.now(tz=timezone.utc).isoformat(),
            )
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                {"status": "error", "code": "quarantine_failed", "message": str(exc)},
                status_code=500,
            )
        return JSONResponse(
            {"status": "quarantined",
             "reason": "missing recognizable **来源** metadata; held for manual review",
             "review_url": "/dashboard/inbox",
             "source_description": body.source_description,
             "source_obs_id": body.source_obs_id})

    # Acknowledging a task without its original input would make manual recovery
    # impossible. Save it before creating the claim or starting model work.
    request_id = str(uuidlib.uuid4())
    try:
        await asyncio.to_thread(_backup_episode, body, ref_time, request_id)
    except Exception:
        return JSONResponse(
            {"status": "error", "code": "ingest_backup_unavailable"},
            status_code=503,
        )

    # 1. Piggyback cleanup of stuck-pending IngestedKey rows. Cheap when none stuck.
    try:
        await cleanup_stuck_jobs(g)
    except Exception:
        logger.exception("[ingest:cleanup_failed] continuing anyway")

    # 2. Atomic check-and-create IngestedKey (episode_uuid filled later by graphiti)
    try:
        merge_result = await merge_or_get_ingested_key(
            g, body.source_description, body.source_obs_id, request_id,
            body.name,
        )
    except Exception as exc:
        return JSONResponse(
            {"status": "error", "code": "ingest_failed",
             # 仅暴露异常类名供消费端状态归因；原始 message 可能含驱动/查询细节，
             # 不应进入 refinery 的持久化运行状态。
             "diagnostic": type(exc).__name__,
             "message": f"idempotency merge failed: {exc}"},
            status_code=500,
        )

    sd = body.source_description
    sid = body.source_obs_id
    # urlencode the query params for the poll_url; keep light by hand
    from urllib.parse import urlencode
    poll_url = f"/api/ingest/status?{urlencode({'source_description': sd, 'source_obs_id': sid})}"

    # 3. Route based on what MERGE returned
    if not merge_result["newly_created"]:
        existing_uuid = merge_result["episode_uuid"]
        existing_status = merge_result["status"]
        if existing_status == "ok":
            return JSONResponse(
                {"status": "skipped", "reason": "duplicate",
                 "episode_uuid": existing_uuid,
                 "source_description": sd, "source_obs_id": sid}
            )
        if existing_status == "pending":
            return JSONResponse(
                {"status": "in_progress",
                 "reason": "another request is currently extracting this episode",
                 "source_description": sd, "source_obs_id": sid,
                 "poll_url": poll_url},
                status_code=202,
            )
        if existing_status == "needs_reconciliation":
            return JSONResponse(
                {"status": "needs_reconciliation",
                 "code": "reconciliation_required",
                 "source_description": sd, "source_obs_id": sid,
                 "poll_url": poll_url},
                status_code=409,
            )
        # existing_status == 'error'
        return JSONResponse(
            {"status": "error", "code": "previous_attempt_failed",
             "message": merge_result.get("error_message")
                        or "previous attempt failed; delete the IngestedKey to retry",
             "source_description": sd, "source_obs_id": sid},
            status_code=409,
        )

    # 4. We own this row — do the extraction.
    if body.sync:
        # Old-callers path: block until done.
        await do_extract(g, body, ref_time, merge_result.get("execution_epoch") or merge_result.get("created_at"))
        rows, _, _ = await g.driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            "RETURN k.status AS status, k.episode_uuid AS episode_uuid, "
            "       k.nodes AS nodes, k.edges AS edges, "
            "       k.error_message AS error_message",
            sd=sd, sid=sid,
        )
        if not rows:
            return JSONResponse(
                {"status": "error", "code": "internal", "message": "IngestedKey vanished post-extract"},
                status_code=500,
            )
        r = rows[0]
        if r.get("status") == "ok":
            return JSONResponse(
                {"status": "ok", "episode_uuid": r.get("episode_uuid"),
                 "nodes": r.get("nodes"), "edges": r.get("edges"),
                 "source_description": sd, "source_obs_id": sid}
            )
        return JSONResponse(
            {"status": "error", "code": "ingest_failed",
             "message": r.get("error_message"),
             "source_description": sd, "source_obs_id": sid},
            status_code=500,
        )

    # Default async path: return 202 immediately, background does the work.
    asyncio.create_task(do_extract(g, body, ref_time, (merge_result.get("execution_epoch") or merge_result.get("created_at"))))
    return JSONResponse(
        {"status": "accepted",
         "source_description": sd, "source_obs_id": sid,
         "poll_url": poll_url,
         "hint": "extraction running in background; check status via poll_url or just kg_search later. episode_uuid populated when extraction completes."},
        status_code=202,
    )


class PendingEntity(BaseModel):
    name: str
    type: str


class ExtractedIngestBody(IngestBody):
    """预抽取入库的请求体：IngestBody 全部字段 + 调用方自带的实体/关系与来源标记。

    extractor_model 是来源标记（如 claude-fable-5-1 / claude-haiku-5-5），只用于落图分组对比，
    不是网关业务 key，也不会触发任何模型调用。
    """
    extractor_model: str
    extractor_session: str | None = None
    prompt_version: str | None = None
    # 2026-10-19 框架 §1：执行工具（claude-code / codex / qoder / script）与实验 run 是独立于模型的两个变量，
    # 都是可选来源标记；缺省 null，与已入图的旧 episode 一致（读侧 coalesce）。
    extractor_tool: str | None = None
    run_id: str | None = None
    entities: list[ExtractedEntity]
    edges: list[ExtractedEdge] = []
    # 只做消解不写图：返回每个实体会复用到哪个旧实体（第 2 轮复盘要求的写入前预览）
    dry_run: bool = False
    # 执行者读完判定「没有可抽取的知识」：entities / edges 必须为空，只记一条 status=empty 的 IngestedKey、不写图。
    # 否则这类观测在服务端没有任何记录，refinery 对账认不出、一直挂在「剩余」里，断路器恢复后还会被网关再抽一遍
    # （2026-10-24：codex 战役 300 条里 7 条空观测因此留在队列）。
    empty: bool = False
    quality_review: dict | None = None
    quality_context: dict | None = None
    # 仅 dry_run：同一批前面条目会新建的实体 [{name, type}]，由执行器按 dry-run 返回的 new_entities 累积。
    # 正式提交时它们已在图里、参与消解；不带上就看不见同批内的误并（2026-10-22 补交 b0024）。
    dry_run_pending: list[PendingEntity] = Field(default_factory=list, max_length=5000)


async def _run_recorded_extracted(graphiti, body: ExtractedIngestBody, extraction,
                                  ref_time: datetime) -> None:
    """预抽取写图，套用与 /api/ingest 相同的 task_executions 记账与排空计数。

    没有模型调用，所以没有 model_attempts 行；task_executions 仍记一行 succeeded，
    这样 tools/digest_retro 的「每 500 条复盘」门禁对这条路同样生效。
    """
    from utils.task_execution import run_task_execution

    sd, sid = body.source_description, body.source_obs_id

    async def worker():
        started = datetime.now(tz=timezone.utc)
        lock_acquired = None
        try:
            async with _ingest_execution_lock(owner=f"api_ingest_extracted({sd})",
                                              timeout_seconds=INGEST_LOCK_TIMEOUT_SEC):
                lock_acquired = datetime.now(tz=timezone.utc)
                result = await write_extraction(
                    graphiti.driver, graphiti.embedder, extraction,
                    name=body.name, episode_body=body.episode_body, source_description=sd,
                    reference_time=ref_time, extractor_model=body.extractor_model,
                    group_id=GROUP_ID, extractor_session=body.extractor_session,
                    prompt_version=body.prompt_version, extractor_tool=body.extractor_tool,
                    run_id=body.run_id)
            try:
                await _tag_schema_fields(graphiti, result.episode_uuid, body)
            except Exception:  # noqa: BLE001 — 元数据打标失败不影响入图
                logger.exception("[ingest_extracted:schema_tag_failed] uuid=%s", result.episode_uuid)
            await update_ingested_key_status(
                graphiti, sd, sid, "ok", episode_uuid=result.episode_uuid,
                nodes=result.nodes_new + result.nodes_reused,
                edges=result.edges_new + result.edges_reused)
            _record_ingest_timing(started, lock_acquired, datetime.now(tz=timezone.utc), "ok")
            logger.info("[ingest_extracted:done] sd=%s sid=%s uuid=%s model=%s nodes=%d+%d edges=%d+%d",
                        sd, sid, result.episode_uuid, body.extractor_model, result.nodes_new,
                        result.nodes_reused, result.edges_new, result.edges_reused)
            return result
        except WriterLockBusy:
            await update_ingested_key_status(graphiti, sd, sid, "error",
                                             error_message="writer.lock busy")
            _record_ingest_timing(started, None, None, "lock_timeout")
            return None
        except Exception as exc:  # noqa: BLE001
            logger.exception("[ingest_extracted:error] sd=%s sid=%s", sd, sid)
            try:
                await update_ingested_key_status(
                    graphiti, sd, sid, "error", error_message=f"{type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                pass
            _record_ingest_timing(started, lock_acquired, None, "error")
            return None

    _extraction_started()
    try:
        return await run_task_execution(
            driver=graphiti.driver, sd=sd, sid=sid, worker=worker,
            journal_factory=journal_from_backup_env,
            business_result_persisted=_persisted_business_result,
            deadline_seconds=MIN_CLIENT_TIMEOUT_SEC)
    finally:
        _extraction_finished()


def _dry_run_entity(ent, res: dict) -> dict:
    out = {"name": ent.name, "type": ent.type, "reused": res["reused"]}
    if res["reused"]:
        out.update({k: res.get(k) for k in ("matched_name", "matched_type", "match")})
        for k in ("matched_summary", "in_batch", "matched_alias", "alias_via"):
            if res.get(k):
                out[k] = res[k]
    # 节点治理旧名的提示（utils/extracted_ingest._resolve_alias）：旧名指向多个节点而未复用 / 被同名现存节点挡住
    for k in ("alias_ambiguous", "shadows_alias_of"):
        if res.get(k):
            out[k] = res[k]
    return out


async def ingest_extracted(request: Request) -> JSONResponse:
    """POST /api/ingest_extracted — 调用方自带实体/关系的入库（不调模型）。

    同步返回：{"status": "ok", episode_uuid, nodes_new, nodes_reused, edges_new, edges_reused,
    "stats": 归一阶段的纪律指标}。幂等与 /api/ingest 同键 (source_description, source_obs_id)；
    已入库返回 status=skipped。断路器不管这条路：它本来就不花钱。
    """
    left = drain_seconds_left()
    if left > 0:
        refused = note_drain_refusal()
        logger.info("[drain] 挡下第 %d 次预抽取写入，剩余 %.0fs", refused, left)
        return JSONResponse(
            {"status": "error", "code": "draining", "retry_after_seconds": int(left) + 1},
            status_code=503, headers={"Retry-After": str(int(left) + 1)})
    try:
        raw = await request.json()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "code": "bad_json", "message": str(exc)}, status_code=400)
    try:
        body = ExtractedIngestBody.model_validate(raw)
    except ValidationError as exc:
        return JSONResponse({"status": "error", "code": "bad_schema", "message": exc.errors()}, status_code=400)
    if not EXTRACTOR_MODEL_PATTERN.fullmatch(body.extractor_model):
        return JSONResponse({"status": "error", "code": "bad_extractor_model"}, status_code=400)
    # 两个可选来源标记与 extractor_model 同一字符集：它们会作为分组键出现在报表与 Cypher 参数里
    if body.extractor_tool is not None and not EXTRACTOR_MODEL_PATTERN.fullmatch(body.extractor_tool):
        return JSONResponse({"status": "error", "code": "bad_extractor_tool"}, status_code=400)
    if body.run_id is not None and not EXTRACTOR_MODEL_PATTERN.fullmatch(body.run_id):
        return JSONResponse({"status": "error", "code": "bad_run_id"}, status_code=400)
    try:
        ref_time = datetime.fromisoformat(body.reference_time.replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return JSONResponse({"status": "error", "code": "bad_reference_time"}, status_code=400)
    principal = getattr(request.state, "kg_hub_principal", None)
    if (principal and token_auth.EXTRACT_SCOPE in principal.get("scopes", [])
            and not requires_quality(body.prompt_version)):
        return JSONResponse({"status": "error", "code": "extract_protocol_required",
                             "message": "extract scope requires agent-v5 or newer with a valid quality review"}, status_code=403)
    quality_errors = validate_payload_quality(raw)
    if quality_errors:
        return JSONResponse({"status": "error", "code": "quality_review_failed",
                             "errors": quality_errors}, status_code=400)
    if body.empty:
        return await _record_empty(body)
    try:
        extraction = normalize_extraction(body.entities, body.edges,
                                          set(ENTITY_TYPES), set(EDGE_TYPES))
    except ValueError as exc:
        return JSONResponse({"status": "error", "code": "bad_extraction", "message": str(exc)}, status_code=400)
    if not extraction.entities:
        return JSONResponse({"status": "error", "code": "empty_extraction",
                             "message": "至少要有一个实体；确实无可抽取内容请不要提交"}, status_code=400)
    try:
        g = await get_graphiti()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "code": "graphiti_unavailable",
                             "diagnostic": type(exc).__name__}, status_code=503)
    if body.dry_run:
        # 不备份、不建键、不加锁：只读消解。
        try:
            preview = await write_extraction(
                g.driver, g.embedder, extraction, name=body.name, episode_body=body.episode_body,
                source_description=body.source_description, reference_time=ref_time,
                extractor_model=body.extractor_model, group_id=GROUP_ID, dry_run=True,
                pending=[p.model_dump() for p in body.dry_run_pending])
        except Exception as exc:  # noqa: BLE001
            logger.exception("[ingest_extracted:dry_run_failed]")
            return JSONResponse({"status": "error", "code": "dry_run_failed",
                                 "diagnostic": type(exc).__name__}, status_code=500)
        return JSONResponse({
            "status": "dry_run", "nodes_new": preview.nodes_new, "nodes_reused": preview.nodes_reused,
            "resolved": {k: {"uuid": v["uuid"], "reused": v["reused"], "matched_name": v["matched_name"],
                             **({"in_batch": True} if v.get("in_batch") else {})}
                         for k, v in preview.resolved.items()},
            # 每个实体一行：新建还是复用、复用到的节点名 / 类型 / 怎么命中 / summary 开头（同批新建的标 in_batch）。
            # 让执行者一眼看出跨仓库同名、跨类型的误复用（2026-10-25 opus2000 战役）
            "entities": [_dry_run_entity(e, preview.resolved[e.key]) for e in extraction.entities],
            # 本条正式提交时会新建的实体：执行器累积进后续条目的 dry_run_pending
            "new_entities": [{"name": e.name, "type": e.type} for e in extraction.entities
                             if not preview.resolved[e.key]["reused"]],
            "stats": extraction.stats, "extractor_model": body.extractor_model,
            "source_description": body.source_description, "source_obs_id": body.source_obs_id})
    request_id = str(uuidlib.uuid4())
    try:
        await asyncio.to_thread(_backup_episode, body, ref_time, request_id)
    except Exception:  # noqa: BLE001
        return JSONResponse({"status": "error", "code": "ingest_backup_unavailable"}, status_code=503)
    try:
        await cleanup_stuck_jobs(g)
    except Exception:  # noqa: BLE001
        logger.exception("[ingest_extracted:cleanup_failed] continuing anyway")
    try:
        merge_result = await merge_or_get_ingested_key(
            g, body.source_description, body.source_obs_id, request_id, body.name)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "code": "ingest_failed",
                             "diagnostic": type(exc).__name__}, status_code=500)
    sd, sid = body.source_description, body.source_obs_id
    if not merge_result["newly_created"]:
        st = merge_result["status"]
        if st == "ok":
            return JSONResponse({"status": "skipped", "reason": "duplicate",
                                 "episode_uuid": merge_result["episode_uuid"],
                                 "source_description": sd, "source_obs_id": sid})
        if st == "pending":
            return JSONResponse({"status": "in_progress", "source_description": sd,
                                 "source_obs_id": sid}, status_code=202)
        return JSONResponse({"status": st, "code": "previous_attempt_" + str(st),
                             "message": merge_result.get("error_message")
                             or "delete the IngestedKey to retry",
                             "source_description": sd, "source_obs_id": sid}, status_code=409)
    result = await _run_recorded_extracted(g, body, extraction, ref_time)
    if result is None:
        rows, _, _ = await g.driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            "RETURN k.error_message AS error_message", sd=sd, sid=sid)
        return JSONResponse({"status": "error", "code": "ingest_failed",
                             "message": (rows[0].get("error_message") if rows else None),
                             "source_description": sd, "source_obs_id": sid}, status_code=500)
    return JSONResponse({
        "status": "ok", "episode_uuid": result.episode_uuid,
        "nodes_new": result.nodes_new, "nodes_reused": result.nodes_reused,
        "edges_new": result.edges_new, "edges_reused": result.edges_reused,
        "resolved": {k: {"uuid": v["uuid"], "reused": v["reused"], "matched_name": v["matched_name"]}
                     for k, v in result.resolved.items()},
        "stats": extraction.stats, "extractor_model": body.extractor_model,
        "extractor_tool": body.extractor_tool, "run_id": body.run_id,
        "source_description": sd, "source_obs_id": sid})


async def _record_empty(body: ExtractedIngestBody) -> JSONResponse:
    """空观测：只建 / 复用 IngestedKey 并记为 empty（带判定的模型与运行），不写任何图数据、不备份正文。
    幂等：已是 empty 的再交一次照样回 empty_recorded；已入库（ok）的回 skipped；正在入库的回 in_progress；
    之前失败过的与正常提交一样回 409，不覆盖。"""
    sd, sid = body.source_description, body.source_obs_id
    if body.entities or body.edges:
        return JSONResponse({"status": "error", "code": "empty_with_content",
                             "message": "empty=true 时 entities 与 edges 都必须为空"}, status_code=400)
    if body.dry_run:
        return JSONResponse({"status": "dry_run_empty", "source_description": sd, "source_obs_id": sid})
    try:
        g = await get_graphiti()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "code": "graphiti_unavailable",
                             "diagnostic": type(exc).__name__}, status_code=503)
    request_id = str(uuidlib.uuid4())
    try:
        merge_result = await merge_or_get_ingested_key(g, sd, sid, request_id, body.name)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "code": "ingest_failed",
                             "diagnostic": type(exc).__name__}, status_code=500)
    st = merge_result["status"]
    if not merge_result["newly_created"] and st != "empty":
        if st == "ok":
            return JSONResponse({"status": "skipped", "reason": "duplicate",
                                 "episode_uuid": merge_result["episode_uuid"],
                                 "source_description": sd, "source_obs_id": sid})
        if st == "pending":
            return JSONResponse({"status": "in_progress", "source_description": sd,
                                 "source_obs_id": sid}, status_code=202)
        return JSONResponse({"status": st, "code": "previous_attempt_" + str(st),
                             "message": merge_result.get("error_message") or "delete the IngestedKey to retry",
                             "source_description": sd, "source_obs_id": sid}, status_code=409)
    if st != "empty":
        await update_ingested_key_status(g, sd, sid, "empty")
        await g.driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            "SET k.empty_by_model = $model, k.empty_by_tool = $tool, k.empty_run_id = $run_id, "
            "k.empty_source_sha256 = $source_sha",
            sd=sd, sid=sid, model=body.extractor_model, tool=body.extractor_tool, run_id=body.run_id,
            source_sha=extraction_repair.source_digest(body.model_dump()))
        logger.info("[ingest_extracted:empty] sd=%s sid=%s model=%s", sd, sid, body.extractor_model)
    return JSONResponse({"status": "empty_recorded", "duplicate": st == "empty",
                         "extractor_model": body.extractor_model, "source_description": sd, "source_obs_id": sid})


async def extraction_capabilities(request: Request) -> JSONResponse:
    """Authenticated, model-free protocol probe used before campaign claims."""
    import hashlib
    from utils import extraction_quality
    revision = hashlib.sha256(Path(__file__).read_bytes()
        + Path(extraction_quality.__file__).read_bytes()
        + Path(extraction_repair.__file__).read_bytes()
        + Path(graph_governance.__file__).read_bytes()).hexdigest()
    return JSONResponse({"quality_versions": [extraction_quality.QUALITY_VERSION],
        "prompt_versions": ["agent-v5"], "repair": True, "revision": revision,
        "title_qualifiers": ["superseded", "evidence_scope_v1"],
        "repair_paths": {"preview": "/api/extraction/repair/preview",
                         "apply": "/api/extraction/repair", "status": "/api/extraction/repair"},
        "graph_governance": {"version": graph_governance.VERSION,
                             "operations": list(graph_governance.OPERATIONS),
                             "paths": {"preview": "/api/graph/governance/preview",
                                       "apply": "/api/graph/governance", "status": "/api/graph/governance"}}})


async def extraction_repair_preview(request: Request) -> JSONResponse:
    """Read-only source/edge snapshot and optional reviewed repair preview."""
    try:
        raw = await request.json()
        g = await get_graphiti()
        result = await extraction_repair.preview(g, raw, GROUP_ID,
                                                quality_validator=validate_payload_quality)
        return JSONResponse(result)
    except extraction_repair.RepairError as exc:
        return JSONResponse({"status": "error", "code": exc.code, "message": str(exc)}, status_code=exc.status)
    except (ValueError, TypeError):
        return JSONResponse({"status": "error", "code": "bad_request"}, status_code=400)
    except Exception:
        logger.exception("[extraction_repair:preview_failed]")
        return JSONResponse({"status": "error", "code": "repair_preview_failed"}, status_code=503)


async def extraction_repair_status(request: Request) -> JSONResponse:
    rid = request.query_params.get("repair_id", "")
    if not extraction_repair._ID.fullmatch(rid):
        return JSONResponse({"status": "error", "code": "bad_repair_id"}, status_code=400)
    try:
        result = await extraction_repair.audit(get_status_driver(), rid)
        if result is None:
            return JSONResponse({"status": "error", "code": "repair_not_found"}, status_code=404)
        return JSONResponse({"status": "ok", "repair": result})
    except Exception:
        logger.exception("[extraction_repair:status_failed]")
        return JSONResponse({"status": "error", "code": "repair_status_failed"}, status_code=503)


async def extraction_repair_apply(request: Request) -> JSONResponse:
    """Admin-authenticated, locked and replayable episode-scoped correction."""
    if drain_seconds_left() > 0:
        return JSONResponse({"status": "error", "code": "draining"}, status_code=503)
    try:
        raw = await request.json()
        parsed = extraction_repair.parse_request(raw)
    except (ValueError, TypeError) as exc:
        code = exc.code if isinstance(exc, extraction_repair.RepairError) else "bad_request"
        return JSONResponse({"status": "error", "code": code, "message": str(exc)}, status_code=400)
    _extraction_started()
    try:
        g = await get_graphiti()
        async with _ingest_execution_lock(owner="extraction-repair", timeout_seconds=INGEST_LOCK_TIMEOUT_SEC):
            result = await extraction_repair.apply(g, parsed, GROUP_ID,
                                                  quality_validator=validate_payload_quality)
        return JSONResponse(result)
    except extraction_repair.RepairError as exc:
        return JSONResponse({"status": "error", "code": exc.code, "message": str(exc)}, status_code=exc.status)
    except WriterLockBusy:
        return JSONResponse({"status": "error", "code": "writer_lock_busy"}, status_code=503)
    except Exception:
        logger.exception("[extraction_repair:apply_failed] id=%s", parsed["repair_id"])
        return JSONResponse({"status": "error", "code": "repair_apply_failed",
                             "repair_id": parsed["repair_id"],
                             "message": "retry the exact request with the same repair_id"}, status_code=503)
    finally:
        _extraction_finished()


def _governance_error(exc) -> JSONResponse:
    body = {"status": "error", "code": exc.code, "message": str(exc)}
    if exc.detail is not None:
        body["detail"] = exc.detail
    return JSONResponse(body, status_code=exc.status)


async def graph_governance_preview(request: Request) -> JSONResponse:
    """Read-only node merge/rename/retype/split plan bound to a snapshot digest."""
    try:
        raw = await request.json()
        g = await get_graphiti()
        return JSONResponse(await graph_governance.preview(g, raw, GROUP_ID))
    except graph_governance.GovernanceError as exc:
        return _governance_error(exc)
    except (ValueError, TypeError):
        return JSONResponse({"status": "error", "code": "bad_request"}, status_code=400)
    except Exception:
        logger.exception("[graph_governance:preview_failed]")
        return JSONResponse({"status": "error", "code": "governance_preview_failed"}, status_code=503)


async def graph_governance_status(request: Request) -> JSONResponse:
    gid = request.query_params.get("governance_id", "")
    if not extraction_repair._ID.fullmatch(gid):
        return JSONResponse({"status": "error", "code": "bad_governance_id"}, status_code=400)
    try:
        result = await graph_governance.audit(get_status_driver(), gid)
        if result is None:
            return JSONResponse({"status": "error", "code": "governance_not_found"}, status_code=404)
        return JSONResponse({"status": "ok", "governance": result})
    except Exception:
        logger.exception("[graph_governance:status_failed]")
        return JSONResponse({"status": "error", "code": "governance_status_failed"}, status_code=503)


async def graph_governance_apply(request: Request) -> JSONResponse:
    """Admin-only, writer-locked, replayable node governance bound to a reviewed snapshot."""
    if drain_seconds_left() > 0:
        return JSONResponse({"status": "error", "code": "draining"}, status_code=503)
    try:
        raw = await request.json()
        parsed = graph_governance.parse_request(raw)
    except graph_governance.GovernanceError as exc:
        return _governance_error(exc)
    except (ValueError, TypeError):
        return JSONResponse({"status": "error", "code": "bad_request"}, status_code=400)
    _extraction_started()
    try:
        g = await get_graphiti()
        async with _ingest_execution_lock(owner="graph-governance", timeout_seconds=INGEST_LOCK_TIMEOUT_SEC):
            result = await graph_governance.apply(g, raw, GROUP_ID)
        return JSONResponse(result)
    except graph_governance.GovernanceError as exc:
        return _governance_error(exc)
    except WriterLockBusy:
        return JSONResponse({"status": "error", "code": "writer_lock_busy"}, status_code=503)
    except Exception:
        logger.exception("[graph_governance:apply_failed] id=%s", parsed["governance_id"])
        return JSONResponse({"status": "error", "code": "governance_apply_failed",
                             "governance_id": parsed["governance_id"],
                             "message": "check status, then retry the exact request with the same governance_id"},
                            status_code=503)
    finally:
        _extraction_finished()


async def ingest_extracted_check(request: Request) -> JSONResponse:
    """POST /api/ingest_extracted/check — 批量查 (sd, sid) 的 IngestedKey 状态（只读）。"""
    try:
        raw = await request.json()
        items = raw.get("items") if isinstance(raw, dict) else None
        if (not isinstance(items, list) or len(items) > 500
                or not all(isinstance(i, dict) and isinstance(i.get("source_description"), str)
                           and isinstance(i.get("source_obs_id"), str) for i in items)):
            raise ValueError("items 必须是最多 500 个 {source_description, source_obs_id}")
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "code": "bad_request", "message": str(exc)}, status_code=400)
    found = await check_keys(get_status_driver(), items)
    return JSONResponse({"status": "ok", "items": [
        {"source_description": i["source_description"], "source_obs_id": i["source_obs_id"],
         **(found.get((i["source_description"], i["source_obs_id"])) or {"status": None, "episode_uuid": None})}
        for i in items]})


async def ingest_check_names(request: Request) -> JSONResponse:
    """POST /api/ingest/check_names — 按 episode 名批量查 IngestedKey 状态（只读，最多 500 个）。

    refinery 每隔一段时间拿待处理观测的名字来问，把别的路径（会话自抽取）已入库的记为完成，
    看板的队列剩余才会随之下降。"""
    try:
        raw = await request.json()
        names = raw.get("names") if isinstance(raw, dict) else None
        if (not isinstance(names, list) or len(names) > 500
                or not all(isinstance(n, str) and 0 < len(n) <= 200 for n in names)):
            raise ValueError("names 必须是最多 500 个字符串")
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "code": "bad_request", "message": str(exc)}, status_code=400)
    found = await check_names(get_status_driver(), names)
    return JSONResponse({"status": "ok", "items": {n: found.get(n) for n in names}})


async def ingest_status(request: Request) -> JSONResponse:
    """
    GET /api/ingest/status — poll an ingest job's outcome.

    Two forms:
      ?source_description=X&source_obs_id=Y  (primary — works pre-completion)
      ?episode_uuid=Z                         (after completion, alternative)
    """
    sd = request.query_params.get("source_description", "").strip()
    sid = request.query_params.get("source_obs_id", "").strip()
    episode_uuid = request.query_params.get("episode_uuid", "").strip()
    driver = get_status_driver()
    if sd and sid:
        rows, _, _ = await driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            "RETURN k.status AS status, k.episode_uuid AS episode_uuid, "
            "       k.source_description AS source_description, "
            "       k.source_obs_id AS source_obs_id, "
            "       k.created_at AS created_at, k.execution_epoch AS execution_epoch, k.updated_at AS updated_at, "
            "       k.nodes AS nodes, k.edges AS edges, "
            "       k.error_message AS error_message, k.error_kind AS error_kind, "
            "       k.predigest_children AS predigest_children, "
            "       k.failed_children AS failed_children "
            "LIMIT 1",
            sd=sd, sid=sid,
        )
        row = rows[0] if rows else None
    elif episode_uuid:
        row = await lookup_status_by_uuid(driver, episode_uuid)
    else:
        return JSONResponse(
            {"status": "error", "code": "bad_request",
             "message": "provide either source_description+source_obs_id or episode_uuid"},
            status_code=400,
        )

    if not row:
        return JSONResponse(
            {"status": "error", "code": "not_found",
             "message": "no IngestedKey matching the supplied keys"},
            status_code=404,
        )
    return JSONResponse({
        "status": row.get("status"),
        "episode_uuid": row.get("episode_uuid"),
        "source_description": row.get("source_description"),
        "source_obs_id": row.get("source_obs_id"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "nodes": row.get("nodes"),
        "edges": row.get("edges"),
        "error_message": row.get("error_message"),
        "error_kind": row.get("error_kind"),
        "predigest_children": row.get("predigest_children"),
        "failed_children": row.get("failed_children"),
        # Still pending because the gateway holds our model calls for a
        # provider rate limit: the refinery keeps waiting and sends nothing new.
        "provider_wait": (provider_wait() if row.get("status") == "pending" else None),
    })


def _reconciliation_task_view(row: dict, journal, *,
                              missing_receipt_step_id: str | None = None) -> dict:
    sd, sid = row.get("source_description"), row.get("source_obs_id")
    attempts = journal.find_task(sd, sid) if journal else []
    summary = summarize_attempts(
        attempts, deadline_seconds=MIN_CLIENT_TIMEOUT_SEC,
        missing_receipt_step_id=missing_receipt_step_id)
    try:
        failed_attempts = journal.task_execution_summary(sd, sid)["failed_attempts"]
    except Exception:
        failed_attempts = 0
    return {
        "source_description": sd,
        "source_obs_id": sid,
        "name": row.get("name"),
        "status": row.get("status"),
        "worker_state": row.get("worker_state"),
        "manual_resume_command_id": row.get("manual_resume_command_id"),
        "worker_execution_id": row.get("worker_execution_id"),
        "stage": row.get("stage"),
        "created_at": row.get("created_at"),
        "created_by_request": row.get("created_by_request"),
        "execution_epoch": row.get("execution_epoch"),
        "episode_uuid": row.get("episode_uuid"),
        "error_kind": row.get("error_kind"),
        "error_message": row.get("error_message"),
        "predigest_children": row.get("predigest_children"),
        "failed_children": row.get("failed_children") or [],
        "updated_at": row.get("updated_at"),
        "failed_attempts": min(3, int(failed_attempts)),
        **summary,
    }


async def ingest_reconciliation(request: Request) -> JSONResponse:
    """Bearer protected local task list/detail; this endpoint never calls a model."""
    sd = request.query_params.get("source_description", "").strip()
    sid = request.query_params.get("source_obs_id", "").strip()
    driver = get_status_driver()
    try:
        journal = await asyncio.to_thread(journal_from_backup_env)
    except Exception:
        return JSONResponse({"status": "error", "code": "journal_unavailable"}, status_code=503)
    projection = (
        "k.source_description AS source_description, k.source_obs_id AS source_obs_id, "
        "k.status AS status, k.episode_uuid AS episode_uuid, "
        "k.created_by_request AS created_by_request, "
        "k.error_kind AS error_kind, k.error_message AS error_message, "
        "k.predigest_children AS predigest_children, "
        "k.failed_children AS failed_children, k.worker_state AS worker_state, "
        "k.created_at AS created_at, k.execution_epoch AS execution_epoch, k.stage AS stage, "
        "k.updated_at AS updated_at, "
        "k.name AS name, "
        "k.manual_resume_command_id AS manual_resume_command_id, "
        "k.worker_execution_id AS worker_execution_id"
    )
    if sd and sid:
        rows, _, _ = await driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            f"RETURN {projection} LIMIT 1", sd=sd, sid=sid)
        if not rows:
            return JSONResponse({"status": "error", "code": "not_found"}, status_code=404)
        return JSONResponse({"status": "ok", "task": await asyncio.to_thread(
            _reconciliation_task_view, rows[0], journal)})
    if bool(sd) != bool(sid):
        return JSONResponse({"status": "error", "code": "bad_request"}, status_code=400)
    try:
        limit = min(max(int(request.query_params.get("limit", "50")), 1), 100)
        offset = max(int(request.query_params.get("offset", "0")), 0)
    except ValueError:
        return JSONResponse({"status": "error", "code": "bad_request"}, status_code=400)
    rows, _, _ = await driver.execute_query(
        "MATCH (k:IngestedKey) "
        "WHERE k.status IN ['needs_reconciliation', 'error', 'failed'] "
        f"RETURN {projection} ORDER BY k.updated_at DESC SKIP $offset LIMIT $limit",
        offset=offset, limit=limit)
    count_rows, _, _ = await driver.execute_query(
        "MATCH (k:IngestedKey) "
        "WHERE k.status IN ['needs_reconciliation', 'error', 'failed'] RETURN count(k) AS c")
    items = await asyncio.to_thread(
        lambda: [_reconciliation_task_view(row, journal) for row in rows])
    return JSONResponse({"status": "ok", "items": items,
        "total": int(count_rows[0].get("c") or 0) if count_rows else 0,
        "limit": limit, "offset": offset})


async def _persisted_business_result(driver, row: dict) -> bool:
    """Require the exact persisted episode and every expected split child."""
    from utils.ingest_workflow import verify_task_plan
    verified = await verify_task_plan(
        driver, journal_from_backup_env(), row, observation_body=obs_to_episode_body)
    if verified is not None:
        return verified
    uuid = row.get("episode_uuid")
    if not uuid or not row.get("name") or not row.get("source_description"):
        return False
    rows, _, _ = await driver.execute_query(
        "MATCH (e:Episodic {uuid: $uuid}) "
        "WHERE e.name = $name AND e.source_description = $sd "
        "RETURN count(e) AS c",
        uuid=uuid, name=row.get("name"), sd=row.get("source_description"))
    if not rows or int(rows[0].get("c") or 0) != 1:
        return False
    child_ratio = row.get("predigest_children")
    if not child_ratio:
        # A split may have crashed before writing its completion count.
        return not str(row.get("stage") or "").startswith("predigest_")
    try:
        completed_raw, expected_raw = child_ratio.split("/", 1)
        completed = int(completed_raw)
        expected = int(expected_raw)
    except (AttributeError, ValueError):
        return False
    if (expected <= 0 or expected > MAX_OBS or completed != expected
            or row.get("failed_children")):
        return False
    child_rows, _, _ = await driver.execute_query(
        "MATCH (e:Episodic) "
        "WHERE e.name STARTS WITH $prefix "
        "  AND e.source_description STARTS WITH $sd "
        "  AND e.derived_from = $parent AND e.predigest = true "
        "RETURN e.name AS name",
        prefix=f"{row['name']}--obs-", sd=f"{row['source_description']} · predigest type=",
        parent=row["name"])
    actual = {r.get("name") for r in child_rows}
    return all(f"{row['name']}--obs-{i:02d}" in actual
               for i in range(1, expected + 1))


# One per process: pacing is advisory and safe to forget on restart.
_attempt_status_pacer = AttemptStatusPacer()


async def ingest_reconciliation_check(request: Request) -> JSONResponse:
    """Read model/graph evidence and settle only a proven business outcome."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"status": "error", "code": "bad_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"status": "error", "code": "bad_request"}, status_code=400)
    sd = str(body.get("source_description") or "").strip()
    sid = str(body.get("source_obs_id") or "").strip()
    wire_step_id = str(body.get("model_step_id") or "").strip()
    if not sd or not sid or len(sd) > 2000 or len(sid) > 500:
        return JSONResponse({"status": "error", "code": "bad_request"}, status_code=400)
    driver = get_status_driver()
    rows, _, _ = await driver.execute_query(
        "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
        "RETURN k.source_description AS source_description, k.source_obs_id AS source_obs_id, "
        "k.status AS status, k.episode_uuid AS episode_uuid, k.name AS name, "
        "k.created_by_request AS created_by_request, "
        "k.stage AS stage, k.worker_state AS worker_state, "
        "k.manual_resume_command_id AS manual_resume_command_id, "
        "k.worker_execution_id AS worker_execution_id, "
        "k.created_at AS created_at, k.execution_epoch AS execution_epoch, "
        "k.predigest_children AS predigest_children, "
        "k.failed_children AS failed_children, k.error_kind AS error_kind, "
        "k.error_message AS error_message, k.updated_at AS updated_at LIMIT 1",
        sd=sd, sid=sid)
    if not rows:
        return JSONResponse({"status": "error", "code": "not_found"}, status_code=404)
    row = rows[0]
    try:
        journal = await asyncio.to_thread(journal_from_backup_env)
        if journal is None:
            return JSONResponse({"status": "error", "code": "journal_unavailable"}, status_code=503)
        attempts = await asyncio.to_thread(journal.find_task, sd, sid)
    except Exception:
        return JSONResponse({"status": "error", "code": "journal_unavailable"}, status_code=503)
    for attempt in attempts:
        if attempt["result_json"] or attempt["provider_call_started"] == 0:
            continue
        if not attempt.get("business_key") or not attempt.get("idempotency_key"):
            # A malformed durable identity cannot be queried at the gateway.
            # Its explicit failed-list classification happens below.
            continue
        if not _attempt_status_pacer.due(attempt["idempotency_key"]):
            # The journal already holds the last answer; it is the evidence.
            continue
        try:
            evidence = await asyncio.to_thread(
                query_gateway_attempt_status, gateway_base_url(), gateway_token(),
                attempt["business_key"], attempt["idempotency_key"])
            _attempt_status_pacer.observed(attempt["idempotency_key"], evidence)
            await asyncio.to_thread(
                journal.update_gateway_status, attempt["idempotency_key"], evidence)
        except Exception:
            # The saved intent is still evidence; failed status reads cannot
            # turn an unknown model call into a safe retry.
            pass
    missing_receipt_step_id = None
    if wire_step_id:
        try:
            mapping = await asyncio.to_thread(
                journal.resolve_gateway_step, sd, sid, wire_step_id)
            missing_receipt_step_id = mapping.get("local_step_id")
        except Exception:
            # Missing/ambiguous sidecar identity fails closed: this check may
            # still report other exact HTTP failures but cannot assign a
            # completed response without its dashboard step identity.
            pass
    complete = await _persisted_business_result(driver, row)
    if complete and row["status"] in {"pending", "needs_reconciliation", "error", "failed"}:
        changed, _, _ = await driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            "WHERE k.status IN ['pending', 'needs_reconciliation', 'error', 'failed'] "
            "  AND (k.episode_uuid IS NULL OR k.episode_uuid = $uuid) "
            "  AND k.created_by_request = $request_id "
            "SET k.status = 'ok', k.episode_uuid = $uuid, k.updated_at = $now, k.reconciled_at = $now, "
            "    k.error_kind = null, k.error_message = null, k.worker_state = null "
            "RETURN count(k) AS c",
            sd=sd, sid=sid, uuid=row["episode_uuid"], request_id=row.get("created_by_request"),
            now=datetime.now(tz=timezone.utc).isoformat())
        if changed and changed[0].get("c") == 1:
            row["status"] = "ok"
    refreshed = await asyncio.to_thread(journal.find_task, sd, sid)
    summary = summarize_attempts(
        refreshed, deadline_seconds=MIN_CLIENT_TIMEOUT_SEC,
        missing_receipt_step_id=missing_receipt_step_id)
    execution_id = row.get("worker_execution_id")
    if execution_id:
        try:
            if complete:
                await asyncio.to_thread(journal.finish_task_execution, sd, sid, execution_id,
                                        state="succeeded",
                                        reason="business_result_persisted")
            elif (row.get("status") not in {"pending", "running"}
                  and row.get("worker_state") != "running"):
                from utils.task_execution import REFUSED_BEFORE_RESULT
                execution_state = ("uncertain" if summary["in_flight"]
                                   or summary["unknown_without_http_evidence"]
                                   else "deferred" if row.get("status") == "error"
                                   and row.get("error_kind") in REFUSED_BEFORE_RESULT
                                   else "failed")
                await asyncio.to_thread(
                    journal.finish_task_execution,
                    sd, sid, execution_id, state=execution_state,
                    reason=("model_call_outcome_unknown" if execution_state == "uncertain"
                            else "refused_before_result" if execution_state == "deferred"
                            else "business_result_missing"))
        except RuntimeError:
            # A settled execution is immutable; the exact graph receipt may
            # still promote an uncertain record to succeeded.
            pass
    try:
        execution_summary = await asyncio.to_thread(journal.task_execution_summary, sd, sid)
    except Exception:
        execution_summary = {"failed_attempts": 0}
    if not complete and execution_summary["failed_attempts"] >= 3:
        # Terminal business failure is based on three whole failed worker runs,
        # never on the number of normal Graphiti stage requests in those runs.
        changed, _, _ = await driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            "WHERE k.status IN ['needs_reconciliation', 'error'] "
            "SET k.status = 'failed', k.updated_at = $now, "
            "    k.error_kind = 'model_attempts_exhausted', k.worker_state = null "
            "RETURN count(k) AS c",
            sd=sd, sid=sid, now=datetime.now(tz=timezone.utc).isoformat())
        if changed and changed[0].get("c") == 1:
            row["status"] = "failed"
            row["error_kind"] = "model_attempts_exhausted"
    elif (not complete and row["status"] == "needs_reconciliation"
          and not summary["in_flight"]):
        # Only permanent identity gaps are terminalized here. Gateway status
        # errors, locally in-flight calls and unproven prepared intents remain
        # held. A missing exact identity cannot authorize a model retry or
        # prove the original business write, so surface it in the failed list.
        missing = None
        if not row.get("name") or not row.get("source_description") or not row.get("source_obs_id"):
            missing = "reconciliation_source_identity_missing"
        elif not refreshed:
            missing = "reconciliation_model_step_missing"
        elif any(not all((a.get("idempotency_key"), a.get("business_key"),
                          a.get("step_id"), a.get("request_digest"))) for a in refreshed):
            missing = "reconciliation_model_step_identity_missing"
        if not missing and not row.get("worker_state"):
            execution_summary = await asyncio.to_thread(
                journal.task_execution_summary, sd, sid)
            if execution_summary.get("execution_count") == 0:
                missing = "task_execution_history_missing"
        if missing:
            changed, _, _ = await driver.execute_query(
                "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
                "WHERE k.status = 'needs_reconciliation' "
                "SET k.status = 'failed', k.updated_at = $now, "
                "    k.error_kind = $reason, "
                "    k.error_message = 'exact reconciliation identity unavailable', "
                "    k.worker_state = null "
                "RETURN count(k) AS c",
                sd=sd, sid=sid, reason=missing,
                now=datetime.now(tz=timezone.utc).isoformat())
            if changed and changed[0].get("c") == 1:
                row["status"] = "failed"
                row["error_kind"] = missing
                row["error_message"] = "exact reconciliation identity unavailable"
    return JSONResponse({"status": "ok", "business_result_persisted": complete,
                         "task": _reconciliation_task_view(
                             row, journal,
                             missing_receipt_step_id=missing_receipt_step_id),
                         "mode": "read_only_model_check"})


class _MailboxCheckRequest:
    """Small request adapter so mailbox checks reuse the same local verifier."""

    def __init__(self, source_description: str, source_obs_id: str,
                 model_step_id: str | None = None):
        self.payload = {"source_description": source_description,
                        "source_obs_id": source_obs_id,
                        "model_step_id": model_step_id}

    async def json(self) -> dict:
        return self.payload


async def _check_task_from_mailbox(source_description: str, source_obs_id: str,
                                   *, model_step_id: str | None = None) -> dict:
    """Run the same authoritative graph/journal check without an HTTP loopback."""
    response = await ingest_reconciliation_check(
        _MailboxCheckRequest(source_description, source_obs_id, model_step_id))
    try:
        payload = json.loads(response.body)
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError("local reconciliation check returned invalid response") from exc
    if response.status_code != 200 or not isinstance(payload, dict):
        raise RuntimeError("local reconciliation check unavailable")
    return payload


def _ingest_epoch(value) -> str:
    if isinstance(value, datetime):
        value = value.isoformat()
    epoch = str(value or "")
    parsed = datetime.fromisoformat(epoch.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise RuntimeError("original ingest epoch has no timezone")
    return epoch


async def _enqueue_manual_resume(command: dict, task: dict, report: dict,
                                 *, store: MailboxStore, journal,
                                 driver) -> dict:
    """Persist one human-authorized resume and CAS the original graph claim."""
    if not GRAPHITI_STAGE_CONTINUATION_AVAILABLE:
        raise RuntimeError("production Graphiti continuation is not wired")
    if (command.get("action") != "reconcile" or not report.get("retryable")
            or task.get("status") not in {"needs_reconciliation", "error"}):
        raise RuntimeError("manual resume gate changed after authoritative check")
    sd, sid = task.get("source_description"), task.get("source_obs_id")
    wire_step_id = report.get("model_step_id")
    step_id, stage = report.get("journal_step_id"), report.get("stage")
    task_id = report.get("task_id")
    if (not sd or not sid or task_id != command.get("task_id")
            or wire_step_id != command.get("model_step_id")
            or stage not in {"node_extraction", "node_resolution",
                             "edge_phase", "attribute_phase", "predigest_split"}):
        raise RuntimeError("manual resume identity is incomplete")
    existing = store.manual_resume_job(command["command_id"])
    if existing:
        if (existing["task_id"] != task_id
                or existing["model_step_id"] != wire_step_id
                or existing.get("journal_step_id") != step_id):
            raise RuntimeError("manual resume command identity collision")
        if existing["state"] in {"queued", "running"}:
            if existing["state"] == "queued":
                ok = await _cas_manual_resume_claim(
                    driver, sd=sd, sid=sid,
                    request_id=existing.get("created_by_request"),
                    command_id=command["command_id"])
                if not ok:
                    raise RuntimeError("manual resume claim could not be recovered")
            return {"state": existing["state"], "retryable": False,
                    "reason": "manual_retry_queued" if existing["state"] == "queued"
                    else "manual_retry_running"}
        return {"state": existing.get("result_state") or "reconciliation",
                "retryable": False,
                "reason": existing.get("result_reason") or "manual_retry_finished"}
    active = store.active_manual_resume_job(task_id, wire_step_id)
    if active:
        if active["state"] == "queued":
            ok = await _cas_manual_resume_claim(
                driver, sd=sd, sid=sid,
                request_id=active.get("created_by_request"),
                command_id=active["command_id"])
            if not ok:
                raise RuntimeError("active manual resume claim could not be recovered")
        return {"state": active["state"], "retryable": False,
                "reason": "manual_retry_queued" if active["state"] == "queued"
                else "manual_retry_running"}

    from utils.graphiti_stage_adapter import StageArtifactStore
    from utils.ingest_workflow import locate_plan
    plan = locate_plan(StageArtifactStore(journal.path), sd, sid,
                       task.get("execution_epoch") or task.get("created_at"))
    if plan is None:
        changed, _, _ = await driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            "WHERE k.status IN ['needs_reconciliation', 'error'] "
            "AND k.worker_state IS NULL AND k.created_by_request = $request_id "
            "SET k.status = 'failed', k.error_kind = 'reconciliation_plan_missing' "
            "RETURN count(k) AS c", sd=sd, sid=sid,
            request_id=task.get("created_by_request"))
        if not changed or changed[0].get("c") != 1:
            raise RuntimeError("original task changed before legacy classification")
        return {"state": "unrecoverable", "retryable": False,
                "reason": "reconciliation_plan_missing"}
    request_id = task.get("created_by_request")
    epoch = _ingest_epoch(task.get("execution_epoch") or task.get("created_at"))
    snapshot = _load_original_ingest_snapshot(sd, sid, request_id)
    body = IngestBody.model_validate(snapshot)
    if (body.source_description != sd or body.source_obs_id != sid
            or body.name != task.get("name")):
        raise RuntimeError("original ingest snapshot does not match graph claim")
    ref_time = datetime.fromisoformat(body.reference_time.replace("Z", "+00:00"))
    attempts = journal.find_task(sd, sid)
    matching = [row for row in attempts if row.get("step_id") == step_id
                and row.get("stage") == stage and not row.get("result_json")]
    if not matching:
        raise RuntimeError("failed exact model step is absent from journal")
    target = matching[-1]
    if (target.get("business_key") != BUSINESS_KEY
            or not target.get("request_digest")):
        raise RuntimeError("failed exact model request identity is incomplete")
    wire_mapping = journal.resolve_gateway_step(sd, sid, wire_step_id)
    if (wire_mapping.get("local_step_id") != step_id
            or wire_mapping.get("request_digest") != target["request_digest"]
            or wire_mapping.get("stage") != stage):
        raise RuntimeError("dashboard wire step does not resolve to the failed local request")
    grant_id = journal.authorize_retry(
        sd, sid, step_id, target["request_digest"],
        deadline_seconds=MIN_CLIENT_TIMEOUT_SEC, expected_stage=stage)
    job = store.enqueue_manual_resume(
        command, stage=stage, grant_id=grant_id, attempt_epoch=epoch,
        input_snapshot=body.model_dump(mode="json"),
        created_by_request=request_id, journal_step_id=step_id)
    ok = await _cas_manual_resume_claim(
        driver, sd=sd, sid=sid, request_id=request_id,
        command_id=command["command_id"])
    if not ok:
        store.discard_queued_manual_resume(command["command_id"])
        journal.revoke_retry(grant_id)
        raise RuntimeError("original IngestedKey claim changed before manual enqueue")
    return {"state": "queued", "retryable": False,
            "reason": "manual_retry_queued"}


async def _cas_manual_resume_claim(driver, *, sd: str, sid: str,
                                   request_id: str | None,
                                   command_id: str) -> bool:
    if not request_id:
        return False
    changed, _, _ = await driver.execute_query(
        "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
        "WHERE k.status IN ['needs_reconciliation', 'error'] "
        "  AND k.worker_state IS NULL AND k.created_by_request = $request_id "
        "SET k.status = 'pending', k.worker_state = 'queued', "
        "    k.manual_resume_command_id = $command_id, "
        "    k.error_kind = null, k.error_message = null, k.updated_at = $now "
        "RETURN count(k) AS c",
        sd=sd, sid=sid, request_id=request_id,
        command_id=command_id,
        now=datetime.now(tz=timezone.utc).isoformat())
    count = int(changed[0].get("c") or 0) if changed else 0
    if count != 1:
        # Redelivery after the CAS may observe the already-queued original job.
        rows, _, _ = await driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
            "RETURN k.status AS status, k.worker_state AS worker_state, "
            "k.manual_resume_command_id AS command_id, "
            "k.created_by_request AS request_id LIMIT 1", sd=sd, sid=sid)
        row = rows[0] if rows else {}
        return bool(row.get("status") == "pending"
                    and row.get("worker_state") in {"queued", "running"}
                    and row.get("command_id") == command_id
                    and row.get("request_id") == request_id)
    return True


_manual_resume_tasks: set[asyncio.Task] = set()


async def _run_manual_resume_job(job: dict, *, store: MailboxStore,
                                 journal) -> None:
    """Run one outboxed human request through the original do_extract worker."""
    command_id = job["command_id"]
    terminal_state, reason = "reconciliation", "manual_retry_interrupted"
    finish_job = True
    try:
        result = await _check_task_from_mailbox(
            job["source_description"], job["source_obs_id"],
            model_step_id=job["model_step_id"])
        if (result.get("status") != "ok" or not isinstance(result.get("task"), dict)
                or not isinstance(result.get("business_result_persisted"), bool)):
            raise RuntimeError("business status check unavailable before worker resume")
        current = result["task"]
        if result["business_result_persisted"]:
            terminal_state, reason = "succeeded", "business_result_persisted"
            return
        if (current.get("status") != "pending"
                or current.get("worker_state") != "queued"
                or current.get("manual_resume_command_id") != command_id
                or current.get("created_by_request") is None):
            raise RuntimeError("original worker claim is no longer queued")
        if current.get("created_by_request") != job.get("created_by_request"):
            raise RuntimeError("original worker request identity changed")
        body = IngestBody.model_validate(job["input_snapshot"])
        if (body.source_description != job["source_description"]
                or body.source_obs_id != job["source_obs_id"]):
            raise RuntimeError("manual resume input identity changed")
        epoch = _ingest_epoch(job["attempt_epoch"])
        ref_time = datetime.fromisoformat(body.reference_time.replace("Z", "+00:00"))
        graphiti = await get_graphiti()
        with model_manual_resume(body.source_description, body.source_obs_id,
                                 job["journal_step_id"], job["grant_id"],
                                 job["stage"], gateway_step_id=job["model_step_id"],
                                 execution_id=command_id):
            await do_extract(graphiti, body, ref_time, epoch,
                             manual_command_id=command_id)
        final = await _check_task_from_mailbox(
            job["source_description"], job["source_obs_id"],
            model_step_id=job["model_step_id"])
        if final.get("business_result_persisted") is True:
            terminal_state, reason = "succeeded", "business_result_persisted"
        elif isinstance(final.get("task"), dict):
            report = _task_report_data(
                journal, final["task"], deadline_seconds=MIN_CLIENT_TIMEOUT_SEC,
                business_result_persisted=False)
            terminal_state, reason = report["state"], report["reason"]
    except asyncio.CancelledError:
        # Leave the durable lease running. The mailbox loop will verify graph
        # state and close it after the cancellation settles or after restart.
        finish_job = False
        raise
    except Exception as exc:
        logger.exception("[reconciliation:manual_resume_failed] command=%s", command_id)
        terminal_state = "reconciliation"
        reason = "manual_retry_worker_error"
        try:
            journal.revoke_retry(job["grant_id"])
        except Exception:
            logger.exception("[reconciliation:manual_resume_grant_revoke_failed] command=%s",
                             command_id)
        try:
            await get_status_driver().execute_query(
                "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
                "WHERE k.status = 'pending' "
                "  AND k.manual_resume_command_id = $command_id "
                "SET k.status = 'needs_reconciliation', k.worker_state = null, "
                "    k.error_kind = 'manual_retry_worker_error', "
                "    k.error_message = 'manual continuation could not be completed', "
                "    k.updated_at = $now RETURN count(k) AS c",
                sd=job["source_description"], sid=job["source_obs_id"],
                command_id=command_id,
                now=datetime.now(tz=timezone.utc).isoformat())
        except Exception:
            logger.exception("[reconciliation:manual_resume_recover_failed] command=%s",
                             command_id)
    finally:
        if finish_job:
            try:
                store.finish_manual_resume_job(command_id, state=terminal_state,
                                               reason=reason)
            except Exception:
                logger.exception("[reconciliation:manual_resume_finish_failed] command=%s",
                                 command_id)


async def _dispatch_manual_resume(store: MailboxStore, journal) -> None:
    job = store.claim_manual_resume_job()
    if job is None:
        return
    task = asyncio.create_task(_run_manual_resume_job(job, store=store, journal=journal),
                               name=f"manual-resume-{job['command_id']}")
    _manual_resume_tasks.add(task)
    task.add_done_callback(_manual_resume_tasks.discard)


async def _recover_interrupted_manual_resumes(store: MailboxStore, journal) -> None:
    """Close worker leases after restart without replaying their model call."""
    driver = get_status_driver()
    for job in store.list_manual_resume_jobs(state="running"):
        if any(task.get_name() == f"manual-resume-{job['command_id']}"
               for task in _manual_resume_tasks):
            continue
        try:
            result = await _check_task_from_mailbox(
                job["source_description"], job["source_obs_id"],
                model_step_id=job["model_step_id"])
            if (result.get("status") != "ok" or not isinstance(result.get("task"), dict)
                    or not isinstance(result.get("business_result_persisted"), bool)):
                continue
            current = result["task"]
            if result["business_result_persisted"]:
                state, reason = "succeeded", "business_result_persisted"
            elif current.get("status") in {"failed", "ok"}:
                settled = _task_report_data(
                    journal, current, deadline_seconds=MIN_CLIENT_TIMEOUT_SEC,
                    business_result_persisted=False)
                state, reason = settled["state"], settled["reason"]
            else:
                if (current.get("status") == "pending"
                        and current.get("manual_resume_command_id") == job["command_id"]
                        and current.get("created_by_request") == job.get("created_by_request")):
                    await driver.execute_query(
                        "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) "
                        "WHERE k.status = 'pending' "
                        "  AND k.manual_resume_command_id = $command_id "
                        "  AND k.created_by_request = $request_id "
                        "SET k.status = 'needs_reconciliation', k.worker_state = null, "
                        "    k.error_kind = 'manual_retry_interrupted', "
                        "    k.error_message = 'manual worker stopped before terminal result', "
                        "    k.updated_at = $now RETURN count(k) AS c",
                        sd=job["source_description"], sid=job["source_obs_id"],
                        command_id=job["command_id"],
                        request_id=job["created_by_request"],
                        now=datetime.now(tz=timezone.utc).isoformat())
                state, reason = "reconciliation", "manual_retry_interrupted"
            journal.revoke_retry(job["grant_id"])
            store.finish_manual_resume_job(job["command_id"], state=state,
                                           reason=reason)
        except Exception:
            # Keep the durable running row as a fail-closed lease when graph or
            # journal evidence is unavailable; a later cycle can re-check it.
            logger.exception("[reconciliation:manual_resume_recovery_failed] command=%s",
                             job["command_id"])


_reconciliation_mailbox_task: asyncio.Task | None = None


async def _reconciliation_mailbox_loop() -> None:
    """Consume only mailbox commands created by a human dashboard action.

    Polling only publishes current evidence and claims an already-created
    command. It never creates a retry command or grants model work by itself.
    """
    if not RECONCILIATION_MAILBOX_ENABLED or not INGEST_BACKUP_PATH:
        return
    journal = journal_from_backup_env()
    if journal is None:
        logger.error("[reconciliation-mailbox] disabled: durable journal unavailable")
        return
    store = MailboxStore(Path(INGEST_BACKUP_PATH).with_name(
        "reconciliation-mailbox.sqlite3"))
    await _recover_interrupted_manual_resumes(store, journal)
    sent_versions: dict[str, int] = {}
    refresh_schedule = RefreshSchedule()
    while True:
        try:
            await _recover_interrupted_manual_resumes(store, journal)
            enqueue_manual_resume = None
            dispatch_manual_resume = None
            if (not plan_b.frozen() and MANUAL_RECONCILIATION_REPLAY_ENABLED
                    and GRAPHITI_STAGE_CONTINUATION_AVAILABLE):
                async def enqueue_manual_resume(command, task, report):
                    return await _enqueue_manual_resume(
                        command, task, report, store=store, journal=journal,
                        driver=get_status_driver())

                async def dispatch_manual_resume():
                    await _dispatch_manual_resume(store, journal)
            await run_mailbox_cycle(
                driver=get_status_driver(), store=store, journal=journal,
                check_task=_check_task_from_mailbox,
                base_url=gateway_base_url(), token=gateway_token(),
                deadline_seconds=MIN_CLIENT_TIMEOUT_SEC,
                sent_versions=sent_versions,
                enqueue_manual_resume=enqueue_manual_resume,
                dispatch_manual_resume=dispatch_manual_resume,
                schedule=refresh_schedule,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[reconciliation-mailbox] cycle failed")
        await asyncio.sleep(RECONCILIATION_MAILBOX_POLL_SECONDS)


async def _start_reconciliation_mailbox() -> None:
    global _reconciliation_mailbox_task
    if not RECONCILIATION_MAILBOX_ENABLED or not INGEST_BACKUP_PATH:
        logger.info("[reconciliation-mailbox] disabled by configuration")
        return
    if _reconciliation_mailbox_task is None or _reconciliation_mailbox_task.done():
        _reconciliation_mailbox_task = asyncio.create_task(
            _reconciliation_mailbox_loop(), name="kg-hub-reconciliation-mailbox")


async def _stop_reconciliation_mailbox() -> None:
    global _reconciliation_mailbox_task
    task = _reconciliation_mailbox_task
    _reconciliation_mailbox_task = None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def queue_stats(request: Request) -> JSONResponse:
    """
    GET /api/queue_stats — aggregate snapshot for monitoring.

    Counts pending/ok/error IngestedKey rows + identifies the oldest stuck
    pending. The watchdog polls this to decide whether to alert.
    """
    driver = get_status_driver()
    rows, _, _ = await driver.execute_query(
        "MATCH (k:IngestedKey) "
        "RETURN k.status AS status, k.created_at AS created_at, k.execution_epoch AS execution_epoch, "
        "       k.updated_at AS updated_at, k.error_message AS error_message, "
        "       k.source_obs_id AS sid, k.source_description AS sd"
    )
    # OpenClaw 直推链路新鲜度:最新知识胶囊的账龄(小时)。VPS→NAS 断供时
    # watchdog 据此告警(capsule_stale_hours,kb-001 每日 04:00 产出,默认阈值 30h)。
    capsule_age_hours: float | None = None
    quarantined_count = 0
    try:
        crows, _, _ = await driver.execute_query(
            "MATCH (n:Episodic) WHERE n.name STARTS WITH 'openclaw-capsule-' "
            "RETURN max(n.created_at) AS newest")
        newest = crows[0].get("newest") if crows else None
        if newest:
            dt = datetime.fromisoformat(str(newest).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            capsule_age_hours = round(
                (datetime.now(tz=timezone.utc) - dt).total_seconds() / 3600, 1)
        qrows, _, _ = await driver.execute_query(
            "MATCH (q:QuarantinedCapsule) RETURN count(q) AS c")
        quarantined_count = int(qrows[0].get("c") or 0) if qrows else 0
    except Exception:  # noqa: BLE001 — 监控字段,失败不拖垮主统计
        pass
    # 边向量索引的墓碑比例(T-0347):只读索引元数据,watchdog 据此提醒重建。取不到为 None。
    # 平时几毫秒;重建时 CREATE VECTOR INDEX 执行的那几秒(本机 2.9 秒、10-22 线上 6.5 秒)它要等,
    # 本机在 1 秒查询超时下直接报错。限时,免得把整份统计拖长。
    edge_vector_index: dict | None = None
    try:
        from utils.vector_index_health import edge_vector_index_stats
        irows, _, _ = await asyncio.wait_for(driver.execute_query("CALL db.indexes()"),
                                             timeout=VECTOR_INDEX_STATS_TIMEOUT)
        edge_vector_index = edge_vector_index_stats(irows)
    except Exception:  # noqa: BLE001 — 监控字段,失败不拖垮主统计
        pass
    pending = ok = errored = failed = needs_reconciliation = 0
    needs_reconciliation_last_1h = 0
    reconciliation_samples: list[dict] = []
    oldest_pending: str | None = None
    last_hour = datetime.now(tz=timezone.utc) - timedelta(hours=1)
    ok_last_1h = errored_last_1h = 0
    recent_error_samples: list[dict] = []  # surface WHY ingests failed (e.g. timeouts)
    for r in rows:
        s = r.get("status")
        created = r.get("created_at")
        updated = r.get("updated_at") or created
        if s == "pending":
            pending += 1
            if not oldest_pending or (created and created < oldest_pending):
                oldest_pending = created
        elif s == "ok":
            ok += 1
            try:
                if updated and datetime.fromisoformat(updated.replace("Z", "+00:00")) > last_hour:
                    ok_last_1h += 1
            except Exception:
                pass
        elif s == "error":
            errored += 1
            try:
                if updated and datetime.fromisoformat(updated.replace("Z", "+00:00")) > last_hour:
                    errored_last_1h += 1
                    em = (r.get("error_message") or "").strip()
                    recent_error_samples.append({
                        "sid": r.get("sid"),
                        "sd": r.get("sd"),
                        "error": em[:200],
                    })
            except Exception:
                pass
        elif s == "needs_reconciliation":
            needs_reconciliation += 1
            try:
                if updated and datetime.fromisoformat(updated.replace("Z", "+00:00")) > last_hour:
                    needs_reconciliation_last_1h += 1
            except Exception:
                pass
            if len(reconciliation_samples) < 20:
                reconciliation_samples.append({
                    "source_description": r.get("sd"),
                    "source_obs_id": r.get("sid"),
                    "reason": (r.get("error_message") or "")[:200],
                })
        elif s == "failed":
            failed += 1

    oldest_pending_age_seconds: float | None = None
    if oldest_pending:
        try:
            oldest_dt = datetime.fromisoformat(oldest_pending.replace("Z", "+00:00"))
            oldest_pending_age_seconds = (datetime.now(tz=timezone.utc) - oldest_dt).total_seconds()
        except Exception:
            pass

    return JSONResponse({
        "status": "ok",
        "openclaw_capsule_age_hours": capsule_age_hours,
        "quarantined_capsules": quarantined_count,
        "edge_vector_index": edge_vector_index,
        "pending": pending,
        "ok_total": ok,
        "errored_total": errored,
        "failed_total": failed,
        "needs_reconciliation": needs_reconciliation,
        # watchdog 按增速报警:总量里有大量历史存量,看总数看不出「正在变坏」。
        "needs_reconciliation_last_1h": needs_reconciliation_last_1h,
        "model_breaker": _model_breaker_view(),
        "reconciliation_samples": reconciliation_samples,
        "ok_last_1h": ok_last_1h,
        "errored_last_1h": errored_last_1h,
        "oldest_pending_at": oldest_pending,
        "oldest_pending_age_seconds": oldest_pending_age_seconds,
        "stuck_threshold_minutes": STUCK_THRESHOLD_MIN,
        "recent_error_samples": recent_error_samples[:5],
    })


# 标识符腿的提权：与语义分（排名换算，0~1）同量级。离线网格（T-0339 子任务）：
# 0.8 中文问英文 +5，1.0 与 1.2 都是 +8；取 1.0，不让关键词腿压过语义主序太多。
IDENT_WEIGHT = 1.0
# 每个稀有片段从全文索引取的候选数。与离线评测同口径。
IDENT_PER_UNIT = 200


async def _ident_leg(driver, query: str, limit: int) -> list[tuple[dict, float]]:
    """查询里的英文标识符走 RELATES_TO.fact 全文索引，返回 [(行, 覆盖度)]。

    子串腿要求整句或所有词都出现在事实里，「launchctl bootout 之后马上 bootstrap」这类
    中英夹杂的问法因为中文虚词永远不中。这里只用 ASCII 片段：先查每个片段的 df，泛词
    （df > IDENT_DF_MAX）不拿来召回、只进覆盖度分母；稀有片段各取索引分最高的
    IDENT_PER_UNIT 条，按命中片段的 idf 之和排出前 limit 条再取行。不用一次 OR 查询：
    索引自己的分数不看覆盖了几个片段，2026-10-21 线上实测全覆盖的事实排不进 OR 的前 100。
    全走倒排索引，线上抽样每次 p50 27 ms、最大 52 ms（同一次检索里整句 CONTAINS 扫描约 300–600 ms）。
    """
    units = ident_units(query)
    if not units:
        return []
    unit_queries = {unit: ident_fulltext_query(unit) for unit in units}
    df_rows, _, _ = await driver.execute_query(
        "UNWIND $qs AS s CALL db.idx.fulltext.queryRelationships('RELATES_TO', s) "
        "YIELD relationship RETURN s AS s, count(relationship) AS n",
        qs=list(unit_queries.values()))
    df_by_query = {r.get("s"): int(r.get("n") or 0) for r in df_rows}
    dfs = {unit: df_by_query.get(q, 0) for unit, q in unit_queries.items()}
    distinctive = [unit for unit in units if 0 < dfs[unit] <= IDENT_DF_MAX]
    if not distinctive:
        return []
    total_rows, _, _ = await driver.execute_query(
        "MATCH ()-[e:RELATES_TO]->() RETURN count(e) AS n")
    weights = ident_weights(units, dfs, total_rows[0].get("n") if total_rows else 0)
    by_uuid: dict[str, float] = {}
    for unit in distinctive:
        id_rows, _, _ = await driver.execute_query(
            "CALL db.idx.fulltext.queryRelationships('RELATES_TO', $ftq) YIELD relationship AS e, score "
            "RETURN e.uuid AS u ORDER BY score DESC LIMIT $lim",
            ftq=unit_queries[unit], lim=IDENT_PER_UNIT)
        for r in id_rows:
            if r.get("u"):
                by_uuid[r["u"]] = by_uuid.get(r["u"], 0.0) + weights[unit]
    if not by_uuid:
        return []
    ids = sorted(by_uuid, key=lambda u: -by_uuid[u])[:limit]
    rows, _, _ = await driver.execute_query(
        "MATCH (s)-[e:RELATES_TO]->(t) WHERE e.uuid IN $ids AND e.fact IS NOT NULL "
        "RETURN e.fact AS fact, s.uuid AS su, t.uuid AS tu, e.valid_at AS va, "
        "e.invalid_at AS ia, e.expired_at AS xa, "
        "e.created_at AS ca, e.episodes AS eps",
        ids=ids)
    out = []
    for r in rows:
        cov = ident_coverage(r.get("fact") or "", weights)
        if cov >= IDENT_MIN_COVERAGE:
            out.append((r, cov))
    return out


# 子串腿每一步从全文索引取回、再按子串核对的行数上限。与标识符腿每片段的取数同量级。
LITERAL_INDEX_LIMIT = 200


async def _literal_leg(driver, query: str, known: list[str],
                       limit: int) -> tuple[set[str], list[dict], list[str]]:
    """字面命中，返回 (known 里字面命中的 fact, 补入的新行, 用上的别名规则)。

    步骤与原来一样：整句 → bounded_terms 全词 → 别名扩展，前一步有命中就不往下走（别名逐条累加）。
    原来每一步都是 toLower(e.fact) CONTAINS 扫全部 17 万条边，单步约 1.1 s，一次检索一到两步，
    是 /api/search 最慢、最让 NAS 发热的地方。现在「有没有命中」只看两处，都不扫图：
    known（语义池 + 标识符腿的候选）在 Python 里判；新候选走全文索引取 LITERAL_INDEX_LIMIT 行再核。
    索引只能前缀匹配（见 literal_fulltext_query），落在汉字串中间的中文词补不进新候选，只能给
    known 提权。离线 231 条评测（T-0343）：补入对 top-10 零贡献，起作用的只有给语义候选提权。
    """
    async def check(terms: tuple[str, ...], taken: set[str]) -> tuple[set[str], list[dict]]:
        hits = {fact for fact in known if contains_all_terms(fact, terms)}
        rows: list[dict] = []
        ftq = literal_fulltext_query(terms)
        if not ftq:
            return hits, rows
        index_rows, _, _ = await driver.execute_query(
            "CALL db.idx.fulltext.queryRelationships('RELATES_TO', $ftq) "
            "YIELD relationship AS e, score WITH e, score ORDER BY score DESC LIMIT $lim "
            "RETURN e.fact AS fact, startNode(e).uuid AS su, endNode(e).uuid AS tu, "
            "e.valid_at AS va, e.invalid_at AS ia, e.expired_at AS xa, "
            "e.created_at AS ca, e.episodes AS eps",
            ftq=ftq, lim=LITERAL_INDEX_LIMIT)
        for r in index_rows:
            fact = r.get("fact")
            if not fact or not contains_all_terms(fact, terms):
                continue
            if fact in known_set:
                hits.add(fact)
            elif fact not in taken and len(rows) < limit:
                taken.add(fact)
                rows.append(r)
        return hits, rows

    known_set = set(known)
    steps = [(query.lower(),)]
    terms = bounded_terms(query)
    if terms:
        steps.append(terms)
    for step_terms in steps:
        hits, rows = await check(step_terms, set())
        if hits or rows:
            return hits, rows, []
    hit_known: set[str] = set()
    new_rows: list[dict] = []
    applied: list[str] = []
    taken: set[str] = set()
    for alias in query_aliases(query):
        hits, rows = await check(alias.expand_terms, taken)
        if hits or rows:
            hit_known |= hits
            new_rows.extend(rows)
            applied.append(alias.rule_id)
    return hit_known, new_rows, applied


async def search(request: Request) -> JSONResponse:
    query = (request.query_params.get("q") or "").strip()
    if not query:
        return JSONResponse(
            {"status": "error", "code": "bad_request", "message": "missing query param 'q'"},
            status_code=400,
        )
    try:
        num_results = min(int(request.query_params.get("num_results", "10")), 30)
    except (TypeError, ValueError):
        num_results = 10
    # 可选 facet 过滤(track① 一等字段):按 episode 的 origin_project/kind/durability 筛。
    f_project = (request.query_params.get("project") or "").strip()
    f_kind = (request.query_params.get("kind") or "").strip()
    f_durability = (request.query_params.get("durability") or "").strip()
    include_boundaries = (
        (request.query_params.get("boundaries") or "").strip().lower()
        in ("1", "true", "yes")
    )

    driver = get_status_driver()
    pool = min(num_results * 4, 60)

    # —— 语义腿(主序):graphiti cosine 向量检索。亚秒级(本地 fastembed)。失败则回退。
    cand: dict[str, dict] = {}   # fact → 候选(去重合并两腿)
    sem_ok = False
    try:
        g = await get_graphiti()
        sem_edges = await search_edges_semantic(g, query, pool)
        for rank, e in enumerate(sem_edges):
            if not e.fact:
                continue
            cand[e.fact] = {
                "fact": e.fact,
                "source_node_uuid": str(e.source_node_uuid),
                "target_node_uuid": str(e.target_node_uuid),
                "valid_at": e.valid_at.isoformat() if e.valid_at else None,
                "invalid_at": e.invalid_at.isoformat() if e.invalid_at else None,
                "expired_at": e.expired_at.isoformat() if e.expired_at else None,
                "created_at": e.created_at.isoformat() if e.created_at else None,
                # 边自己的背书。原来合并后按 fact 再查一次（e.fact IN $facts 没有索引，
                # 每次检索扫全图 0.3–0.4 s）；语义腿返回的边本来就带 episodes。
                "episodes": [str(u) for u in (getattr(e, "episodes", None) or [])],
                "sem": 1.0 - rank / max(len(sem_edges), 1),   # 排名转分
                "exact": False,
            }
        sem_ok = True
    except Exception:  # noqa: BLE001 — 语义腿失败不致命,靠子串腿兜底(保探针可用)
        logger.exception("[search] semantic leg failed for q=%r; falling back to substring", query)

    # —— 标识符腿：中文问句里夹的英文标识符单独命中，按覆盖度提权 / 补入新候选。
    try:
        for r, cov in await _ident_leg(driver, query, 100):
            fact = r.get("fact")
            if fact in cand:
                cand[fact]["ident"] = max(cand[fact].get("ident", 0.0), cov)
            else:
                cand[fact] = {
                    "fact": fact, "source_node_uuid": str(r.get("su")),
                    "target_node_uuid": str(r.get("tu")), "valid_at": r.get("va"),
                    "invalid_at": r.get("ia"), "expired_at": r.get("xa"),
                    "created_at": r.get("ca"),
                    "episodes": [str(u) for u in (r.get("eps") or [])],
                    "sem": 0.0, "exact": False, "ident": cov,
                }
    except Exception:  # noqa: BLE001 — 失败只少一条腿，不影响语义/子串结果
        logger.exception("[search] ident leg failed for q=%r", query)

    # —— 子串腿：字面命中（高精度），给已有候选提权 / 经全文索引补入新候选。不扫全图，见 _literal_leg。
    applied_aliases: list[str] = []
    try:
        exact_facts, exact_rows, applied_aliases = await _literal_leg(
            driver, query, list(cand), pool)
        for fact in exact_facts:
            cand[fact]["exact"] = True
        for r in exact_rows:
            cand[r["fact"]] = {
                "fact": r["fact"], "source_node_uuid": str(r.get("su")),
                "target_node_uuid": str(r.get("tu")), "valid_at": r.get("va"),
                "invalid_at": r.get("ia"), "expired_at": r.get("xa"),
                "created_at": r.get("ca"),
                "episodes": [str(u) for u in (r.get("eps") or [])],
                "sem": 0.0, "exact": True,
            }
    except Exception:  # noqa: BLE001
        logger.exception("[search] substring leg failed for q=%r", query)

    if not cand:
        return JSONResponse({"status": "ok", "query": query,
                             "mode": "hybrid" if sem_ok else "substring_fallback",
                             "query_expansions": applied_aliases, "results": []})

    # —— 拉候选涉及的 episode 属性,供多因子排序 + facet 过滤 ——
    all_eps = sorted({u for c in cand.values() for u in c["episodes"]})
    attr: dict[str, dict] = {}
    if all_eps:
        try:
            arows, _, _ = await driver.execute_query(
                "MATCH (ep:Episodic) WHERE ep.uuid IN $u RETURN ep.uuid AS u, "
                "coalesce(ep.provenance,'') AS prov, coalesce(ep.durability,'') AS dur, "
                "coalesce(ep.verified,false) AS ver, coalesce(ep.usage_count,0) AS uc, "
                "coalesce(ep.kind,'') AS kind, coalesce(ep.origin_project,'') AS proj, "
                "coalesce(ep.archived,false) AS arch, coalesce(ep.name,'') AS nm, "
                "coalesce(ep.reference_time, ep.created_at, '') AS ref",
                u=all_eps)
            for r in arows:
                attr[str(r.get("u"))] = {"prov": r.get("prov"), "dur": r.get("dur"),
                                         "ver": bool(r.get("ver")), "uc": int(r.get("uc") or 0),
                                         "kind": r.get("kind"), "proj": r.get("proj"),
                                         "arch": bool(r.get("arch")), "ref": r.get("ref") or "",
                                         "nm": r.get("nm") or ""}
        except Exception:  # noqa: BLE001
            attr = {}

    def agg(c):
        backing = [attr[u] for u in c["episodes"] if u in attr]
        # 退休生效:被归档的 episode 不作背书;fact 若只由已归档 episode 支撑则整体退休
        eps = [a for a in backing if not a["arch"]]
        if backing and not eps:
            return None  # 全部背书已退休 → 该 fact 不再召回
        # internal 若有任一亲历背书;external 仅当全部背书都是 external
        external = bool(eps) and all(a["prov"].startswith("external") for a in eps)
        stale = bool(eps) and all(a["dur"] == "time-bound" for a in eps)
        verified = any(a["ver"] for a in eps)
        usage = max((a["uc"] for a in eps), default=0)
        newest_ref = max((a["ref"] for a in eps if a["ref"]), default="")  # 最新背书时间
        return eps, external, stale, verified, usage, newest_ref

    scored = []
    for c in cand.values():
        agged = agg(c)
        if agged is None:        # fact 的背书全被退休 → 不召回
            continue
        eps, external, stale, verified, usage, newest_ref = agged
        # facet 过滤:任一背书 episode 命中即保留(命中不了直接丢)
        if f_project and not any(a["proj"] == f_project for a in eps):
            continue
        if f_kind and not any(a["kind"] == f_kind for a in eps):
            continue
        if f_durability and not any(a["dur"] == f_durability for a in eps):
            continue
        # 相关性(语义)为主;来源/时效/验证/使用是**次级加减 nudge**,不做大乘子——
        # 否则把相关但 external 的结果踢出 top-k,反伤召回(实测 ×0.35 会掉召回)。
        score = c["sem"] + (0.15 if c["exact"] else 0.0)      # 语义分 + 精确命中小提权
        score += IDENT_WEIGHT * c.get("ident", 0.0)           # 标识符覆盖度（0 或 ≥ 门槛）
        if external:
            score -= 0.12                                     # external 温和沉底(不吃相关性)
        if stale:
            score -= 0.08                                     # 过期(time-bound)轻沉
        if verified:
            score += 0.08                                     # 已验证轻提
        score += min(usage, 10) * 0.01                        # 使用量 Lindy 轻推(有界)
        # 新鲜度 nudge:主要给"相似/同主题"里较新者小幅优先(旧版不冒充当前),
        # 不惩罚好的老 evergreen——只近30天小提、超1年微降,幅度小于语义主项。
        if newest_ref:
            try:
                age_d = (datetime.now(tz=timezone.utc)
                         - datetime.fromisoformat(newest_ref.replace("Z", "+00:00"))).days
                if age_d <= 30:
                    score += 0.05
                elif age_d > 365:
                    score -= 0.03
            except Exception:
                pass
        c["provenance"] = "external" if external else "internal"
        c["score"] = round(score, 4)
        # 保留活背书 uuid,供命中后 bump + verbose 报告用(返回前再剥掉)
        c["_eps_live"] = [u for u in c["episodes"] if u in attr and not attr[u]["arch"]] \
            or c["episodes"]
        c.pop("episodes", None); c.pop("sem", None); c.pop("exact", None); c.pop("ident", None)
        scored.append(c)

    scored.sort(key=lambda r: -r["score"])
    top = scored[:num_results]

    # —— 检索即使用:命中即 bump 背书 episode 的 usage_count(2026-07-24 起,
    # MCP/HTTP 检索计入使用度量,不再只有 PUSH hook)。bump=0 关闭(eval 工具用,
    # 免评估跑分污染统计)。只加计数,不进排序权重(防刷分回路)。
    do_bump = (request.query_params.get("bump", "1") or "").lower() not in ("0", "false", "no", "")
    if do_bump and top:
        bump_eps = sorted({u for c in top for u in (c.get("_eps_live") or [])})
        if bump_eps:
            try:
                await driver.execute_query(
                    "MATCH (ep:Episodic) WHERE ep.uuid IN $u "
                    "SET ep.usage_count = coalesce(ep.usage_count,0)+1, "
                    "    ep.retrieval_count = coalesce(ep.retrieval_count,0)+1, "
                    "    ep.last_used_at = $now",
                    u=bump_eps, now=datetime.now(tz=timezone.utc).isoformat())
            except Exception as exc:  # noqa: BLE001 — 计数失败不影响检索
                logger.warning("[search] retrieval bump failed: %s", exc)

    # verbose=1:附带背书 episode 元数据(kg-use skill 的使用报告要 name/verified 等)
    verbose = (request.query_params.get("verbose", "") or "").lower() in ("1", "true", "yes")
    for c in top:
        if include_boundaries:
            c["episode_uuids"] = bounded_search_episode_uuids(c)
        if verbose:
            c["backing"] = [{"name": attr[u]["nm"], "kind": attr[u]["kind"],
                             "durability": attr[u]["dur"], "verified": attr[u]["ver"],
                             "provenance": attr[u]["prov"], "project": attr[u]["proj"]}
                            for u in (c.get("_eps_live") or []) if u in attr]
        c.pop("_eps_live", None)
    return JSONResponse({"status": "ok", "query": query,
                         "mode": "hybrid" if sem_ok else "substring_fallback",
                         "query_expansions": applied_aliases, "results": top})


# ---------------------------------------------------------------------------
# Canonical capsule ranking config (DESIGN: PUSH-hook relevance, not coincidence)
#
# Scope is a SOFT routing prior, not a hard partition — the cross-tool/-device/
# -session commons stays a single pool. A capsule is eligible in a session if it
# is `global` (relevant everywhere), mentions the cwd keyword, or is explicitly
# scoped to that project. `global` capsules compete in EVERY session; that is
# what preserves公共性 (cross-* sharing). usage_count is used ONLY inverted, as
# a bounded exploration term, so popular capsules can't crowd out the long tail
# (anti rich-get-richer).
#
# CANONICAL_SCOPE is a built-in fallback so scoping works with ZERO DB migration
# (FalkorDB is NAS-localhost-only; no remote write path). A node's own `n.scope`
# property, once set by tools/ingest_canonical_docs.py, takes precedence.
DEFAULT_SCOPE = "global"
SCOPE_MATCH_BONUS = 0.5      # capsule scoped to the current project
SCOPE_OTHER_PENALTY = -0.3   # capsule scoped to a *different* project (soft, not excluded)
EXPLORE_C = 1.0              # UCB exploration coefficient (bounded to 1 reserved slot)
CANONICAL_SCOPE = {
    # kg-hub internal docs — only inject when actually working on kg-hub
    "kg-hub-canonical-DESIGN": "project:kg-hub",
    "kg-hub-canonical-ROADMAP": "project:kg-hub",
    "kg-hub-canonical-PHASE-3-REPORT": "project:kg-hub",
    "kg-hub-canonical-OBSERVATION-PHASE": "project:kg-hub",
    "kg-hub-canonical-INCIDENT-RETRO": "project:kg-hub",
    "kg-hub-canonical-NOTIFICATION": "project:kg-hub",
    # cross-tool / cross-device commons — relevant in any session, any tool
    "kg-hub-canonical-ONBOARDING": "global",
    "kg-hub-canonical-INTEGRATION-GUIDE": "global",
    "kg-hub-canonical-AGENT-TOOL-DISCOVERY": "global",
}


# ---------- G5 交付分层 + G6-lite 使用度量（0.4 层③；delivery_replay 已离线验证）----------
# 对「按 score 排 Episodic」的交付面（canonical_context pass-2 填位 / episode_search）做
# type 软加权 + 探索地板：知识型上浮、操作型降权但保留 1 席。config `delivery_tiering.enabled`
# 门控，默认 false=inert（行为与今日一致）。config baked，flip 需 rebuild。
_DT_TYPE_RE = re.compile(r"type=(\S+)")
_DT_KNOWLEDGE = {"decision", "security_note", "security_alert"}
_DT_OPERATIONAL = {"bugfix", "change", "feature", "refactor"}


def _load_delivery_tiering() -> dict:
    try:
        p = Path(__file__).resolve().parent / "config" / "ingest_filter.json"
        return json.loads(p.read_text()).get("delivery_tiering", {}) or {}
    except Exception:
        return {}


_DELIVERY = _load_delivery_tiering()  # cached at import（config baked，重启即重读）


def _ep_type(source_description: str) -> str:
    m = _DT_TYPE_RE.search(source_description or "")
    return m.group(1) if m else "?"


def _tier_weight(typ: str) -> float:
    return float((_DELIVERY.get("weights") or {}).get(typ, 1.0))


def _tiered_rerank(items: list, n: int) -> list:
    """items: dicts 含 'score' + 'source'(=source_description)。enabled=false 时纯按 score 取
    top-n（与今日一致）。enabled=true：score×type权重 重排 + 1 席操作型探索地板（只牺牲最低分
    非知识型，绝不牺牲知识型；全知识型不强插）。逻辑镜像 tools/delivery_replay.py。"""
    for it in items:
        it["_type"] = _ep_type(it.get("source") or "")
    if not _DELIVERY.get("enabled"):
        return sorted(items, key=lambda r: -(r.get("score") or 0))[:n]
    for it in items:
        it["_tscore"] = float(it.get("score") or 0) * _tier_weight(it["_type"])
    ranked = sorted(items, key=lambda x: -x["_tscore"])
    picked = ranked[:n]
    if n <= 0 or any(c["_type"] in _DT_OPERATIONAL for c in picked):
        return picked
    rest_ops = [c for c in ranked[n:] if c["_type"] in _DT_OPERATIONAL]
    non_know = [c for c in picked if c["_type"] not in _DT_KNOWLEDGE]
    if rest_ops and non_know:
        drop = min(non_know, key=lambda c: c["_tscore"])
        picked = [c for c in picked if c is not drop] + [rest_ops[0]]
    return picked


def _log_delivery(endpoint: str, kw: str, picked: list) -> None:
    """G6-lite：把每次注入/搜索的命中(name+type+是否tiered)追加到 /backup 卷。绝不因日志失败影响交付。"""
    try:
        rec = {
            "ts": datetime.now(tz=timezone.utc).isoformat(),
            "endpoint": endpoint, "kw": kw, "tiering": bool(_DELIVERY.get("enabled")),
            "picked": [{"name": p.get("name"),
                        "type": p.get("_type") or _ep_type(p.get("source") or "")}
                       for p in picked],
        }
        path = os.environ.get("KG_HUB_DELIVERY_LOG", "/backup/delivery-hits.jsonl")
        with open(path, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _latest_per_name(rows) -> list:
    """同名 Episodic 只留 created_at 最新的一个。

    tools/ingest_canonical_docs.py 重新入库时 add_episode 新建节点、旧版不归档，
    同一篇胶囊会有多个未归档版本：不去重就会同时注入新旧两版、占掉两个名额。
    """
    latest: dict = {}
    for row in rows:
        nm = row.get("name")
        cur = latest.get(nm)
        if cur is None or str(row.get("created_at") or "") > str(cur.get("created_at") or ""):
            latest[nm] = row
    return list(latest.values())


async def canonical_context(request: Request) -> JSONResponse:
    """GET /api/canonical_context?kw=<keyword>&top_n=3&bump=1

    Server-side replacement for kg_push_hook.py's old direct-FalkorDB
    read+bump. Runs the two-pass canonical/fulltext retrieval, ranks
    (canonical first), and — when bump=1 — increments usage_count +
    last_used_at on the picked episodes, all on localhost FalkorDB.

    Why: after the NAS migration the SessionStart hook's cross-network
    FalkorDB write (1s fail-fast) was silently dropped, so usage_count
    stopped accumulating and the direct read drifted to ~3.6s (close to the
    5s hook timeout). Moving read+bump here makes the hook a single tolerant
    HTTP round-trip; the bump is now reliable because server↔falkordb is local.
    """
    kw = (request.query_params.get("kw") or "").strip()
    if not kw:
        return JSONResponse(
            {"status": "error", "code": "bad_request", "message": "missing query param 'kw'"},
            status_code=400,
        )
    try:
        top_n = min(max(int(request.query_params.get("top_n", "3")), 1), 10)
    except (TypeError, ValueError):
        top_n = 3
    bump = (request.query_params.get("bump", "1") or "").lower() not in ("0", "false", "no", "")
    tool = (request.query_params.get("tool") or "").strip()[:32]  # which tool pulled (claude/cursor/codex/…)
    EXCERPT_CAP = 2000  # hook only excerpts ~400 chars; cap payload size

    driver = get_status_driver()
    if plan_b.MODE == "active":
        try:
            return await plan_b.canonical(driver, kw, top_n, INGEST_BACKUP_PATH)
        except Exception:
            return plan_b.error("canonical_unavailable", 503)
    rows: list[dict] = []
    seen: set[str] = set()

    # Pass 1: rank the canonical capsule set by real relevance + scope prior,
    # with a single bounded exploration slot. Replaces the old flat score=100,
    # which made every canonical a tie broken by insertion order + top_n cut —
    # i.e. selection-by-coincidence (see capsule-usage-audit-2026-06-18).
    proj_scope = f"project:{kw}"
    kw_lc = kw.lower()
    cand: list[dict] = []
    try:
        r1, _, _ = await driver.execute_query(
            # G3: 排除归档胶囊（如 INCIDENT-RETRO），不再进 canonical 注入候选
            "MATCH (n:Episodic) WHERE n.name STARTS WITH 'kg-hub-canonical' "
            "AND NOT coalesce(n.archived, false) "
            "RETURN n.name AS name, n.uuid AS uuid, n.content AS content, "
            "       n.source_description AS source, "
            "       coalesce(n.usage_count, 0) AS uc, n.scope AS scope, "
            "       n.created_at AS created_at",
        )
        for row in _latest_per_name(r1):
            nm = row.get("name")
            content = row.get("content") or ""
            scope = row.get("scope") or CANONICAL_SCOPE.get(nm, DEFAULT_SCOPE)
            hits = content.lower().count(kw_lc)
            # Eligibility: global (everywhere) OR mentions cwd OR this project.
            if not (scope == "global" or hits > 0 or scope == proj_scope):
                continue
            if scope == proj_scope:
                bonus = SCOPE_MATCH_BONUS
            elif scope.startswith("project:"):
                bonus = SCOPE_OTHER_PENALTY
            else:  # global
                bonus = 0.0
            cand.append({
                "name": nm,
                "uuid": row.get("uuid"),
                "content": content[:EXCERPT_CAP],
                "source": row.get("source") or "",
                "is_canonical": True,
                "uc": int(row.get("uc") or 0),
                "relscore": math.log1p(hits) + bonus,
            })
            seen.add(nm)
    except Exception as exc:
        logger.warning("[canonical_context] canonical pass failed for kw=%r: %s", kw, exc)

    # Select: relevance fills all but the last slot; the final slot is reserved
    # for the most under-exposed eligible capsule (deterministic UCB) so the
    # long tail and newly-added capsules can't be permanently starved.
    # Primary: relevance. Tie-break: lower usage first, so equally-relevant
    # capsules rotate through the relevance slots too (not just the explore
    # slot) — otherwise an incumbent with high usage keeps an arbitrary tie.
    cand.sort(key=lambda r: (-r["relscore"], r["uc"]))
    if len(cand) > top_n and top_n >= 2:
        picked_canon = cand[:top_n - 1]
        rest = cand[top_n - 1:]
        T = sum(c["uc"] for c in cand) + 1
        picked_canon.append(
            max(rest, key=lambda r: EXPLORE_C * math.sqrt(math.log(T + 1) / (r["uc"] + 1)))
        )
    else:
        picked_canon = cand[:top_n]
    for c in picked_canon:
        c["score"] = round(c["relscore"], 3)  # display/back-compat field
    rows.extend(picked_canon)

    # Pass 2: general fulltext over Episodic to fill remaining slots.
    if len(rows) < top_n:
        try:
            r2, _, _ = await driver.execute_query(
                "CALL db.idx.fulltext.queryNodes('Episodic', $q) YIELD node, score "
                "WHERE NOT node.name IN $exclude AND NOT coalesce(node.archived, false) "
                "RETURN node.name AS name, node.uuid AS uuid, node.content AS content, "
                "       node.source_description AS source, score AS score "
                "ORDER BY score DESC LIMIT $lim",
                q=kw,
                exclude=list(seen),
                lim=(top_n - len(rows)) * 3,
            )
            for row in r2:
                nm = row.get("name")
                if nm in seen:  # 同名多版本只取得分最高的那个
                    continue
                seen.add(nm)
                rows.append({
                    "name": nm,
                    "uuid": row.get("uuid"),
                    "content": (row.get("content") or "")[:EXCERPT_CAP],
                    "source": row.get("source") or "",
                    "score": float(row.get("score") or 0),
                    "is_canonical": bool(nm and nm.startswith("kg-hub-canonical-")),
                })
        except Exception as exc:
            logger.warning("[canonical_context] pass2 failed for q=%r: %s", kw, exc)

    # rank_and_pick: canonical first (already relevance-ranked + exploration-
    # padded above, so keep that order), then fulltext others by score.
    canonical = [r for r in rows if r["is_canonical"]]
    others_all = [r for r in rows if not r["is_canonical"]]
    picked = canonical[:top_n]
    if len(picked) < top_n:
        # G5 交付分层：type-weighted 重排 others 填位（enabled=false 时等价原按 score 取）
        picked.extend(_tiered_rerank(others_all, top_n - len(picked)))
    _log_delivery("canonical_context", kw, picked)  # G6-lite：记录本次注入命中

    bumped = 0
    if bump and picked:
        try:
            br, _, _ = await driver.execute_query(
                # 按 uuid 记：按 name 会把同名的历史版本一起 +1（2026-10-22 实测
                # 9 篇胶囊有 19 个未归档节点，一次注入 DESIGN 记 4 次）。
                "MATCH (n:Episodic) WHERE n.uuid IN $uuids "
                "SET n.usage_count = coalesce(n.usage_count, 0) + 1, "
                "    n.last_used_at = $now "
                "RETURN count(n) AS c",
                uuids=[p["uuid"] for p in picked if p.get("uuid")],
                now=datetime.now(tz=timezone.utc).isoformat(),
            )
            if br:
                bumped = int(br[0].get("c") or 0)
        except Exception as exc:
            logger.warning("[canonical_context] usage bump failed: %s", exc)
        # Per-tool injection tally — which tool is actually pulling kg-hub.
        if tool:
            try:
                await driver.execute_query(
                    "MERGE (t:ToolStat {tool: $tool}) "
                    "SET t.injections = coalesce(t.injections, 0) + 1, t.last_at = $now",
                    tool=tool, now=datetime.now(tz=timezone.utc).isoformat())
            except Exception as exc:
                logger.warning("[canonical_context] tool stat failed: %s", exc)

    return JSONResponse({
        "status": "ok",
        "keyword": kw,
        "bumped": bumped,
        "picked": picked,
    })


async def usage_ranking(request: Request) -> JSONResponse:
    """GET /api/usage_ranking?top_n=10

    Server-side usage-count ranking (the Lindy / implicit-feedback signal the
    PUSH hook produces by bumping `usage_count` on injected canonical episodes).
    Returns three rankings + summary stats as JSON, computed on localhost
    FalkorDB. `tools/usage_ranking.py` fetches this over HTTP and renders the
    markdown report — replacing its old direct-FalkorDB connection, which the
    Mac can no longer reach after the NAS migration (falkordb binds localhost
    only). Same lesson as the push hook: reads/writes收敛到与图同机的 server。
    """
    try:
        top_n = min(max(int(request.query_params.get("top_n", "10")), 1), 50)
    except (TypeError, ValueError):
        top_n = 10
    driver = get_status_driver()

    async def q(cypher, **params):
        rows, _, _ = await driver.execute_query(cypher, **params)
        return rows

    try:
        r = await q(
            "MATCH (n:Episodic) WHERE n.name STARTS WITH 'kg-hub-canonical' "
            "AND coalesce(n.usage_count, 0) > 0 "
            "RETURN n.name AS name, coalesce(n.usage_count, 0) AS uc, n.last_used_at AS last "
            "ORDER BY uc DESC LIMIT $n", n=top_n)
        top_canonical = [{"name": x.get("name"), "usage_count": int(x.get("uc") or 0),
                          "last_used_at": x.get("last")} for x in r]

        r = await q(
            "MATCH (n:Episodic) WHERE NOT (n.name STARTS WITH 'kg-hub-canonical') "
            "AND coalesce(n.usage_count, 0) > 0 "
            "RETURN n.name AS name, coalesce(n.usage_count, 0) AS uc, "
            "substring(coalesce(n.content, ''), 0, 4000) AS detail "
            "ORDER BY uc DESC LIMIT $n", n=top_n)
        promote = [{"name": x.get("name"), "usage_count": int(x.get("uc") or 0),
                    "preview": (x.get("detail") or "").strip().replace("\n", " ")[:90],
                    "detail": x.get("detail") or ""} for x in r]

        r = await q(
            "MATCH (n:Episodic) WHERE n.name STARTS WITH 'kg-hub-canonical' "
            "AND coalesce(n.usage_count, 0) = 0 "
            "RETURN n.name AS name, n.created_at AS created "
            "ORDER BY n.created_at LIMIT $n", n=top_n)
        demote = [{"name": x.get("name"), "created_at": x.get("created")} for x in r]

        r = await q(
            "MATCH (n:Episodic) RETURN count(n) AS total, "
            "sum(coalesce(n.usage_count, 0)) AS total_usage, "
            "sum(CASE WHEN coalesce(n.usage_count, 0) > 0 THEN 1 ELSE 0 END) AS used_count")
        row = r[0] if r else {}
        rc = await q(
            "MATCH (n:Episodic) WHERE n.name STARTS WITH 'kg-hub-canonical' "
            "RETURN count(n) AS total, sum(coalesce(n.usage_count, 0)) AS used")
        crow = rc[0] if rc else {}
        stats = {
            "total_episodes": int(row.get("total") or 0),
            "total_usage_events": int(row.get("total_usage") or 0),
            "episodes_with_usage": int(row.get("used_count") or 0),
            "canonical_total": int(crow.get("total") or 0),
            "canonical_total_usage": int(crow.get("used") or 0),
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("[usage_ranking] query failed")
        return JSONResponse(
            {"status": "error", "message": f"{type(exc).__name__}: {exc}"}, status_code=500
        )

    return JSONResponse({
        "status": "ok",
        "stats": stats,
        "top_canonical": top_canonical,
        "promote": promote,
        "demote": demote,
    })


async def stats(request: Request) -> JSONResponse:
    """GET /api/stats — entity/edge/episode counts (NAS-local read for kg_stats)."""
    driver = get_status_driver()

    async def c(cypher):
        rows, _, _ = await driver.execute_query(cypher)
        return rows

    ent = await c("MATCH (n:Entity) RETURN count(n) AS c")
    edg = await c("MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity) RETURN count(e) AS c")
    epi = await c("MATCH (n:Episodic) RETURN count(n) AS c")
    return JSONResponse({
        "status": "ok",
        "entities": int(ent[0]["c"]) if ent else 0,
        "edges": int(edg[0]["c"]) if edg else 0,
        "episodes": int(epi[0]["c"]) if epi else 0,
    })


_EPISODE_PREVIEW_DEFAULT_CHARS = 600
_EPISODE_PREVIEW_MAX_CHARS = 8000
_EPISODE_FETCH_DEFAULT_CHARS = 32_000
_EPISODE_FETCH_MAX_CHARS = 64_000
_EPISODE_FETCH_CANDIDATE_ROWS = 10


def bounded_int_param(raw: object, default: int, low: int, high: int) -> int:
    """Parse an optional integer query param, clamping into [low, high]; garbage → default."""
    try:
        value = int(str(raw).strip()) if raw not in (None, "") else default
    except (TypeError, ValueError):
        value = default
    return min(max(value, low), high)


def episode_preview_payload(item: dict, preview_chars: int) -> dict:
    """One episode_search result row. Callers that pass no preview_chars keep the 600-char contract."""
    content = item.get("content") or ""
    limit = bounded_int_param(preview_chars, _EPISODE_PREVIEW_DEFAULT_CHARS, 1, _EPISODE_PREVIEW_MAX_CHARS)
    return {
        "name": item.get("name"),
        "source": item.get("source"),
        "score": item.get("score"),
        "uuid": item.get("uuid"),
        "body_preview": content[:limit],
        "content_chars": len(content),
        "truncated": len(content) > limit,
    }


def episode_fetch_payload(rows: list[dict], max_chars: int) -> dict | None:
    """Pick the newest active row among same-name duplicates and bound its content.

    Episodic names repeat when the same document was ingested with and without a
    platform tag; the newest created_at wins and `duplicates` says how many we skipped.
    """
    candidates = [row for row in rows if isinstance(row, dict) and row.get("name")]
    if not candidates:
        return None
    candidates.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    chosen = candidates[0]
    content = chosen.get("content") or ""
    limit = bounded_int_param(max_chars, _EPISODE_FETCH_DEFAULT_CHARS, 1, _EPISODE_FETCH_MAX_CHARS)
    return {
        "status": "ok",
        "uuid": chosen.get("uuid"),
        "name": chosen.get("name"),
        "source": chosen.get("source"),
        "created_at": chosen.get("created_at"),
        "content": content[:limit],
        "content_chars": len(content),
        "truncated": len(content) > limit,
        "duplicates": len(candidates) - 1,
    }


async def episode_fetch(request: Request) -> JSONResponse:
    """GET /api/episode?name=|uuid=&max_chars= — one active episode's full content, read-only.

    No delivery log, no retrieval bump: this is the "open the source" step after a
    search already counted the delivery. Bounded by max_chars (default 32K, cap 64K).
    """
    name = (request.query_params.get("name") or "").strip()
    uuid_raw = (request.query_params.get("uuid") or "").strip()
    if not name and not uuid_raw:
        return JSONResponse({"status": "error", "code": "bad_request", "message": "missing name or uuid"},
                            status_code=400)
    if uuid_raw:
        try:
            uuid_raw = str(uuidlib.UUID(uuid_raw))
        except ValueError:
            return JSONResponse({"status": "error", "code": "bad_request", "message": "invalid uuid"},
                                status_code=400)
    max_chars = bounded_int_param(request.query_params.get("max_chars"),
                                  _EPISODE_FETCH_DEFAULT_CHARS, 1, _EPISODE_FETCH_MAX_CHARS)
    where = "n.uuid = $key" if uuid_raw else "n.name = $key"
    driver = get_status_driver()
    rows, _, _ = await driver.execute_query(
        "MATCH (n:Episodic) WHERE NOT coalesce(n.archived, false) AND " + where + " "
        "RETURN n.uuid AS uuid, n.name AS name, n.source_description AS source, "
        "n.content AS content, n.created_at AS created_at "
        f"LIMIT {_EPISODE_FETCH_CANDIDATE_ROWS}",
        key=uuid_raw or name,
    )
    payload = episode_fetch_payload([dict(r) for r in rows], max_chars)
    if payload is None:
        return JSONResponse({"status": "error", "code": "not_found", "message": "episode not found"},
                            status_code=404)
    return JSONResponse(payload)


async def episode_search(request: Request) -> JSONResponse:
    """GET /api/episode_search?q=&num_results=&preview_chars= — fulltext over Episodic (+ substring fallback)."""
    q = (request.query_params.get("q") or "").strip()
    if not q:
        return JSONResponse({"status": "error", "message": "missing q"}, status_code=400)
    try:
        lim = min(max(int(request.query_params.get("num_results", "5")), 1), 15)
    except (TypeError, ValueError):
        lim = 5
    # 默认仍是 600 字：mcp_server 和 tools 不传就不变。editorial 传 preview_chars 拿长预览。
    preview_chars = bounded_int_param(request.query_params.get("preview_chars"),
                                      _EPISODE_PREVIEW_DEFAULT_CHARS, 1, _EPISODE_PREVIEW_MAX_CHARS)
    driver = get_status_driver()
    # disabled 时 pool=lim（查询与今日字节一致，避免平局下返回不同子集）；enabled 时放大供重排
    pool = min(lim * 3, 45) if _DELIVERY.get("enabled") else lim
    rows = []
    applied_aliases: list[str] = []
    try:
        rows, _, _ = await driver.execute_query(
            "CALL db.idx.fulltext.queryNodes('Episodic', $q) YIELD node, score "
            "WHERE NOT coalesce(node.archived, false) "
            "RETURN node.name AS name, node.uuid AS uuid, node.content AS content, "
            "node.source_description AS source, score "
            f"ORDER BY score DESC LIMIT {pool}",
            q=q,
        )
    except Exception:
        rows = []
    # 中文必须走这条:FalkorDB fulltext 无 CJK 分词,中文查询**成功但返回 0 行**
    # (不抛异常),所以只在 except 里回退等于中文正文永远搜不到——中文分析型
    # 知识因此在图里不可达(2026-07-26 实测 q=公众号 → 0 条,正文明确含该词)。
    # 与 dashboard_knowledge 的处理保持一致(那里早有 `if not rows` 回退)。
    if not rows:
        rows, _, _ = await driver.execute_query(
            "MATCH (n:Episodic) WHERE (n.name CONTAINS $q OR n.content CONTAINS $q) "
            "AND NOT coalesce(n.archived, false) "
            "RETURN n.name AS name, n.uuid AS uuid, n.content AS content, "
            f"n.source_description AS source, 0.0 AS score LIMIT {pool}",
            q=q,
        )
    if not rows:
        terms = bounded_terms(q)
        if terms:
            clause, term_params = all_terms_clause(terms, ("n.name", "n.content"))
            rows, _, _ = await driver.execute_query(
                "MATCH (n:Episodic) WHERE NOT coalesce(n.archived, false) AND " + clause + " "
                "RETURN n.name AS name, n.uuid AS uuid, n.content AS content, "
                f"n.source_description AS source, 0.0 AS score LIMIT {pool}",
                **term_params,
            )
    if not rows:
        for alias in query_aliases(q):
            clause, term_params = all_terms_clause(alias.expand_terms, ("n.name", "n.content"))
            alias_rows, _, _ = await driver.execute_query(
                "MATCH (n:Episodic) WHERE NOT coalesce(n.archived, false) AND " + clause + " "
                "RETURN n.name AS name, n.uuid AS uuid, n.content AS content, "
                f"n.source_description AS source, 0.0 AS score LIMIT {pool}",
                **term_params,
            )
            if alias_rows:
                rows.extend(alias_rows)
                applied_aliases.append(alias.rule_id)
    items = [{"name": r.get("name"), "source": r.get("source"), "uuid": r.get("uuid"),
              "score": r.get("score"), "content": r.get("content")} for r in rows]
    items = _tiered_rerank(items, lim)          # G5：type-weighted（enabled=false 时等价原样）
    if plan_b.MODE != "active" and request.query_params.get("trial") != "1":
        _log_delivery("episode_search", q, items)   # G6-lite
    # 检索即使用:episode 全文被交付 = 实打实的取用(MCP kg_episode_search)。bump=0 关闭。
    do_bump = (request.query_params.get("bump", "1") or "").lower() not in ("0", "false", "no", "")
    names = [it.get("name") for it in items if it.get("name")]
    if do_bump and names and request.query_params.get("trial") != "1":
        try:
            await driver.execute_query(
                "MATCH (n:Episodic) WHERE n.name IN $names "
                "SET n.usage_count = coalesce(n.usage_count,0)+1, "
                "    n.retrieval_count = coalesce(n.retrieval_count,0)+1, "
                "    n.last_used_at = $now",
                names=names, now=datetime.now(tz=timezone.utc).isoformat())
        except Exception as exc:  # noqa: BLE001
            logger.warning("[episode_search] retrieval bump failed: %s", exc)
    results = [episode_preview_payload(it, preview_chars) for it in items]
    return JSONResponse({"status": "ok", "query_expansions": applied_aliases, "results": results})


_EPISODE_EXACT_MATCH_METHOD = "normalized_exact_substring"
_EPISODE_EXACT_MATCH_MIN = 48
_EPISODE_EXACT_MATCH_MAX = 240
_EPISODE_EXACT_MATCH_MAX_RESULTS = 2
_EPISODE_EXACT_MATCH_SCAN_LIMIT = _EPISODE_EXACT_MATCH_MAX_RESULTS + 1
_EPISODE_EXACT_MATCH_MAX_BODY_BYTES = 4096
# 条数上限只是防失控的护栏，内存由下面的总字符上限约束。原值 10_000 在 09-20 被
# 活跃 episode 自然增长越过，此后接口对每次请求都 503。2026-10-17 实测：活跃 19,992 条、
# 正文 3632 万字符，容器内全量拉取 + NFKC + 扫描约 0.9s（时限 6s）。按这个体量，
# 约 3.7 万条时总字符上限先触发，所以条数上限放到 50_000 不会放宽内存边界。
_EPISODE_EXACT_MATCH_MAX_ACTIVE_EPISODES = 50_000
_EPISODE_EXACT_MATCH_MAX_TOTAL_CONTENT_CHARS = 64 * 1024 * 1024
_EPISODE_EXACT_MATCH_MAX_SINGLE_CONTENT_CHARS = 256 * 1024
_EPISODE_EXACT_MATCH_QUERY_TIMEOUT_SECONDS = 5.0
_EPISODE_EXACT_MATCH_BODY_TIMEOUT_SECONDS = 1.0
_EPISODE_EXACT_MATCH_TOTAL_TIMEOUT_SECONDS = 6.0
_EPISODE_EXACT_MATCH_CONCURRENCY = 2
_episode_exact_match_semaphore = asyncio.Semaphore(_EPISODE_EXACT_MATCH_CONCURRENCY)
_episode_exact_match_executor = ThreadPoolExecutor(
    max_workers=_EPISODE_EXACT_MATCH_CONCURRENCY,
    thread_name_prefix="episode-exact-match",
)


class _EpisodeExactMatchDeadlineExceeded(Exception):
    pass


class _EpisodeExactMatchScanLimitExceeded(Exception):
    pass


class _EpisodeExactMatchIncompleteScan(Exception):
    pass


def _normalize_exact_match_text(value: str) -> str:
    """Apply deterministic Unicode/newline normalization without fuzzy matching."""
    return (
        unicodedata.normalize("NFKC", value)
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )


def _episode_exact_match_error(code: str, message: str, status_code: int) -> JSONResponse:
    return JSONResponse(
        {"status": "error", "code": code, "message": message},
        status_code=status_code,
    )


def _episode_exact_match_query_timeout_ms(deadline: float) -> int:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _EpisodeExactMatchDeadlineExceeded
    return max(
        1,
        min(int(_EPISODE_EXACT_MATCH_QUERY_TIMEOUT_SECONDS * 1000), int(remaining * 1000)),
    )


def _episode_exact_match_result_records(result) -> list[dict[str, object]]:
    header = [str(item[1]) for item in result.header]
    return [
        {
            field_name: row[index] if index < len(row) else None
            for index, field_name in enumerate(header)
        }
        for row in result.result_set
    ]


def _episode_exact_match_fetch_snapshot_with_query_sync(query_fn, deadline: float):
    stats_query = (
        "MATCH (n:Episodic) "
        "WHERE NOT coalesce(n.archived, false) "
        "AND n.uuid IS NOT NULL AND n.content IS NOT NULL "
        f"WITH n LIMIT {_EPISODE_EXACT_MATCH_MAX_ACTIVE_EPISODES + 1} "
        "RETURN count(n) AS active_count, "
        "       coalesce(sum(size(n.content)), 0) AS total_content_chars, "
        "       coalesce(max(size(n.content)), 0) AS max_content_chars"
    )
    stats_rows = query_fn(
        stats_query,
        _episode_exact_match_query_timeout_ms(deadline),
    )
    if len(stats_rows) != 1:
        raise _EpisodeExactMatchIncompleteScan
    stats = stats_rows[0]
    active_count = int(stats.get("active_count") or 0)
    total_content_chars = int(stats.get("total_content_chars") or 0)
    max_content_chars = int(stats.get("max_content_chars") or 0)
    if active_count < 0 or total_content_chars < 0 or max_content_chars < 0:
        raise _EpisodeExactMatchIncompleteScan
    if (
        active_count > _EPISODE_EXACT_MATCH_MAX_ACTIVE_EPISODES
        or total_content_chars > _EPISODE_EXACT_MATCH_MAX_TOTAL_CONTENT_CHARS
        or max_content_chars > _EPISODE_EXACT_MATCH_MAX_SINGLE_CONTENT_CHARS
    ):
        logger.warning(
            "[episode_exact_match] scan_limit_exceeded episodes=%d total_chars=%d max_chars=%d",
            active_count,
            total_content_chars,
            max_content_chars,
        )
        raise _EpisodeExactMatchScanLimitExceeded

    rows_query = (
        "MATCH (n:Episodic) "
        "WHERE NOT coalesce(n.archived, false) "
        "AND n.uuid IS NOT NULL AND n.content IS NOT NULL "
        "RETURN n.uuid AS episode_uuid, n.content AS content "
        f"ORDER BY episode_uuid LIMIT {_EPISODE_EXACT_MATCH_MAX_ACTIVE_EPISODES + 1}"
    )
    rows = query_fn(
        rows_query,
        _episode_exact_match_query_timeout_ms(deadline),
    )
    if time.monotonic() >= deadline:
        raise _EpisodeExactMatchDeadlineExceeded
    return active_count, total_content_chars, rows


def _episode_exact_match_fetch_snapshot_sync(deadline: float):
    """Run blocking FalkorDB reads in a worker thread with server-side timeouts."""
    client = SyncFalkorDB(
        host=FALKORDB_HOST,
        port=FALKORDB_PORT,
        password=os.environ.get("KG_HUB_FALKORDB_PASSWORD") or None,
        socket_connect_timeout=_EPISODE_EXACT_MATCH_QUERY_TIMEOUT_SECONDS,
        socket_timeout=_EPISODE_EXACT_MATCH_QUERY_TIMEOUT_SECONDS + 1.0,
    )
    try:
        graph = client.select_graph(FALKORDB_DATABASE)
        return _episode_exact_match_fetch_snapshot_with_query_sync(
            lambda query, timeout_ms: _episode_exact_match_result_records(
                graph.ro_query(query, timeout=timeout_ms)
            ),
            deadline,
        )
    finally:
        client.close()


def _episode_exact_match_worker(
    snippet: str,
    num_results: int,
    deadline: float,
) -> dict[str, object]:
    """Fetch, normalize, scan, and build the bounded response in one worker."""
    active_count, total_content_chars, rows = _episode_exact_match_fetch_snapshot_sync(
        deadline
    )
    if time.monotonic() >= deadline:
        raise _EpisodeExactMatchDeadlineExceeded
    matches: list[dict[str, str]] = []
    seen_uuids: set[str] = set()
    observed_total_chars = 0
    for row in rows:
        if time.monotonic() >= deadline:
            raise _EpisodeExactMatchDeadlineExceeded
        episode_uuid = str(row.get("episode_uuid") or "").strip()
        content = row.get("content")
        if not episode_uuid or episode_uuid in seen_uuids or not isinstance(content, str):
            logger.warning("[episode_exact_match] incomplete_scan invalid_row=true")
            raise _EpisodeExactMatchIncompleteScan
        seen_uuids.add(episode_uuid)
        content_chars = len(content)
        observed_total_chars += content_chars
        if (
            content_chars > _EPISODE_EXACT_MATCH_MAX_SINGLE_CONTENT_CHARS
            or observed_total_chars > _EPISODE_EXACT_MATCH_MAX_TOTAL_CONTENT_CHARS
        ):
            logger.warning("[episode_exact_match] scan_limit_exceeded during_scan=true")
            raise _EpisodeExactMatchScanLimitExceeded
        normalized_content = _normalize_exact_match_text(content)
        if time.monotonic() >= deadline:
            raise _EpisodeExactMatchDeadlineExceeded
        if snippet in normalized_content:
            matches.append({
                "episode_uuid": episode_uuid,
                "match_method": _EPISODE_EXACT_MATCH_METHOD,
            })

    if (
        len(rows) != active_count
        or len(seen_uuids) != active_count
        or observed_total_chars != total_content_chars
    ):
        logger.warning(
            "[episode_exact_match] incomplete_scan expected=%d observed=%d",
            active_count,
            len(rows),
        )
        raise _EpisodeExactMatchIncompleteScan

    count = len(matches)
    if time.monotonic() >= deadline:
        raise _EpisodeExactMatchDeadlineExceeded
    return {
        "status": "ok",
        "match_method": _EPISODE_EXACT_MATCH_METHOD,
        "count": count,
        "count_capped": count >= _EPISODE_EXACT_MATCH_SCAN_LIMIT,
        "ambiguous": count > 1,
        "results": matches[:num_results],
    }


def _episode_exact_match_release_on_worker_done(
    _future,
    loop: asyncio.AbstractEventLoop,
    semaphore: asyncio.Semaphore,
) -> None:
    """Release a permit on the owning event loop after the worker really exits."""
    try:
        loop.call_soon_threadsafe(semaphore.release)
    except RuntimeError:
        logger.warning("[episode_exact_match] permit_release_loop_closed=true")


def _episode_exact_match_consume_future_exception(future: asyncio.Future) -> None:
    """Observe a shielded worker failure after its caller timed out or cancelled."""
    try:
        future.exception()
    except (asyncio.CancelledError, Exception):
        pass


async def _episode_exact_match_read_body(request: Request) -> bytearray:
    raw_body = bytearray()
    async with asyncio.timeout(_EPISODE_EXACT_MATCH_BODY_TIMEOUT_SECONDS):
        async for chunk in request.stream():
            if len(raw_body) + len(chunk) > _EPISODE_EXACT_MATCH_MAX_BODY_BYTES:
                raise OverflowError
            raw_body.extend(chunk)
    return raw_body


async def episode_exact_match(request: Request) -> JSONResponse:
    """POST /api/episode_exact_match — strict, side-effect-free episode lookup.

    This endpoint intentionally does not call delivery logging or update retrieval
    counters. It returns only stable identifiers and match metadata.
    """
    deadline = time.monotonic() + _EPISODE_EXACT_MATCH_TOTAL_TIMEOUT_SECONDS
    content_length = request.headers.get("content-length", "")
    try:
        if content_length and int(content_length) > _EPISODE_EXACT_MATCH_MAX_BODY_BYTES:
            return _episode_exact_match_error(
                "payload_too_large", "request body too large", 413
            )
    except ValueError:
        return _episode_exact_match_error("bad_request", "invalid content length", 400)

    try:
        raw_body = await _episode_exact_match_read_body(request)
    except TimeoutError:
        return _episode_exact_match_error(
            "request_timeout", "request body timed out", 408
        )
    except OverflowError:
        return _episode_exact_match_error(
            "payload_too_large", "request body too large", 413
        )
    try:
        body = json.loads(raw_body)
    except Exception:
        return _episode_exact_match_error("bad_json", "invalid JSON body", 400)
    if not isinstance(body, dict):
        return _episode_exact_match_error("bad_schema", "JSON body must be an object", 400)

    unknown_fields = set(body) - {"snippet", "num_results"}
    if unknown_fields:
        return _episode_exact_match_error(
            "bad_schema", "only snippet and num_results are allowed", 400
        )
    snippet_raw = body.get("snippet")
    if not isinstance(snippet_raw, str):
        return _episode_exact_match_error("bad_schema", "snippet must be a string", 400)
    snippet = _normalize_exact_match_text(snippet_raw)
    if not (_EPISODE_EXACT_MATCH_MIN <= len(snippet) <= _EPISODE_EXACT_MATCH_MAX):
        return _episode_exact_match_error(
            "bad_schema",
            f"snippet length must be {_EPISODE_EXACT_MATCH_MIN}..{_EPISODE_EXACT_MATCH_MAX}",
            400,
        )
    if any(ord(char) < 32 and char not in "\t\n" for char in snippet):
        return _episode_exact_match_error(
            "bad_schema", "snippet contains unsupported control characters", 400
        )

    num_results = body.get("num_results", _EPISODE_EXACT_MATCH_MAX_RESULTS)
    if isinstance(num_results, bool) or not isinstance(num_results, int):
        return _episode_exact_match_error("bad_schema", "num_results must be 1 or 2", 400)
    if not 1 <= num_results <= _EPISODE_EXACT_MATCH_MAX_RESULTS:
        return _episode_exact_match_error("bad_schema", "num_results must be 1 or 2", 400)

    acquired = False
    worker_future = None
    loop = asyncio.get_running_loop()
    semaphore = _episode_exact_match_semaphore
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return _episode_exact_match_error(
            "deadline_exceeded", "episode exact match timed out", 503
        )
    acquire_timeout = min(0.1, remaining)
    acquire_is_deadline_bound = remaining <= 0.1
    try:
        await asyncio.wait_for(
            semaphore.acquire(),
            timeout=acquire_timeout,
        )
        acquired = True
    except TimeoutError:
        if acquire_is_deadline_bound:
            return _episode_exact_match_error(
                "deadline_exceeded", "episode exact match timed out", 503
            )
        return _episode_exact_match_error(
            "busy", "episode exact match temporarily busy", 503
        )

    try:
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _EpisodeExactMatchDeadlineExceeded
            worker_future = _episode_exact_match_executor.submit(
                _episode_exact_match_worker,
                snippet,
                num_results,
                deadline,
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _EpisodeExactMatchDeadlineExceeded
            async_worker_future = asyncio.wrap_future(worker_future, loop=loop)
            async_worker_future.add_done_callback(
                _episode_exact_match_consume_future_exception
            )
            response = await asyncio.wait_for(
                asyncio.shield(async_worker_future),
                timeout=remaining,
            )
        except TimeoutError:
            return _episode_exact_match_error(
                "deadline_exceeded", "episode exact match timed out", 503
            )
        except _EpisodeExactMatchDeadlineExceeded:
            return _episode_exact_match_error(
                "deadline_exceeded", "episode exact match timed out", 503
            )
        except _EpisodeExactMatchScanLimitExceeded:
            return _episode_exact_match_error(
                "scan_limit_exceeded", "episode exact match unavailable", 503
            )
        except _EpisodeExactMatchIncompleteScan:
            return _episode_exact_match_error(
                "incomplete_scan", "episode exact match unavailable", 503
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[episode_exact_match] database_error type=%s", type(exc).__name__
            )
            return _episode_exact_match_error(
                "database_error", "episode exact match unavailable", 503
            )
        logger.info(
            "[episode_exact_match] status=ok count=%d ambiguous=%s",
            response["count"],
            response["ambiguous"],
        )
        return JSONResponse(response)
    finally:
        if acquired:
            if worker_future is not None and not worker_future.done():
                def release_permit(future) -> None:
                    _episode_exact_match_release_on_worker_done(
                        future,
                        loop,
                        semaphore,
                    )

                worker_future.add_done_callback(release_permit)
            else:
                semaphore.release()


async def node_neighbors(request: Request) -> JSONResponse:
    """GET /api/node_neighbors?name=&limit= — fuzzy-match an Entity, return 1-hop neighbors."""
    name = (request.query_params.get("name") or "").strip()
    if not name:
        return JSONResponse({"status": "error", "message": "missing name"}, status_code=400)
    try:
        limit = min(max(int(request.query_params.get("limit", "20")), 1), 100)
    except (TypeError, ValueError):
        limit = 20
    driver = get_status_driver()
    m, _, _ = await driver.execute_query(
        "MATCH (n:Entity) WHERE n.name = $name OR n.name CONTAINS $name "
        "RETURN n.name AS name, labels(n) AS labels LIMIT 1",
        name=name,
    )
    if not m:
        return JSONResponse({"status": "ok", "matched_node": None, "labels": [], "neighbors": []})
    matched = m[0]["name"]
    labels = list(m[0].get("labels") or [])
    out_rows, _, _ = await driver.execute_query(
        "MATCH (a:Entity {name: $name})-[e:RELATES_TO]->(b:Entity) "
        "RETURN b.name AS name, e.name AS edge, e.fact AS fact LIMIT $lim",
        name=matched, lim=limit,
    )
    in_rows, _, _ = await driver.execute_query(
        "MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity {name: $name}) "
        "RETURN a.name AS name, e.name AS edge, e.fact AS fact LIMIT $lim",
        name=matched, lim=limit,
    )
    neighbors = ([{**r, "direction": "out"} for r in out_rows]
                 + [{**r, "direction": "in"} for r in in_rows])
    return JSONResponse({"status": "ok", "matched_node": matched, "labels": labels,
                         "neighbors": neighbors})


async def path_between(request: Request) -> JSONResponse:
    """GET /api/path_between?source=&target=&max_hops= — up to 3 paths between two entities."""
    src = (request.query_params.get("source") or "").strip()
    tgt = (request.query_params.get("target") or "").strip()
    if not src or not tgt:
        return JSONResponse({"status": "error", "message": "missing source/target"}, status_code=400)
    try:
        hops = min(max(int(request.query_params.get("max_hops", "4")), 1), 6)
    except (TypeError, ValueError):
        hops = 4
    driver = get_status_driver()
    rows, _, _ = await driver.execute_query(
        f"MATCH path = (a:Entity)-[:RELATES_TO*1..{hops}]->(b:Entity) "
        "WHERE a.name CONTAINS $src AND b.name CONTAINS $tgt "
        "RETURN [n IN nodes(path) | n.name] AS names LIMIT 3",
        src=src, tgt=tgt,
    )
    return JSONResponse({"status": "ok", "paths": [r["names"] for r in rows if r.get("names")]})


async def search_semantic(request: Request) -> JSONResponse:
    """GET /api/search_semantic?q=&num_results= — vector-only semantic edge search.

    The MCP kg_search tool calls this over one HTTP hop. Uses graphiti's edge
    search with cosine_similarity only (drops the slow bm25 fulltext leg), so it
    gives natural-language semantic recall without the CPU-pegging fulltext path.
    Runs on NAS-local FalkorDB. For literal keyword / liveness probes use /api/search.
    """
    q = (request.query_params.get("q") or "").strip()
    if not q:
        return JSONResponse({"status": "error", "message": "missing q"}, status_code=400)
    try:
        num = min(max(int(request.query_params.get("num_results", "10")), 1), 30)
    except (TypeError, ValueError):
        num = 10
    try:
        g = await get_graphiti()
        edges = await search_edges_semantic(g, q, num)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[search_semantic] failed for q=%r", q)
        return JSONResponse(
            {"status": "error", "message": f"{type(exc).__name__}: {exc}"}, status_code=500
        )
    out = [{
        "fact": e.fact,
        "source_node_uuid": str(e.source_node_uuid),
        "target_node_uuid": str(e.target_node_uuid),
        "valid_at": e.valid_at.isoformat() if e.valid_at else None,
        # graphiti 判定的失效（T-0281：误判多，只标注不过滤）
        "invalid_at": e.invalid_at.isoformat() if e.invalid_at else None,
        "expired_at": e.expired_at.isoformat() if e.expired_at else None,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    } for e in edges]
    # 检索即使用:bump 命中 fact 的背书 episode(MCP kg_search 的真实取用)。bump=0 关闭。
    do_bump = (request.query_params.get("bump", "1") or "").lower() not in ("0", "false", "no", "")
    facts = [o["fact"] for o in out if o.get("fact")]
    if do_bump and facts:
        try:
            driver = get_status_driver()
            await driver.execute_query(
                "MATCH ()-[e:RELATES_TO]->() WHERE e.fact IN $facts AND e.episodes IS NOT NULL "
                "UNWIND e.episodes AS epu "
                "MATCH (ep:Episodic {uuid: epu}) WHERE NOT coalesce(ep.archived, false) "
                "SET ep.usage_count = coalesce(ep.usage_count,0)+1, "
                "    ep.retrieval_count = coalesce(ep.retrieval_count,0)+1, "
                "    ep.last_used_at = $now",
                facts=facts, now=datetime.now(tz=timezone.utc).isoformat())
        except Exception as exc:  # noqa: BLE001
            logger.warning("[search_semantic] retrieval bump failed: %s", exc)
    return JSONResponse({"status": "ok", "query": q, "mode": "semantic_vector", "results": out})


# ---------- App ----------
# ---------- Report portal + dashboards (read-only, server-rendered) ----------
# 统一入口：所有看板/报表收拢到 /portal。新增报表 = 在 PORTAL_REPORTS 加一条
# {name,desc,url} + 写一个 /dashboard/* 处理器。数据服务端渲染进页面（免客户端
# 二次鉴权）；17171 仅绑 NAS loopback + tailscale。
PORTAL_REPORTS = [
    {"name": "注入胶囊看板", "desc": "canonical 注入胶囊(项目预热文档)曝光 + 各 cwd 下实时排序与注入。OpenClaw 知识胶囊在「知识库速览」搜",
     "url": "/dashboard/capsules", "icon": "📎", "ready": True},
    {"name": "使用排行", "desc": "注入胶囊(canonical)累计注入排行 + 建议晋升 / 建议下线",
     "url": "/dashboard/usage", "icon": "📊", "ready": True},
    {"name": "知识库速览", "desc": "全图概览(Episode/实体/关系) + 最近知识",
     "url": "/dashboard/knowledge", "icon": "🧠", "ready": True},
    {"name": "知识使用率", "desc": "全图/注入胶囊利用率 + 被取用知识 + 沉睡长尾",
     "url": "/dashboard/utilization", "icon": "📈", "ready": True},
    {"name": "各工具与 kg-hub", "desc": "各工具贡献(写入) + 注入使用(读取)统计",
     "url": "/dashboard/tools", "icon": "🛠", "ready": True},
    {"name": "案例整理台", "desc": "给知识打标签(内部/方法/可公开)+验证,一键操作",
     "url": "/dashboard/curate", "icon": "🗂", "ready": True},
    {"name": "精炼层", "desc": "统一摄入 refinery:claude-mem 复活线吞吐/积压烧进度 + fact 层质量指标",
     "url": "/dashboard/refinery", "icon": "⚗️", "ready": True},
    {"name": "积压消化链路", "desc": "工具→claude-mem→refinery→kg-hub→知识图谱:拓扑/用例/流程/架构/应用架构图 + 积压消化速度 + 卡点定位",
     "url": "/dashboard/flow", "icon": "🔀", "ready": True},
    {"name": "运营反馈", "desc": "录入文章阅读/点赞/涨粉,写回知识库(真实 outcome)",
     "url": "/dashboard/feedback", "icon": "📣", "ready": True},
    {"name": "反馈待办", "desc": "自动列出需你拍板的:待分层(AI已建议)+待补运营数据",
     "url": "/dashboard/inbox", "icon": "📥", "ready": True},
    {"name": "采集链路拓扑", "desc": "各设备/工具 → hook → claude-mem → SQLite → 传输 → kg-hub 全链路灯色 + 空闲时长 + 阻塞点",
     "url": "/dashboard/topology", "icon": "🕸", "ready": True},
    {"name": "监控拓扑", "desc": "watchdog 监控的设备/服务存活:kg-hub/falkordb/队列/openclaw + 各 watchdog 监控边,实时探测灯色 15s 自动刷新",
     "url": "/dashboard/monitor", "icon": "📡", "ready": True},
]

_PORTAL_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>kg-hub 报表门户</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
h1{font-size:20px;font-weight:500}.sub{color:GrayText;font-size:13px;margin-bottom:1.5rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}
a.card{display:block;text-decoration:none;color:inherit;border:1px solid color-mix(in srgb,CanvasText 18%,transparent);border-radius:12px;padding:1rem 1.1rem}
a.card:hover{border-color:color-mix(in srgb,CanvasText 45%,transparent)}
.t{font-size:15px;font-weight:500}.d{font-size:13px;color:GrayText;margin-top:4px}
.soon{opacity:.5;pointer-events:none}.foot{color:GrayText;font-size:12px;margin-top:2rem}
a.back{font-size:13px;color:GrayText;text-decoration:none}</style></head><body>
<a class=back href="http://100.123.208.32:17172/portal">← 返回主门户</a>
<h1>kg-hub 报表门户</h1><div class=sub>kg-hub 的看板集合 · 从主门户进入 · 部署在常开 NAS · tailnet 内任意设备可访问</div>
<div class=grid id=grid></div>
<div class=foot>新增报表：kg_hub_server.PORTAL_REPORTS 加一条 + 写 /dashboard/* 处理器。</div>
<script>document.getElementById('grid').innerHTML=(__DATA__).map(function(r){
return '<a class="card'+(r.ready?'':' soon')+'" href="'+r.url+'"><div class=t>'+r.icon+' '+r.name+(r.ready?'':' · 即将上线')+'</div><div class=d>'+r.desc+'</div></a>';}).join('');</script></body></html>"""


async def portal(request: Request) -> HTMLResponse:
    html = _PORTAL_HTML
    if plan_b.frozen():
        html = html.replace("<div class=grid", "<p>自动扩图与图谱周报已停用。"
                            "历史看板保留。新增原文请在获授权的查询工具中核对。</p><div class=grid")
    return HTMLResponse(html.replace("__DATA__", json.dumps(PORTAL_REPORTS, ensure_ascii=False)))


async def portal_manifest(request: Request) -> JSONResponse:
    """GET /portal_manifest — for the standalone aggregator (主门户) to fetch.

    Advertises a SINGLE entry pointing at kg-hub 自带门户 `/portal` — NOT the full
    dashboard list. Rationale (2026-07-22 用户澄清): the aggregator was expanding all
    kg-hub 看板卡, duplicating kg-hub's own /portal. 收敛 = 主门户只留一个 kg-hub 入口,
    具体功能都在 kg-hub /portal 里执行。kg-hub 自带 /portal 页仍用 PORTAL_REPORTS 显示全部。
    URL 相对本 server;聚合器用本源 link base(:17171) 前缀 → :17171/portal。"""
    return JSONResponse({"source": "kg-hub", "reports": [
        {"name": "kg-hub 报表门户",
         "desc": "胶囊/知识库/使用率/各工具/案例整理/运营反馈/反馈待办 等全部看板",
         "url": "/portal", "icon": "🗂", "ready": True},
    ]})


_DASH_CAPSULES_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta http-equiv=refresh content=60>
<title>kg-hub 注入胶囊看板</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:860px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}
.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:1rem 0}
.mc{background:color-mix(in srgb,CanvasText 6%,transparent);border-radius:8px;padding:.7rem .9rem}
.mc .l{font-size:13px;color:GrayText}.mc .v{font-size:22px;font-weight:500}
.lbl{font-size:12px;color:GrayText;margin:1.3rem 0 .3rem}
.row{display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}
.nm{flex:1;min-width:120px;font-family:ui-monospace,Menlo,monospace;font-size:13px}
.bar{width:110px;height:6px;border-radius:3px;overflow:hidden;background:color-mix(in srgb,CanvasText 10%,transparent)}
.bar>i{display:block;height:100%}.bdg{font-size:11px;padding:2px 8px;border-radius:8px}
.g{background:#E1F5EE;color:#085041}.p{background:#EEEDFE;color:#3C3489}
.inj{background:#E6F1FB;color:#185FA5;font-size:11px;padding:2px 6px;border-radius:8px}
button{font-family:ui-monospace,monospace;font-size:13px;padding:4px 10px;border-radius:8px;border:1px solid color-mix(in srgb,CanvasText 25%,transparent);background:transparent;color:inherit;cursor:pointer}
button[aria-pressed=true]{background:color-mix(in srgb,CanvasText 12%,transparent)}
.ts{color:GrayText;font-size:12px}
details{border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}details .row{border-bottom:none}
summary{list-style:none;cursor:pointer}summary::-webkit-details-marker{display:none}
summary:hover{background:color-mix(in srgb,CanvasText 5%,transparent)}
.chev{color:GrayText;transition:transform .15s;width:14px;text-align:center;flex:none}
details[open] .chev{transform:rotate(90deg)}
.body{padding:.4rem .2rem 1.1rem;font-size:14px;overflow-x:auto;border-left:2px solid color-mix(in srgb,CanvasText 12%,transparent);margin:.2rem 0 .6rem;padding-left:12px}
.body pre{white-space:pre-wrap;font-size:12px}.body code{font-family:ui-monospace,monospace;font-size:12px}
.body h1,.body h2,.body h3{font-size:15px;font-weight:500;margin:.7rem 0 .3rem}
.body table{border-collapse:collapse;font-size:12px}.body td,.body th{border:1px solid color-mix(in srgb,CanvasText 15%,transparent);padding:3px 6px}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>注入胶囊看板</h1>
<div style="font-size:12px;color:GrayText">注入胶囊 = canonical 项目预热文档(SessionStart 注入)。OpenClaw 每日提炼的「知识胶囊」不在此列,在 <a href="/dashboard/knowledge" style="color:inherit">知识库速览</a> 搜索。</div>
<div class=cards id=cards></div>
<div class=lbl>胶囊总览 · 按曝光排序</div><div id=caps></div>
<div class=lbl>实时排序 · 选 cwd 关键词（<span style="color:#185FA5">注入</span> = 进 top-3 会被钉进会话）</div>
<div id=kw style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:.5rem"></div><div id=rank></div>
<div class=ts style="margin-top:1.5rem">每 60s 自动刷新 · score = log1p(命中数)+scope加成 · 曝光=被注入次数(非贡献度)</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/marked/4.3.0/marked.min.js"></script>
<script>var D=__DATA__;
function badge(s){var g=s==='global';return '<span class="bdg '+(g?'g':'p')+'">'+(g?'global':'kg-hub')+'</span>';}
var s=D.stats;document.getElementById('cards').innerHTML='<div class=mc><div class=l>胶囊总数</div><div class=v>'+s.canonical_total+'</div></div><div class=mc><div class=l>累计注入</div><div class=v>'+s.canonical_total_usage+'</div></div><div class=mc><div class=l>有曝光</div><div class=v>'+s.with_usage+' / '+s.canonical_total+'</div></div>';
var mu=Math.max.apply(null,D.caps.map(function(c){return c.usage}).concat([1]));
document.getElementById('caps').innerHTML=D.caps.map(function(c){return '<details><summary class=row><span class=nm>'+c.name+'</span>'+badge(c.scope)+'<div class=bar><i style="width:'+Math.round(c.usage/mu*100)+'%;background:#888780"></i></div><span style="width:32px;text-align:right;font-weight:500">'+c.usage+'</span><span class=ts style="width:80px;text-align:right">'+c.last+'</span><span class=chev>›</span></summary><div class=body></div></details>';}).join('');
Array.prototype.forEach.call(document.querySelectorAll('#caps details'),function(d,i){d.addEventListener('toggle',function(){if(d.open&&!d.dataset.done){var md=D.caps[i].content||'(无内容)';var b=d.querySelector('.body');try{b.innerHTML=marked.parse(md);}catch(e){var p=document.createElement('pre');p.textContent=md;b.innerHTML='';b.appendChild(p);}d.dataset.done='1';}});});
function rank(kw){var r=D.rankings[kw]||[];var mx=Math.max.apply(null,r.map(function(x){return x.score}).concat([0.001]));document.getElementById('rank').innerHTML=r.map(function(x,i){return '<div class=row><span class=ts style="width:16px">'+(i+1)+'</span><span class=nm>'+x.name+'</span>'+badge(x.scope)+'<div class=bar><i style="width:'+Math.round(x.score/mx*100)+'%;background:'+(x.injected?'#378ADD':'#B4B2A9')+'"></i></div><span style="width:38px;text-align:right">'+x.score.toFixed(2)+'</span><span style="width:46px;text-align:right">'+(x.injected?'<span class=inj>注入</span>':'')+'</span></div>';}).join('');}
var kws=Object.keys(D.rankings);document.getElementById('kw').innerHTML=kws.map(function(k,i){return '<button data-k="'+k+'" aria-pressed="'+(i===0)+'">'+k+'</button>';}).join('');
Array.prototype.forEach.call(document.querySelectorAll('#kw button'),function(b){b.onclick=function(){Array.prototype.forEach.call(document.querySelectorAll('#kw button'),function(x){x.setAttribute('aria-pressed','false')});b.setAttribute('aria-pressed','true');rank(b.dataset.k);};});
rank(kws[0]);</script></body></html>"""

# 模拟 PUSH hook 在几个典型目录下推导出的关键词（tools/kg_push_hook.py
# derive_project_keywords：目录名 + 上级目录名）。仓库迁到 ~/work-ai 后，
# ~/work-ai/kg-hub 推导出的是 kg-hub、work-ai，不再有 workspace_claudeCode。
_DASH_KWS = ["kg-hub", "work-ai", "sd-server"]


async def dashboard_capsules(request: Request) -> HTMLResponse:
    driver = get_status_driver()
    try:
        rows, _, _ = await driver.execute_query(
            "MATCH (n:Episodic) WHERE n.name STARTS WITH 'kg-hub-canonical' "
            "AND NOT coalesce(n.archived, false) "
            "RETURN n.name AS name, n.content AS content, "
            "       coalesce(n.usage_count,0) AS uc, n.last_used_at AS last, n.scope AS scope")
    except Exception as exc:
        return HTMLResponse(f"<p>dashboard 取数失败: {exc}</p>", status_code=503)

    caps_raw = []
    for r in rows:
        nm = r.get("name")
        caps_raw.append({
            "name": nm, "content": r.get("content") or "",
            "scope": r.get("scope") or CANONICAL_SCOPE.get(nm, DEFAULT_SCOPE),
            "usage": int(r.get("uc") or 0), "last": (r.get("last") or "")[:10] or "—",
        })
    def _cap_view(c):
        body = c["content"]
        if len(body) > 8000:
            body = body[:8000] + "\n\n…（已截断，完整见源文档）"
        return {"name": c["name"].replace("kg-hub-canonical-", ""), "scope": c["scope"],
                "usage": c["usage"], "last": c["last"], "content": body}
    caps = sorted((_cap_view(c) for c in caps_raw), key=lambda c: -c["usage"])

    rankings = {}
    for kw in _DASH_KWS:
        proj, kl, scored = f"project:{kw}", kw.lower(), []
        for c in caps_raw:
            hits = c["content"].lower().count(kl)
            if not (c["scope"] == "global" or hits > 0 or c["scope"] == proj):
                continue
            bonus = (SCOPE_MATCH_BONUS if c["scope"] == proj
                     else SCOPE_OTHER_PENALTY if c["scope"].startswith("project:") else 0.0)
            scored.append({"name": c["name"].replace("kg-hub-canonical-", ""),
                           "scope": c["scope"], "score": round(math.log1p(hits) + bonus, 3)})
        scored.sort(key=lambda x: -x["score"])
        for i, x in enumerate(scored):
            x["injected"] = i < 3
        rankings[kw] = scored

    data = {"stats": {"canonical_total": len(caps_raw),
                      "canonical_total_usage": sum(c["usage"] for c in caps_raw),
                      "with_usage": sum(1 for c in caps_raw if c["usage"] > 0)},
            "caps": caps, "rankings": rankings}
    return HTMLResponse(_DASH_CAPSULES_HTML.replace("__DATA__", json.dumps(data, ensure_ascii=False)))


_DASH_USAGE_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta http-equiv=refresh content=60>
<title>kg-hub 使用排行</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:860px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}
.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:1rem 0}
.mc{background:color-mix(in srgb,CanvasText 6%,transparent);border-radius:8px;padding:.7rem .9rem}
.mc .l{font-size:13px;color:GrayText}.mc .v{font-size:22px;font-weight:500}
.lbl{font-size:12px;color:GrayText;margin:1.3rem 0 .3rem}
.row{display:flex;align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}
.nm{flex:1;min-width:120px;font-family:ui-monospace,Menlo,monospace;font-size:13px;word-break:break-all}
.bar{width:110px;height:6px;border-radius:3px;overflow:hidden;background:color-mix(in srgb,CanvasText 10%,transparent)}
.bar>i{display:block;height:100%}.ts{color:GrayText;font-size:12px}
.empty{color:GrayText;font-size:13px;padding:6px 0}
details{border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}details .row{border-bottom:none}
summary{list-style:none;cursor:pointer}summary::-webkit-details-marker{display:none}summary:hover{background:color-mix(in srgb,CanvasText 5%,transparent)}
.dtl{white-space:pre-wrap;font-size:12px;font-family:ui-monospace,Menlo,monospace;background:color-mix(in srgb,CanvasText 5%,transparent);border-radius:8px;padding:10px;margin:.2rem 0 .6rem;max-height:400px;overflow:auto}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>使用排行</h1>
<div class=cards id=cards></div>
<div class=lbl>注入胶囊累计排行 · canonical 被 PUSH 钩子注入的次数（Lindy / 隐式反馈信号）</div><div id=top></div>
<div class=lbl>建议晋升 · 高频命中但尚非 canonical 的普通节点</div><div id=promote></div>
<div class=lbl>建议下线 · 零曝光的 canonical 注入胶囊（按创建时间）</div><div id=demote></div>
<div class=ts style="margin-top:1.5rem">每 60s 自动刷新 · 曝光=被注入次数(非贡献度) · 数据同 /api/usage_ranking</div>
<script>var D=__DATA__;var s=D.stats;
document.getElementById('cards').innerHTML='<div class=mc><div class=l>胶囊总数</div><div class=v>'+s.canonical_total+'</div></div><div class=mc><div class=l>胶囊累计注入</div><div class=v>'+s.canonical_total_usage+'</div></div><div class=mc><div class=l>全图有曝光</div><div class=v>'+s.episodes_with_usage+' / '+s.total_episodes+'</div></div>';
function fill(id,arr,render){var el=document.getElementById(id);if(!arr||!arr.length){el.innerHTML='<div class=empty>暂无</div>';return;}el.innerHTML=arr.map(render).join('');}
var mu=Math.max.apply(null,D.top_canonical.map(function(x){return x.usage_count}).concat([1]));
fill('top',D.top_canonical,function(x,i){return '<div class=row><span class=ts style="width:16px">'+(i+1)+'</span><span class=nm>'+x.name.replace('kg-hub-canonical-','')+'</span><div class=bar><i style="width:'+Math.round(x.usage_count/mu*100)+'%;background:#378ADD"></i></div><span style="width:32px;text-align:right;font-weight:500">'+x.usage_count+'</span><span class=ts style="width:80px;text-align:right">'+((x.last_used_at||'').slice(0,10)||'—')+'</span></div>';});
fill('promote',D.promote,function(x,i){return '<details data-i="'+i+'"><summary class=row><span class=nm>'+x.name+(x.preview?' <span class=ts>'+x.preview.replace(/[<>]/g,'')+'</span>':'')+'</span><span style="width:32px;text-align:right;font-weight:500">'+x.usage_count+'</span><span class=ts>›</span></summary><pre class=dtl></pre></details>';});
document.getElementById('promote').addEventListener('toggle',function(e){var d=e.target;if(d.tagName!=='DETAILS'||!d.open||d.dataset.done)return;var it=D.promote[+d.dataset.i];var p=d.querySelector('.dtl');if(p){p.textContent=(it&&it.detail)||'(无内容)';d.dataset.done='1';}},true);
fill('demote',D.demote,function(x){return '<div class=row><span class=nm>'+x.name.replace('kg-hub-canonical-','')+'</span><span class=ts style="width:90px;text-align:right">'+((x.created_at||'').slice(0,10)||'—')+'</span></div>';});
</script></body></html>"""


async def dashboard_usage(request: Request) -> HTMLResponse:
    """Server-rendered view over the same data as /api/usage_ranking."""
    driver = get_status_driver()

    async def q(cypher, **params):
        rows, _, _ = await driver.execute_query(cypher, **params)
        return rows

    top_n = 15
    try:
        r = await q(
            "MATCH (n:Episodic) WHERE n.name STARTS WITH 'kg-hub-canonical' "
            "AND coalesce(n.usage_count, 0) > 0 "
            "RETURN n.name AS name, coalesce(n.usage_count, 0) AS uc, n.last_used_at AS last "
            "ORDER BY uc DESC LIMIT $n", n=top_n)
        top_canonical = [{"name": x.get("name"), "usage_count": int(x.get("uc") or 0),
                          "last_used_at": x.get("last")} for x in r]

        r = await q(
            "MATCH (n:Episodic) WHERE NOT (n.name STARTS WITH 'kg-hub-canonical') "
            "AND coalesce(n.usage_count, 0) > 0 "
            "RETURN n.name AS name, coalesce(n.usage_count, 0) AS uc, "
            "substring(coalesce(n.content, ''), 0, 4000) AS detail "
            "ORDER BY uc DESC LIMIT $n", n=top_n)
        promote = [{"name": x.get("name"), "usage_count": int(x.get("uc") or 0),
                    "preview": (x.get("detail") or "").strip().replace("\n", " ")[:90],
                    "detail": x.get("detail") or ""} for x in r]

        r = await q(
            "MATCH (n:Episodic) WHERE n.name STARTS WITH 'kg-hub-canonical' "
            "AND coalesce(n.usage_count, 0) = 0 "
            "RETURN n.name AS name, n.created_at AS created "
            "ORDER BY n.created_at LIMIT $n", n=top_n)
        demote = [{"name": x.get("name"), "created_at": x.get("created")} for x in r]

        r = await q(
            "MATCH (n:Episodic) RETURN count(n) AS total, "
            "sum(coalesce(n.usage_count, 0)) AS total_usage, "
            "sum(CASE WHEN coalesce(n.usage_count, 0) > 0 THEN 1 ELSE 0 END) AS used_count")
        row = r[0] if r else {}
        rc = await q(
            "MATCH (n:Episodic) WHERE n.name STARTS WITH 'kg-hub-canonical' "
            "RETURN count(n) AS total, sum(coalesce(n.usage_count, 0)) AS used")
        crow = rc[0] if rc else {}
        stats = {
            "total_episodes": int(row.get("total") or 0),
            "total_usage_events": int(row.get("total_usage") or 0),
            "episodes_with_usage": int(row.get("used_count") or 0),
            "canonical_total": int(crow.get("total") or 0),
            "canonical_total_usage": int(crow.get("used") or 0),
        }
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"<p>dashboard 取数失败: {exc}</p>", status_code=503)

    data = {"stats": stats, "top_canonical": top_canonical,
            "promote": promote, "demote": demote}
    return HTMLResponse(_DASH_USAGE_HTML.replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")))


_DASH_KNOWLEDGE_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta http-equiv=refresh content=60>
<title>kg-hub 知识库速览</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:860px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}
.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:1rem 0}
.mc{background:color-mix(in srgb,CanvasText 6%,transparent);border-radius:8px;padding:.7rem .9rem}
.mc .l{font-size:13px;color:GrayText}.mc .v{font-size:22px;font-weight:500}
.lbl{font-size:12px;color:GrayText;margin:1.3rem 0 .3rem}
.row{display:flex;gap:10px;padding:7px 0;border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}
.bdg{font-size:11px;padding:1px 7px;border-radius:8px;flex:none;height:fit-content;background:color-mix(in srgb,CanvasText 10%,transparent)}
.sn{flex:1;font-size:13px}.meta{color:GrayText;font-size:12px;margin-top:2px}.ts{color:GrayText;font-size:12px}
details{border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}details .row{border-bottom:none}
summary{list-style:none;cursor:pointer}summary::-webkit-details-marker{display:none}
summary:hover{background:color-mix(in srgb,CanvasText 5%,transparent)}
.chev{color:GrayText;transition:transform .15s;flex:none;align-self:center}details[open] .chev{transform:rotate(90deg)}
.src{font-size:11px;color:GrayText;margin:.2rem 0;word-break:break-all}
.dtl{white-space:pre-wrap;font-size:12px;font-family:ui-monospace,Menlo,monospace;background:color-mix(in srgb,CanvasText 5%,transparent);border-radius:8px;padding:10px;margin:.2rem 0 .7rem;max-height:440px;overflow:auto}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>知识库速览</h1>
<div class=cards id=cards></div>
<form method=get action="/dashboard/knowledge" style="display:flex;gap:8px;margin:1rem 0 .3rem">
<input id=q name=q placeholder="搜索全图知识（关键词，中英文均可）…" autocomplete=off style="flex:1;padding:6px 10px;border-radius:8px;border:1px solid color-mix(in srgb,CanvasText 25%,transparent);background:Canvas;color:CanvasText;font-size:14px">
<button style="padding:6px 14px;border-radius:8px;border:1px solid color-mix(in srgb,CanvasText 25%,transparent);background:transparent;color:inherit;cursor:pointer">搜索</button>
</form>
<div class=lbl id=lbl></div><div id=items></div>
<div class=ts style="margin-top:1.5rem">搜索走全图 fulltext（+子串兜底）· 无关键词时显示最近知识 · 全图=claude-mem 等工具汇入</div>
<script>var D=__DATA__;var s=D.stats;
document.getElementById('cards').innerHTML='<div class=mc><div class=l>Episode 知识条目</div><div class=v>'+s.episodes+'</div></div><div class=mc><div class=l>实体 Entity</div><div class=v>'+s.entities+'</div></div><div class=mc><div class=l>关系 Edge</div><div class=v>'+s.edges+'</div></div>';
document.getElementById('q').value=D.q||'';
document.getElementById('lbl').textContent=D.q?('搜索结果："'+D.q+'" · '+D.items.length+' 条'):'最近知识 · 最新 observation（全图，非 canonical 胶囊）';
document.getElementById('items').innerHTML=D.items.map(function(r,i){return '<details data-i="'+i+'"><summary class=row><span class=bdg>'+r.type+'</span>'+(r.prov&&r.prov.indexOf('external')===0?'<span class=bdg style="background:#F6E3C5;color:#8A4B08" title="来源为外部文章/社区采集,未验证">📰 外部</span>':'')+'<div class=sn>'+r.snippet+'<div class=meta>'+r.project+' · '+r.created+'</div></div><span class=chev>›</span></summary><div class=src></div><pre class=dtl></pre></details>';}).join('')||'<div class=ts>'+(D.q?'无匹配':'暂无')+'</div>';
Array.prototype.forEach.call(document.querySelectorAll('#items details'),function(d){d.addEventListener('toggle',function(){if(d.open&&!d.dataset.done){var it=D.items[+d.dataset.i];d.querySelector('.src').textContent=(it.name||'')+(it.source?('  ·  '+it.source):'');d.querySelector('.dtl').textContent=it.detail||'(无内容)';d.dataset.done='1';}});});
</script></body></html>"""


async def dashboard_knowledge(request: Request) -> HTMLResponse:
    import re as _re
    driver = get_status_driver()
    q = (request.query_params.get("q") or "").strip()

    async def one(cy, **p):
        rows, _, _ = await driver.execute_query(cy, **p)
        return rows

    def esc(t):
        return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    try:
        ent = int((await one("MATCH (n:Entity) RETURN count(n) AS c"))[0].get("c") or 0)
        edg = int((await one("MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity) RETURN count(e) AS c"))[0].get("c") or 0)
        epi = int((await one("MATCH (n:Episodic) RETURN count(n) AS c"))[0].get("c") or 0)
        if q:
            rows = []
            try:  # fulltext first (good for English / multi-word)
                rows = await one(
                    "CALL db.idx.fulltext.queryNodes('Episodic', $q) YIELD node, score "
                    "WHERE NOT coalesce(node.archived, false) "
                    "RETURN substring(coalesce(node.content,''),0,4000) AS detail, "
                    "node.name AS name, node.source_description AS source, node.created_at AS created, "
                    "coalesce(node.provenance,'') AS prov "
                    "ORDER BY score DESC LIMIT 30", q=q)
            except Exception:
                rows = []
            if not rows:  # substring fallback (handles Chinese / no fulltext hit)
                rows = await one(
                    "MATCH (n:Episodic) WHERE (n.content CONTAINS $q OR n.name CONTAINS $q) "
                    "AND NOT coalesce(n.archived, false) "
                    "RETURN substring(coalesce(n.content,''),0,4000) AS detail, "
                    "n.name AS name, n.source_description AS source, n.created_at AS created, "
                    "coalesce(n.provenance,'') AS prov LIMIT 30", q=q)
        else:  # no query → recent knowledge
            rows = await one(
                "MATCH (n:Episodic) WHERE NOT (n.name STARTS WITH 'kg-hub-canonical') "
                "AND NOT coalesce(n.archived, false) "
                "RETURN substring(coalesce(n.content,''),0,4000) AS detail, "
                "n.name AS name, n.source_description AS source, n.created_at AS created, "
                "coalesce(n.provenance,'') AS prov "
                "ORDER BY n.created_at DESC LIMIT 25")
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"<p>知识库取数失败: {exc}</p>", status_code=503)

    items = []
    for r in rows:
        src = r.get("source") or ""
        mt = _re.search(r"type=(\S+)", src)
        mp = _re.search(r"project=(\S+)", src)
        full = r.get("detail") or ""
        oneline = full.strip().replace("\n", " ")
        snippet = esc(oneline[:400]) + ("…" if len(oneline) > 400 else "")
        nm = r.get("name") or ""
        typ = "知识胶囊" if nm.startswith("openclaw-capsule-") else (esc(mt.group(1)) if mt else "obs")
        items.append({"type": typ,
                      "project": esc(mp.group(1)) if mp else "—",
                      "snippet": snippet, "created": (r.get("created") or "")[:16],
                      "name": nm, "source": src, "detail": full,
                      "prov": r.get("prov") or ""})
    data = {"stats": {"entities": ent, "edges": edg, "episodes": epi},
            "q": esc(q), "items": items}
    # detail/name/source 走 textContent 安全；但 JSON 内嵌进内联 <script> 时，
    # 原文里的 "</script>" 会截断脚本——把 "</" 转义为 "<\/"（JS 字符串等价）。
    data_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return HTMLResponse(_DASH_KNOWLEDGE_HTML.replace("__DATA__", data_json))


_DASH_UTIL_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta http-equiv=refresh content=60>
<title>kg-hub 知识使用率</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:860px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}
.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:1rem 0}
.mc{background:color-mix(in srgb,CanvasText 6%,transparent);border-radius:8px;padding:.7rem .9rem}
.mc .l{font-size:13px;color:GrayText}.mc .v{font-size:22px;font-weight:500}.mc .s{font-size:12px;color:GrayText}
.lbl{font-size:12px;color:GrayText;margin:1.3rem 0 .3rem}
.row{display:flex;gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}
.uc{width:30px;text-align:right;font-weight:500;font-size:13px;flex:none}
.bar{width:84px;height:6px;border-radius:3px;overflow:hidden;background:color-mix(in srgb,CanvasText 10%,transparent);flex:none}.bar>i{display:block;height:100%}
.nm{flex:1;font-size:13px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bdg{font-size:11px;padding:1px 7px;border-radius:8px;flex:none}.cap{background:#EEEDFE;color:#3C3489}.con{background:color-mix(in srgb,CanvasText 12%,transparent);color:GrayText}
.chev{color:GrayText;transition:transform .15s;flex:none}details[open] .chev{transform:rotate(90deg)}
details{border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}details .row{border-bottom:none}
summary{list-style:none;cursor:pointer}summary::-webkit-details-marker{display:none}summary:hover{background:color-mix(in srgb,CanvasText 5%,transparent)}
.src{font-size:11px;color:GrayText;margin:.2rem 0;word-break:break-all}
.dtl{white-space:pre-wrap;font-size:12px;font-family:ui-monospace,Menlo,monospace;background:color-mix(in srgb,CanvasText 5%,transparent);border-radius:8px;padding:10px;margin:.2rem 0 .7rem;max-height:440px;overflow:auto}
.ts{color:GrayText;font-size:12px}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>知识使用率</h1>
<div class=cards id=cards></div>
<div class=lbl>被取用过的知识 · 按使用量排序（胶囊 + 普通知识）</div><div id=items></div>
<div class=ts style="margin-top:1.5rem" id=note></div>
<script>var D=__DATA__;var r=D.rates;
document.getElementById('cards').innerHTML='<div class=mc><div class=l>全图利用率</div><div class=v>'+r.util_pct+'%</div><div class=s>'+r.used+' / '+r.total+' 被取用</div></div><div class=mc><div class=l>注入胶囊利用率</div><div class=v>'+r.canon_pct+'%</div><div class=s>'+r.canon_used+' / '+r.canon_total+'</div></div><div class=mc><div class=l>从未取用</div><div class=v>'+r.never+'</div><div class=s>沉睡知识</div></div>';
var mu=Math.max.apply(null,D.items.map(function(x){return x.usage}).concat([1]));
document.getElementById('items').innerHTML=D.items.map(function(x,i){return '<details data-i="'+i+'"><summary class=row><span class=uc>'+x.usage+'</span><div class=bar><i style="width:'+Math.round(x.usage/mu*100)+'%;background:'+(x.cap?'#7F77DD':'#888780')+'"></i></div><span class=nm>'+x.label+'</span>'+(x.prov&&x.prov.indexOf('external')===0?'<span class=bdg style="background:#F6E3C5;color:#8A4B08" title="来源为外部文章/社区采集,未验证">📰 外部</span>':'')+'<span class="bdg '+(x.cap?'cap':'con')+'">'+(x.cap?'注入胶囊':x.type)+'</span><span class=chev>›</span></summary><div class=src></div><pre class=dtl></pre></details>';}).join('')||'<div class=ts>暂无被取用的知识</div>';
Array.prototype.forEach.call(document.querySelectorAll('#items details'),function(d){d.addEventListener('toggle',function(){if(d.open&&!d.dataset.done){var it=D.items[+d.dataset.i];d.querySelector('.src').textContent=(it.name||'')+(it.source?('  ·  '+it.source):'')+(it.last?('  ·  最近 '+it.last):'');d.querySelector('.dtl').textContent=it.detail||'(无内容)';d.dataset.done='1';}});});
document.getElementById('note').textContent='每 60s 自动刷新 · usage = PUSH hook 注入 + MCP/HTTP 检索命中（2026-07-24 起检索计入）· 利用率低=大量知识沉睡';
</script></body></html>"""


async def dashboard_utilization(request: Request) -> HTMLResponse:
    import re as _re
    driver = get_status_driver()

    async def one(cy):
        rows, _, _ = await driver.execute_query(cy)
        return rows

    def esc(t):
        return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    try:
        s = (await one("MATCH (n:Episodic) RETURN count(n) AS total, "
                       "sum(CASE WHEN coalesce(n.usage_count,0)>0 THEN 1 ELSE 0 END) AS used"))[0]
        cs = (await one("MATCH (n:Episodic) WHERE n.name STARTS WITH 'kg-hub-canonical' "
                        "RETURN count(n) AS total, "
                        "sum(CASE WHEN coalesce(n.usage_count,0)>0 THEN 1 ELSE 0 END) AS used"))[0]
        top = await one(
            "MATCH (n:Episodic) WHERE coalesce(n.usage_count,0)>0 "
            "RETURN n.name AS name, substring(coalesce(n.content,''),0,4000) AS detail, "
            "n.source_description AS source, coalesce(n.usage_count,0) AS uc, n.last_used_at AS last, "
            "coalesce(n.provenance,'') AS prov "
            "ORDER BY uc DESC LIMIT 40")
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"<p>使用率取数失败: {exc}</p>", status_code=503)

    total, used = int(s.get("total") or 0), int(s.get("used") or 0)
    ct, cu = int(cs.get("total") or 0), int(cs.get("used") or 0)
    items = []
    for x in top:
        nm = x.get("name") or ""
        cap = nm.startswith("kg-hub-canonical-")
        full = x.get("detail") or ""
        src = x.get("source") or ""
        mt = _re.search(r"type=(\S+)", src)
        if cap:
            label, typ = esc(nm.replace("kg-hub-canonical-", "")), "注入胶囊"
        else:
            oneline = full.strip().replace("\n", " ")
            label = esc(oneline[:80]) + ("…" if len(oneline) > 80 else "")
            # OpenClaw 每日提炼的知识胶囊 ≠ canonical 注入胶囊,类型上区分开
            typ = "知识胶囊" if nm.startswith("openclaw-capsule-") else (esc(mt.group(1)) if mt else "obs")
        items.append({"label": label, "type": typ, "cap": cap,
                      "usage": int(x.get("uc") or 0), "last": (x.get("last") or "")[:10],
                      "name": nm, "source": src, "detail": full,
                      "prov": x.get("prov") or ""})
    rates = {"total": total, "used": used, "util_pct": round(100 * used / max(total, 1), 1),
             "canon_total": ct, "canon_used": cu, "canon_pct": round(100 * cu / max(ct, 1), 1),
             "never": total - used}
    data_json = json.dumps({"rates": rates, "items": items}, ensure_ascii=False).replace("</", "<\\/")
    return HTMLResponse(_DASH_UTIL_HTML.replace("__DATA__", data_json))


_DASH_TOOLS_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta http-equiv=refresh content=60>
<title>kg-hub 各工具</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:860px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}
.lbl{font-size:12px;color:GrayText;margin:1.4rem 0 .3rem}
.row{display:flex;gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}
.nm{width:130px;flex:none;font-size:13px}
.bar{flex:1;height:8px;border-radius:4px;overflow:hidden;background:color-mix(in srgb,CanvasText 10%,transparent)}.bar>i{display:block;height:100%}
.n{width:56px;text-align:right;font-weight:500;font-size:13px;flex:none}
.ts{color:GrayText;font-size:12px}.empty{color:GrayText;font-size:13px;padding:6px 0}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>各工具与 kg-hub</h1>
<div class=lbl>贡献（写入）· 各工具喂进 kg-hub 的知识条数（按 project 目录名归属）</div><div id=contrib></div>
<div class=lbl>使用（读取）· 各工具被注入 kg-hub 注入胶囊的次数（PUSH hook 上报）</div><div id=usage></div>
<div class=ts style="margin-top:1.5rem" id=note></div>
<script>var D=__DATA__;
function bars(el,arr,key,label,color){var mx=Math.max.apply(null,arr.map(function(x){return x[key]}).concat([1]));
document.getElementById(el).innerHTML=arr.length?arr.map(function(x){return '<div class=row><span class=nm>'+label(x)+'</span><div class=bar><i style="width:'+Math.round(x[key]/mx*100)+'%;background:'+color+'"></i></div><span class=n>'+x[key]+'</span></div>';}).join(''):'<div class=empty>暂无（尚无上报）</div>';}
bars('contrib',D.contrib,'count',function(x){return x.tool},'#1D9E75');
bars('usage',D.usage,'n',function(x){return x.tool+(x.last?' <span class=ts>'+x.last+'</span>':'')},'#378ADD');
document.getElementById('note').textContent='每 60s 刷新 · 贡献先按 project=workspace_<工具> 目录、再按 claude-mem 的 platform 归属，两者都没有归"工具未知" · 使用=PUSH hook 注入上报（检索取用已计入全图 usage，但此处按工具拆分仍只覆盖 hook）';
</script></body></html>"""


# 工具贡献归属。source_description 形如
#   claude-mem obs id=1 project=<p> type=<t> platform=<claude|codex|cursor|qoder|_default>
# 以前只认 project=workspace_<工具>：那只在会话开在 ~/workspace_<工具> 根目录时成立，
# 仓库迁到 ~/work-ai 后 project 成了仓库名，新数据几乎全落进「工具未知」
# （2026-10-14：最新 2000 条里约 1443 条）。规则：
#   1. project=workspace_<工具> → 该工具（目录明确；claude-mem 曾把 Cursor/Qoder
#      会话硬编码成 platform=claude，两者冲突时以目录为准）
#   2. 否则 platform=<工具> → 该工具
#   3. 都没有（platform 为 _default 或早期记录无 platform）→ 工具未知
_TOOL_NAMES = {"claudeCode": "Claude Code", "claude": "Claude Code", "codex": "Codex",
               "cursor": "Cursor", "qoder": "Qoder"}
_TOOL_ORDER = ["Claude Code", "Codex", "Cursor", "Qoder", "工具未知"]
_TOOL_CONTRIB_QUERY = (
    "MATCH (n:Episodic) WHERE n.source_description CONTAINS 'claude-mem obs' "
    "WITH split(split(n.source_description, ' project=')[1], ' ')[0] AS proj, "
    "CASE WHEN n.source_description CONTAINS ' platform=' "
    "THEN split(split(n.source_description, ' platform=')[1], ' ')[0] ELSE '' END AS plat "
    "WITH CASE WHEN proj STARTS WITH 'workspace_' THEN proj ELSE '' END AS ws, plat "
    "RETURN ws, plat, count(*) AS c")


def tool_of(project_dir: str, platform: str) -> str:
    if project_dir.startswith("workspace_"):
        name = _TOOL_NAMES.get(project_dir[len("workspace_"):])
        if name:
            return name
    return _TOOL_NAMES.get(platform, "工具未知")


def tool_contributions(rows) -> list[dict]:
    counts = dict.fromkeys(_TOOL_ORDER, 0)
    for r in rows:
        counts[tool_of(r.get("ws") or "", r.get("plat") or "")] += int(r.get("c") or 0)
    return [{"tool": t, "count": counts[t]} for t in _TOOL_ORDER]


async def dashboard_tools(request: Request) -> HTMLResponse:
    driver = get_status_driver()

    def esc(t):
        return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    try:
        rows, _, _ = await driver.execute_query(_TOOL_CONTRIB_QUERY)
        contrib = tool_contributions(rows)
        rows, _, _ = await driver.execute_query(
            "MATCH (t:ToolStat) RETURN t.tool AS tool, coalesce(t.injections,0) AS n, t.last_at AS last "
            "ORDER BY n DESC")
        usage = [{"tool": esc(r.get("tool")), "n": int(r.get("n") or 0),
                  "last": (r.get("last") or "")[:10]} for r in rows]
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"<p>工具统计取数失败: {exc}</p>", status_code=503)

    data = {"contrib": [c for c in contrib if c["count"] > 0], "usage": usage}
    return HTMLResponse(_DASH_TOOLS_HTML.replace("__DATA__", json.dumps(data, ensure_ascii=False)))


# 可见性枚举（写作素材分层）：内部留存 / 可提炼方法 / 可公开讲成案例
_VIS = {"internal-note": "内部", "professional-guide": "方法", "public-story": "可公开"}


async def capsule_requeue(request: Request) -> JSONResponse:
    """POST /dashboard/capsule_requeue {source_obs_id, provenance} —
    把「格式异常」隔离区的胶囊以人工指定的 provenance 入图。
    有界写:只消费 QuarantinedCapsule 节点,provenance 限枚举;
    抽取走标准 do_extract(异步),隔离节点在任务排队后即删
    (do_extract 前有 durable backup,失败可从 IngestedKey 追责)。"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    sid = (body.get("source_obs_id") or "").strip()
    prov = (body.get("provenance") or "").strip()
    if not sid or prov not in PROV_VALUES:
        return JSONResponse({"ok": False, "error": "need source_obs_id + provenance∈" + str(PROV_VALUES)},
                            status_code=400)
    g = await get_graphiti()
    rows, _, _ = await g.driver.execute_query(
        "MATCH (q:QuarantinedCapsule {source_obs_id: $sid}) "
        "RETURN q.name AS name, q.content AS content, "
        "q.source_description AS sd, q.created_at AS created", sid=sid)
    if not rows:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    r = rows[0]
    try:
        ref_time = datetime.fromisoformat(str(r.get("created")).replace("Z", "+00:00"))
    except Exception:
        ref_time = datetime.now(tz=timezone.utc)
    ib = IngestBody(
        name=r.get("name") or f"openclaw-capsule-requeue-{sid[:12]}",
        episode_body=r.get("content") or "",
        source_description=r.get("sd") or "openclaw-requeue",
        reference_time=ref_time.isoformat(),
        source_obs_id=sid, sync=False, provenance=prov,
    )
    merge_result = await merge_or_get_ingested_key(
        g, ib.source_description, ib.source_obs_id, str(uuidlib.uuid4()))
    if not merge_result["newly_created"]:
        st = merge_result.get("status")
        if st == "ok":  # 早已入图(重放产生的隔离残影)→ 清掉待办即可
            await g.driver.execute_query(
                "MATCH (q:QuarantinedCapsule {source_obs_id: $sid}) DELETE q", sid=sid)
            return JSONResponse({"ok": True, "queued": False, "already": "ok"})
        if st == "pending":  # 别人在抽取:保留待办,让用户稍后刷新
            return JSONResponse({"ok": False, "error": "该胶囊正在抽取中,稍后刷新再看"},
                                status_code=409)
        # status=error:上次抽取失败——清掉错误键,像人工排障那样重试一次
        await g.driver.execute_query(
            "MATCH (k:IngestedKey {source_description: $sd, source_obs_id: $sid}) DELETE k",
            sd=ib.source_description, sid=sid)
        merge_result = await merge_or_get_ingested_key(
            g, ib.source_description, ib.source_obs_id, str(uuidlib.uuid4()))
        if not merge_result["newly_created"]:
            return JSONResponse({"ok": False, "error": "重试竞争失败,请再点一次"}, status_code=409)
    asyncio.create_task(do_extract(g, ib, ref_time, (merge_result.get("execution_epoch") or merge_result.get("created_at"))))
    await g.driver.execute_query(
        "MATCH (q:QuarantinedCapsule {source_obs_id: $sid}) DELETE q", sid=sid)
    return JSONResponse({"ok": True, "queued": True, "provenance": prov})


async def archive_episode(request: Request) -> JSONResponse:
    """POST /dashboard/archive_episode {name} — 退休(归档)一条知识。
    有界写:只置 n.archived=true(可逆,看板一律 NOT archived 过滤,search 也不返回);
    不删数据。补"只进不出"缺口:过期 time-bound 一键退休。"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    name = (body.get("name") or "").strip()
    if not name:
        return JSONResponse({"ok": False, "error": "need name"}, status_code=400)
    g = await get_graphiti()
    await g.driver.execute_query(
        "MATCH (n:Episodic {name: $n}) SET n.archived = true, "
        "n.archived_at = $now", n=name, now=datetime.now(tz=timezone.utc).isoformat())
    return JSONResponse({"ok": True})


async def capsule_discard(request: Request) -> JSONResponse:
    """POST /dashboard/capsule_discard {source_obs_id} — 丢弃隔离区胶囊(不入图)。
    有界写:只删 QuarantinedCapsule 节点;原文仍在 VPS notes/ 里,非毁灭性。"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    sid = (body.get("source_obs_id") or "").strip()
    if not sid:
        return JSONResponse({"ok": False, "error": "need source_obs_id"}, status_code=400)
    g = await get_graphiti()
    await g.driver.execute_query(
        "MATCH (q:QuarantinedCapsule {source_obs_id: $sid}) DELETE q", sid=sid)
    return JSONResponse({"ok": True})


async def dashboard_tag(request: Request) -> JSONResponse:
    """POST /dashboard/tag {name, visibility?, verified?, kind?, durability?, provenance?}
    — 给一条知识打标签(面板维护)。有界写:各字段过白名单(visibility/kind/
    durability/provenance 枚举, verified bool),按 name 精确匹配 Episodic。
    kind 为人工覆写 → kind_confidence 置 1.0(人工判定最权威)。
    免鉴权但仅 tailnet 可达、且是本人的图,故可接受(同 /dashboard* 放行)。"""
    from utils.origin import KINDS, DURABILITY
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    name = (body.get("name") or "").strip()
    if not name:
        return JSONResponse({"ok": False, "error": "missing name"}, status_code=400)
    sets, params = [], {"name": name}
    if "visibility" in body:
        vis = body.get("visibility") or ""
        if vis and vis not in _VIS:
            return JSONResponse({"ok": False, "error": "bad visibility"}, status_code=400)
        sets.append("n.visibility = $vis")
        params["vis"] = vis
    if "verified" in body:
        sets.append("n.verified = $ver")
        params["ver"] = bool(body.get("verified"))
    if "kind" in body:
        kd = body.get("kind") or ""
        if kd not in KINDS:
            return JSONResponse({"ok": False, "error": "bad kind"}, status_code=400)
        sets.append("n.kind = $kind")
        sets.append("n.kind_confidence = 1.0")   # 人工判定=最高权威
        params["kind"] = kd
    if "durability" in body:
        du = body.get("durability") or ""
        if du not in DURABILITY:
            return JSONResponse({"ok": False, "error": "bad durability"}, status_code=400)
        sets.append("n.durability = $dur")
        params["dur"] = du
    if "provenance" in body:
        pv = body.get("provenance") or ""
        if pv not in PROV_VALUES:
            return JSONResponse({"ok": False, "error": "bad provenance"}, status_code=400)
        sets.append("n.provenance = $prov")
        params["prov"] = pv
    if not sets:
        return JSONResponse({"ok": False, "error": "nothing to set"}, status_code=400)
    driver = get_status_driver()
    try:
        r, _, _ = await driver.execute_query(
            f"MATCH (n:Episodic {{name: $name}}) SET {', '.join(sets)} "
            "RETURN n.visibility AS visibility, coalesce(n.verified, false) AS verified, "
            "coalesce(n.kind,'') AS kind, coalesce(n.durability,'') AS durability, "
            "coalesce(n.provenance,'') AS provenance",
            **params)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    if not r:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "name": name,
                         "visibility": r[0].get("visibility") or "",
                         "verified": bool(r[0].get("verified")),
                         "kind": r[0].get("kind") or "",
                         "durability": r[0].get("durability") or "",
                         "provenance": r[0].get("provenance") or ""})


_DASH_CURATE_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>kg-hub 案例整理台</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:880px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}
.tip{font-size:12px;color:GrayText;margin:.3rem 0 1rem}
.item{border:1px solid color-mix(in srgb,CanvasText 14%,transparent);border-radius:10px;padding:10px 12px;margin:8px 0}
.top{display:flex;gap:8px;align-items:flex-start}
.bdg{font-size:11px;padding:1px 7px;border-radius:8px;flex:none;background:color-mix(in srgb,CanvasText 10%,transparent)}
.sn{flex:1;font-size:13px}
.ctrl{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:8px;font-size:12px}
.ctrl .lb{color:GrayText}
button{font:inherit;font-size:12px;padding:3px 10px;border-radius:7px;border:1px solid color-mix(in srgb,CanvasText 22%,transparent);background:transparent;color:inherit;cursor:pointer}
button.on{background:#378ADD;color:#fff;border-color:#378ADD}
button.ver.on{background:#1D9E75;border-color:#1D9E75}
.saved{color:#1D9E75;font-size:12px;opacity:0;transition:opacity .2s}.saved.show{opacity:1}
.dtl{white-space:pre-wrap;font-size:12px;font-family:ui-monospace,Menlo,monospace;background:color-mix(in srgb,CanvasText 5%,transparent);border-radius:8px;padding:10px;margin-top:8px;max-height:420px;overflow:auto}
.hidden{display:none}.meta{color:GrayText;font-size:12px;margin-top:2px}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>案例整理台</h1>
<div class=tip>给知识分层，供写作/复用挑选：<b>内部</b>=只留存 · <b>方法</b>=可提炼方法 · <b>可公开</b>=可讲成案例；<b>✓已验证</b>=结论已核实。第二行可改<b>类型/时效/来源</b>(纠正 AI 分类)。点即存，无需命令。</div>
<form method=get action="/dashboard/curate" style="display:flex;gap:8px;margin-bottom:1rem">
<input id=q name=q placeholder="搜索要整理的知识…" autocomplete=off style="flex:1;padding:6px 10px;border-radius:8px;border:1px solid color-mix(in srgb,CanvasText 25%,transparent);background:Canvas;color:CanvasText;font-size:14px">
<button>搜索</button></form>
<div id=synthbar style="display:flex;gap:8px;align-items:center;margin:.4rem 0;font-size:13px"><span>已选 <b id=cnt>0</b> 条</span><button id=synth disabled>合成选中为案例包 ↴</button><span class=tip style="margin:0">勾选相关的几条 → 合成主结论/时间线/证据/结果/可迁移</span></div>
<div id=cpresult></div>
<div id=list></div>
<script>var D=__DATA__;var VIS=[["internal-note","内部"],["professional-guide","方法"],["public-story","可公开"]];
var KINDS=["方法论","手册","决策","事故","项目事实","生命周期事件","素材","公开故事","unclassified"];
var PROV=[["firsthand","亲历"],["external-article","外文"],["external-community","社区"]];
function tag(name,patch,cb){fetch('/dashboard/tag',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({name:name},patch))}).then(function(r){return r.json()}).then(cb).catch(function(){cb({ok:false})});}
document.getElementById('q').value=D.q||'';
document.getElementById('list').innerHTML=D.items.length?D.items.map(function(x,i){
 var vb=VIS.map(function(v){return '<button class="vis'+(x.visibility===v[0]?' on':'')+'" data-i="'+i+'" data-v="'+v[0]+'">'+v[1]+'</button>';}).join('');
 return '<div class=item><div class=top><input type=checkbox class=pick data-i="'+i+'" style="margin-top:3px"><span class=bdg>'+x.type+'</span>'+(x.prov&&x.prov.indexOf('external')===0?'<span class=bdg style="background:#F6E3C5;color:#8A4B08" title="来源为外部文章/社区采集,未验证">📰 外部</span>':'')+'<div class=sn>'+x.snippet+'<div class=meta>'+x.project+' · '+x.created+'</div></div></div>'
   +'<div class=ctrl><span class=lb>可见性:</span>'+vb
   +'<button class="ver'+(x.verified?' on':'')+'" data-i="'+i+'">✓已验证</button>'
   +'<button class=exp data-i="'+i+'">展开全文 ▾</button><button class=tr data-i="'+i+'">译中文</button><span class=saved data-i="'+i+'">✓已存</span></div>'
   +'<div class=ctrl><span class=lb>类型:</span><select class=kindsel data-i="'+i+'"><option value="">(选类型)</option>'+KINDS.map(function(k){return '<option value="'+k+'"'+(x.kind===k?' selected':'')+'>'+k+'</option>';}).join('')+'</select>'
   +'<span class=lb>时效:</span><button class=dur data-i="'+i+'">'+(x.durability==='time-bound'?'⏳时效':(x.durability==='evergreen'?'♾长期':'时效?'))+'</button>'
   +'<span class=lb>来源:</span>'+PROV.map(function(p){return '<button class="prov'+(x.prov===p[0]?' on':'')+'" data-i="'+i+'" data-p="'+p[0]+'">'+p[1]+'</button>';}).join('')+'</div>'
   +'<pre class="dtl hidden"></pre></div>';
}).join(''):'<div class=tip>无匹配</div>';
function saved(i){var s=document.querySelector('.saved[data-i="'+i+'"]');if(s){s.classList.add('show');setTimeout(function(){s.classList.remove('show')},1200);}}
document.getElementById('list').addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;var i=+b.dataset.i;var it=D.items[i];var item=b.closest('.item');
 if(b.classList.contains('vis')){var nv=(it.visibility===b.dataset.v)?'':b.dataset.v;tag(it.name,{visibility:nv},function(d){if(d.ok){it.visibility=d.visibility;item.querySelectorAll('.vis').forEach(function(x){x.classList.toggle('on',x.dataset.v===d.visibility&&d.visibility!=='');});saved(i);}});}
 else if(b.classList.contains('ver')){tag(it.name,{verified:!it.verified},function(d){if(d.ok){it.verified=d.verified;b.classList.toggle('on',d.verified);saved(i);}});}
 else if(b.classList.contains('exp')){var p=item.querySelector('.dtl');if(p.classList.contains('hidden')){p.textContent=it.detail||'(无内容)';p.classList.remove('hidden');}else{p.classList.add('hidden');}}
 else if(b.classList.contains('dur')){var nd=(it.durability==='time-bound')?'evergreen':'time-bound';tag(it.name,{durability:nd},function(d){if(d.ok){it.durability=d.durability;b.textContent=d.durability==='time-bound'?'⏳时效':'♾长期';saved(i);}});}
 else if(b.classList.contains('prov')){tag(it.name,{provenance:b.dataset.p},function(d){if(d.ok){it.prov=d.provenance;item.querySelectorAll('.prov').forEach(function(x){x.classList.toggle('on',x.dataset.p===d.provenance);});saved(i);}});}
 else if(b.classList.contains('exp')){var p=item.querySelector('.dtl');if(p.classList.contains('hidden')){p.textContent=it.detail||'(无内容)';p.classList.remove('hidden');}else{p.classList.add('hidden');}}
 else if(b.classList.contains('tr')){var p2=item.querySelector('.dtl');if(p2.classList.contains('hidden')){p2.textContent=it.detail||'';p2.classList.remove('hidden');}if(p2.dataset.tr){return;}var orig=p2.textContent;b.textContent='翻译中…';b.disabled=true;fetch('/dashboard/translate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:orig})}).then(function(r){return r.json();}).then(function(d){b.disabled=false;b.textContent='译中文';if(d.ok){p2.textContent=orig+'\\n\\n—— 中文翻译 ——\\n'+d.zh;p2.dataset.tr='1';}else{b.textContent='翻译失败';}}).catch(function(){b.disabled=false;b.textContent='翻译失败';});}
});
function selected(){return Array.prototype.filter.call(document.querySelectorAll('.pick'),function(c){return c.checked;}).map(function(c){return D.items[+c.dataset.i].name;});}
document.getElementById('list').addEventListener('change',function(e){if(e.target.classList.contains('pick')){var n=selected().length;document.getElementById('cnt').textContent=n;document.getElementById('synth').disabled=n<1;return;}
 if(e.target.classList.contains('kindsel')){var i=+e.target.dataset.i;var it=D.items[i];if(!e.target.value)return;tag(it.name,{kind:e.target.value},function(d){if(d.ok){it.kind=d.kind;saved(i);}});}});
document.getElementById('synth').addEventListener('click',function(){var names=selected();if(!names.length)return;var btn=this;btn.disabled=true;btn.textContent='合成中…';document.getElementById('cpresult').innerHTML='';
fetch('/dashboard/casepack',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({names:names})}).then(function(r){return r.json();}).then(function(d){btn.textContent='合成选中为案例包 ↴';btn.disabled=false;var box=document.getElementById('cpresult');if(d.ok){var h=document.createElement('div');h.style.margin='.6rem 0 .2rem';h.innerHTML='<b>案例包已生成并保存：</b>'+d.name+' <span class=meta>（'+d.n+' 条合成；可在知识库搜到）</span>';var pre=document.createElement('pre');pre.className='dtl';pre.style.maxHeight='none';pre.textContent=d.markdown;box.appendChild(h);box.appendChild(pre);box.scrollIntoView({behavior:'smooth'});}else{box.textContent='合成失败：'+(d.error||'未知');}}).catch(function(){btn.textContent='合成选中为案例包 ↴';btn.disabled=false;document.getElementById('cpresult').textContent='请求失败';});});
</script></body></html>"""


async def dashboard_curate(request: Request) -> HTMLResponse:
    import re as _re
    driver = get_status_driver()
    q = (request.query_params.get("q") or "").strip()

    def esc(t):
        return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    async def one(cy, **p):
        rows, _, _ = await driver.execute_query(cy, **p)
        return rows

    RET = ("RETURN n.name AS name, substring(coalesce(n.content,''),0,4000) AS detail, "
           "n.source_description AS source, n.created_at AS created, "
           "n.visibility AS visibility, coalesce(n.verified,false) AS verified, "
           "coalesce(n.provenance,'') AS prov, coalesce(n.kind,'') AS kind, "
           "coalesce(n.durability,'') AS durability ")
    filt = (request.query_params.get("filter") or "").strip()
    try:
        if filt == "unclassified":   # 从待办"待归类"跳来:只列 kind 未定的,便于集中归类
            rows = await one("MATCH (n:Episodic) WHERE NOT (n.name STARTS WITH 'kg-hub-canonical') "
                             "AND (n.kind IS NULL OR n.kind = 'unclassified') " + RET
                             + "ORDER BY n.created_at DESC LIMIT 40")
        elif q:
            rows = await one("MATCH (n:Episodic) WHERE NOT (n.name STARTS WITH 'kg-hub-canonical') "
                             "AND (n.content CONTAINS $q OR n.name CONTAINS $q) " + RET + "LIMIT 40", q=q)
        else:
            rows = await one("MATCH (n:Episodic) WHERE NOT (n.name STARTS WITH 'kg-hub-canonical') "
                             + RET + "ORDER BY n.created_at DESC LIMIT 30")
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"<p>整理台取数失败: {exc}</p>", status_code=503)

    items = []
    for r in rows:
        src = r.get("source") or ""
        mt = _re.search(r"type=(\S+)", src)
        mp = _re.search(r"project=(\S+)", src)
        full = r.get("detail") or ""
        oneline = full.strip().replace("\n", " ")
        nm = r.get("name") or ""
        items.append({"name": nm,
                      "type": "知识胶囊" if nm.startswith("openclaw-capsule-") else (esc(mt.group(1)) if mt else "obs"),
                      "project": esc(mp.group(1)) if mp else "—",
                      "snippet": esc(oneline[:400]) + ("…" if len(oneline) > 400 else ""),
                      "created": (r.get("created") or "")[:16],
                      "visibility": r.get("visibility") or "",
                      "verified": bool(r.get("verified")), "detail": full,
                      "prov": r.get("prov") or "",
                      "kind": r.get("kind") or "", "durability": r.get("durability") or ""})
    data_json = json.dumps({"q": esc(q), "items": items}, ensure_ascii=False).replace("</", "<\\/")
    return HTMLResponse(_DASH_CURATE_HTML.replace("__DATA__", data_json))


async def _llm_complete(prompt: str, max_tokens: int = 1600) -> str:
    """One-shot LLM completion via the stable model-gateway client. Used for
    on-demand case-pack synthesis. Raises on failure (caller returns an error)."""
    from model_gateway_client import create_gateway_client, gateway_model
    client = create_gateway_client()
    try:
        operation_id = stable_operation_id(prompt, max_tokens)
        with model_operation("server.one-shot", operation_id):
            resp = await client.messages.create(
                model=gateway_model(), max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
        return "".join(getattr(b, "text", "") for b in resp.content)
    finally:
        await client.close()


async def classify_kind(body: str) -> tuple[str, float]:
    """独立 LLM 分类器 pass(北极星 §2 生产者④):给胶囊定 kind + 置信度。
    与生成方(kb-001)无关、不评判内容好坏、且低置信由调用方弃权转人工。
    失败/解析不出 → ('unclassified', 0.0),绝不抛。prompt+解析共用 utils.origin。"""
    from utils.origin import KIND_PROMPT, parse_kind_json
    try:
        raw = await _llm_complete(KIND_PROMPT.format(body=(body or "")[:6000]), max_tokens=120)
        return parse_kind_json(raw)
    except Exception:
        return ("unclassified", 0.0)


async def _tag_schema_fields(graphiti, episode_uuid: str, body: "IngestBody") -> None:
    """给 episode 打一等来源/内容元数据(北极星 §9)。
    覆写优先 → 确定性派生 → kind 兜底 LLM 分类器 pass。低置信 kind = unclassified。"""
    from utils.origin import derive_origin, derive_durability, derive_kind, KINDS, DURABILITY
    o = derive_origin(body.name, body.source_description)
    device = body.origin_device or o["origin_device"]
    tool = body.origin_tool or o["origin_tool"]
    project = body.origin_project or o["origin_project"]
    # 覆写值也要过白名单——北极星"自报不可信"对显式覆写同样成立,非法值不得落图
    durability = body.durability if body.durability in DURABILITY \
        else derive_durability(body.name, body.episode_body)

    if body.kind in KINDS and body.kind != "unclassified":  # 合法覆写:采信
        kind, conf = body.kind, 1.0
    else:
        kind, conf = derive_kind(body.name, body.source_description)
        # kind 分类器 pass:胶囊 + 案例包 + OpenClaw 知识文档(标准/方法论,openclaw-kb-*)
        # 都无 type= 但承载知识,低置信时兜底分类
        if conf < KIND_CONF_THRESHOLD and (
                body.name.startswith("openclaw-capsule-")
                or body.name.startswith("openclaw-kb-")
                or body.name.startswith("case-pack")
                or body.source_description.startswith("case-pack")):
            kind, conf = await classify_kind(body.episode_body)   # ④ LLM 分类器
    if conf < KIND_CONF_THRESHOLD:
        kind, conf = "unclassified", 0.0   # unclassified 一律 0 置信,不留误导性分值

    await graphiti.driver.execute_query(
        "MATCH (e:Episodic {uuid: $u}) SET "
        "e.origin_device=$dev, e.origin_tool=$tool, e.origin_project=$proj, "
        "e.durability=$dur, e.kind=$kind, e.kind_confidence=$conf",
        u=episode_uuid, dev=device, tool=tool, proj=project,
        dur=durability, kind=kind, conf=conf,
    )


CASEPACK_PROMPT = """你在把若干条零散的实践记录合成一个「案例包」，供写作 / 复用。
**只用下面提供的内容**——缺的段落写「(证据不足)」，绝不编造数字、结果或时间。

输出 markdown，正好五段：
## 主结论
一句话：这组记录的核心、可迁移的结论。
## 时间线
按时间列关键事件（带日期，取自记录）。
## 证据
来源（文件 / 报告 / 命令 / 状态）+ 记录里的具体点；没有就写 (证据不足)。
## 结果
成了吗？有什么数字 / 状态？没有明确结果就写 (证据不足)。
## 可迁移经验
下次遇到类似情况能复用什么；并写清**边界**（这个结论不能推出什么）。

== 提供的记录（共 {n} 条）==
{joined}
"""


async def dashboard_casepack(request: Request) -> JSONResponse:
    """POST /dashboard/casepack {names:[...]} — 把选中的知识 LLM 合成为案例包，
    存成一个 Episodic(case_pack=true) 节点(可检索、默认 visibility=professional-guide)。"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    names = [n for n in (body.get("names") or []) if isinstance(n, str)][:12]
    if not names:
        return JSONResponse({"ok": False, "error": "no items selected"}, status_code=400)
    driver = get_status_driver()
    try:
        rows, _, _ = await driver.execute_query(
            "MATCH (n:Episodic) WHERE n.name IN $names "
            "RETURN n.name AS name, n.source_description AS source, "
            "substring(coalesce(n.content,''),0,1600) AS content, n.created_at AS created",
            names=names)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"query: {exc}"}, status_code=500)
    if not rows:
        return JSONResponse({"ok": False, "error": "selected items not found"}, status_code=404)
    parts = []
    for r in rows:
        parts.append(f"[{(r.get('created') or '')[:10]}] 来源: {r.get('source') or '—'}\n"
                     f"{(r.get('content') or '').strip()}")
    joined = "\n\n---\n\n".join(parts)[:9000]
    try:
        md = await _llm_complete(CASEPACK_PROMPT.format(n=len(rows), joined=joined))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"LLM 不可用: {type(exc).__name__}"}, status_code=502)
    if not md.strip():
        return JSONResponse({"ok": False, "error": "LLM 空返回"}, status_code=502)
    cpname = "casepack-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        await driver.execute_query(
            "CREATE (n:Episodic {name:$name, uuid:$uuid, group_id:$gid, content:$content, "
            "source_description:$src, created_at:$now, case_pack:true, sources:$srcs, "
            "visibility:'professional-guide'})",
            name=cpname, uuid=str(uuidlib.uuid4()), gid=GROUP_ID, content=md,
            src=f"case-pack 合成自 {len(rows)} 条: {', '.join(names)}",
            now=datetime.now(tz=timezone.utc).isoformat(), srcs=", ".join(names))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"存储失败: {exc}", "markdown": md}, status_code=500)
    return JSONResponse({"ok": True, "name": cpname, "markdown": md, "n": len(rows)})


async def feedback_submit(request: Request) -> JSONResponse:
    """POST /dashboard/feedback — 记一篇文章的运营表现(手动录入)。
    存成 :ArticleFeedback 节点(独立标签,不污染知识/Episodic)。这是把「哪条经验
    真带来阅读/涨粉」接上真实 outcome 信号的写入口。"""
    try:
        b = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    title = (b.get("title") or "").strip()
    if not title:
        return JSONResponse({"ok": False, "error": "标题必填"}, status_code=400)

    def num(v):
        try:
            return int(float(v))
        except Exception:
            return 0
    driver = get_status_driver()
    fid = "fb-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        await driver.execute_query(
            "CREATE (n:ArticleFeedback {id:$id, platform:$p, title:$t, url:$u, "
            "reads:$reads, likes:$likes, shares:$shares, saves:$saves, comments:$comments, "
            "followers_delta:$fd, published_at:$pub, linked_casepack:$link, created_at:$now})",
            id=fid, p=(b.get("platform") or "").strip()[:20], t=title[:300],
            u=(b.get("url") or "").strip()[:500],
            reads=num(b.get("reads")), likes=num(b.get("likes")), shares=num(b.get("shares")),
            saves=num(b.get("saves")), comments=num(b.get("comments")), fd=num(b.get("followers_delta")),
            pub=(b.get("published_at") or "")[:10], link=(b.get("linked_casepack") or "").strip()[:120],
            now=datetime.now(tz=timezone.utc).isoformat())
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"存储失败: {exc}"}, status_code=500)
    return JSONResponse({"ok": True, "id": fid})


_DASH_FEEDBACK_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>kg-hub 运营反馈</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:880px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}
.tip{font-size:12px;color:GrayText;margin:.3rem 0 1rem}
.form{border:1px solid color-mix(in srgb,CanvasText 14%,transparent);border-radius:10px;padding:12px 14px;margin-bottom:1rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
label{font-size:12px;color:GrayText;display:block}
input,select{width:100%;box-sizing:border-box;padding:6px 8px;border-radius:7px;border:1px solid color-mix(in srgb,CanvasText 22%,transparent);background:Canvas;color:CanvasText;font-size:14px}
.wide{grid-column:1/-1}
button{font:inherit;font-size:13px;padding:6px 16px;border-radius:8px;border:1px solid #378ADD;background:#378ADD;color:#fff;cursor:pointer;margin-top:10px}
.saved{color:#1D9E75;font-size:13px;margin-left:10px}
.row{display:flex;gap:8px;align-items:baseline;padding:8px 0;border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent);font-size:13px;flex-wrap:wrap}
.ttl{font-weight:500;flex:1;min-width:180px}.pf{font-size:11px;padding:1px 7px;border-radius:8px;background:color-mix(in srgb,CanvasText 10%,transparent)}
.m{color:GrayText;font-size:12px}.lk{color:#378ADD;font-size:12px}.meta{color:GrayText;font-size:12px}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>运营反馈</h1>
<div class=tip>文章发出去后花 1 分钟录一条：让"哪条经验/案例真带来阅读和涨粉"变成数据，写回知识库。</div>
<div class=form>
  <div class=grid>
    <div><label>平台</label><select id=platform><option>公众号</option><option>小红书</option><option>微博</option><option>知乎</option><option>其他</option></select></div>
    <div><label>发布日期</label><input id=published type=date></div>
    <div class=wide><label>标题 *</label><input id=title placeholder="文章标题"></div>
    <div class=wide><label>链接</label><input id=url placeholder="https://…"></div>
    <div><label>阅读</label><input id=reads type=number value=0></div>
    <div><label>点赞</label><input id=likes type=number value=0></div>
    <div><label>转发</label><input id=shares type=number value=0></div>
    <div><label>收藏</label><input id=saves type=number value=0></div>
    <div><label>评论</label><input id=comments type=number value=0></div>
    <div><label>涨粉</label><input id=followers_delta type=number value=0></div>
    <div class=wide><label>关联案例包（可选）</label><select id=linked_casepack></select></div>
  </div>
  <button id=save>保存这条反馈</button><span id=saved class=saved></span>
</div>
<h1 style="font-size:16px">已记录</h1><div id=list></div>
<script>var D=__DATA__;
document.getElementById('published').value=new Date().toISOString().slice(0,10);
var sel=document.getElementById('linked_casepack');sel.innerHTML='<option value="">(无)</option>'+D.casepacks.map(function(c){return '<option value="'+c+'">'+c+'</option>';}).join('');
function renderList(items){document.getElementById('list').innerHTML=items.length?items.map(function(x){return '<div class=row><span class=ttl>'+(x.url?'<a class=lk href="'+x.url+'" target=_blank>'+x.title+'</a>':x.title)+'</span><span class=pf>'+x.platform+'</span><span class=m>阅读 '+x.reads+' · 赞 '+x.likes+' · 转 '+x.shares+' · 藏 '+x.saves+' · 评 '+x.comments+' · 粉 '+(x.followers_delta>=0?'+':'')+x.followers_delta+'</span><span class=meta>'+(x.published_at||'')+(x.linked_casepack?(' · '+x.linked_casepack):'')+'</span></div>';}).join(''):'<div class=tip>还没有记录</div>';}
renderList(D.items);
document.getElementById('save').addEventListener('click',function(){var btn=this;var g=function(id){return document.getElementById(id).value;};var payload={platform:g('platform'),published_at:g('published'),title:g('title'),url:g('url'),reads:g('reads'),likes:g('likes'),shares:g('shares'),saves:g('saves'),comments:g('comments'),followers_delta:g('followers_delta'),linked_casepack:g('linked_casepack')};if(!payload.title.trim()){document.getElementById('saved').textContent='标题必填';return;}btn.disabled=true;
fetch('/dashboard/feedback',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}).then(function(r){return r.json();}).then(function(d){btn.disabled=false;if(d.ok){document.getElementById('saved').textContent='✓ 已保存';var it={title:payload.title,url:payload.url,platform:payload.platform,reads:+payload.reads||0,likes:+payload.likes||0,shares:+payload.shares||0,saves:+payload.saves||0,comments:+payload.comments||0,followers_delta:+payload.followers_delta||0,published_at:payload.published_at,linked_casepack:payload.linked_casepack};D.items.unshift(it);renderList(D.items);['title','url'].forEach(function(id){document.getElementById(id).value='';});['reads','likes','shares','saves','comments','followers_delta'].forEach(function(id){document.getElementById(id).value=0;});setTimeout(function(){document.getElementById('saved').textContent='';},1500);}else{document.getElementById('saved').textContent='失败: '+(d.error||'');}}).catch(function(){btn.disabled=false;document.getElementById('saved').textContent='请求失败';});});
</script></body></html>"""


async def dashboard_feedback(request: Request) -> HTMLResponse:
    driver = get_status_driver()

    def esc(t):
        return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    try:
        rows, _, _ = await driver.execute_query(
            "MATCH (n:ArticleFeedback) RETURN n.title AS title, n.url AS url, n.platform AS platform, "
            "coalesce(n.reads,0) AS reads, coalesce(n.likes,0) AS likes, coalesce(n.shares,0) AS shares, "
            "coalesce(n.saves,0) AS saves, coalesce(n.comments,0) AS comments, "
            "coalesce(n.followers_delta,0) AS fd, n.published_at AS pub, n.linked_casepack AS link "
            "ORDER BY n.created_at DESC LIMIT 50")
        cps, _, _ = await driver.execute_query(
            "MATCH (n:Episodic) WHERE n.case_pack = true RETURN n.name AS name ORDER BY n.created_at DESC LIMIT 50")
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"<p>运营反馈取数失败: {exc}</p>", status_code=503)

    items = [{"title": esc(r.get("title")), "url": esc(r.get("url")), "platform": esc(r.get("platform")),
              "reads": int(r.get("reads") or 0), "likes": int(r.get("likes") or 0),
              "shares": int(r.get("shares") or 0), "saves": int(r.get("saves") or 0),
              "comments": int(r.get("comments") or 0), "followers_delta": int(r.get("fd") or 0),
              "published_at": esc((r.get("pub") or "")[:10]), "linked_casepack": esc(r.get("link"))}
             for r in rows]
    casepacks = [esc(r.get("name")) for r in cps]
    data_json = json.dumps({"items": items, "casepacks": casepacks,
                            "prefill": esc(request.query_params.get("casepack") or "")},
                           ensure_ascii=False).replace("</", "<\\/")
    return HTMLResponse(_DASH_FEEDBACK_HTML.replace("__DATA__", data_json))


_SUGGEST_PROMPT = """给下面每条实践记录判定「写作可见性」，只输出一个 JSON 字符串数组，
顺序与记录一一对应，每项取值：
- "internal-note"        只该内部留存（纯操作日志/临时状态/无普遍价值）
- "professional-guide"   有可提炼的方法或经验，适合内部方法库
- "public-story"         有普遍价值、能讲成对读者有用的案例
默认从严：拿不准归 internal-note。只输出数组，共 {n} 个，例：["internal-note","public-story",...]

记录：
{listing}
"""


async def dashboard_suggest_tags(request: Request) -> JSONResponse:
    """POST /dashboard/suggest_tags {names:[...]} — LLM 批量建议可见性(一次调用)。
    返回 {name: visibility}，供待办台预高亮，用户一键确认。"""
    import re
    try:
        b = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    names = [n for n in (b.get("names") or []) if isinstance(n, str)][:15]
    if not names:
        return JSONResponse({"ok": True, "suggest": {}})
    driver = get_status_driver()
    rows, _, _ = await driver.execute_query(
        "MATCH (n:Episodic) WHERE n.name IN $names "
        "RETURN n.name AS name, substring(coalesce(n.content,''),0,300) AS snip", names=names)
    by = {r.get("name"): (r.get("snip") or "").strip().replace("\n", " ") for r in rows}
    ordered = [n for n in names if n in by]
    if not ordered:
        return JSONResponse({"ok": True, "suggest": {}})
    listing = "\n".join(f"{i+1}. {by[n][:200]}" for i, n in enumerate(ordered))
    try:
        out = await _llm_complete(_SUGGEST_PROMPT.format(n=len(ordered), listing=listing), max_tokens=400)
        m = re.search(r"\[.*\]", out, re.S)
        arr = json.loads(m.group(0)) if m else []
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"LLM: {type(exc).__name__}"}, status_code=502)
    valid = {"internal-note", "professional-guide", "public-story"}
    suggest = {}
    for i, n in enumerate(ordered):
        v = arr[i] if i < len(arr) else ""
        suggest[n] = v if v in valid else "internal-note"
    return JSONResponse({"ok": True, "suggest": suggest})


_UF_VERDICTS = {"stale", "conflict", "supplement", "inaccurate",
                # 检索质量类(2026-07-26):主语是**这次查询**而不是知识本身。
                # irrelevant=该条被召回但离题;missed=该条本该被召回却没进结果。
                # 知识本身没毛病,所以**不进拍板队列**(否则又是一个没人排的队),
                # 存成 status='diagnostic' 只做度量:面板只读展示 + 进每日日报。
                "irrelevant", "missed"}
_UF_RETRIEVAL = {"irrelevant", "missed"}


async def knowledge_feedback(request: Request) -> JSONResponse:
    """POST /api/knowledge_feedback  {episode_name, verdict, note?, tool?}

    使用现场反馈(kg-use skill 上报):模型在会话里刚用过某条知识,对它的评价
    (stale 过时 / conflict 冲突 / supplement 可补充 / inaccurate 不准确)。

    处理策略(2026-07-25 起 veto-after,事前批准队列在本系统实证会烂尾——
    ①待分层积压 1305:人工处理 2):**证据够格就自动执行,人事后可撤销**;
    不够格才进待办⑥等拍板。自动规则(全部满足才自动):
      - auto_retire:verdict∈{stale,inaccurate} 且 非canonical 且 未被人工verified
        且(replacement_name 指向的替代知识已在图 或 同判定被≥2次独立上报)
        → episode archived=true(可逆,同治理②退休语义)
      - auto_noted:verdict=supplement 且补充内容已写回(replacement_name 在图)
      - conflict 一律进队列(推翻性判断留人);verified=true 的知识一律留人。
    有界写:verdict 枚举、note 截断、episode 必须存在;同知识同 verdict 的
    pending 去重刷新并累计 report_count。撤销:待办⑥「最近自动处理」。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    name = str(body.get("episode_name") or "").strip()
    verdict = str(body.get("verdict") or "").strip()
    note = str(body.get("note") or "").strip()[:600]
    tool = str(body.get("tool") or "").strip()[:40]
    replacement = str(body.get("replacement_name") or "").strip()
    query = str(body.get("query") or "").strip()[:200]   # 检索质量类必带:哪次查询
    if not name or verdict not in _UF_VERDICTS:
        return JSONResponse(
            {"ok": False,
             "error": f"episode_name required; verdict must be one of {sorted(_UF_VERDICTS)}"},
            status_code=400)
    driver = get_status_driver()
    try:
        rows, _, _ = await driver.execute_query(
            "MATCH (n:Episodic {name: $name}) "
            "RETURN coalesce(n.verified,false) AS ver LIMIT 1", name=name)
        if not rows:
            return JSONResponse({"ok": False, "error": "unknown episode_name"}, status_code=404)
        ep_verified = bool(rows[0].get("ver"))
        canonical = name.startswith("kg-hub-canonical")
        now = datetime.now(tz=timezone.utc).isoformat()
        # —— 检索质量类:纯度量,不动知识、不排队 ——
        if verdict in _UF_RETRIEVAL:
            if not query:
                return JSONResponse(
                    {"ok": False, "error": "irrelevant/missed 必须带 query(说明是哪次检索)"},
                    status_code=400)
            fid = uuidlib.uuid4().hex[:12]
            rows, _, _ = await driver.execute_query(
                "MERGE (f:UsageFeedback {episode_name: $name, verdict: $verdict, "
                "                        query: $q, status: 'diagnostic'}) "
                "ON CREATE SET f.id = $fid, f.created_at = $now, f.report_count = 1 "
                "ON MATCH SET f.report_count = coalesce(f.report_count, 1) + 1 "
                "SET f.note = $note, f.tool = $tool, f.updated_at = $now "
                "RETURN f.id AS id",
                name=name, verdict=verdict, q=query, fid=fid, now=now, note=note, tool=tool)
            return JSONResponse({"ok": True, "id": (rows[0].get("id") if rows else fid),
                                 "status": "diagnostic",
                                 "note": "已记录为检索质量度量(不改知识、不需你拍板)"})
        repl_ok = False
        if replacement:
            rrows, _, _ = await driver.execute_query(
                "MATCH (r:Episodic {name: $r}) WHERE NOT coalesce(r.archived,false) "
                "RETURN count(r) AS c", r=replacement)
            repl_ok = bool(rrows and int(rrows[0].get("c") or 0))
        fid = uuidlib.uuid4().hex[:12]
        rows, _, _ = await driver.execute_query(
            "MERGE (f:UsageFeedback {episode_name: $name, verdict: $verdict, status: 'pending'}) "
            "ON CREATE SET f.id = $fid, f.created_at = $now, f.report_count = 1 "
            "ON MATCH SET f.report_count = coalesce(f.report_count, 1) + 1 "
            "SET f.note = $note, f.tool = $tool, f.updated_at = $now"
            + (", f.replacement_name = $repl " if repl_ok else " ") +
            "RETURN f.id AS id, f.report_count AS rc",
            name=name, verdict=verdict, fid=fid, now=now, note=note, tool=tool,
            repl=replacement)
        out_id = rows[0].get("id") if rows else fid
        rc = int(rows[0].get("rc") or 1) if rows else 1
        # —— 自动处理判定 ——
        action = None
        if (not plan_b.frozen() and verdict in ("stale", "inaccurate") and not canonical and not ep_verified
                and (repl_ok or rc >= 2)):
            action = "auto_retire"
        elif not plan_b.frozen() and verdict == "supplement" and repl_ok:
            action = "auto_noted"
        if action:
            if action == "auto_retire":
                await driver.execute_query(
                    "MATCH (n:Episodic {name: $name}) SET n.archived = true", name=name)
            await driver.execute_query(
                "MATCH (f:UsageFeedback {id: $fid}) "
                "SET f.status = 'auto_handled', f.handled_action = $a, f.handled_at = $now",
                fid=out_id, a=action, now=now)
            return JSONResponse({"ok": True, "id": out_id, "status": "auto_handled",
                                 "action": action,
                                 "undo": "反馈待办⑥「最近自动处理」可一键撤销"})
        return JSONResponse({"ok": True, "id": out_id, "status": "pending",
                             "report_count": rc})
    except Exception as exc:  # noqa: BLE001
        logger.exception("[knowledge_feedback] failed")
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                            status_code=503)


async def usage_feedback_undo(request: Request) -> JSONResponse:
    """POST /dashboard/usage_feedback_undo {id} — 撤销一条已(自动)处理的使用反馈。

    veto-after 的"否决"入口:退休类动作回滚 episode(archived=false),反馈
    退回 pending 由人重新拍板。有界写:只碰该 feedback 与其 episode 的 archived。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    fid = str(body.get("id") or "").strip()
    if not fid:
        return JSONResponse({"ok": False, "error": "need id"}, status_code=400)
    driver = get_status_driver()
    try:
        rows, _, _ = await driver.execute_query(
            "MATCH (f:UsageFeedback {id: $fid}) "
            "WHERE f.status IN ['auto_handled','handled'] "
            "RETURN f.episode_name AS name, f.handled_action AS act", fid=fid)
        if not rows:
            return JSONResponse({"ok": False, "error": "feedback not found or not handled"},
                                status_code=404)
        name, act = rows[0].get("name") or "", rows[0].get("act") or ""
        if act in ("retire", "auto_retire"):
            await driver.execute_query(
                "MATCH (n:Episodic {name: $name}) SET n.archived = false", name=name)
        await driver.execute_query(
            "MATCH (f:UsageFeedback {id: $fid}) "
            "SET f.status = 'pending', f.handled_action = NULL, f.handled_at = NULL", fid=fid)
        return JSONResponse({"ok": True, "restored": act in ("retire", "auto_retire"),
                             "episode_name": name})
    except Exception as exc:  # noqa: BLE001
        logger.exception("[usage_feedback_undo] failed")
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                            status_code=503)


async def usage_feedback_resolve(request: Request) -> JSONResponse:
    """POST /dashboard/usage_feedback_resolve  {id, action}  action: verified|retire|dismiss

    人对一条使用反馈拍板。有界写:verified→episode.verified=true;retire→archived=true
    (可逆,同退休回路;canonical 注入胶囊不可退休);dismiss→仅关闭反馈,不动知识。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    fid = str(body.get("id") or "").strip()
    action = str(body.get("action") or "").strip()
    if not fid or action not in ("verified", "retire", "dismiss"):
        return JSONResponse({"ok": False, "error": "id required; action ∈ verified|retire|dismiss"},
                            status_code=400)
    driver = get_status_driver()
    try:
        rows, _, _ = await driver.execute_query(
            "MATCH (f:UsageFeedback {id: $fid}) WHERE f.status = 'pending' "
            "RETURN f.episode_name AS name", fid=fid)
        if not rows:
            return JSONResponse({"ok": False, "error": "feedback not found or already handled"},
                                status_code=404)
        name = rows[0].get("name") or ""
        if action == "retire" and name.startswith("kg-hub-canonical"):
            return JSONResponse({"ok": False, "error": "canonical 注入胶囊不可退休"}, status_code=400)
        now = datetime.now(tz=timezone.utc).isoformat()
        if action == "verified":
            await driver.execute_query(
                "MATCH (n:Episodic {name: $name}) SET n.verified = true", name=name)
        elif action == "retire":
            await driver.execute_query(
                "MATCH (n:Episodic {name: $name}) SET n.archived = true", name=name)
        await driver.execute_query(
            "MATCH (f:UsageFeedback {id: $fid}) "
            "SET f.status = 'handled', f.handled_action = $a, f.handled_at = $now",
            fid=fid, a=action, now=now)
        return JSONResponse({"ok": True, "action": action, "episode_name": name})
    except Exception as exc:  # noqa: BLE001
        logger.exception("[usage_feedback_resolve] failed")
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                            status_code=503)


_DASH_INBOX_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>kg-hub 反馈待办</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:880px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}h2{font-size:15px;font-weight:500;margin:1.2rem 0 .4rem}
.tip{font-size:12px;color:GrayText;margin:.2rem 0 .6rem}
.item{border:1px solid color-mix(in srgb,CanvasText 14%,transparent);border-radius:10px;padding:9px 12px;margin:7px 0}
.sn{font-size:13px}.meta{color:GrayText;font-size:12px;margin-top:2px}
.ctrl{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:8px;font-size:12px}.lb{color:GrayText}
button{font:inherit;font-size:12px;padding:3px 10px;border-radius:7px;border:1px solid color-mix(in srgb,CanvasText 22%,transparent);background:transparent;color:inherit;cursor:pointer}
button.on{background:#378ADD;color:#fff;border-color:#378ADD}button.ver.on{background:#1D9E75;border-color:#1D9E75}
button.sug{border-color:#EF9F27;box-shadow:0 0 0 1px #EF9F27 inset}
.sugtag{font-size:11px;color:#BA7517}
.saved{color:#1D9E75;font-size:12px;opacity:0;transition:opacity .2s}.saved.show{opacity:1}
.go{color:#378ADD;text-decoration:none;font-size:13px}.empty{color:GrayText;font-size:13px;padding:6px 0}
.dtl{white-space:pre-wrap;font-size:12px;font-family:ui-monospace,Menlo,monospace;background:color-mix(in srgb,CanvasText 5%,transparent);border-radius:8px;padding:10px;margin-top:6px;max-height:360px;overflow:auto}.hidden{display:none}
details.how{font-size:12px;margin:.2rem 0 .5rem}details.how summary{cursor:pointer;color:#378ADD;list-style:none}details.how summary::-webkit-details-marker{display:none}
.howbody{background:color-mix(in srgb,CanvasText 5%,transparent);border-radius:10px;padding:10px 14px;margin-top:6px;line-height:1.7}
.howbody table{border-collapse:collapse;margin:.4rem 0;width:100%}.howbody th,.howbody td{border:1px solid color-mix(in srgb,CanvasText 18%,transparent);padding:4px 9px;font-size:12px;text-align:left}
.howbody th{background:color-mix(in srgb,CanvasText 8%,transparent);font-weight:500}.howbody .dim{color:GrayText}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>反馈待办</h1>
<div class=tip>系统自动列出「需要你拍板」的事，尽量一键清掉。<b id=aistat>正在让 AI 预判可见性…</b></div>
<h2>① 待分层 · <span id=c1>0</span> 条（AI 已建议，点确认或改）</h2><div id=cls></div>
<h2>② 待补运营数据 · <span id=c2>0</span> 条（标了可公开但没录表现）</h2><div id=fb></div>
<h2>③ 格式异常胶囊 · <span id=c3>0</span> 条（缺来源元数据被拦截，补标入图或丢弃）</h2><div id=quar></div>
<h2>④ 待退休 · <span id=c4>0</span> 条（过期时效内容:行情/日报/快照 >30天，一键归档，可逆）</h2><div id=retire></div>
<h2>⑤ 待归类 · <span id=c5>0</span> 条（kind 未定，去整理台集中归类）</h2><div id=uncls></div>
<h2>⑥ 使用反馈 · <span id=c6>0</span> 条待拍板</h2>
<details class=how><summary>❓ 这个分区怎么运作 —— 自动执行 + 事后否决(点开看规则)</summary><div class=howbody>
<b>来源</b>:你在任何工具里说「使用知识库」,模型用完知识后对每条提交评价(过时/冲突/可补充/不准确)。<br>
<b>处理</b>:证据够格的<b>系统直接执行</b>,不等你;只有真争议才进上面的待拍板列表。
<table>
<tr><th>评价</th><th>自动执行的条件(须全部满足)</th><th>系统动作</th></tr>
<tr><td>⚠ 过时 / ❌ 不准确</td><td>替代知识已写入图 <span class=dim>或</span> 同一判定被 ≥2 次独立上报;且不是注入胶囊、没被你标过✓已验证</td><td>🤖 自动退休(归档,<b>可逆</b>)</td></tr>
<tr><td>➕ 可补充</td><td>补充内容已写回图</td><td>🤖 自动关闭</td></tr>
<tr><td>❌ 冲突</td><td class=dim>一律不自动——推翻性判断留给人</td><td>👤 等你拍板</td></tr>
<tr><td>任何评价</td><td class=dim>目标是注入胶囊(canonical),或你标过 ✓已验证</td><td>👤 等你拍板</td></tr>
<tr><td>🔍 召回离题 / 该召回却没召回</td><td class=dim>说的是"搜得准不准",知识本身没问题</td><td>📊 只记度量(本区底部+日报),<b>不排队</b></td></tr>
</table>
<b>你的监督(两个入口,都是事后)</b>:<br>
① 每天 09:35 飞书「使用反馈日报」列出 24h 自动处理清单;<br>
② 本区底部灰色「最近自动处理(7天)」,点 <b>↩ 撤销</b> 即回滚——退休类会恢复该知识、反馈退回待拍板。<br>
<span class=dim><b>为什么不每条等你批</b>:本系统实证"事前批准队列"会烂尾(①待分层曾积压 1305 条,人工只处理过 2 条)。改为"自动执行+事后否决":可逆的、有证据的不占用你;不可逆的、有争议的才找你。</span>
</div></details>
<div id=usefb></div>
<div id=autofb style="margin-top:6px"></div>
<div id=diagfb style="margin-top:10px"></div>
<script>var D=__DATA__;var VIS=[["internal-note","内部"],["professional-guide","方法"],["public-story","可公开"]];
function tag(name,patch,cb){fetch('/dashboard/tag',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({name:name},patch))}).then(function(r){return r.json();}).then(cb).catch(function(){cb({ok:false});});}
document.getElementById('c1').textContent=D.classify.length;document.getElementById('c2').textContent=D.needfb.length;document.getElementById('c3').textContent=D.quar.length;document.getElementById('c4').textContent=D.retire.length;document.getElementById('c5').textContent=D.uncls;document.getElementById('c6').textContent=D.usefb.length;
document.getElementById('usefb').innerHTML=D.usefb.length?D.usefb.map(function(x,i){
 return '<div class=item data-ui="'+i+'"><div class=sn><b>['+x.verdict+']</b> '+(x.note||'(无说明)')+'<div class=meta>'+x.name+(x.tool?' · '+x.tool:'')+' · '+x.created+'</div><div class=meta>知识摘录: '+x.snippet+'</div></div>'
  +'<div class=ctrl><button class=ufv data-ui="'+i+'">✓采纳·标已验证</button><button class=ufr data-ui="'+i+'" style="color:#C0392B;border-color:#C0392B">采纳·退休</button><button class=ufd data-ui="'+i+'">忽略</button><button class=ufe data-ui="'+i+'">展开全文 ▾</button><a class=go href="/dashboard/curate?q='+encodeURIComponent(x.name)+'">去整理台 →</a></div><pre class="dtl hidden"></pre></div>';
}).join(''):'<div class=empty>没有待处理的使用反馈 🎉</div>';
document.getElementById('usefb').addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;var i=+b.dataset.ui;var it=D.usefb[i];var item=b.closest('.item');
 function resolve(action){b.disabled=true;fetch('/dashboard/usage_feedback_resolve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:it.id,action:action})}).then(function(r){return r.json();}).then(function(d){if(d.ok){item.remove();}else{b.disabled=false;b.textContent='失败:'+(d.error||'');}}).catch(function(){b.disabled=false;b.textContent='失败';});}
 if(b.classList.contains('ufv')){resolve('verified');}
 else if(b.classList.contains('ufr')){if(confirm('归档退休该知识?(可逆)'))resolve('retire');}
 else if(b.classList.contains('ufd')){resolve('dismiss');}
 else if(b.classList.contains('ufe')){var p=item.querySelector('.dtl');if(p.classList.contains('hidden')){p.textContent=it.detail||'(无内容)';p.classList.remove('hidden');}else{p.classList.add('hidden');}}
});
document.getElementById('autofb').innerHTML=D.autofb.length?('<div style="font-size:12px;color:GrayText;margin:.4rem 0 .2rem">最近自动处理(7天) · 事后可否决:</div>'+D.autofb.map(function(x,i){
 return '<div class=item data-ai="'+i+'" style="opacity:.75"><div class=sn style="font-size:12px"><b>['+x.verdict+'→'+x.act+']</b> '+x.name+(x.retired?'':'')+'<div class=meta>'+(x.note||'')+' · '+x.at+'</div></div><div class=ctrl><button class=ufu data-ai="'+i+'">↩ 撤销'+(x.retired?'(恢复该知识)':'')+'</button></div></div>';
}).join('')):'';
document.getElementById('diagfb').innerHTML=D.diagfb.length?('<div style="font-size:12px;color:GrayText;margin:.4rem 0 .2rem">🔍 检索质量诊断(7天,只读度量 · 不需你拍板;反映"搜得准不准",非知识本身问题):</div>'+D.diagfb.map(function(x){
 return '<div class=item style="opacity:.7"><div class=sn style="font-size:12px"><b>['+x.verdict+']</b> 查询「'+x.q+'」'+(x.rc>1?(' ×'+x.rc):'')+'<div class=meta>'+x.name+' · '+(x.note||'')+' · '+x.at+'</div></div></div>';
}).join('')):'';
document.getElementById('autofb').addEventListener('click',function(e){var b=e.target.closest('button.ufu');if(!b)return;var it=D.autofb[+b.dataset.ai];b.disabled=true;b.textContent='撤销中…';
 fetch('/dashboard/usage_feedback_undo',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:it.id})}).then(function(r){return r.json();}).then(function(d){if(d.ok){b.textContent='已撤销,退回待拍板(刷新可见)';}else{b.disabled=false;b.textContent='失败:'+(d.error||'');}}).catch(function(){b.disabled=false;b.textContent='失败';});
});
document.getElementById('uncls').innerHTML=D.uncls?('<div class=item><div class=sn>有 <b>'+D.uncls+'</b> 条知识 kind 未定(AI 判不了或没判)。</div><div class=ctrl><a class=go href="/dashboard/curate?filter=unclassified">去整理台集中归类 →</a></div></div>'):'<div class=empty>没有待归类 🎉</div>';
document.getElementById('retire').innerHTML=D.retire.length?('<div style="margin:.3rem 0"><button id=retireall style="border-color:#C0392B;color:#C0392B">全部归档 ('+D.retire.length+')</button></div>'+D.retire.map(function(x,i){
 return '<div class=item data-ri="'+i+'"><div class=sn>'+x.snippet+'<div class=meta>'+x.project+' · '+x.created+'</div></div><div class=ctrl><button class=arc data-ri="'+i+'">归档退休</button></div></div>';
}).join('')):'<div class=empty>没有待退休内容 🎉</div>';
function archiveOne(name,item,btn){btn.disabled=true;btn.textContent='归档中…';return fetch('/dashboard/archive_episode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name})}).then(function(r){return r.json();}).then(function(d){if(d.ok){if(item)item.remove();return true;}btn.disabled=false;btn.textContent='失败';return false;}).catch(function(){btn.disabled=false;btn.textContent='失败';return false;});}
document.getElementById('retire').addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;
 if(b.id==='retireall'){if(!confirm('归档全部 '+D.retire.length+' 条过期内容?(可逆)'))return;b.disabled=true;b.textContent='批量归档中…';Promise.all(D.retire.map(function(x){return fetch('/dashboard/archive_episode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:x.name})}).then(function(r){return r.json();}).then(function(d){return d&&d.ok;}).catch(function(){return false;});})).then(function(rs){var ok=rs.filter(Boolean).length,fail=rs.length-ok;document.getElementById('retire').innerHTML='<div class=empty>已归档 '+ok+' 条'+(fail?(' · '+fail+' 条失败,刷新重试'):' ✓')+'</div>';});}
 else if(b.classList.contains('arc')){var i=+b.dataset.ri;archiveOne(D.retire[i].name,b.closest('.item'),b);}
});
document.getElementById('quar').innerHTML=D.quar.length?D.quar.map(function(x,i){
 return '<div class=item data-qi="'+i+'"><div class=sn>'+x.snippet+'<div class=meta>'+x.reason+' · '+x.created+'</div></div>'
  +'<div class=ctrl><span class=lb>补标入图:</span><button class=rq data-qi="'+i+'" data-p="firsthand">亲历</button><button class=rq data-qi="'+i+'" data-p="external-article">外部文章</button><button class=rq data-qi="'+i+'" data-p="external-community">社区采集</button><button class=exq data-qi="'+i+'">展开全文 ▾</button><button class=dsq data-qi="'+i+'" style="color:#C0392B;border-color:#C0392B">丢弃</button></div><pre class="dtl hidden"></pre></div>';
}).join(''):'<div class=empty>没有被拦截的胶囊 🎉</div>';
document.getElementById('quar').addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;var i=+b.dataset.qi;var it=D.quar[i];var item=b.closest('.item');
 if(b.classList.contains('exq')){var p=item.querySelector('.dtl');if(p.classList.contains('hidden')){p.textContent=it.detail||'(无内容)';p.classList.remove('hidden');}else{p.classList.add('hidden');}}
 else if(b.classList.contains('rq')){b.disabled=true;b.textContent='入图中…';fetch('/dashboard/capsule_requeue',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source_obs_id:it.sid,provenance:b.dataset.p})}).then(function(r){return r.json();}).then(function(d){if(d.ok){item.remove();}else{b.disabled=false;b.textContent='失败';}}).catch(function(){b.disabled=false;b.textContent='失败';});}
 else if(b.classList.contains('dsq')){if(!confirm('丢弃该胶囊?(不入图;VPS 原文件仍在)'))return;fetch('/dashboard/capsule_discard',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source_obs_id:it.sid})}).then(function(r){return r.json();}).then(function(d){if(d.ok){item.remove();}});}
});
document.getElementById('cls').innerHTML=D.classify.length?D.classify.map(function(x,i){
 var vb=VIS.map(function(v){return '<button class=vis data-i="'+i+'" data-v="'+v[0]+'">'+v[1]+'</button>';}).join('');
 return '<div class=item data-i="'+i+'"><div class=sn>'+(x.prov&&x.prov.indexOf('external')===0?'<span style="font-size:11px;padding:1px 7px;border-radius:8px;background:#F6E3C5;color:#8A4B08" title="来源为外部文章/社区采集,未验证">📰 外部</span> ':'')+x.snippet+'<div class=meta>'+x.project+' · '+x.created+'</div></div>'
  +'<div class=ctrl><span class=lb>可见性:</span>'+vb+'<button class=ver data-i="'+i+'">✓已验证</button><button class=exp data-i="'+i+'">展开全文 ▾</button><button class=tr data-i="'+i+'">译中文</button><span class=sugtag data-i="'+i+'"></span><span class=saved data-i="'+i+'">✓已存</span></div><pre class="dtl hidden"></pre></div>';
}).join(''):'<div class=empty>没有待分层的知识 🎉</div>';
document.getElementById('fb').innerHTML=D.needfb.length?D.needfb.map(function(x){return '<div class=item><div class=sn>'+x.snippet+'<div class=meta>'+x.created+'</div></div><div class=ctrl><a class=go href="/dashboard/feedback?casepack='+encodeURIComponent(x.name)+'">录入表现 →</a></div></div>';}).join(''):'<div class=empty>没有待补数据 🎉</div>';
function saved(i){var s=document.querySelector('.saved[data-i="'+i+'"]');if(s){s.classList.add('show');setTimeout(function(){s.classList.remove('show');},1200);}}
document.getElementById('cls').addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;var i=+b.dataset.i;var it=D.classify[i];var item=b.closest('.item');
 if(b.classList.contains('vis')){var nv=(it.visibility===b.dataset.v)?'':b.dataset.v;tag(it.name,{visibility:nv},function(d){if(d.ok){it.visibility=d.visibility;item.querySelectorAll('.vis').forEach(function(x){x.classList.toggle('on',x.dataset.v===d.visibility&&d.visibility!=='');});saved(i);}});}
 else if(b.classList.contains('ver')){tag(it.name,{verified:!it.verified},function(d){if(d.ok){it.verified=d.verified;b.classList.toggle('on',d.verified);saved(i);}});}
 else if(b.classList.contains('exp')){var p=item.querySelector('.dtl');if(p.classList.contains('hidden')){p.textContent=it.detail||'(无内容)';p.classList.remove('hidden');}else{p.classList.add('hidden');}}
 else if(b.classList.contains('tr')){var p2=item.querySelector('.dtl');if(p2.classList.contains('hidden')){p2.textContent=it.detail||'';p2.classList.remove('hidden');}if(p2.dataset.tr){return;}var orig=p2.textContent;b.textContent='翻译中…';b.disabled=true;fetch('/dashboard/translate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:orig})}).then(function(r){return r.json();}).then(function(d){b.disabled=false;b.textContent='译中文';if(d.ok){p2.textContent=orig+'\\n\\n—— 中文翻译 ——\\n'+d.zh;p2.dataset.tr='1';}else{b.textContent='翻译失败';}}).catch(function(){b.disabled=false;b.textContent='翻译失败';});}
});
if(D.classify.length){fetch('/dashboard/suggest_tags',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({names:D.classify.map(function(x){return x.name;})})}).then(function(r){return r.json();}).then(function(d){var st=document.getElementById('aistat');if(!d.ok){st.textContent='AI 建议不可用，手动分类即可。';return;}st.textContent='AI 已建议（橙框=建议值），点确认或改。';D.classify.forEach(function(x,i){var v=d.suggest[x.name];if(!v)return;x.suggested=v;var lbl=VIS.filter(function(z){return z[0]===v;})[0];var item=document.querySelector('.item[data-i="'+i+'"]');if(!item)return;item.querySelectorAll('.vis').forEach(function(bt){bt.classList.toggle('sug',bt.dataset.v===v);});var tg=item.querySelector('.sugtag');if(tg&&lbl)tg.textContent='AI建议:'+lbl[1];});}).catch(function(){document.getElementById('aistat').textContent='AI 建议请求失败，手动分类即可。';});}else{document.getElementById('aistat').textContent='';}
</script></body></html>"""


async def dashboard_inbox(request: Request) -> HTMLResponse:
    import re as _re
    driver = get_status_driver()

    def esc(t):
        return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    async def one(cy, **p):
        rows, _, _ = await driver.execute_query(cy, **p)
        return rows

    try:
        untagged = await one(
            "MATCH (n:Episodic) WHERE NOT (n.name STARTS WITH 'kg-hub-canonical') AND n.visibility IS NULL "
            "AND (n.source_description CONTAINS 'type=feature' OR n.source_description CONTAINS 'type=bugfix' "
            "OR n.source_description CONTAINS 'type=decision' OR n.source_description CONTAINS 'type=refactor') "
            "RETURN n.name AS name, substring(coalesce(n.content,''),0,4000) AS detail, "
            "n.source_description AS source, n.created_at AS created, "
            "coalesce(n.provenance,'') AS prov "
            "ORDER BY n.created_at DESC LIMIT 15")
        pub = await one(
            "MATCH (n:Episodic) WHERE n.visibility = 'public-story' "
            "RETURN n.name AS name, substring(coalesce(n.content,''),0,160) AS snip, n.created_at AS created "
            "ORDER BY n.created_at DESC LIMIT 50")
        fbrows = await one("MATCH (f:ArticleFeedback) WHERE coalesce(f.linked_casepack,'') <> '' "
                           "RETURN DISTINCT f.linked_casepack AS l")
        quarrows = await one(
            "MATCH (q:QuarantinedCapsule) "
            "RETURN q.name AS name, q.source_obs_id AS sid, "
            "substring(coalesce(q.content,''),0,4000) AS detail, "
            "q.reason AS reason, q.created_at AS created "
            "ORDER BY q.created_at DESC LIMIT 20")
        # ④ 退休候选:过期的 time-bound(行情/日报/快照,创建 >30 天)。退休回路补"只进不出"缺口。
        # 只收 time-bound——evergreen+usage=0 是弱信号(usage 探针覆盖不全),不据此退休,免误伤。
        retire_cut = (datetime.now(tz=timezone.utc) - timedelta(days=30)).isoformat()
        retirerows = await one(
            "MATCH (n:Episodic) WHERE n.durability='time-bound' AND NOT coalesce(n.archived,false) "
            "AND NOT (n.name STARTS WITH 'kg-hub-canonical') "  # 注入胶囊不退休(掉出注入候选)
            "AND coalesce(n.created_at,'') < $cut "
            "RETURN n.name AS name, substring(coalesce(n.content,''),0,160) AS snip, "
            "n.created_at AS created, coalesce(n.origin_project,'') AS proj "
            "ORDER BY n.created_at ASC LIMIT 40", cut=retire_cut)
        unclsrows = await one(
            "MATCH (n:Episodic) WHERE NOT (n.name STARTS WITH 'kg-hub-canonical') "
            "AND (n.kind IS NULL OR n.kind='unclassified') AND NOT coalesce(n.archived,false) "
            "RETURN count(n) AS c")
        # ⑥ 使用反馈:kg-use skill 在会话现场对刚用过知识的评价,等人拍板
        ufrows = await one(
            "MATCH (f:UsageFeedback) WHERE f.status = 'pending' "
            "OPTIONAL MATCH (n:Episodic {name: f.episode_name}) "
            "RETURN f.id AS id, f.episode_name AS name, f.verdict AS verdict, "
            "coalesce(f.note,'') AS note, coalesce(f.tool,'') AS tool, "
            "coalesce(f.updated_at, f.created_at) AS created, "
            "substring(coalesce(n.content,''),0,4000) AS detail "
            "ORDER BY created DESC LIMIT 30")
        # ⑥ 底部:最近 7 天自动处理(veto-after 的否决入口)
        auto_cut = (datetime.now(tz=timezone.utc) - timedelta(days=7)).isoformat()
        autorows = await one(
            "MATCH (f:UsageFeedback) WHERE f.status = 'auto_handled' "
            "AND coalesce(f.handled_at,'') >= $cut "
            "RETURN f.id AS id, f.episode_name AS name, f.verdict AS verdict, "
            "f.handled_action AS act, coalesce(f.note,'') AS note, "
            "f.handled_at AS at ORDER BY at DESC LIMIT 12", cut=auto_cut)
        # 检索质量诊断(只读度量,不需拍板):近 7 天离题/漏召回上报
        diagrows = await one(
            "MATCH (f:UsageFeedback) WHERE f.status = 'diagnostic' "
            "AND coalesce(f.updated_at, f.created_at) >= $cut "
            "RETURN coalesce(f.query,'') AS q, f.verdict AS verdict, "
            "f.episode_name AS name, coalesce(f.note,'') AS note, "
            "coalesce(f.report_count,1) AS rc, "
            "coalesce(f.updated_at, f.created_at) AS at ORDER BY at DESC LIMIT 15",
            cut=auto_cut)
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"<p>待办取数失败: {exc}</p>", status_code=503)

    linked = {r.get("l") for r in fbrows}

    def view(r, full_key="detail"):
        src = r.get("source") or ""
        mt = _re.search(r"type=(\S+)", src)
        mp = _re.search(r"project=(\S+)", src)
        one_line = (r.get(full_key) or r.get("snip") or "").strip().replace("\n", " ")
        nm = r.get("name") or ""
        return {"name": nm,
                "type": "知识胶囊" if nm.startswith("openclaw-capsule-") else (esc(mt.group(1)) if mt else "obs"),
                "project": esc(mp.group(1)) if mp else "—",
                "snippet": esc(one_line[:400]) + ("…" if len(one_line) > 400 else ""),
                "created": (r.get("created") or "")[:16],
                "visibility": r.get("visibility") or "", "verified": False,
                "detail": (r.get("detail") or ""),
                "prov": r.get("prov") or ""}
    classify = [view(r) for r in untagged]
    needfb = []
    for r in pub:
        if r.get("name") not in linked:
            sn = (r.get("snip") or "").strip().replace("\n", " ")
            needfb.append({"name": r.get("name") or "",
                           "snippet": esc(sn[:120]) + ("…" if len(sn) > 120 else ""),
                           "created": (r.get("created") or "")[:16]})
    quar = []
    for r in quarrows:
        full = r.get("detail") or ""
        one_line = full.strip().replace("\n", " ")
        quar.append({"name": r.get("name") or "", "sid": r.get("sid") or "",
                     "snippet": esc(one_line[:400]) + ("…" if len(one_line) > 400 else ""),
                     "reason": esc(r.get("reason") or ""),
                     "created": (r.get("created") or "")[:16], "detail": full})
    retire = []
    for r in retirerows:
        sn = (r.get("snip") or "").strip().replace("\n", " ")
        retire.append({"name": r.get("name") or "",
                       "snippet": esc(sn[:120]) + ("…" if len(sn) > 120 else ""),
                       "created": (r.get("created") or "")[:10],
                       "project": esc(r.get("proj") or "—")})
    uncls = int(unclsrows[0].get("c") or 0) if unclsrows else 0
    _VLABEL = {"stale": "过时", "conflict": "冲突", "supplement": "可补充", "inaccurate": "不准确",
               "irrelevant": "召回离题", "missed": "该召回却没召回"}
    usefb = []
    for r in ufrows:
        full = r.get("detail") or ""
        one_line = full.strip().replace("\n", " ")
        usefb.append({"id": r.get("id") or "", "name": esc(r.get("name") or ""),
                      "verdict": _VLABEL.get(r.get("verdict"), esc(r.get("verdict") or "")),
                      "note": esc((r.get("note") or "")[:300]),
                      "tool": esc(r.get("tool") or ""),
                      "created": (r.get("created") or "")[:16],
                      "snippet": esc(one_line[:300]) + ("…" if len(one_line) > 300 else ""),
                      "detail": full})
    _ALABEL = {"auto_retire": "已自动退休", "auto_noted": "已记录(补充已写回)"}
    autofb = []
    for r in autorows:
        autofb.append({"id": r.get("id") or "", "name": esc(r.get("name") or ""),
                       "verdict": _VLABEL.get(r.get("verdict"), esc(r.get("verdict") or "")),
                       "act": _ALABEL.get(r.get("act"), esc(r.get("act") or "")),
                       "retired": (r.get("act") == "auto_retire"),
                       "note": esc((r.get("note") or "")[:160]),
                       "at": (r.get("at") or "")[:16]})
    diagfb = []
    for r in diagrows:
        diagfb.append({"q": esc(r.get("q") or ""),
                       "verdict": _VLABEL.get(r.get("verdict"), esc(r.get("verdict") or "")),
                       "name": esc(r.get("name") or ""),
                       "note": esc((r.get("note") or "")[:160]),
                       "rc": int(r.get("rc") or 1), "at": (r.get("at") or "")[:16]})
    data_json = json.dumps({"classify": classify, "needfb": needfb, "quar": quar,
                            "retire": retire, "uncls": uncls, "usefb": usefb,
                            "autofb": autofb, "diagfb": diagfb},
                           ensure_ascii=False).replace("</", "<\\/")
    return HTMLResponse(_DASH_INBOX_HTML.replace("__DATA__", data_json))


_DASH_REFINERY_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta http-equiv=refresh content=60>
<title>kg-hub 精炼层</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:860px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}h2{font-size:15px;font-weight:500;margin:1.2rem 0 .4rem}
.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:1rem 0}
.mc{background:color-mix(in srgb,CanvasText 6%,transparent);border-radius:8px;padding:.7rem .9rem}
.mc .l{font-size:13px;color:GrayText}.mc .v{font-size:22px;font-weight:500}.mc .s{font-size:12px;color:GrayText}
.ts{color:GrayText;font-size:12px}.warn{color:#C0392B}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>⚗️ 精炼层(refinery)</h1>
<div class=ts id=hb></div>
<h2>Level-1:claude-mem 复活线</h2><div class=cards id=l1></div>
<h2>fact 层质量(Phase B' 预拆的疗效指标)</h2><div class=cards id=fq></div>
<div class=ts>基线 2026-07-28:文献元数据型 fact 611 条(4.4%)· 中文洞察查询命中 0/10 · 预拆前每篇长文档洞察 fact≈0。指标向好 = 预拆在起作用。</div>
<script>var D=__DATA__;
document.getElementById('hb').textContent=(D.heartbeat_ts&&!D.heartbeat_invalid?('refinery 最后心跳: '+D.heartbeat_ts+' UTC'+(D.stale?' ⚠ 超过10分钟未见心跳（预警；15分钟才触发采集链路告警）':'')):(D.heartbeat_invalid?'⚠ status.json 的 heartbeat_at 非法或来自未来，无法作为存活信号':(D.heartbeat_missing?'⚠ status.json 未含 heartbeat_at，等待 refinery 新版本部署':'⚠ 尚无 status.json——refinery 容器未启动或共享卷未挂')))+(D.progress_ts?(' · 最近处理状态: '+D.progress_ts+' UTC'):'')+(D.last_error?(' · ⚠ 最近错误: '+D.last_error):'');
var s=D.l1;document.getElementById('l1').innerHTML='<div class=mc><div class=l>积压剩余</div><div class=v>'+s.backlog_remaining+'</div><div class=s>工作窗口'+(s.window_open?'开':'关')+' · 每轮'+s.per_cycle+'条</div></div><div class=mc><div class=l>已入图(水印)</div><div class=v>'+s.ingested+'</div><div class=s>拒绝 '+s.rejected+' · 失败 '+s.failed+'</div></div><div class=mc><div class=l>IngestedKey</div><div class=v>'+D.keys.ok+'</div><div class=s>pending '+D.keys.pending+' · error '+D.keys.error+'</div></div>';
var f=D.fq;document.getElementById('fq').innerHTML='<div class=mc><div class=l>fact 总数</div><div class=v>'+f.total+'</div></div><div class=mc><div class=l>文献元数据型占比</div><div class="v'+(f.meta_pct>4.4?' warn':'')+'">'+f.meta_pct+'%</div><div class=s>'+f.meta+' 条 · 目标:随预拆下降</div></div><div class=mc><div class=l>预拆产物</div><div class=v>'+f.predigest_children+'</div><div class=s>子observation · registry标记 '+f.registry+'</div></div>';
</script></body></html>"""


_DASH_GATEWAY_USAGE_HTML = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta http-equiv=refresh content=300>
<title>kg-hub 模型用量与成本</title>
<style>:root{color-scheme:light dark}
body{font-family:-apple-system,system-ui,"PingFang SC",sans-serif;max-width:900px;margin:1.5rem auto;padding:0 1rem;background:Canvas;color:CanvasText;line-height:1.6}
a.back{font-size:13px;color:GrayText;text-decoration:none}h1{font-size:20px;font-weight:500;margin:.3rem 0}
.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:1rem 0}
.mc{background:color-mix(in srgb,CanvasText 6%,transparent);border-radius:8px;padding:.7rem .9rem}
.mc .l{font-size:13px;color:GrayText}.mc .v{font-size:22px;font-weight:500}
.lbl{font-size:12px;color:GrayText;margin:1.3rem 0 .3rem}
.row{display:flex;align-items:center;gap:10px;padding:5px 0;border-bottom:1px solid color-mix(in srgb,CanvasText 12%,transparent)}
.nm{width:132px;font-family:ui-monospace,Menlo,monospace;font-size:12px;flex:none}
.bar{width:150px;height:6px;border-radius:3px;overflow:hidden;background:color-mix(in srgb,CanvasText 10%,transparent);flex:none}
.bar>i{display:block;height:100%;background:#5B8FF9}
.ct{font-size:12px;width:56px;text-align:right;flex:none;font-family:ui-monospace,monospace}
.ts{color:GrayText;font-size:12px}
.warn{background:#FDEDED;color:#8A1C1C;border-radius:8px;padding:.5rem .8rem;font-size:13px;margin:.6rem 0}
.note{font-size:12px;color:GrayText;margin:.4rem 0 0}
.chead{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin:1.3rem 0 .2rem}
.chead .t{font-size:13px;color:GrayText}.chead .u{font-size:12px;color:GrayText}
.seg{margin-left:auto;display:flex;gap:2px;background:color-mix(in srgb,CanvasText 10%,transparent);border-radius:999px;padding:2px}
.seg button{border:0;background:transparent;color:GrayText;font:inherit;font-size:12px;padding:3px 12px;border-radius:999px;cursor:pointer}
.seg button[aria-pressed=true]{background:color-mix(in srgb,CanvasText 22%,transparent);color:CanvasText}
.lg{display:flex;flex-wrap:wrap;gap:10px 18px;margin:.5rem 0 0;font-size:12px}
.lg span.i{display:inline-flex;align-items:center;gap:5px}
.lg i{width:9px;height:9px;border-radius:2px;display:inline-block}
.lg b{font-weight:500;font-family:ui-monospace,monospace}
.lg u{text-decoration:none;color:GrayText}</style></head><body>
<a class=back href="/portal">← 报表门户</a><h1>模型用量与成本</h1>
<div id=warn></div>
<div class=note id=note></div>
<div class=cards id=cards></div>
<div class=chead><span class=t id=chartTitle></span><span class=u id=chartUnit></span>
<span class=seg id=seg></span></div>
<div id=chart></div><div class=lg id=legend></div>
<div class=lbl>按月</div><div id=monthly></div>
<div class=lbl>按日（最近 14 天）</div><div id=daily></div>
<div class=lbl>按小时（最近 48 小时）</div><div id=hourly></div>
<script>
const D=__DATA__;
// 一律 textContent 写入：标签与 business_key 来自见证库，虽已校验过形状，
// 但看板不该是第二道信任边界。
function put(id,txt){const e=document.getElementById(id);if(txt){e.textContent=txt}else{e.remove()}}
if(D.error){const w=document.getElementById('warn');w.className='warn';w.textContent=D.error}
document.getElementById('note').textContent=
 '「调用量」= 网关放行并发起外呼的次数（成本代理，非 token 账单）。403/限流在外呼前被拒，不计入。'
 +'快照 '+(D.generated_at||'—')+'（小时窗 '+(D.window&&D.window.hourly_hours||'—')
 +'h／日窗 '+(D.window&&D.window.daily_days||'—')+'d）'
 +(D.backlog_at?('；积压快照 '+D.backlog_at):'');
const cards=document.getElementById('cards');
function card(label,value){const d=document.createElement('div');d.className='mc';
 const l=document.createElement('div');l.className='l';l.textContent=label;
 const v=document.createElement('div');v.className='v';v.textContent=value;
 d.append(l,v);cards.append(d)}
Object.keys(D.totals||{}).sort().forEach(k=>card(k,D.totals[k]));
if(typeof D.backlog==='number')card('kg-hub 待入图积压',D.backlog);
if(!Object.keys(D.totals||{}).length&&typeof D.backlog!=='number')card('暂无数据','—');
function bars(rows,labelKey,target,keep){
 const box=document.getElementById(target);
 const buckets=new Map();
 (rows||[]).forEach(r=>{const k=String(r[labelKey]);
  if(!buckets.has(k))buckets.set(k,new Map());
  buckets.get(k).set(String(r.business_key),Number(r.count)||0)});
 let labels=[...buckets.keys()].sort().reverse();
 if(keep)labels=labels.slice(0,keep);
 if(!labels.length){const e=document.createElement('div');e.className='ts';
  e.textContent='暂无数据';box.append(e);return}
 const peak=Math.max(...labels.map(l=>[...buckets.get(l).values()].reduce((a,b)=>a+b,0)),1);
 labels.forEach(l=>{const per=buckets.get(l);
  const total=[...per.values()].reduce((a,b)=>a+b,0);
  const row=document.createElement('div');row.className='row';
  const nm=document.createElement('span');nm.className='nm';nm.textContent=l;
  const bar=document.createElement('span');bar.className='bar';
  const fill=document.createElement('i');fill.style.width=Math.max(2,Math.round(total*100/peak))+'%';
  bar.append(fill);
  const ct=document.createElement('span');ct.className='ct';ct.textContent=total;
  const dt=document.createElement('span');dt.className='ts';dt.style.flex='1';
  dt.textContent=[...per.entries()].sort().map(([k,v])=>k.split('.')[0]+' '+v).join(' · ');
  row.append(nm,bar,ct,dt);box.append(row)})}
// ---- 逐小时堆叠柱 ----
// 两个口径**绝不混算**:网关记的是模型调用次数,refinery 记的是观测条数,实测差约
// 20 倍(一条观测要抽实体/关系/去重/摘要)。所以下钻换的不只是分组,连单位一起换,
// 标题上如实写明。宁可让人多看一眼,也不要给一个看起来精确的假比例。
const PALETTE=['#5B8FF9','#7B61FF','#5AD8A6','#F6BD16','#E8684A','#6DC8EC'];
function colorOf(i){return PALETTE[i%PALETTE.length]}
function seriesByKey(n){
 const hours=[...new Set((D.hourly||[]).map(r=>String(r.hour)))].sort().slice(-n);
 const keys=[...new Set((D.hourly||[]).map(r=>String(r.business_key)))].sort();
 const at=new Map();(D.hourly||[]).forEach(r=>at.set(r.hour+'|'+r.business_key,Number(r.count)||0));
 return {hours:hours,keys:keys,get:(h,k)=>at.get(h+'|'+k)||0,
   unit:'调用次数（网关放行的外呼）',title:'逐小时调用量 · 按业务 key（近 24 小时，跨 UTC 日）'}}
function seriesByLine(n){
 const bh=D.budget_hourly||{},hours=Object.keys(bh).sort().slice(-n);
 const keys=[...new Set(hours.flatMap(h=>Object.keys(bh[h]||{})))].sort();
 const LB={backlog:'积压处理 backlog',live:'实时数据 live'};
 return {hours:hours,keys:keys,label:k=>LB[k]||k,
   get:(h,k)=>{const v=(bh[h]||{})[k]||{};return (Number(v.ingested)||0)+(Number(v.rejected)||0)},
   unit:'观测条数（终态：入图＋拒绝）—— 不是调用次数，两者实测差约 20 倍',
   title:'逐小时处理量 · kg_hub.entity_extract 下钻到两条线'}}
let MODE='key';
function draw(){
 const n=24,S=MODE==='key'?seriesByKey(n):seriesByLine(n);
 document.getElementById('chartTitle').textContent=S.title;
 document.getElementById('chartUnit').textContent='单位：'+S.unit;
 const box=document.getElementById('chart'),lg=document.getElementById('legend');
 box.textContent='';lg.textContent='';
 if(!S.hours.length||!S.keys.length){const e=document.createElement('div');e.className='ts';
  e.textContent=MODE==='key'?'暂无用量快照':'暂无去向账 —— refinery 需跑过一轮窗口才会产生';
  box.append(e);return}
 const W=880,H=210,PL=44,PB=22;
 const peak=Math.max(1,...S.hours.map(h=>S.keys.reduce((a,k)=>a+S.get(h,k),0)));
 const NS='http://www.w3.org/2000/svg';
 function el(t,a){const e=document.createElementNS(NS,t);for(const k in a)e.setAttribute(k,a[k]);return e}
 const svg=el('svg',{viewBox:'0 0 '+W+' '+H,width:'100%'});
 [0,.5,1].forEach(f=>{const y=(H-PB)-(H-PB-10)*f;
  svg.append(el('line',{x1:PL,x2:W,y1:y,y2:y,stroke:'currentColor','stroke-opacity':.15}));
  const t=el('text',{x:0,y:y+4,'font-size':11,fill:'currentColor','fill-opacity':.5});
  t.textContent=Math.round(peak*f);svg.append(t)});
 const bw=(W-PL)/S.hours.length;
 S.hours.forEach((h,hi)=>{let acc=0;
  S.keys.forEach((k,ki)=>{const v=S.get(h,k);if(!v)return;
   const hh=(H-PB-10)*v/peak,y=(H-PB)-hh-acc;acc+=hh;
   const r=el('rect',{x:PL+hi*bw+bw*0.15,y:y,width:Math.max(1,bw*0.7),
                      height:Math.max(1,hh),fill:colorOf(ki),rx:1});
   const ti=document.createElementNS(NS,'title');
   ti.textContent=h+'  '+(S.label?S.label(k):k)+'  '+v;r.append(ti);svg.append(r)});
  if(hi%6===0||hi===S.hours.length-1){
   const t=el('text',{x:PL+hi*bw,y:H-6,'font-size':11,fill:'currentColor','fill-opacity':.5});
   t.textContent=h.slice(-2)+':00';svg.append(t)}});
 box.append(svg);
 // 占比的分子**只能取当日**那些小时。柱子画的是近 24 小时,会跨两个 UTC 配额日,
 // 拿跨日合计去除以日上限必然超 100%——实测第一版就显示成了「10000 / 5000 (200%)」。
 // 额度是按 UTC 日重置的,所以分子分母必须落在同一天。
 const dayOf=h=>String(h).slice(0,10);
 const today=S.hours.length?dayOf(S.hours[S.hours.length-1]):null;
 S.keys.forEach((k,ki)=>{const tot=S.hours.reduce((a,h)=>a+S.get(h,k),0);
  const sp=document.createElement('span');sp.className='i';
  const sw=document.createElement('i');sw.style.background=colorOf(ki);
  const nm=document.createElement('span');nm.textContent=(S.label?S.label(k):k)+' ';
  const b=document.createElement('b');b.textContent=tot;
  sp.append(sw,nm,b);
  const u=document.createElement('u');
  if(MODE==='key'){const cap=(D.limits||{})[k];
   const dayTot=S.hours.filter(h=>dayOf(h)===today).reduce((a,h)=>a+S.get(h,k),0);
   u.textContent=' ｜今日 '+dayTot+(cap?(' / '+cap+'（'+Math.round(dayTot*100/cap)+'%）'):' ／上限未知');
  }else{u.textContent=' （近 24h 合计）'}
  sp.append(u);lg.append(sp)})}
const seg=document.getElementById('seg');
[['key','业务 key'],['line','下钻：backlog / live']].forEach(function(pair){
 const b=document.createElement('button');b.textContent=pair[1];
 b.setAttribute('aria-pressed',String(pair[0]===MODE));
 b.onclick=function(){MODE=pair[0];
  [].forEach.call(seg.children,c=>c.setAttribute('aria-pressed',String(c===b)));draw()};
 seg.append(b)});
draw();
bars(D.monthly,'month','monthly',0);
bars(D.daily,'day','daily',14);
bars(D.hourly,'hour','hourly',48);
</script></body></html>"""


async def gateway_usage_snapshot(request: Request) -> JSONResponse:
    """Return the historical aggregate behind the NAS gateway dashboard.

    数据来自 tools/export_gateway_usage.py 定时导出的快照(共享卷 ro),**不直接查
    回滚见证库** —— 网关把见证不可用当致命(对外 503「网关本地配置不可用」),任何
    在请求路径上碰那个库的读者都可能把整条链路打成 503(T-0046 已实测其敏感度)。
    导出器读文件副本、与活库零锁交互。

    「调用量」是**成本代理**而非账单:计的是网关放行并发起外呼的次数(见证
    attempts / daily_counts),不含 token 数;403 与限流在外呼前被拒,不计入。
    """
    data: dict = {"totals": {}, "monthly": [], "daily": [], "hourly": [],
                  "window": {}, "generated_at": None, "backlog": None,
                  "backlog_at": None, "error": None,
                  # 每个 business_key 的当前日上限 —— "5000 额度被谁占了多少"要有分母
                  "limits": {},
                  # refinery 的小时级去向账(单位:观测条数,与调用次数差约 20 倍)
                  "budget_hourly": {}, "budget_day": None}
    path = Path(os.environ.get("KG_HUB_GATEWAY_USAGE", "/gateway-usage/usage.json"))
    try:
        if path.exists():
            snapshot = json.loads(path.read_text())
            for key in ("totals", "monthly", "daily", "hourly", "window",
                        "generated_at"):
                if key in snapshot:
                    data[key] = snapshot[key]
            # 分母取"当前有效额度"而非审批上限:后者不是正在执行的那一个。
            limits = snapshot.get("effective_limits")
            if isinstance(limits, dict):
                data["limits"] = {
                    k: v.get("daily_requests") for k, v in limits.items()
                    if isinstance(v, dict) and isinstance(v.get("daily_requests"), int)}
        else:
            data["error"] = f"用量快照不存在({path})—— 导出器未运行或共享卷未挂"
    except Exception as exc:  # noqa: BLE001
        data["error"] = f"用量快照不可读:{type(exc).__name__}"

    # 积压:refinery 的 backlog_remaining 是 kg-hub 侧唯一权威数字。
    try:
        rp = Path(os.environ.get("KG_HUB_REFINERY_STATUS",
                                 "/refinery-state/status.json"))
        if rp.exists():
            rstatus = json.loads(rp.read_text())
            if isinstance(rstatus.get("backlog_remaining"), int):
                data["backlog"] = rstatus["backlog_remaining"]
            data["backlog_at"] = (rstatus.get("ts") or "")[:19] or None
            # 下钻用:kg_hub.entity_extract 这一条线内部,积压 vs 实时各占多少。
            # 只有 refinery 知道这件事,网关那边只看得到一个 business_key。
            budget = rstatus.get("budget_today")
            if isinstance(budget, dict):
                hourly = budget.get("hourly")
                if isinstance(hourly, dict):
                    data["budget_hourly"] = hourly
                data["budget_day"] = budget.get("day")
    except Exception:  # noqa: BLE001
        pass

    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    # This intentionally returns data only. The visual model-usage module lives
    # exclusively in the NAS model gateway dashboard; keeping a second kg-hub
    # page made it too easy to compare incompatible units or stale snapshots.
    return JSONResponse(json.loads(payload))


async def dashboard_refinery(request: Request) -> HTMLResponse:
    """精炼层看板:refinery status.json(共享卷 ro)+ 图内 fact 层质量指标。"""
    driver = get_status_driver()

    async def cnt(cy, **p):
        rows, _, _ = await driver.execute_query(cy, **p)
        return int(rows[0].get("c") or 0) if rows else 0

    status, heartbeat_ts, progress_ts, stale, heartbeat_invalid = {}, "", "", False, False
    try:
        sp = Path(os.environ.get("KG_HUB_REFINERY_STATUS", "/refinery-state/status.json"))
        if sp.exists():
            status = json.loads(sp.read_text())
            heartbeat_raw = status.get("heartbeat_at")
            heartbeat_ts = (heartbeat_raw or "")[:19]
            progress_ts = (status.get("ts") or "")[:19]
            try:
                age = (datetime.now(tz=timezone.utc)
                       - datetime.fromisoformat(str(heartbeat_raw).replace("Z", "+00:00"))).total_seconds()
                if age < 0:
                    raise ValueError("heartbeat_at is in the future")
                stale = age > 600
            except Exception:  # noqa: BLE001
                heartbeat_invalid = bool(heartbeat_raw)
    except Exception:  # noqa: BLE001
        logger.exception("[dashboard_refinery] status.json read failed")

    try:
        total = await cnt("MATCH ()-[e:RELATES_TO]->() RETURN count(e) AS c")
        meta = await cnt(
            "MATCH ()-[e:RELATES_TO]->() WHERE e.fact CONTAINS 'documents that' "
            "OR e.fact CONTAINS 'was extracted from' OR e.fact CONTAINS 'belongs to the' "
            "OR e.fact CONTAINS 'references the' RETURN count(e) AS c")
        children = await cnt(
            "MATCH (n:Episodic) WHERE n.predigest = true RETURN count(n) AS c")
        registry = await cnt(
            "MATCH (n:Episodic) WHERE n.kind = 'registry' RETURN count(n) AS c")
        k_ok = await cnt("MATCH (k:IngestedKey) WHERE k.status='ok' RETURN count(k) AS c")
        k_pend = await cnt("MATCH (k:IngestedKey) WHERE k.status='pending' RETURN count(k) AS c")
        k_err = await cnt("MATCH (k:IngestedKey) WHERE k.status='error' RETURN count(k) AS c")
    except Exception as exc:  # noqa: BLE001
        return HTMLResponse(f"<p>精炼层取数失败: {exc}</p>", status_code=503)

    wmk = status.get("watermark") or {}
    data = {
        "heartbeat_ts": heartbeat_ts, "progress_ts": progress_ts,
        "heartbeat_missing": bool(status) and not heartbeat_ts,
        "heartbeat_invalid": heartbeat_invalid, "stale": stale,
        "last_error": str(status.get("last_error") or "")[:160],
        "l1": {"backlog_remaining": status.get("backlog_remaining", "—"),
               "window_open": bool(status.get("backlog_window_open")),
               "per_cycle": status.get("per_cycle", 15),
               "ingested": wmk.get("ingested", "—"),
               "rejected": wmk.get("rejected", "—"),
               "failed": wmk.get("failed", "—")},
        "keys": {"ok": k_ok, "pending": k_pend, "error": k_err},
        "fq": {"total": total, "meta": meta,
               "meta_pct": round(100 * meta / max(total, 1), 1),
               "predigest_children": children, "registry": registry},
    }
    data_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return HTMLResponse(_DASH_REFINERY_HTML.replace("__DATA__", data_json))


_TRANSLATE_PROMPT = """把下面内容翻译成**简体中文**。代码、命令、路径、标识符、URL、
专有名词保持原样不译。已是中文的部分原样保留。只输出译文，不要任何解释或前缀。

原文：
{text}
"""


async def dashboard_translate(request: Request) -> JSONResponse:
    """POST /dashboard/translate {text} — 把详情正文(常为英文)译成中文。复用 server
    的 LLM 端点。有界:只吃 text、只回译文。免鉴权(tailnet+只读式)。"""
    try:
        b = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    text = (b.get("text") or "").strip()[:6000]
    if not text:
        return JSONResponse({"ok": False, "error": "empty"}, status_code=400)
    try:
        zh = await _llm_complete(_TRANSLATE_PROMPT.format(text=text), max_tokens=2200)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"LLM: {type(exc).__name__}"}, status_code=502)
    return JSONResponse({"ok": True, "zh": zh.strip()})


@asynccontextmanager
async def _application_lifespan(app):
    from utils.loop_block_probe import start_probe, stop_probe
    start_probe()
    await _start_reconciliation_mailbox()
    from utils.gateway_queue import receipt_loop
    from utils import sqlite_anchor
    if INGEST_BACKUP_PATH:
        # T-0234: keep -wal/-shm of the two hot WAL databases from being
        # deleted and recreated on every open/close (see utils/sqlite_anchor).
        await asyncio.to_thread(sqlite_anchor.hold_backup_databases,
                                INGEST_BACKUP_PATH, journal_from_backup_env)
    receipt_task = None
    try:
        if INGEST_BACKUP_PATH:
            async def verify_queue_business_result(sd, sid):
                from utils.task_execution import read_task
                driver = get_status_driver()
                row = await read_task(driver, sd, sid)
                if row and await _persisted_business_result(driver, row):
                    return 'neo4j:ingest:' + str(row.get('episode_uuid') or row.get('created_by_request'))
                return None
            receipt_task = asyncio.create_task(receipt_loop(journal_from_backup_env,
                gateway_base_url(), gateway_token(), verify_result=verify_queue_business_result), name='model-queue-business-receipts')
        yield
    finally:
        if receipt_task is not None:
            receipt_task.cancel()
            try:
                await receipt_task
            except asyncio.CancelledError:
                pass
        await _stop_reconciliation_mailbox()
        await stop_probe()
        sqlite_anchor.release_all()


app = Starlette(
    debug=False,
    lifespan=_application_lifespan,
    routes=[
        Route("/", portal, methods=["GET"]),
        Route("/portal", portal, methods=["GET"]),
        Route("/portal_manifest", portal_manifest, methods=["GET"]),
        Route("/dashboard/capsules", dashboard_capsules, methods=["GET"]),
        Route("/dashboard/usage", dashboard_usage, methods=["GET"]),
        Route("/dashboard/knowledge", dashboard_knowledge, methods=["GET"]),
        Route("/dashboard/utilization", dashboard_utilization, methods=["GET"]),
        Route("/dashboard/tools", dashboard_tools, methods=["GET"]),
        Route("/dashboard/curate", dashboard_curate, methods=["GET"]),
        Route("/dashboard/refinery", dashboard_refinery, methods=["GET"]),
        Route("/api/gateway-usage", gateway_usage_snapshot, methods=["GET"]),
        Route("/dashboard/pipeline",
              lambda request: RedirectResponse("/dashboard/flow", status_code=301),
              methods=["GET"]),
        Route("/dashboard/tag", dashboard_tag, methods=["POST"]),
        Route("/dashboard/capsule_requeue", capsule_requeue, methods=["POST"]),
        Route("/dashboard/archive_episode", archive_episode, methods=["POST"]),
        Route("/dashboard/capsule_discard", capsule_discard, methods=["POST"]),
        Route("/dashboard/casepack", dashboard_casepack, methods=["POST"]),
        Route("/dashboard/feedback", dashboard_feedback, methods=["GET"]),
        Route("/dashboard/feedback", feedback_submit, methods=["POST"]),
        Route("/dashboard/inbox", dashboard_inbox, methods=["GET"]),
        Route("/dashboard/suggest_tags", dashboard_suggest_tags, methods=["POST"]),
        Route("/dashboard/translate", dashboard_translate, methods=["POST"]),
        Route("/dashboard/usage_feedback_resolve", usage_feedback_resolve, methods=["POST"]),
        Route("/dashboard/usage_feedback_undo", usage_feedback_undo, methods=["POST"]),
        Route("/dashboard/topology", dashboard_topology, methods=["GET"]),
        Route("/dashboard/flow", dashboard_flow, methods=["GET"]),
        Route("/dashboard/flow.json", dashboard_flow_json, methods=["GET"]),
        Route("/dashboard/breakers", breakers_state, methods=["GET"]),
        Route("/dashboard/breaker", breakers_set, methods=["POST"]),
        Route("/api/topology/report", topology_report, methods=["POST"]),
        Route("/api/topology/latest", topology_latest, methods=["GET"]),
        Route("/dashboard/monitor", dashboard_monitor, methods=["GET"]),
        Route("/dashboard/monitor/status", monitor_status, methods=["GET"]),
        Route("/api/knowledge_feedback", knowledge_feedback, methods=["POST"]),
        Route("/health", health, methods=["GET"]),
        Route("/api/model-readiness", model_readiness, methods=["GET"]),
        Route("/api/archive-probe", archive_probe, methods=["GET"]),
        *(Route("/api/raw/" + op, raw_request, methods=["POST"]) for op in plan_b.ENDPOINTS),
        Route("/api/ingest", ingest, methods=["POST"]),
        Route("/api/extraction/capabilities", extraction_capabilities, methods=["GET"]),
        Route("/api/extraction/repair/preview", extraction_repair_preview, methods=["POST"]),
        Route("/api/extraction/repair", extraction_repair_status, methods=["GET"]),
        Route("/api/extraction/repair", extraction_repair_apply, methods=["POST"]),
        Route("/api/graph/governance/preview", graph_governance_preview, methods=["POST"]),
        Route("/api/graph/governance", graph_governance_status, methods=["GET"]),
        Route("/api/graph/governance", graph_governance_apply, methods=["POST"]),
        Route("/api/ingest_extracted", ingest_extracted, methods=["POST"]),
        Route("/api/ingest_extracted/check", ingest_extracted_check, methods=["POST"]),
        Route("/api/ingest/check_names", ingest_check_names, methods=["POST"]),
        Route("/api/drain", drain, methods=["POST"]),
        Route("/api/ingest/status", ingest_status, methods=["GET"]),
        Route("/api/ingest/reconciliation", ingest_reconciliation, methods=["GET"]),
        Route("/api/ingest/reconciliation/check", ingest_reconciliation_check, methods=["POST"]),
        Route("/api/queue_stats", queue_stats, methods=["GET"]),
        Route("/api/search", search, methods=["GET"]),
        Route("/api/search_semantic", search_semantic, methods=["GET"]),
        Route("/api/canonical_context", canonical_context, methods=["GET"]),
        Route("/api/usage_ranking", usage_ranking, methods=["GET"]),
        Route("/api/stats", stats, methods=["GET"]),
        Route("/api/quality-summary", quality_summary, methods=["GET"]),
        Route("/api/episode_search", episode_search, methods=["GET"]),
        Route("/api/episode", episode_fetch, methods=["GET"]),
        Route("/api/episode_exact_match", episode_exact_match, methods=["POST"]),
        Route("/api/node_neighbors", node_neighbors, methods=["GET"]),
        Route("/api/path_between", path_between, methods=["GET"]),
    ],
    # 看板把数据内联进 HTML，走 Tailscale DERP 中转时每秒只有十几 KB；
    # Starlette 的 GZip 自动跳过 text/event-stream，不影响流式响应。
    middleware=[Middleware(GZipMiddleware, minimum_size=1024),
                Middleware(BearerAuthMiddleware)],
)


if __name__ == "__main__":
    # Boot-race mitigation: server lazy-inits graphiti on first request, but if
    # FalkorDB isn't up at startup, the first incoming request would hit
    # ConnectionError. Block startup until FalkorDB is reachable (up to 90s).
    # If FalkorDB never comes up, KeepAlive will restart us after ThrottleInterval=30s.
    if not wait_for_falkordb(timeout_seconds=90.0):
        print("[fatal] FalkorDB not ready after 90s — exiting; launchd KeepAlive will retry")
        sys.exit(2)

    import uvicorn  # noqa: E402

    uvicorn.run(app, host=HOST, port=PORT, log_level="info", access_log=plan_b.MODE == "off")
