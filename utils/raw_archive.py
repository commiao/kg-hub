"""Model-free RawEpisode writes, isolated from Graphiti's extraction state.

Only the NAS server mounts the private receipt volume. Its flock covers
both stores. SQLite commits the exact input before the single Cypher mutation,
then a separate receipt only after reading the active node back by UUID.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
from uuid import NAMESPACE_URL, uuid5

from utils.origin import derive_all
from utils.provenance import classify_provenance


class ArchiveConflict(Exception):
    """Do not acknowledge or automatically retry a stale or ambiguous version."""


class ArchiveUnavailable(RuntimeError):
    """The receipt store could not establish which versions may be delivered."""


def archive_directory(backup_path):
    """NAS receipts must never fall back to the legacy shared backup bind."""
    parent = Path(backup_path).parent
    if not parent.is_relative_to("/backup"):
        # Standalone development and tests use private temporary directories.
        return parent / "raw"
    root = Path("/raw-store")
    # ismount() misses bind mounts on the same filesystem.
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not any(line.split()[4] == str(root) for line in mounts):
        raise ArchiveUnavailable("missing private receipt volume")
    directory = root / "raw"
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ArchiveUnavailable("invalid receipt directory")
    return directory


# The installed FalkorDriver logs its entire parameter map on query errors.
# Suppress that message only in this task, without muting concurrent callers.
_private_query = ContextVar("kg_hub_raw_query", default=False)
logging.getLogger("graphiti_core.driver.falkordb_driver").addFilter(
    lambda record: not _private_query.get()
)


async def query(driver, cypher: str, **params) -> list:
    token = _private_query.set(True)
    try:
        rows, _, _ = await asyncio.wait_for(driver.execute_query(cypher, **params), timeout=10)
        if not isinstance(rows, list):
            raise RuntimeError("invalid raw query response")
        return rows
    finally:
        _private_query.reset(token)


@asynccontextmanager
async def _locked(directory: Path):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("expected a private raw archive directory")
    fd = os.open(directory / "raw-archive.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = asyncio.get_running_loop().time() + 10
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("raw archive is busy")
                await asyncio.sleep(0.02)
        yield directory / "raw-archive.sqlite3"
    finally:
        os.close(fd)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _properties(snapshot: dict) -> dict:
    sd, sid = snapshot["source_description"], snapshot["source_obs_id"]
    name, content = snapshot["name"], snapshot["episode_body"]
    if any(not s.strip() or "\x00" in s for s in (sd, sid, name, content)):
        raise ValueError("invalid raw episode")
    event = datetime.fromisoformat(snapshot["reference_time"].replace("Z", "+00:00"))
    if event.tzinfo is None:
        raise ValueError("raw reference time requires a zone")
    digest = hashlib.sha256(content.encode()).hexdigest()
    version = json.dumps([sd, sid, digest], ensure_ascii=False, separators=(",", ":"))
    props = derive_all(name, sd, content)
    for field in ("origin_project", "origin_tool", "origin_device", "kind", "durability"):
        if snapshot.get(field):
            props[field] = snapshot[field]
    if not props["origin_project"].strip() or props["origin_project"] in ("unknown", "?"):
        raise ValueError("missing raw project")
    provenance = snapshot.get("provenance")
    if not provenance and name.startswith("openclaw-capsule-"):
        provenance = classify_provenance(content)
    return {
        **props, "uuid": str(uuid5(NAMESPACE_URL, "kg-hub:raw:" + version)),
        "name": name, "content": content, "content_hash": digest, "source": "text",
        "source_description": sd, "source_obs_id": sid, "group_id": "kg_hub",
        "valid_at": event.astimezone(timezone.utc).isoformat(),
        "provenance": provenance or "unverified", "verified": sd == "canonical-docs",
        "entity_edges": [], "archived": False,
    }


_SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_inputs (
    seq INTEGER PRIMARY KEY,
    episode_uuid TEXT UNIQUE NOT NULL,
    source_description TEXT NOT NULL, source_obs_id TEXT NOT NULL,
    content_hash TEXT NOT NULL, created_at TEXT NOT NULL, supersedes_uuid TEXT NOT NULL,
    snapshot_json TEXT NOT NULL, metadata_json TEXT NOT NULL,
    UNIQUE(source_description, source_obs_id, content_hash)
);
CREATE INDEX IF NOT EXISTS raw_latest ON raw_inputs(source_description, source_obs_id, seq);
CREATE TABLE IF NOT EXISTS raw_receipts (
    episode_uuid TEXT PRIMARY KEY REFERENCES raw_inputs(episode_uuid),
    content_hash TEXT NOT NULL, verified_at TEXT NOT NULL, restored_at TEXT
);
CREATE TABLE IF NOT EXISTS raw_withdrawals (
    episode_uuid TEXT PRIMARY KEY REFERENCES raw_receipts(episode_uuid),
    requested_at TEXT NOT NULL, verified_at TEXT
);
"""


def _open(path: Path):
    os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
    db = sqlite3.connect(path)
    db.execute("PRAGMA synchronous=EXTRA")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _saved(row):
    # Keep the original metadata even when derivation rules change in a later image.
    snapshot = json.loads(row["snapshot_json"])
    props = json.loads(row["metadata_json"])
    props["content"] = snapshot["episode_body"]
    if (props["uuid"] != row["episode_uuid"] or props["content_hash"] != row["content_hash"]
            or hashlib.sha256(props["content"].encode()).hexdigest() != row["content_hash"]
            or (row["verified_at"] and row["receipt_hash"] != row["content_hash"])
            or any(props[k] != row[k] for k in ("source_description", "source_obs_id",
                                                 "created_at", "supersedes_uuid"))):
        raise ArchiveConflict("raw journal mismatch")
    return props


def _prepare(path: Path, snapshot: dict, mode: str):
    """Keep submission order even for revisions sharing the same event time."""
    props = _properties(snapshot)
    if mode != "archive" and not path.exists():
        return None, None, False
    with closing(_open(path)) as db, db:
        if mode == "archive":
            db.executescript(_SCHEMA)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if mode == "archive" else "BEGIN")
        key = props["source_description"], props["source_obs_id"]
        history = db.execute("""
            SELECT i.*, r.verified_at, r.content_hash AS receipt_hash, w.requested_at
            FROM raw_inputs i LEFT JOIN raw_receipts r USING (episode_uuid)
            LEFT JOIN raw_withdrawals w USING (episode_uuid)
            WHERE i.source_description=? AND i.source_obs_id=?
            ORDER BY i.seq DESC LIMIT 2
        """, key).fetchall()
        previous = None
        if history:
            head = history[0]
            if head["requested_at"]:
                raise ArchiveConflict("withdrawn raw source")
            previous = _saved(head)
            if previous["origin_project"] != props["origin_project"]:
                raise ArchiveConflict("raw project mismatch")
            if previous["uuid"] == props["uuid"]:
                # A retry must enforce the same predecessor check as the first
                # attempt, even after crashing between the two durable commits.
                predecessor = None
                if head["supersedes_uuid"] and (not head["verified_at"] or mode == "restore"):
                    if (len(history) != 2 or history[1]["episode_uuid"] != head["supersedes_uuid"]
                            or not history[1]["verified_at"] or history[1]["requested_at"]):
                        raise ArchiveConflict("inconsistent raw version history")
                    predecessor = _saved(history[1])
                return previous, predecessor, bool(head["verified_at"])
            if not head["verified_at"]:
                raise ArchiveConflict("unresolved raw predecessor")
            if datetime.fromisoformat(props["valid_at"]) < datetime.fromisoformat(previous["valid_at"]):
                raise ArchiveConflict("older raw revision")
            if db.execute("SELECT 1 FROM raw_inputs WHERE episode_uuid=?", (props["uuid"],)).fetchone():
                raise ArchiveConflict("superseded version")
        if mode != "archive":
            return None, previous, False
        props.update(created_at=_now(), supersedes_uuid=previous["uuid"] if previous else "")
        db.execute("""
            INSERT INTO raw_inputs (episode_uuid, source_description, source_obs_id, content_hash,
                                    created_at, supersedes_uuid, snapshot_json, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (props["uuid"], *key, props["content_hash"], props["created_at"],
              props["supersedes_uuid"], json.dumps(snapshot, ensure_ascii=False),
              json.dumps({k: v for k, v in props.items() if k != "content"}, ensure_ascii=False)))
        return props, previous, False


def _confirm(path: Path, props: dict, restored: bool):
    with closing(_open(path)) as db, db:
        if restored:
            changed = db.execute("UPDATE raw_receipts SET restored_at=? WHERE episode_uuid=? AND content_hash=?",
                                 (_now(), props["uuid"], props["content_hash"]))
            if changed.rowcount != 1:
                raise ArchiveConflict("missing original receipt")
        else:
            db.execute("INSERT INTO raw_receipts(episode_uuid, content_hash, verified_at) VALUES (?, ?, ?)",
                       (props["uuid"], props["content_hash"], _now()))


async def _active(driver, props: dict):
    rows = await query(driver,
        "MATCH (n:RawEpisode {source_description:$sd, source_obs_id:$sid}) "
        "WHERE n.archived = false RETURN properties(n) AS node LIMIT 2",
        sd=props["source_description"], sid=props["source_obs_id"])
    if len(rows) > 1:
        raise ArchiveConflict("multiple active raw versions")
    return rows[0]["node"] if rows else None


async def _by_uuid(driver, uid: str):
    rows = await query(driver,
        "MATCH (n:RawEpisode {uuid:$uid}) RETURN properties(n) AS node LIMIT 2", uid=uid)
    if len(rows) > 1:
        raise ArchiveConflict("ambiguous raw UUID")
    return rows[0]["node"] if rows else None


async def _check_legacy(driver, props: dict):
    # Shadow copies are private. Never reactivate a withdrawn source, or
    # return a legacy UUID under a principal with only raw access.
    archived = await query(driver,
        "MATCH (e:Episodic {name:$name}) WHERE e.archived = true AND "
        "(e.source_description=$sd OR (e.name STARTS WITH 'claude-mem-obs-' AND e.origin_project=$project)) "
        "RETURN e.uuid AS uuid LIMIT 1",
        name=props["name"], sd=props["source_description"], project=props["origin_project"])
    if archived:
        raise ArchiveConflict("legacy source archived")


async def _publish(driver, props: dict, active: dict | None):
    # Compare-and-swap the exact predecessor and insert its successor in one
    # statement. A late replay of a timed-out MERGE can never unarchive a node.
    match, retire, params = "", "", {}
    if active:
        match = ("MATCH (old:RawEpisode {uuid:$previous, archived:false, "
                 "source_description:$sd, source_obs_id:$sid, origin_project:$project}) ")
        params = dict(previous=active["uuid"], sd=props["source_description"],
                      sid=props["source_obs_id"], project=props["origin_project"])
        retire = ", old.archived=true, old.superseded_by_uuid=$uid"
    rows = await query(driver,
        match + "MERGE (n:RawEpisode {uuid:$uid}) ON CREATE SET n += $props" + retire
        + " RETURN n.uuid AS uuid", uid=props["uuid"], props=dict(props), **params)
    if len(rows) != 1 or rows[0]["uuid"] != props["uuid"]:
        raise ArchiveConflict("raw publish outcome unknown")


def _matches(node, expected):
    return node is not None and all(node.get(k) == v for k, v in expected.items())


async def _run(driver, body, backup_dir, mode):
    snapshot = body.model_dump(mode="json")
    async with _locked(Path(backup_dir)) as path:
        props, previous, confirmed = await asyncio.to_thread(_prepare, path, snapshot, mode)
        if not props:
            if mode == "restore":
                raise ArchiveConflict("no matching receipt")
            # Never tell a client to resend when the graph outlived its journal.
            requested = _properties(snapshot)
            if await _by_uuid(driver, requested["uuid"]) or await _active(driver, requested) != previous:
                raise ArchiveConflict("raw journal missing")
            return None

        uid = props["uuid"]
        active = await _active(driver, props)
        existing = await _by_uuid(driver, uid)
        wrote = False
        if existing is None:
            if mode == "status" or (confirmed and mode != "restore") or (not confirmed and mode == "restore"):
                raise ArchiveConflict("missing raw node")
            if active:
                if (active["uuid"] != props["supersedes_uuid"]
                        or active["origin_project"] != props["origin_project"]
                        or (previous and not _matches(active, previous))):
                    raise ArchiveConflict("raw predecessor mismatch")
            elif props["supersedes_uuid"] and mode != "restore":
                raise ArchiveConflict("missing raw predecessor")
            await _check_legacy(driver, props)
            await _publish(driver, props, active)
            existing = await _by_uuid(driver, uid)
            active = await _active(driver, props)
            wrote = True
        if not _matches(existing, props) or not _matches(active, props):
            raise ArchiveConflict("raw readback mismatch")
        if not confirmed:
            if mode != "archive":
                raise ArchiveConflict("pending raw receipt")
            if previous:
                retired = await _by_uuid(driver, previous["uuid"])
                if not _matches(retired, dict(previous, archived=True, superseded_by_uuid=uid)):
                    raise ArchiveConflict("raw predecessor not archived")
            await asyncio.to_thread(_confirm, path, props, False)
        elif wrote:
            await asyncio.to_thread(_confirm, path, props, True)
        return {"status": "ok" if wrote or mode == "status" else "skipped",
                "episode_uuid": uid, "content_hash": props["content_hash"]}


async def archive(driver, body, *, backup_dir: Path) -> dict:
    """Durably archive a server-authorized and validated IngestBody."""
    return await _run(driver, body, backup_dir, "archive")


async def status(driver, body, *, backup_dir: Path) -> dict | None:
    """Read-only reconciliation. None means neither store contains this version."""
    return await _run(driver, body, backup_dir, "status")


async def restore(driver, body, *, backup_dir: Path) -> dict:
    """Operator-only recovery after confirmed graph loss. Never auto-run on a miss."""
    return await _run(driver, body, backup_dir, "restore")


def _withdraw_request(path: Path, uid: str, digest: str, project: str):
    if not path.exists():
        raise ArchiveConflict("missing raw journal")
    with closing(_open(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT i.*, r.verified_at, r.content_hash AS receipt_hash, w.requested_at
            FROM raw_inputs i LEFT JOIN raw_receipts r USING (episode_uuid)
            LEFT JOIN raw_withdrawals w USING (episode_uuid)
            WHERE i.episode_uuid=? AND i.content_hash=?
        """, (uid, digest)).fetchone()
        if not row:
            raise ArchiveConflict("withdrawal needs current verified version")
        props = _saved(row)
        if props["origin_project"] != project:
            raise ArchiveConflict("wrong withdrawal project")
        # Reads may still see the last verified active node while its successor
        # is pending. Withdrawing it now would let the successor revive a source.
        head = db.execute("""
            SELECT i.episode_uuid, r.verified_at FROM raw_inputs i
            LEFT JOIN raw_receipts r USING (episode_uuid)
            WHERE i.source_description=? AND i.source_obs_id=?
            ORDER BY i.seq DESC LIMIT 1
        """, (row["source_description"], row["source_obs_id"])).fetchone()
        if not head["verified_at"]:
            raise ArchiveConflict("resolve pending raw version before withdrawal")
        if head["episode_uuid"] != uid:
            raise ArchiveConflict("withdrawal needs current verified version")
        when = row["requested_at"] or _now()
        if not row["requested_at"]:
            db.execute("INSERT INTO raw_withdrawals(episode_uuid, requested_at) VALUES (?, ?)", (uid, when))
        return props, when


def _withdraw_confirm(path: Path, uid: str, when: str):
    with closing(_open(path)) as db, db:
        changed = db.execute("""UPDATE raw_withdrawals SET verified_at=coalesce(verified_at, ?)
                              WHERE episode_uuid=? AND requested_at=?""", (_now(), uid, when))
        if changed.rowcount != 1:
            raise ArchiveConflict("withdrawal request missing")


async def withdraw(driver, *, backup_dir: Path, episode_uuid: str, content_hash: str, project: str) -> dict:
    """Withdraw one authorized head. Its durable intent blocks replay and restore
    even after an interrupted mutation or loss of the archived graph node."""
    uid = episode_uuid
    async with _locked(Path(backup_dir)) as path:
        props, when = await asyncio.to_thread(_withdraw_request, path, uid, content_hash, project)
        expected = dict(props, archived=True, withdrawn=True, withdrawn_at=when)
        existing = await _by_uuid(driver, uid)
        wrote = False
        if not _matches(existing, expected):
            if not _matches(existing, props) or not _matches(await _active(driver, props), props):
                raise ArchiveConflict("unexpected withdrawal target")
            changed = await query(driver,
                "MATCH (n:RawEpisode {uuid:$uid, content_hash:$digest, origin_project:$project, archived:false}) "
                "SET n.archived=true, n.withdrawn=true, n.withdrawn_at=$when RETURN n.uuid AS uuid",
                uid=uid, digest=content_hash, project=project, when=when)
            if len(changed) != 1 or changed[0]["uuid"] != uid:
                raise ArchiveConflict("withdrawal outcome unknown")
            existing = await _by_uuid(driver, uid)
            wrote = True
        if not _matches(existing, expected) or await _active(driver, props) is not None:
            raise ArchiveConflict("withdrawal readback failed")
        await asyncio.to_thread(_withdraw_confirm, path, uid, when)
        return {"status": "ok" if wrote else "skipped", "episode_uuid": uid, "content_hash": content_hash}


def _matches_delivery(row: dict, saved: dict) -> bool:
    # Metadata shown to a caller is evidence, too. Compare the actual SELECT
    # projection, including its two aliases. Never trust an extra graph field.
    if not {"uuid", "project", "content_hash", "content"}.issubset(row):
        return False
    aliases = {"project": "origin_project", "source": "source_description"}
    for column, value in row.items():
        key = aliases.get(column, column)
        if key not in saved or type(value) is not type(saved[key]) or value != saved[key]:
            return False
    return True


def _confirmed(directory: Path, rows: list[dict]) -> list[dict]:
    path = directory / "raw-archive.sqlite3"
    if directory.is_symlink() or path.is_symlink():
        raise ArchiveUnavailable("unexpected raw archive location")
    candidates = [r for r in rows if isinstance(r.get("uuid"), str)]
    # Read under one snapshot. Check the schema even for an empty result so a
    # missing mount or unreadable receipt database cannot mimic a healthy miss.
    ids = list(dict.fromkeys(r["uuid"] for r in candidates)) or [None]
    allowed = {}
    try:
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                marks = ",".join("?" for _ in batch)
                matches = db.execute(f"""
                    SELECT i.*, r.verified_at, r.content_hash AS receipt_hash
                    FROM raw_inputs i JOIN raw_receipts r USING (episode_uuid)
                    WHERE i.episode_uuid IN ({marks}) AND r.verified_at IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM raw_withdrawals w WHERE w.episode_uuid=i.episode_uuid)
                      AND NOT EXISTS (
                         SELECT 1 FROM raw_inputs newer
                         JOIN raw_receipts accepted ON accepted.episode_uuid=newer.episode_uuid
                         WHERE newer.source_description=i.source_description
                           AND newer.source_obs_id=i.source_obs_id AND newer.seq > i.seq
                           AND accepted.verified_at IS NOT NULL)
                """, batch)
                for match in matches:
                    allowed[match["episode_uuid"]] = _saved(match)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, ArchiveConflict) as exc:
        raise ArchiveUnavailable("raw archive receipts unavailable") from exc

    results = []
    for row in candidates:
        saved = allowed.get(row["uuid"])
        if saved and _matches_delivery(row, saved):
            results.append(row)
    return results


async def confirmed(backup_dir: Path, rows) -> list[dict]:
    """Filter candidate graph rows against the independent, read-only receipts."""
    return await asyncio.to_thread(_confirmed, Path(backup_dir), [dict(r) for r in rows])
