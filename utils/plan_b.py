"""Opt-in HTTP boundary for the raw archive. No model or legacy graph imports."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from starlette.background import BackgroundTask
from starlette.responses import JSONResponse

from utils import token_auth, raw_rank
from utils.canonical_docs import CANONICAL_DOCS
from utils.provenance import classify_provenance, has_recognizable_source

MODE = os.environ.get("KG_HUB_PLAN_B", "off").strip()
if MODE not in ("off", "shadow", "active"):
    raise RuntimeError("invalid KG_HUB_PLAN_B")

BLOCKED = frozenset({
    "/api/ingest", "/api/ingest_extracted", "/api/extraction/repair",
    "/api/graph/governance", "/dashboard/suggest_tags", "/dashboard/translate",
    "/dashboard/capsule_requeue", "/dashboard/casepack",
})
# The ordinary API token does not confer raw access. No wildcard scopes.
GRANTS = {
    "TOKEN": ("ingest", "status"),
    "READ_TOKEN": ("search", "episode"),
    "CANONICAL_TOKEN": ("canonical", "canonical/status"),
    "TASK_TOKEN": ("task", "task/status"),
    "VPS_TOKEN": ("vps", "vps/status"),
}
ENDPOINTS = tuple(op for ops in GRANTS.values() for op in ops)
ROOT = Path(__file__).resolve().parents[1]
DOCS = {doc["path"]: doc for doc in CANONICAL_DOCS}
MAX_REQUEST = 1024 * 1024
RANK_CAP = 2000
RANK_CHARS = 4 * 1024 * 1024
_RANK_LOCK = asyncio.Lock()


def frozen():
    return MODE == "active" or os.getenv("KG_HUB_BACKGROUND_FROZEN") == "1"


def projects():
    allowed = {p.strip() for p in os.getenv("KG_HUB_RAW_PROJECTS", "").split(",") if p.strip()}
    if os.getenv("KG_HUB_RAW_TASK_WRITE_ONLY", "0") != "0":
        allowed.discard("task-hub")
    return allowed


def authorize(op, token, master):
    if MODE == "off" or not token or token == master or token_auth.principal_for(token):
        return False
    matches = [ops for key, ops in GRANTS.items() if hmac.compare_digest(
        os.getenv("KG_HUB_RAW_" + key, "").strip().encode(), token.encode())]
    return len(matches) == 1 and op in matches[0]


def error(code, http):
    return JSONResponse({"status": "error", "code": code}, status_code=http)


async def payload(request):
    raw = bytearray()
    async for part in request.stream():
        if len(part) + len(raw) > MAX_REQUEST:
            raise ValueError
        raw.extend(part)
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError
    return body


def canonical_body(path, timestamp):
    doc = DOCS[path]
    return dict(name=doc["name"], source_description="canonical-docs",
                source_obs_id=path, origin_project="kg-hub", origin_tool="git",
                kind="decision", episode_body=(ROOT / path).read_text(encoding="utf-8"),
                reference_time=timestamp)


def valid_source(op, b):
    sd, sid = b.source_description, b.source_obs_id
    if (not all(x.strip() for x in (sd, sid, b.name, b.episode_body))
            or max(map(len, (sd, sid, b.name))) > 512
            or len(b.episode_body) > 256 * 1024
            or any(ord(c) < 32 for c in sd + sid + b.name)
            or datetime.fromisoformat(b.reference_time.replace("Z", "+00:00")).tzinfo is None):
        return False
    if op.startswith("task"):
        # Legacy task-hub sends no project. Its own partition is opt-in.
        b.origin_project = b.origin_project or "task-hub"
        tid, _, rev = sid.partition("@")
        interim = rev.startswith("interim-")
        b.kind = "interim" if interim else "decision"
        return (sd == b.origin_tool == "task-hub" and b.origin_project == "task-hub"
                and re.fullmatch(r"T-\d+", tid) and rev
                and b.name == "task-hub-" + tid + ("-interim" if interim else ""))
    if op.startswith("vps"):
        from tools.vps_push_capsules import firsthand_capsule, capsule_name
        if not firsthand_capsule(b.episode_body) or b.name != capsule_name(sid):
            return False
        b.provenance = classify_provenance(b.episode_body)
        return (b.origin_project == b.origin_tool == "openclaw"
                and sd == "openclaw-vps: " + sid and b.name.startswith("openclaw-capsule-")
                and b.provenance == "firsthand" and has_recognizable_source(b.episode_body)
                and not Path(sid).is_absolute() and ".." not in Path(sid).parts)
    if op.startswith("canonical"):
        return sid in DOCS and all(getattr(b, k) == v for k, v in
                                   canonical_body(sid, b.reference_time).items())
    match = re.fullmatch(r"claude-mem-id-(\d+)", sid)
    return (match and b.origin_tool == "claude-mem" and b.origin_project
            and b.name == "claude-mem-obs-" + match[1]
            and re.fullmatch(rf"claude-mem obs id={match[1]} project={re.escape(b.origin_project)} "
                             r"type=(decision|bugfix) platform=[\w.-]+", sd))


async def handle(request, body_type, driver_factory, backup_path, drain, start, finish):
    from utils import raw_archive
    op = request.url.path.removeprefix("/api/raw/")
    validating = True
    try:
        data = await payload(request)
        if not backup_path:
            return error("backup_required", 503)
        if op in ("search", "episode"):
            if not isinstance(data.get("project"), str):
                return error("invalid_project", 400)
            if op == "episode":
                data["uuid"] = str(uuid.UUID(str(data.get("uuid"))))
            elif (type(data.get("num_results", 3)) is not int
                  or type(data.get("ranked", False)) is not bool):
                return error("invalid_options", 400)
            validating = False
            return await read(op, data, driver_factory, raw_archive.archive_directory(backup_path))
        b = body_type(**data)
        if not valid_source(op, b):
            return error("source_not_allowed", 403)
        # Only the task principal can reach these two routes. This grant never
        # authorizes search, fetch, canonical context, or ordinary observation writes.
        isolated_task = (op in ("task", "task/status") and b.origin_project == "task-hub"
                         and os.getenv("KG_HUB_RAW_TASK_WRITE_ONLY") == "1")
        if not isolated_task and b.origin_project not in projects():
            return error("source_not_allowed", 403)
        validating = False
        status_only = op == "status" or op.endswith("/status")
        if not status_only and drain() > 0:
            return error("draining", 503)
        if not status_only:
            start()
        try:
            fn = raw_archive.status if status_only else raw_archive.archive
            driver = driver_factory()
            directory = raw_archive.archive_directory(backup_path)
            result = await fn(driver, b, backup_dir=directory)
            if result is None and status_only:
                return JSONResponse({"status": "missing"}, status_code=404)
            # task-hub commits its mark for any 2xx, including an accidental 202.
            if (not result or result.get("status") not in ("ok", "skipped")
                    or not result.get("episode_uuid") or result.get("content_hash") !=
                    hashlib.sha256(b.episode_body.encode()).hexdigest()):
                return error("receipt_unconfirmed", 503)
            # Observe a new delivery only after the client has its receipt.
            # A failed search must never cause a sender to repeat a write.
            probe = None
            if MODE == "active" and isolated_task and op == "task" and result["status"] == "ok":
                probe = BackgroundTask(_observe_task_search, driver, directory, b.name,
                                       result["episode_uuid"], result["content_hash"])
            return JSONResponse(result, background=probe)
        finally:
            if not status_only:
                finish()
    except raw_archive.ArchiveConflict:
        return error("archive_conflict", 409)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return error("invalid_request", 400) if validating else error("archive_unavailable", 503)
    except Exception:
        # No payload, token, query or driver exception in logs.
        return error("archive_unavailable", 503)


FIELDS = ("RETURN n.uuid AS uuid, n.name AS name, n.content AS content, "
          "n.content_hash AS content_hash, n.source_description AS source, "
          "n.source_obs_id AS source_obs_id, n.origin_project AS project, "
          "n.valid_at AS valid_at, n.created_at AS created_at, n.kind AS kind, "
          "n.verified AS verified, n.supersedes_uuid AS supersedes_uuid ")
ACTIVE = "MATCH (n:RawEpisode) WHERE n.archived = false AND n.origin_project = $project "


def excerpt(row, q):
    body = row.pop("content")
    text = body.lower()
    hit = text.find(q.lower())
    if hit < 0:
        hit = next((text.find(w) for w in sorted(set(raw_rank.tokens(q)), key=lambda w: (-len(w), w))
                    if w in text), 0)
    start = max(hit - 180, 0)
    # A preview of an observation can contain conflicting numbers or units.
    row["check_units_in_source"] = bool(re.search(r"\d", body))
    row.update(body_preview=body[start:start + 600], preview_start=start,
               content_chars=len(body), truncated=len(body) > 600)
    return row


async def read(op, data, driver_factory, directory):
    from utils.raw_archive import query, confirmed
    project = data.get("project")
    if project not in projects():
        return error("project_not_allowed", 403)
    if op == "episode":
        key = data["uuid"]
        rows = await asyncio.wait_for(query(driver_factory(), ACTIVE +
            "AND n.uuid = $key " + FIELDS + "LIMIT 2", project=project, key=key), 5)
        rows = await confirmed(directory, rows)
        if len(rows) != 1:
            return error("not_found", 404)
        return JSONResponse({"status": "ok", "episode": rows[0]})
    q = data.get("q")
    if not isinstance(q, str) or not 1 <= len(q.strip()) <= 160:
        return error("invalid_query", 400)
    q = q.strip()
    limit = max(1, min(15, int(data.get("num_results", 3))))
    if data.get("ranked", False):
        context = data.get("context", "")
        if not isinstance(context, str) or len(context) > 2048:
            return error("invalid_context", 400)
        # Two bounded passes. Fetch text only for the measured immutable UUIDs.
        # Do not silently truncate the corpus or give an incomplete top-k.
        if _RANK_LOCK.locked():
            return error("ranking_busy", 429)
        async with _RANK_LOCK:
            driver = driver_factory()
            sizes = await asyncio.wait_for(query(driver, ACTIVE +
                f"RETURN n.uuid AS uuid, size(n.content) AS chars LIMIT {RANK_CAP + 1}",
                project=project), 4)
            if len(sizes) > RANK_CAP or sum(r["chars"] for r in sizes) > RANK_CHARS:
                return error("use_literal_search", 413)
            rows = await asyncio.wait_for(query(driver, ACTIVE + "AND n.uuid IN $ids " + FIELDS +
                f"ORDER BY valid_at DESC, uuid LIMIT {RANK_CAP}", project=project,
                ids=[r["uuid"] for r in sizes]), 4) if sizes else []
            current = await confirmed(directory, rows)
            selected = await asyncio.to_thread(raw_rank.select, current, q, limit, context)
            selected = await confirmed(directory, selected)
            return JSONResponse({"status": "ok", "results": [excerpt(r, q) for r in selected]})
    # Always bind user text. A short identifier or phrase is a literal, not a regex.
    terms = list(dict.fromkeys(q.lower().split()))
    if len(terms) > 8:
        return error("too_many_terms", 400)
    rows = await _literal_rows(driver_factory(), directory, project, terms, limit)
    return JSONResponse({"status": "ok", "results": [excerpt(r, q) for r in rows]})


async def _literal_rows(driver, directory, project, terms, limit):
    from utils.raw_archive import query, confirmed
    bindings = {f"term{i}": term for i, term in enumerate(terms)}
    clause = "".join(f"AND (toLower(n.name) CONTAINS ${k} OR toLower(n.content) CONTAINS ${k}) "
                     for k in bindings)
    rows = await asyncio.wait_for(query(driver, ACTIVE + clause + FIELDS +
        f"ORDER BY valid_at DESC, uuid LIMIT {limit}", project=project, **bindings), 5)
    return await confirmed(directory, rows)


_PROBE_LOCK = asyncio.Lock()


async def _observe_task_search(driver, directory, name, uid, digest):
    """One bounded internal observation. No reader grant or public response."""
    outcome = "busy"
    if not _PROBE_LOCK.locked():
        async with _PROBE_LOCK:
            try:
                rows = await asyncio.wait_for(
                    _literal_rows(driver, directory, "task-hub", [name.lower()], 3), 3)
                outcome = next((str(rank) for rank, row in enumerate(rows, 1)
                                if row["uuid"] == uid and row["content_hash"] == digest
                                and row["project"] == "task-hub" and row["name"] == name), "miss")
            except Exception:
                outcome = "error"
    # Correlate inside the archive host only. Do not log the query, task ID,
    # episode UUID, body, original digest or driver error.
    logging.getLogger("kg_hub.raw").info(
        "task_search sample=%s outcome=%s observed=%s",
        hashlib.sha256(str(uid).encode()).hexdigest()[:24], outcome,
        datetime.now(timezone.utc).isoformat())


async def trusted(driver, project, backup_path, *, probe=False):
    """Only exact bytes registered in this server image can enter SessionStart."""
    from utils.raw_archive import query, confirmed, archive_directory
    if not backup_path:
        raise RuntimeError("backup required")
    picked = []
    if "kg-hub" in projects():
        rows = await asyncio.wait_for(query(driver, ACTIVE +
            "AND n.source_description = 'canonical-docs' AND n.verified = true " +
            ("AND n.source_obs_id = $canary " if probe else "") +
            FIELDS + f"LIMIT {len(DOCS) + 1}", project="kg-hub",
            **({"canary": "docs/ONBOARDING.md"} if probe else {})), 3)
        for row in await confirmed(archive_directory(backup_path), rows):
            path = row["source_obs_id"]
            doc = DOCS.get(path)
            if not doc or doc["scope"] not in ("global", "project:" + project):
                continue
            expected = (ROOT / path).read_text(encoding="utf-8")
            if (expected != row["content"] or doc["name"] != row["name"] or
                    hashlib.sha256(expected.encode()).hexdigest() != row["content_hash"]):
                continue
            picked.append(dict(name=row["name"], uuid=row["uuid"], content=expected[:2000],
                               source="canonical-docs", is_canonical=True, verified=True,
                               score=1 if doc["scope"] == "global" else 2))
    picked.sort(key=lambda r: (-r["score"], r["name"]))
    return picked


async def canonical(driver, project, top_n, backup_path):
    picked = await trusted(driver, project, backup_path)
    return JSONResponse(dict(status="ok", keyword=project, picked=picked[:top_n], bumped=0))
