"""Offline raw archive tests, including the installed driver with fake Redis transport."""
from __future__ import annotations

import asyncio
from contextlib import closing
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import raw_archive as raw


class StorageTests(unittest.TestCase):
    def test_nas_never_uses_the_shared_archive_directory(self):
        from types import SimpleNamespace
        import stat
        backup = "/backup/ingest-backup.jsonl"
        with patch.object(Path, "read_text", return_value="1 2 3:4 / /backup rw"):
            with self.assertRaises(raw.ArchiveUnavailable):
                raw.archive_directory(backup)
        info = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=os.geteuid())
        with patch.object(Path, "read_text", return_value="1 2 3:4 / /raw-store rw"), \
                patch.object(Path, "lstat", return_value=info):
            self.assertEqual(raw.archive_directory(backup), Path("/raw-store/raw"))
            info.st_mode |= 0o040
            with self.assertRaises(raw.ArchiveUnavailable):
                raw.archive_directory(backup)


class Body(dict):
    def model_dump(self, *, mode):
        assert mode == "json"
        return dict(self)


def body(**changes):
    return Body({
        "source_description": "claude-mem obs id=42 project=kg-hub type=decision platform=local",
        "source_obs_id": "claude-mem-id-42",
        "name": "claude-mem-obs-42",
        "reference_time": "2026-12-25T00:00:00Z",
        "episode_body": "原文\n记录里的引号 \" ' 以及 $variable",
        "sync": False,
    } | changes)


def rows(directory, sql):
    with closing(sqlite3.connect(directory / "raw-archive.sqlite3")) as db:
        return db.execute(sql).fetchall()


class Driver:
    """Exercise the driver's (records, header, metadata) contract with disk state
    shared across independently launched Python processes."""
    def __init__(self, directory, fault=None):
        self.directory = directory
        self.path = directory / "fake.json"
        self.fault = fault
        self.calls = []

    @property
    def nodes(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self, nodes):
        self.path.write_text(json.dumps(nodes))

    async def execute_query(self, cypher, **p):
        self.calls.append(cypher)
        assert body()["episode_body"] not in cypher
        if self.fault == "offline":
            raise TimeoutError
        await asyncio.sleep(0)
        nodes = self.nodes
        if "MERGE (n:RawEpisode" in cypher:
            assert "ON CREATE SET n += $props" in cypher
            assert ":Episodic" not in cypher and ":IngestedKey" not in cypher
            # SQLite has really committed in a different connection.
            assert (p["uid"],) in rows(self.directory, "SELECT episode_uuid FROM raw_inputs")
            if self.fault == "before":
                raise TimeoutError
            await asyncio.sleep(0.015)
            uid = p["uid"]
            if uid not in nodes:
                if "previous" in p:
                    assert "old.archived=true" in cypher and "old.superseded_by_uuid=$uid" in cypher
                    old = nodes[p["previous"]]
                    if old["archived"]:
                        return [], [], None
                    old.update(archived=True, superseded_by_uuid=uid)
                nodes[uid] = p["props"]
                self.save(nodes)
            if self.fault == "exit":
                os._exit(17)
            if self.fault == "after":
                raise TimeoutError
            if self.fault == "corrupt":
                nodes[uid]["content"] += "wrong"
                self.save(nodes)
            result = [{"uuid": uid}]
        elif "MATCH (e:Episodic" in cypher:
            assert "archived = true" in cypher and "SET" not in cypher
            result = [{"uuid": "old"}] if self.fault == "legacy" else []
        elif "SET n.archived=true, n.withdrawn=true" in cypher:
            assert "content_hash:$digest, origin_project:$project, archived:false" in cypher
            assert rows(self.directory, "SELECT episode_uuid FROM raw_withdrawals") == [(p["uid"],)]
            node = nodes[p["uid"]]
            assert p["digest"] == node["content_hash"] and p["project"] == node["origin_project"]
            assert not node["archived"]
            node.update(archived=True, withdrawn=True, withdrawn_at=p["when"])
            self.save(nodes)
            if self.fault == "withdraw_timeout":
                raise TimeoutError
            result = [{"uuid": p["uid"]}]
        elif "MATCH (n:RawEpisode {uuid:" in cypher:
            result = [{"node": n} for n in nodes.values() if n["uuid"] == p["uid"]]
        elif "MATCH (n:RawEpisode {source_description:" in cypher:
            assert "n.archived = false" in cypher
            result = [{"node": n} for n in nodes.values() if n["source_description"] == p["sd"]
                      and n["source_obs_id"] == p["sid"] and not n["archived"]]
        else:
            raise AssertionError(cypher)
        return result, [], None


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.driver = Driver(self.directory)

    def submit(self, item=None, method=raw.archive):
        return method(self.driver, item or body(), backup_dir=self.directory)

    def receipts(self):
        return rows(self.directory, "SELECT episode_uuid FROM raw_receipts")

    async def test_durable_snapshot_and_verified_receipt(self):
        self.assertIsNone(await self.submit(method=raw.status))
        self.assertFalse((self.directory / "raw-archive.sqlite3").exists())
        result = await self.submit()
        uid = result["episode_uuid"]
        self.assertEqual(result, {"status": "ok", "episode_uuid": uid,
                                  "content_hash": sha256(body()["episode_body"].encode()).hexdigest()})
        self.assertEqual(self.receipts(), [(uid,)])
        self.assertEqual(json.loads(rows(self.directory, "SELECT snapshot_json FROM raw_inputs")[0][0]), body())
        self.assertEqual((self.directory / "raw-archive.sqlite3").stat().st_mode & 0o077, 0)
        self.assertEqual(await self.submit(method=raw.status), result)
        self.assertEqual(await self.submit(body(sync=True)), dict(result, status="skipped"))
        node = self.driver.nodes[uid]
        self.assertEqual(node["content"], body()["episode_body"])
        self.assertEqual(node["valid_at"], "2026-12-25T00:00:00+00:00")
        self.assertEqual(node["entity_edges"], [])
        self.assertFalse(node["verified"])
        self.assertEqual(node["origin_project"], "kg-hub")
        self.assertEqual(sum("MERGE" in q for q in self.driver.calls), 1)

    async def test_concurrent_retries(self):
        results = await asyncio.gather(*(self.submit() for _ in range(8)))
        self.assertEqual(sum(r["status"] == "ok" for r in results), 1)
        self.assertEqual(len({r["episode_uuid"] for r in results}), 1)
        self.assertEqual(len(self.receipts()), 1)

    async def test_revisions_and_project_scope(self):
        first = (await self.submit())["episode_uuid"]
        changed = body(episode_body="修订")
        self.assertIsNone(await self.submit(changed, raw.status))
        second = (await self.submit(changed))["episode_uuid"]
        self.assertNotEqual(first, second)
        nodes = self.driver.nodes
        self.assertTrue(nodes[first]["archived"])
        self.assertFalse(nodes[second]["archived"])
        self.assertEqual(nodes[second]["supersedes_uuid"], first)
        self.assertEqual(nodes[first]["superseded_by_uuid"], second)
        self.assertEqual(nodes[first]["content"], body()["episode_body"])
        for stale in (body(), body(origin_project="elsewhere", episode_body="修订")):
            with self.assertRaises(raw.ArchiveConflict):
                await self.submit(stale)
        self.assertEqual(self.driver.nodes, nodes)
        self.assertEqual(len(self.receipts()), 2)

    async def test_concurrent_revisions_have_one_active_head(self):
        await asyncio.gather(*(self.submit(body(episode_body=f"v{i}")) for i in range(5)))
        self.assertEqual(len(self.driver.nodes), 5)
        self.assertEqual(sum(not row["archived"] for row in self.driver.nodes.values()), 1)

    async def test_trust_and_source_identity(self):
        canonical = body(source_description="canonical-docs", origin_project="kg-hub",
                         source_obs_id="kg-hub/guide.md")
        first = (await self.submit(canonical))["episode_uuid"]
        second = (await self.submit())["episode_uuid"]
        self.assertTrue(self.driver.nodes[first]["verified"])
        self.assertFalse(self.driver.nodes[second]["verified"])
        self.assertNotEqual(first, second)

    async def test_no_claim_on_storage_failure(self):
        path = self.directory / "raw-archive.sqlite3"
        path.mkdir()
        with self.assertRaises(OSError):
            await self.submit()
        self.assertFalse(self.driver.calls)

    async def test_pending_blocks_advance_and_never_returns_missing(self):
        self.driver.fault = "before"
        with self.assertRaises(TimeoutError):
            await self.submit()
        self.assertFalse(self.receipts())
        self.driver.fault = None
        with self.assertRaises(raw.ArchiveConflict):
            await self.submit(method=raw.status)
        with self.assertRaises(raw.ArchiveConflict):
            await self.submit(body(episode_body="next"))
        self.assertEqual((await self.submit())["status"], "ok")

    async def test_retry_cannot_skip_predecessor_validation(self):
        first = await self.submit()
        nodes = self.driver.nodes
        nodes[first["episode_uuid"]]["content"] = "unexpected"
        self.driver.save(nodes)
        for _ in range(2):
            with self.assertRaises(raw.ArchiveConflict):
                await self.submit(body(episode_body="next"))
        self.assertEqual(self.driver.nodes, nodes)
        self.assertEqual(self.receipts(), [(first["episode_uuid"],)])

    async def test_revision_commit_interrupted_before_receipt(self):
        first = await self.submit()
        self.driver.fault = "after"
        new = body(episode_body="v2")
        with self.assertRaises(TimeoutError):
            await self.submit(new)
        self.driver.fault = None
        second = await self.submit(new)
        self.assertEqual(second["status"], "skipped")
        self.assertEqual(self.driver.nodes[first["episode_uuid"]]["superseded_by_uuid"], second["episode_uuid"])
        self.assertEqual(len(self.receipts()), 2)
        self.assertEqual(sum("MERGE" in q for q in self.driver.calls), 2)

    async def test_timeout_after_graph_commit_recovers_without_rewrite(self):
        self.driver.fault = "after"
        with self.assertRaises(TimeoutError):
            await self.submit()
        self.assertFalse(self.receipts())
        self.driver.fault = None
        with self.assertRaises(raw.ArchiveConflict):
            await self.submit(method=raw.status)
        self.assertFalse(self.receipts())
        self.assertEqual((await self.submit())["status"], "skipped")
        self.assertEqual(sum("MERGE" in q for q in self.driver.calls), 1)
        self.assertEqual(len(self.receipts()), 1)

    async def test_missing_or_corrupt_readback_never_acknowledged(self):
        self.driver.fault = "corrupt"
        with self.assertRaises(raw.ArchiveConflict):
            await self.submit()
        self.assertFalse(self.receipts())
        self.driver.fault = None
        with self.assertRaises(raw.ArchiveConflict):
            await self.submit()
        self.assertFalse(self.receipts())

    async def test_receipt_failure_is_recoverable(self):
        with patch.object(raw, "_confirm", side_effect=OSError):
            with self.assertRaises(OSError):
                await self.submit()
        self.assertFalse(self.receipts())
        self.assertEqual((await self.submit())["status"], "skipped")
        self.assertEqual(len(self.receipts()), 1)

    async def test_withdrawn_sources_stay_closed(self):
        self.driver.fault = "legacy"
        with self.assertRaises(raw.ArchiveConflict):
            await self.submit()
        self.assertFalse(self.driver.nodes)
        self.assertFalse(self.receipts())

    async def test_confirmed_graph_loss_requires_explicit_repair(self):
        result = await self.submit()
        self.driver.save({})
        for mode in (raw.archive, raw.status):
            with self.assertRaises(raw.ArchiveConflict):
                await self.submit(method=mode)
        self.assertFalse(self.driver.nodes)
        self.assertEqual(await self.submit(method=raw.restore), result)
        self.assertEqual(len(self.receipts()), 1)
        self.assertIsNotNone(rows(self.directory, "SELECT restored_at FROM raw_receipts")[0][0])
        nodes = self.driver.nodes
        nodes[result["episode_uuid"]]["archived"] = True
        self.driver.save(nodes)
        with self.assertRaises(raw.ArchiveConflict):
            await self.submit(method=raw.restore)
        self.assertEqual(self.driver.nodes, nodes)

    async def test_stale_revision_considers_time_zones(self):
        latest = await self.submit()
        for method in (raw.archive, raw.status):
            with self.assertRaises(raw.ArchiveConflict):
                await self.submit(body(episode_body="stale", reference_time="2026-12-25T07:59:59+08:00"), method)
        self.assertEqual((await self.submit(method=raw.status)), latest)
        self.assertEqual(len(rows(self.directory, "SELECT 1 FROM raw_inputs")), 1)
        valid = await self.submit(body(episode_body="new", reference_time="2026-12-24T17:00:01-07:00"))
        self.assertNotEqual(latest["episode_uuid"], valid["episode_uuid"])
        self.assertEqual(self.driver.nodes[valid["episode_uuid"]]["valid_at"], "2026-12-25T00:00:01+00:00")

    def withdraw(self, result, **overrides):
        scope = {"episode_uuid": result["episode_uuid"], "project": "kg-hub",
                 "content_hash": result["content_hash"]}
        return raw.withdraw(self.driver, backup_dir=self.directory, **(scope | overrides))

    async def test_scoped_withdrawal_rejects_superseded_wrong_scope_and_replay(self):
        stale = await self.submit()
        newest = body(episode_body="v2")
        current = await self.submit(newest)
        sibling = await self.submit(body(source_obs_id="other"))
        for attempted in (self.withdraw(stale), self.withdraw(current, project="wrong"),
                          self.withdraw(current, content_hash="f" * 64)):
            with self.assertRaises(raw.ArchiveConflict):
                await attempted
        self.assertFalse(rows(self.directory, "SELECT * FROM raw_withdrawals"))
        self.assertEqual(await self.withdraw(current), current)
        self.assertTrue(self.driver.nodes[current["episode_uuid"]]["archived"])
        self.assertFalse(self.driver.nodes[sibling["episode_uuid"]]["archived"])
        self.assertEqual((await self.withdraw(current))["status"], "skipped")
        nodes = self.driver.nodes
        del nodes[current["episode_uuid"]]
        self.driver.save(nodes)
        for method in (raw.archive, raw.status, raw.restore):
            with self.assertRaises(raw.ArchiveConflict):
                await self.submit(newest, method)
        self.assertEqual(self.driver.nodes, nodes)

    async def test_interrupted_withdrawal_blocks_restore_and_can_be_reconciled(self):
        result = await self.submit()
        self.driver.fault = "withdraw_timeout"
        with self.assertRaises(TimeoutError):
            await self.withdraw(result)
        self.assertEqual(rows(self.directory, "SELECT verified_at FROM raw_withdrawals"), [(None,)])
        self.driver.fault = None
        with self.assertRaises(raw.ArchiveConflict):
            await self.submit(method=raw.restore)
        self.assertEqual((await self.withdraw(result))["status"], "skipped")
        self.assertIsNotNone(rows(self.directory, "SELECT verified_at FROM raw_withdrawals")[0][0])
        self.assertEqual(sum("SET n.archived=true" in q for q in self.driver.calls), 1)

    async def test_lost_journal_and_ambiguous_active_head(self):
        result = await self.submit()
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(raw.ArchiveConflict):
                await raw.status(self.driver, body(), backup_dir=Path(empty))
        nodes = self.driver.nodes
        nodes["other"] = dict(nodes[result["episode_uuid"]], uuid="other")
        self.driver.save(nodes)
        with self.assertRaises(raw.ArchiveConflict):
            await self.submit()
        self.assertEqual(self.driver.nodes, nodes)

    def candidate(self, receipt):
        node = self.driver.nodes[receipt["episode_uuid"]]
        return {"uuid": node["uuid"], "project": node["origin_project"],
                "content_hash": node["content_hash"], "content": node["content"]}

    async def test_confirmed_filters_stale_tampered_and_out_of_scope_rows(self):
        old = self.candidate(await self.submit())
        current = self.candidate(await self.submit(body(episode_body="latest")))
        other = self.candidate(await self.submit(body(source_obs_id="other")))
        candidates = [other, old, dict(current, content_hash="x"), dict(current, project="wrong"),
                      dict(current, content="wrong"), dict(current, uuid="other"), current]
        self.assertEqual(await raw.confirmed(self.directory, candidates), [other, current])
        self.assertEqual(await raw.confirmed(self.directory, [{"uuid": str(i)} for i in range(1001)] + candidates),
                         [other, current])
        self.assertEqual(await raw.confirmed(self.directory, []), [])

    async def test_confirmed_checks_all_projected_evidence_including_aliases(self):
        receipt = await self.submit()
        node = self.driver.nodes[receipt["episode_uuid"]]
        projected = {k: node[k] for k in ("name", "source_obs_id", "valid_at", "created_at",
                                          "kind", "verified", "supersedes_uuid")}
        projected.update(self.candidate(receipt), source=node["source_description"])
        modified = [dict(projected, **{k: "wrong"}) for k in projected]
        modified += [dict(projected, verified=True), dict(projected, verified=0),
                     dict(projected, extra="unexpected")]
        self.assertEqual(await raw.confirmed(self.directory, [*modified, projected]), [projected])
        reduced = self.candidate(receipt)
        self.assertEqual(await raw.confirmed(self.directory, [reduced]), [reduced])

    async def test_pending_input_keeps_verified_active_head_but_blocks_withdrawal(self):
        receipt = await self.submit()
        old = self.candidate(receipt)
        changed = body(episode_body="next")
        self.driver.fault = "before"
        with self.assertRaises(TimeoutError):
            await self.submit(changed)
        self.driver.fault = None
        self.assertFalse(self.driver.nodes[old["uuid"]]["archived"])
        self.assertEqual(await raw.confirmed(self.directory, [old]), [old])
        with self.assertRaisesRegex(raw.ArchiveConflict, "resolve pending"):
            await self.withdraw(receipt)
        self.assertFalse(rows(self.directory, "SELECT * FROM raw_withdrawals"))
        newest = await self.submit(changed)
        current = self.candidate(newest)
        self.assertEqual(await raw.confirmed(self.directory, [old, current]), [current])
        await self.withdraw(newest)
        self.assertEqual(await raw.confirmed(self.directory, [old, current]), [])

    async def test_confirmed_blocks_unverified_graph_and_pending_replacement(self):
        old = self.candidate(await self.submit())
        self.driver.fault = "after"
        with self.assertRaises(TimeoutError):
            await self.submit(body(episode_body="next"))
        uid = next(u for u in self.driver.nodes if u != old["uuid"])
        candidate = self.candidate({"episode_uuid": uid})
        # Once graph publication has committed, ACTIVE no longer selects the
        # old node. Its unconfirmed replacement must remain invisible.
        self.assertTrue(self.driver.nodes[old["uuid"]]["archived"])
        self.assertEqual(await raw.confirmed(self.directory, [candidate]), [])
        with self.assertRaisesRegex(raw.ArchiveConflict, "resolve pending"):
            await self.withdraw({"episode_uuid": uid, "content_hash": candidate["content_hash"]})
        self.driver.fault = None
        await self.submit(body(episode_body="next"))
        self.assertEqual(await raw.confirmed(self.directory, [old, candidate]), [candidate])

    async def test_confirmed_blocks_pending_withdrawal_before_graph_update(self):
        receipt = await self.submit()
        candidate = self.candidate(receipt)
        self.driver.fault = "offline"
        with self.assertRaises(TimeoutError):
            await self.withdraw(receipt)
        self.assertFalse(self.driver.nodes[candidate["uuid"]]["archived"])
        self.assertEqual(await raw.confirmed(self.directory, [candidate]), [])
        self.driver.fault = None
        await self.withdraw(receipt)
        self.assertEqual(await raw.confirmed(self.directory, [candidate]), [])

    async def test_confirmed_unavailable_does_not_create_or_hide_bad_database(self):
        path = self.directory / "raw-archive.sqlite3"
        with self.assertRaises(raw.ArchiveUnavailable):
            await raw.confirmed(self.directory, [])
        self.assertFalse(path.exists())
        path.write_bytes(b"corrupt")
        with self.assertRaises(raw.ArchiveUnavailable):
            await raw.confirmed(self.directory, [{"uuid": "unknown"}])
        self.assertEqual(path.read_bytes(), b"corrupt")

    async def test_driver_error_logging_is_scoped(self):
        logger = logging.getLogger("graphiti_core.driver.falkordb_driver")

        class NoisyDriver:
            async def execute_query(self, cypher, **params):
                logger.error("sensitive parameters %r", params)
                raise TimeoutError

        with self.assertLogs(logger, "ERROR") as seen:
            with self.assertRaises(TimeoutError):
                await raw.query(NoisyDriver(), "read", q="private")
            logger.error("unrelated query")
        self.assertEqual(len(seen.output), 1)
        self.assertIn("unrelated query", seen.output[0])


class DriverMappingTests(unittest.TestCase):
    def test_graphiti_and_async_falkor_types_with_fake_redis_response(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from falkordb.asyncio.graph import AsyncGraph
        from graphiti_core.driver.falkordb_driver import FalkorDriver

        # Do not instantiate FalkorDriver: it would schedule its index builder.
        execute = AsyncMock()
        graph = AsyncGraph(SimpleNamespace(execute_command=execute), "local-fixture")
        driver = object.__new__(FalkorDriver)
        driver._database = graph.name
        driver.client = SimpleNamespace(select_graph=lambda _: graph)
        props = raw._properties(body())
        uid = props["uuid"]
        execute.return_value = [[[1, "uuid"]], [[[2, uid]]], []]
        asyncio.run(raw._publish(driver, props, None))
        command, database, cypher, compact = execute.await_args.args
        self.assertEqual((command, database, compact), ("GRAPH.QUERY", graph.name, "--compact"))
        self.assertIn("MERGE (n:RawEpisode", cypher)
        self.assertIn("`entity_edges`:[]", cypher)
        execute.return_value = [[[1, "node"]], [[[10, [
            "uuid", [2, uid], "content", [2, body()["episode_body"].encode()],
            "archived", [4, "false"], "entity_edges", [6, []], "kind_confidence", [5, "0.85"],
        ]]]], []]
        result = asyncio.run(raw._by_uuid(driver, uid))
        self.assertEqual(result, {k: props[k] for k in result})
        self.assertIs(result["archived"], False)


class ProcessTests(unittest.TestCase):
    def worker(self, directory, fault="none"):
        return subprocess.Popen([sys.executable, "-B", __file__, "--worker", str(directory), fault],
                                stdout=subprocess.PIPE, text=True)

    def test_two_processes_and_crash_after_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            workers = [self.worker(directory) for _ in range(2)]
            outputs = [worker.communicate(timeout=15)[0] for worker in workers]
            self.assertEqual([p.returncode for p in workers], [0, 0])
            self.assertEqual(sorted(json.loads(s)["status"] for s in outputs), ["ok", "skipped"])
            self.assertEqual(len(rows(Path(directory), "SELECT * FROM raw_receipts")), 1)
        with tempfile.TemporaryDirectory() as directory:
            worker = self.worker(directory, "exit")
            worker.communicate(timeout=15)
            self.assertEqual(worker.returncode, 17)
            self.assertFalse(rows(Path(directory), "SELECT * FROM raw_receipts"))
            worker = self.worker(directory)
            result = json.loads(worker.communicate(timeout=15)[0])
            self.assertEqual(result["status"], "skipped")
            self.assertEqual(len(rows(Path(directory), "SELECT * FROM raw_receipts")), 1)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        dest = Path(sys.argv[2])
        print(json.dumps(asyncio.run(raw.archive(Driver(dest, sys.argv[3]), body(), backup_dir=dest))))
    else:
        unittest.main()
