"""Exercise the real ASGI app on a disposable local Unix socket. No HTTP network.

Use only with a throwaway server. Each run writes synthetic data to a unique
test graph. No production hostname, credential or graph name is accepted.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import tempfile
import uuid
from unittest.mock import patch

import httpx
from falkordb.asyncio import FalkorDB


async def main(sock):
    if not sock.is_socket() or sock.stat().st_uid != os.getuid():
        raise RuntimeError("test server must be a local socket owned by this user")
    os.environ.update(KG_HUB_ENV_FILE="/dev/null", KG_HUB_PLAN_B="active",
                      KG_HUB_API_TOKEN="test-master", KG_HUB_RAW_TOKEN="observation",
                      KG_HUB_RAW_PROJECTS="kg-hub,task-hub,openclaw",
                      KG_HUB_RAW_VPS_TOKEN="vps", KG_HUB_RAW_CANONICAL_TOKEN="canonical",
                      KG_HUB_RAW_TASK_TOKEN="task", KG_HUB_RAW_READ_TOKEN="read")
    import kg_hub_server as server
    from utils import plan_b, raw_archive
    from tools.vps_push_capsules import capsule_name
    from tools.raw_admin import inspect
    # FalkorDB 1.6.1 passes "path" to the TCP cluster detector for Unix sockets.
    # The disposable Unix server is standalone. All queries use the actual driver.
    with patch("falkordb.asyncio.falkordb.Is_Cluster", return_value=False):
        db = FalkorDB(unix_socket_path=str(sock))
    driver = server.ArchiveDriver(falkor_db=db, database="raw_test_" + uuid.uuid4().hex)
    server._status_driver = driver

    async def call(op, token, data, expected=200):
        r = await client.post("/api/raw/" + op, json=data,
                              headers={"Authorization": "Bearer " + token})
        assert r.status_code == expected, (op, r.status_code, r.json().get("code"))
        return r.json()

    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        await driver.execute_query("RETURN 1 AS connected")
        with tempfile.TemporaryDirectory() as directory:
            server.INGEST_BACKUP_PATH = directory + "/original.jsonl"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                         base_url="http://isolated") as client:
                counts = {}
                async def verify(op, token, data, project, term):
                    receipt = await call(op, token, data)
                    uid = receipt["episode_uuid"]
                    assert receipt["content_hash"] == hashlib.sha256(data["episode_body"].encode()).hexdigest()
                    assert (await call(op, token, data))["status"] == "skipped"
                    status = "status" if op == "ingest" else op + "/status"
                    assert (await call(status, token, data))["episode_uuid"] == uid
                    query = {"project": project, "q": term, "num_results": 15}
                    assert uid in [r["uuid"] for r in (await call("search", "read", query))["results"]]
                    result = await call("episode", "read", {"project": project, "uuid": uid})
                    assert result["episode"]["content"] == data["episode_body"]
                    counts[op] = counts.get(op, 0) + 1
                    return receipt

                stamp = datetime.now(timezone.utc).isoformat()
                for i in range(1, 21):
                    term = f"编号{i:03d}"
                    common = dict(episode_body=f"原始记录 {term} \n**来源**: MEMORY.md",
                                  reference_time=stamp)
                    item = dict(common, name=f"claude-mem-obs-{i}", origin_tool="claude-mem",
                                origin_project="kg-hub", source_obs_id=f"claude-mem-id-{i}",
                                source_description=f"claude-mem obs id={i} project=kg-hub type=decision platform=test")
                    first = await verify("ingest", "observation", item, "kg-hub", term)
                    task = dict(common, name=f"task-hub-T-{i}", source_description="task-hub",
                                origin_tool="task-hub", source_obs_id=f"T-{i}@" + stamp)
                    await verify("task", "task", task, "task-hub", term)
                    rel = f"capsules/CAPSULE-sample-{i}.md"
                    vps = dict(common, name=capsule_name(rel), source_description="openclaw-vps: " + rel,
                               source_obs_id=rel, origin_project="openclaw", origin_tool="openclaw")
                    await verify("vps", "vps", vps, "openclaw", term)
                for path in plan_b.DOCS:
                    doc = plan_b.canonical_body(path, stamp)
                    await verify("canonical", "canonical", doc, "kg-hub", doc["name"])
                updated = dict(item, episode_body="修订原文", reference_time=datetime.now(timezone.utc).isoformat())
                new = await verify("ingest", "observation", updated, "kg-hub", "修订原文")
                await call("episode", "read", {"project": "kg-hub", "uuid": first["episode_uuid"]}, 404)
                query = {"project": "kg-hub", "q": "修订原文", "ranked": True}
                assert (await call("search", "read", query))["results"][0]["uuid"] == new["episode_uuid"]
                def inspect_new():
                    return inspect(Path(directory) / "raw", new["episode_uuid"],
                                   new["content_hash"], "kg-hub")[1]
                assert inspect_new() == dict(confirmed=True, withdrawing=False, withdrawn=False)
                await raw_archive.withdraw(driver, backup_dir=Path(directory) / "raw",
                    episode_uuid=new["episode_uuid"], content_hash=new["content_hash"], project="kg-hub")
                await call("episode", "read", {"project": "kg-hub", "uuid": new["episode_uuid"]}, 404)
                await call("ingest", "observation", updated, 409)
                assert inspect_new()["withdrawn"]
                for project, n in (("other", 3), ("kg-hub", len(plan_b.DOCS))):
                    r = await client.get("/api/canonical_context", params={"kw": project, "top_n": 10},
                                         headers={"Authorization": "Bearer test-master"})
                    assert len(r.json()["picked"]) == n
                assert (await client.get("/api/archive-probe",
                        headers={"Authorization": "Bearer test-master"})).status_code == 200
                rows = await raw_archive.query(driver, "MATCH ()-[r]->() RETURN count(r) AS count")
                assert rows == [{"count": 0}] and server._graphiti is None
                assert not await raw_archive.query(driver, "CALL db.indexes()")
                print("Verified receipts, readback and retries:", counts, "edges=0, Graphiti not initialized")
    finally:
        await driver.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    asyncio.run(main(parser.parse_args().socket))
