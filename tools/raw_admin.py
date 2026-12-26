"""Local-only recovery for one exact raw receipt. Default is read-only.

Run on the archive host with the same private storage, never from the
unprivileged sync worker. No token or original text on the command line.
"""
import argparse
import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import uuid


def inspect(directory, uid, digest, project):
    path = directory / "raw-archive.sqlite3"
    if directory.is_symlink() or path.is_symlink():
        raise ValueError("invalid archive path")
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("""
            SELECT i.snapshot_json, i.metadata_json, r.verified_at, w.requested_at,
                   w.verified_at AS withdrawn
            FROM raw_inputs i LEFT JOIN raw_receipts r USING (episode_uuid)
            LEFT JOIN raw_withdrawals w USING (episode_uuid)
            WHERE i.episode_uuid = ? AND i.content_hash = ? AND NOT EXISTS (
                SELECT 1 FROM raw_inputs j WHERE j.source_description=i.source_description
                AND j.source_obs_id=i.source_obs_id AND j.seq > i.seq)
        """, (uid, digest)).fetchone()
    if not row:
        raise ValueError("expected current archive version")
    data = json.loads(row["snapshot_json"])
    if (json.loads(row["metadata_json"])["origin_project"] != project or
            hashlib.sha256(data["episode_body"].encode()).hexdigest() != digest):
        raise ValueError("wrong identity")
    return data, dict(confirmed=bool(row["verified_at"]), withdrawing=bool(row["requested_at"]),
                      withdrawn=bool(row["withdrawn"]))


async def run(args):
    from kg_hub_server import INGEST_BACKUP_PATH, IngestBody, get_status_driver
    from utils import raw_archive, plan_b
    if not INGEST_BACKUP_PATH or plan_b.MODE == "off" or args.project not in plan_b.projects():
        raise ValueError("archive not configured")
    directory = raw_archive.archive_directory(INGEST_BACKUP_PATH)
    data, state = inspect(directory, args.uuid, args.sha256, args.project)
    if not args.apply:
        print(json.dumps(state))
        return
    if state["withdrawing"] and args.action != "withdraw":
        raise ValueError("withdrawal in progress")
    if args.action == "confirm" and state["confirmed"]:
        raise ValueError("already confirmed")
    body = IngestBody(**data)
    driver = get_status_driver()
    try:
        if args.action == "withdraw":
            result = await raw_archive.withdraw(driver, backup_dir=directory, episode_uuid=args.uuid,
                                                content_hash=args.sha256, project=args.project)
        elif args.action == "restore":
            result = await raw_archive.restore(driver, body, backup_dir=directory)
        else:
            result = await raw_archive.archive(driver, body, backup_dir=directory)
        print(json.dumps(result))
    finally:
        await driver.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["confirm", "restore", "withdraw"])
    parser.add_argument("--project", required=True)
    parser.add_argument("--uuid", type=lambda text: str(uuid.UUID(text)), required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--apply", action="store_true")
    try:
        asyncio.run(run(parser.parse_args()))
    except Exception as exc:
        sys.exit("raw archive operation stopped: " + type(exc).__name__)
