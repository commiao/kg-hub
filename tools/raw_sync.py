"""Sync a bounded prefix of the read-only NAS snapshot without scheduling extraction.

Run python -m tools.raw_sync [--once]. KG_HUB_RAW_START_ID is the exclusive
cutover boundary, never the graph cursor. The private SQLite ledger records
each filter decision or verified receipt. A crash after sending leaves a
pending row: reconcile it before attempting another write, even on restart.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urlsplit

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kg_refinery import to_payload
from utils.ingest_filter import evaluate, load_config, normalize_type


class SyncError(Exception):
    """Only fixed diagnostic codes, never observations, tokens or upstream text."""


@dataclass(frozen=True)
class Config:
    source: Path
    state: Path
    url: str
    token: str = field(repr=False)
    projects: frozenset[str]
    start_id: int

    @classmethod
    def from_env(cls):
        def required(name):
            value = os.environ.get(name, "").strip()
            if not value:
                raise SyncError(f"missing_{name}")
            return value

        projects = frozenset(p.strip() for p in required("KG_HUB_RAW_PROJECTS").split(","))
        if any(not re.fullmatch(r"[\w.-]+", p) or p.lower() == "unknown" for p in projects):
            raise SyncError("invalid_projects")
        start = required("KG_HUB_RAW_START_ID")
        if not re.fullmatch("[0-9]{1,19}", start) or int(start) >= 2**63:
            raise SyncError("invalid_start_id")
        url = required("KG_HUB_URL").rstrip("/")
        u = urlsplit(url)
        if (u.scheme not in ("http", "https") or not u.hostname or u.username is not None
                or u.path or u.query or u.fragment):
            raise SyncError("invalid_server_url")
        source = Path(required("KG_HUB_REFINERY_DB")).resolve()
        state = Path(required("KG_HUB_RAW_STATE")).resolve()
        if state == source.parent or state == source:
            raise SyncError("separate_state_directory_required")
        token = required("KG_HUB_RAW_TOKEN")
        if token == os.environ.get("KG_HUB_API_TOKEN") or not re.fullmatch(r"[!-~]+", token):
            raise SyncError("dedicated_raw_token_required")
        return cls(source, state, url, token, projects, int(start))


@contextmanager
def locked_state(cfg):
    cfg.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = cfg.state / "raw-sync.sqlite3"
    if (cfg.state / "watermark.json").exists() or (cfg.state / "refinery-window.json").exists():
        raise SyncError("legacy_state_directory")
    with (cfg.state / "raw-sync.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fresh = not path.exists()
        if fresh and ((cfg.state / "status.json").exists() or lock.tell()):
            raise SyncError("missing_ledger_restore_required")
        with closing(sqlite3.connect(path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            if fresh:
                with db:
                    db.execute("BEGIN")
                    db.execute("""CREATE TABLE sync (
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        source TEXT NOT NULL, url TEXT NOT NULL, start_id INTEGER NOT NULL,
                        last_id INTEGER NOT NULL, source_max_id INTEGER NOT NULL,
                        anchor TEXT, pending_id INTEGER)""")
                    db.execute("INSERT INTO sync VALUES(1,?,?,?,?,?,NULL,NULL)",
                               (str(cfg.source), cfg.url, cfg.start_id, cfg.start_id, cfg.start_id))
                    db.execute("""CREATE TABLE decisions (
                        id INTEGER PRIMARY KEY, outcome TEXT NOT NULL, request_hash TEXT,
                        content_hash TEXT, episode_uuid TEXT, decided_at INTEGER NOT NULL)""")
                lock.write("initialized\n")
                lock.flush()
                os.fsync(lock.fileno())
            row = progress(db)
            if (row["source"], row["url"], row["start_id"]) != (str(cfg.source), cfg.url, cfg.start_id):
                raise SyncError("source_or_cutover_changed")
            if not cfg.start_id <= row["last_id"] <= row["source_max_id"]:
                raise SyncError("invalid_ledger")
            yield db


def progress(db):
    row = db.execute("SELECT * FROM sync WHERE singleton=1").fetchone()
    if row is None:
        raise SyncError("missing_ledger_restore_required")
    return row


def publish(cfg, db, status, interval, error=None):
    row = progress(db)
    now = datetime.now(timezone.utc)
    snapshot = dict(component="raw_sync", status=status, error=error,
                    updated_at=now.isoformat(), updated_at_epoch=int(now.timestamp()),
                    interval_sec=interval, last_id=row["last_id"],
                    source_max_id=row["source_max_id"], pending_id=row["pending_id"])
    if status == "ok" and row["source_max_id"]:
        # Distinguish a fresh poll of a dormant source from fresh evidence.
        with closing(sqlite3.connect(cfg.source.as_uri() + "?mode=ro&immutable=1", uri=True)) as src:
            head = src.execute("SELECT created_at FROM observations WHERE id=?",
                               (row["source_max_id"],)).fetchone()
        if not head:
            raise SyncError("source_changed_during_pass")
        snapshot["source_event_at"] = head[0]
    temp = cfg.state / ".raw-status.tmp"
    temp.write_text(json.dumps(snapshot) + "\n", encoding="utf-8")
    temp.replace(cfg.state / "status.json")
    print(json.dumps(snapshot), flush=True)


# The NAS mirror is replaced by atomic rename. Hold one immutable inode per
# pass. Do not use this URI for a live, WAL-backed capture database.
def candidates(cfg, db, limit):
    prev = progress(db)
    with closing(sqlite3.connect(cfg.source.as_uri() + "?mode=ro&immutable=1", uri=True)) as src:
        src.row_factory = sqlite3.Row
        high = src.execute("SELECT COALESCE(MAX(id),0) FROM observations").fetchone()[0]
        if high < prev["source_max_id"]:
            raise SyncError("source_rolled_back")

        def anchor(oid):
            row = src.execute("""SELECT memory_session_id, project, created_at, content_hash,
                                        title, type, facts, narrative FROM observations WHERE id=?""",
                              (oid,)).fetchone()
            return digest(dict(row)) if row else None

        if prev["anchor"] and prev["anchor"] != anchor(prev["source_max_id"]):
            raise SyncError("source_anchor_changed")
        if high != prev["source_max_id"] or (high and not prev["anchor"]):
            with db:
                db.execute("UPDATE sync SET source_max_id=?, anchor=?", (high, anchor(high)))
        if high == prev["last_id"]:
            return []
        # No local prompts or session text are read. Keep optional quarantine
        # flags effective on snapshots that expose them.
        flags = []
        for table, alias in (("observations", "o"), ("sdk_sessions", "s")):
            columns = {r["name"] for r in src.execute(f"PRAGMA table_info({table})")}
            for col in ("is_private", "is_quarantined", "quarantined", "deleted_at", "archived"):
                if col in columns:
                    flags.append(f"{alias}.{col} AS blocked_{alias}_{col}")
        extras = ", " + ", ".join(flags) if flags else ""
        return [dict(r) for r in src.execute(f"""
            SELECT o.id, o.project, o.type, o.title, o.subtitle, o.facts, o.narrative,
                   o.concepts, o.files_read, o.files_modified, o.created_at, o.content_hash,
                   o.generated_by_model, o.relevance_count, o.merged_into_project, o.metadata,
                   s.project AS session_project, s.platform_source {extras}
              FROM observations o LEFT JOIN sdk_sessions s USING(memory_session_id)
             WHERE o.id > ? ORDER BY o.id LIMIT ?""", (prev["last_id"], limit))]


def exclusion(obs, projects, filters):
    if obs["project"] not in projects:
        return "project"
    if normalize_type(obs["type"]) not in ("decision", "bugfix"):
        return "type"
    if (obs["session_project"] != obs["project"] or obs["merged_into_project"]
            or not re.fullmatch(r"[\w.-]+", obs["platform_source"] or "")
            or not (obs["created_at"] or "").strip()):
        return "unverified_source"
    if any(v for k, v in obs.items() if k.startswith("blocked_")):
        return "quarantined"
    if obs["metadata"]:
        metadata = json.loads(obs["metadata"])
        if not isinstance(metadata, dict) or any(metadata.get(k) for k in (
                "private", "is_private", "quarantined", "is_quarantined", "deleted_at", "archived")):
            return "quarantined"
    verdict = evaluate(obs, filters)
    if not verdict.would_accept:
        return "filter_" + verdict.layer
    return None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def deliver(db, client, obs, pending):
    oid = obs["id"]
    body = to_payload({**obs, "type": normalize_type(obs["type"])})
    body.update(source_obs_id=f"claude-mem-id-{oid}", origin_project=obs["project"],
                origin_tool="claude-mem")
    request_hash = digest(body)
    content_hash = hashlib.sha256(body["episode_body"].encode("utf-8")).hexdigest()
    if pending:
        record = db.execute("SELECT * FROM decisions WHERE id=?", (oid,)).fetchone()
        if not record or record["outcome"] != "pending" or record["request_hash"] != request_hash:
            raise SyncError("pending_request_changed")
        response = client.post("/api/raw/status", json=body)
        if response.status_code == 404 and response.json().get("status") == "missing":
            response = client.post("/api/raw/ingest", json=body)
    else:
        with db:
            db.execute("INSERT INTO decisions VALUES(?, 'pending', ?, ?, NULL, ?)",
                       (oid, request_hash, content_hash, int(time.time())))
            db.execute("UPDATE sync SET pending_id=?", (oid,))
        response = client.post("/api/raw/ingest", json=body)

    if response.status_code != 200:
        raise SyncError(f"unconfirmed_http_{response.status_code}")
    receipt = response.json()
    if (not isinstance(receipt, dict) or receipt.get("status") not in ("ok", "skipped")
            or not isinstance(receipt.get("episode_uuid"), str)
            or not receipt["episode_uuid"].strip() or receipt.get("content_hash") != content_hash):
        raise SyncError("invalid_receipt")
    with db:
        db.execute("UPDATE decisions SET outcome=?, episode_uuid=?, decided_at=? WHERE id=?",
                   (receipt["status"], receipt["episode_uuid"], int(time.time()), oid))
        db.execute("UPDATE sync SET last_id=?, pending_id=NULL", (oid,))


def run_once(cfg, db, client, limit):
    if not 1 <= limit <= 500:
        raise SyncError("invalid_batch_size")
    rows = candidates(cfg, db, limit)
    pending = progress(db)["pending_id"]
    if pending is not None and (not rows or rows[0]["id"] != pending):
        raise SyncError("missing_pending_observation")
    if not rows:
        return
    filters = load_config()
    for obs in rows:
        oid = obs["id"]
        reason = exclusion(obs, cfg.projects, filters)
        if reason:
            if pending is not None:
                raise SyncError("pending_no_longer_admitted")
            with db:
                db.execute("INSERT INTO decisions VALUES(?,?,NULL,NULL,NULL,?)",
                           (oid, reason, int(time.time())))
                db.execute("UPDATE sync SET last_id=?", (oid,))
        else:
            deliver(db, client, obs, pending is not None)
        pending = None


def check_first_activation(cfg, now):
    """Avoid bringing up a green but empty loop against a dormant replica."""
    if (cfg.state / "raw-sync.sqlite3").exists():
        return
    with closing(sqlite3.connect(cfg.source.as_uri() + "?mode=ro&immutable=1", uri=True)) as src:
        row = src.execute("SELECT id,created_at FROM observations ORDER BY id DESC LIMIT 1").fetchone()
    if not row or row[0] <= cfg.start_id:
        raise SyncError("no_post_cutover_input")
    event = datetime.fromisoformat(row[1].replace("Z", "+00:00"))
    if event.tzinfo is None or not 0 <= (now - event).total_seconds() <= 86400:
        raise SyncError("replica_freshness_unverified")


def diagnostic(exc):
    return str(exc) if isinstance(exc, SyncError) else type(exc).__name__


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=900, help="seconds between passes")
    parser.add_argument("--batch-size", type=int, default=100, help="rows scanned, 1 to 500")
    args = parser.parse_args(argv)
    if not 1 <= args.batch_size <= 500 or args.interval <= 0:
        parser.error("invalid batch size or interval")
    try:
        cfg = Config.from_env()
        if os.getenv("KG_HUB_PLAN_B") == "active":
            check_first_activation(cfg, datetime.now(timezone.utc))
        with locked_state(cfg) as db, httpx.Client(
            base_url=cfg.url, headers={"Authorization": f"Bearer {cfg.token}"},
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(30, connect=5),
        ) as client:
            while True:
                publish(cfg, db, "running", args.interval)
                try:
                    run_once(cfg, db, client, args.batch_size)
                except Exception as exc:
                    publish(cfg, db, "error", args.interval, diagnostic(exc))
                    if args.once:
                        return 1
                else:
                    publish(cfg, db, "ok", args.interval)
                    if args.once:
                        return 0
                time.sleep(args.interval)
    except BlockingIOError:
        print("raw_sync_already_running", file=sys.stderr)
        return 75
    except Exception as exc:
        print(diagnostic(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
