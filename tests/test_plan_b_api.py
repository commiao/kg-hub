"""HTTP contract, scope and lifecycle tests without connections to real services."""
import hashlib
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch
import uuid

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("KG_HUB_API_TOKEN", "test-only")
import kg_hub_server as server
from utils import plan_b, raw_archive, raw_rank
from tools import raw_canonical

STAMP = "2026-01-01T01:02:03Z"
OBS = dict(name="claude-mem-obs-42", origin_project="kg-hub", origin_tool="claude-mem",
           source_description="claude-mem obs id=42 project=kg-hub type=bugfix platform=test",
           source_obs_id="claude-mem-id-42", reference_time=STAMP, episode_body="修复单位冲突")
UID = str(uuid.uuid4())


def receipt(data):
    return dict(episode_uuid=UID, status="ok",
                content_hash=hashlib.sha256(data["episode_body"].encode()).hexdigest())


class Api(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for p in [patch.dict(os.environ, KG_HUB_RAW_PROJECTS="kg-hub,task-hub,openclaw",
                             KG_HUB_RAW_TOKEN="obs", KG_HUB_RAW_READ_TOKEN="read",
                             KG_HUB_RAW_TASK_TOKEN="task", KG_HUB_RAW_CANONICAL_TOKEN="canon",
                             KG_HUB_RAW_VPS_TOKEN="vps", KG_HUB_RAW_SYNC="1"),
                  patch.object(plan_b, "MODE", "active"),
                  patch.object(server, "get_graphiti", side_effect=AssertionError()),
                  patch.object(server, "get_status_driver", return_value=object()),
                  patch.object(server, "INGEST_BACKUP_PATH", "/dummy/log.jsonl"),
                  patch.object(server.token_auth, "principal_for", return_value=None)]:
            p.start()
            self.addCleanup(p.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                        base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def post(self, path, token="obs", data=None):
        return await self.client.post("/api/raw/" + path, json=OBS if data is None else data,
                                      headers={"Authorization": "Bearer " + token})

    async def test_disabled_and_overlapping_or_legacy_credentials(self):
        for token in ("read", "task", "canon", "vps", server.API_TOKEN, "bad"):
            self.assertEqual((await self.post("ingest", token)).status_code, 403)
        for setting in [patch.object(plan_b, "MODE", "off"),
                        patch.dict(os.environ, KG_HUB_RAW_READ_TOKEN="obs"),
                        patch.object(server.token_auth, "principal_for", return_value={"scope": "read"})]:
            with setting:
                self.assertEqual((await self.post("ingest")).status_code, 403)
        self.assertEqual((await self.post("search")).status_code, 403)
        self.assertEqual((await self.post("ingest", data=dict(OBS, origin_project="other"))).status_code, 403)

    async def test_source_is_validated_on_both_status_and_submit(self):
        with patch.object(raw_archive, "archive", AsyncMock()) as fn:
            for op, token in (("task", "task"), ("vps", "vps"), ("canonical", "canon")):
                for suffix in ("", "/status"):
                    self.assertEqual((await self.post(op + suffix, token)).status_code, 403)
            self.assertEqual((await self.post("ingest", data={})).status_code, 400)
            self.assertEqual((await self.post("ingest", data=dict(OBS, reference_time="2026-01-01"))).status_code, 403)
            self.assertEqual((await self.post("ingest", data=dict(OBS, name="a" * (1024 ** 2)))).status_code, 400)
            fn.assert_not_awaited()

    async def test_receipt_drain_and_status(self):
        with patch.object(raw_archive, "archive", AsyncMock(return_value=receipt(OBS))) as write, \
                patch.object(raw_archive, "status", AsyncMock(return_value=None)):
            with patch.object(server, "drain_seconds_left", return_value=1):
                self.assertEqual((await self.post("ingest")).status_code, 503)
                self.assertEqual((await self.post("status")).json(), {"status": "missing"})
                write.assert_not_awaited()
            with patch.object(plan_b, "MODE", "shadow"):
                self.assertEqual((await self.post("ingest")).json(), receipt(OBS))
            write.side_effect = [raw_archive.ArchiveConflict(), OSError("secret"), None, ValueError("secret"),
                                 dict(receipt(OBS), status="accepted"), dict(receipt(OBS), content_hash="?")]
            for expected in (409, 503, 503, 503, 503, 503):
                r = await self.post("ingest")
                self.assertEqual(r.status_code, expected)
                self.assertNotIn("secret", r.text)
                self.assertEqual(server.active_extractions(), 0)

    async def test_private_task_search_after_receipt(self):
        data = dict(name="task-hub-T-0001", source_obs_id="T-0001@" + STAMP,
                    source_description="task-hub", origin_tool="task-hub",
                    episode_body="confidential task body", reference_time=STAMP)
        expected = receipt(data)
        hit = dict(uuid=UID, project="task-hub", content_hash=expected["content_hash"],
                   name=data["name"], content=data["episode_body"])
        with patch.dict(os.environ, KG_HUB_RAW_PROJECTS="kg-hub", KG_HUB_RAW_TASK_WRITE_ONLY="1"), \
                patch.object(raw_archive, "archive", AsyncMock(return_value=expected)) as write, \
                patch.object(raw_archive, "status", AsyncMock(return_value=expected)), \
                patch.object(raw_archive, "query", AsyncMock(return_value=[hit])) as query, \
                patch.object(raw_archive, "confirmed", AsyncMock()) as confirmed:
            for result, outcome in (([dict(hit, uuid="other"), hit], "2"),
                                    ([], "miss"), ([dict(hit, content_hash="?")], "miss"),
                                    (TimeoutError("driver secret"), "error")):
                confirmed.side_effect = [result]
                with self.assertLogs("kg_hub.raw", level="INFO") as log:
                    response = await self.post("task", "task", data)
                self.assertEqual(response.json(), expected)
                self.assertEqual(len(log.output), 1)
                self.assertIn("outcome=" + outcome + " observed=", log.output[0])
                for value in (UID, data["name"], data["episode_body"], "driver secret",
                              expected["content_hash"]):
                    self.assertNotIn(value, log.output[0])
                self.assertEqual(query.await_args.kwargs, dict(project="task-hub", term0="task-hub-t-0001"))
                self.assertIn("LIMIT 3", query.await_args.args[1])
            self.assertEqual(write.await_count, 4)
            query.reset_mock()
            with patch.object(plan_b, "MODE", "shadow"):
                await self.post("task", "task", data)
            await self.post("task/status", "task", data)
            write.return_value = dict(expected, status="skipped")
            await self.post("task", "task", data)
            self.assertEqual((await self.post("search", "read",
                              dict(project="task-hub", q=data["name"]))).status_code, 403)
            query.assert_not_awaited()

    async def test_isolated_task_delivery_never_grants_read_access(self):
        data = dict(name="task-hub-T-0001", source_obs_id="T-0001@" + STAMP,
                    source_description="task-hub", origin_tool="task-hub",
                    episode_body="一次决策", reference_time=STAMP)
        with patch.dict(os.environ, KG_HUB_RAW_PROJECTS="kg-hub",
                        KG_HUB_RAW_TASK_WRITE_ONLY="0"), \
                patch.object(raw_archive, "archive", AsyncMock(return_value=receipt(data))) as write, \
                patch.object(raw_archive, "status", AsyncMock(return_value=receipt(data))) as status:
            for mode in ("0", "bad"):
                os.environ["KG_HUB_RAW_TASK_WRITE_ONLY"] = mode
                for op in ("task", "task/status"):
                    self.assertEqual((await self.post(op, "task", data)).status_code, 403)
            write.assert_not_awaited()
            status.assert_not_awaited()
            os.environ["KG_HUB_RAW_TASK_WRITE_ONLY"] = "1"
            for mode in ("shadow", "active"):
                with patch.object(plan_b, "MODE", mode):
                    for op in ("task", "task/status"):
                        self.assertEqual((await self.post(op, "task", data)).status_code, 200)
                        for token in ("read", "obs", "canon", "vps", server.API_TOKEN):
                            self.assertEqual((await self.post(op, token, data)).status_code, 403)
                        other = dict(data, origin_project="kg-hub")
                        self.assertEqual((await self.post(op, "task", other)).status_code, 403)
            for projects in ("kg-hub", "kg-hub, task-hub"):
                os.environ["KG_HUB_RAW_PROJECTS"] = projects
                self.assertEqual(plan_b.projects(), {"kg-hub"})
                for token in ("read", "task"):
                    for op in ("episode", "search"):
                        req = dict(project="task-hub", q="test", uuid=UID)
                        self.assertEqual((await self.post(op, token, req)).status_code, 403)
                other = dict(OBS, origin_project="task-hub",
                             source_description=OBS["source_description"].replace("kg-hub", "task-hub"))
                self.assertEqual((await self.post("ingest", "obs", other)).status_code, 403)
            self.assertEqual((write.await_count, status.await_count), (2, 2))

    async def test_task_hub_cannot_commit_provisional_receipt(self):
        for suffix, rev, kind in (("", STAMP, "decision"), ("-interim", "interim-23", "interim")):
            data = dict(name="task-hub-T-0001" + suffix, source_obs_id="T-0001@" + rev,
                        source_description="task-hub", origin_tool="task-hub",
                        episode_body="一次决策", reference_time=STAMP)
            with patch.object(raw_archive, "archive", AsyncMock(return_value=receipt(data))) as write:
                self.assertEqual((await self.post("task", "task", data)).status_code, 200)
                body = write.await_args.args[1]
                self.assertEqual((body.origin_project, body.kind), ("task-hub", kind))
                write.return_value = dict(receipt(data), status="pending")
                self.assertEqual((await self.post("task", "task", data)).status_code, 503)

    async def test_untrusted_bytes_and_article_are_denied(self):
        doc = plan_b.canonical_body("DESIGN.md", STAMP)
        doc["episode_body"] += "injected"
        self.assertEqual((await self.post("canonical", "canon", doc)).status_code, 403)
        rel = "capsules/CAPSULE-x.md"
        data = dict(name="openclaw-capsule-CAPSULE-x", source_obs_id=rel,
                    source_description="openclaw-vps: " + rel, origin_project="openclaw",
                    origin_tool="openclaw", episode_body="**来源**: 文章《故障》", reference_time=STAMP)
        self.assertEqual((await self.post("vps", "vps", data)).status_code, 403)

    async def test_active_rejects_graph_writes_keeps_status(self):
        for path in plan_b.BLOCKED:
            r = await self.client.post(path, json={"empty": True})
            self.assertEqual(r.status_code, 403, path)
        self.assertEqual((await self.client.get("/api/ingest/status")).status_code, 401)
        health = (await self.client.get("/health")).json()
        self.assertEqual((health["plan_b"], health["raw_sync"]), ("active", True))
        with patch.object(plan_b, "MODE", "shadow"):
            self.assertEqual((await self.client.post("/api/ingest")).status_code, 401)

    async def test_frozen_shadow_does_not_reopen_models_or_schedulers(self):
        import kg_refinery
        from tools import weekly_report_scheduler, ingest_canonical_docs
        with patch.dict(os.environ, KG_HUB_PLAN_B="shadow", KG_HUB_BACKGROUND_FROZEN="1"), \
                patch.object(plan_b, "MODE", "shadow"):
            self.assertEqual((await self.client.post("/api/ingest")).status_code, 403)
            self.assertEqual(await kg_refinery.main(), 78)
            self.assertEqual(await ingest_canonical_docs.main(), 78)
            self.assertEqual(weekly_report_scheduler.main(), 78)
            self.assertIn("周报已停用", (await self.client.get("/portal")).text)

    async def test_scoped_search_cannot_deliver_unconfirmed_rows(self):
        data = dict(project="kg-hub", q="'x' 中文")
        with patch.object(raw_archive, "query", AsyncMock(return_value=[{"uuid": UID}])) as query, \
                patch.object(raw_archive, "confirmed", AsyncMock(return_value=[])):
            forbidden = await self.post("search", "read", dict(data, project="outside"))
            self.assertEqual(forbidden.status_code, 403)
            query.assert_not_awaited()
            self.assertEqual((await self.post("search", "read", data)).json()["results"], [])
            cypher = query.await_args.args[1]
            self.assertIn("n.archived = false", cypher)
            self.assertIn("n.origin_project = $project", cypher)
            self.assertNotIn("'x'", cypher)
            r = await self.post("episode", "read", dict(data, uuid=UID))
            self.assertEqual(r.status_code, 404)
            query.return_value = [dict(chars=plan_b.RANK_CHARS + 1, uuid=UID)]
            self.assertEqual((await self.post("search", "read", dict(data, ranked=True))).status_code, 413)

    async def test_active_context_has_no_general_fallback_or_usage_bump(self):
        with patch.object(raw_archive, "query", AsyncMock(return_value=[])) as query, \
                patch.object(raw_archive, "confirmed", AsyncMock(return_value=[])), \
                patch.object(server, "_log_delivery") as log:
            r = await self.client.get("/api/canonical_context?kw=kg-hub",
                                      headers={"Authorization": "Bearer " + server.API_TOKEN})
            self.assertEqual(r.json()["picked"], [])
            self.assertIn("n.verified = true", query.await_args.args[1])
            self.assertEqual(query.await_count, 1)
            log.assert_not_called()


class Retrieval(unittest.TestCase):
    def test_rank_requires_query_and_handles_identifiers_and_chinese(self):
        data = [{"project": "x", "content": text} for text in
                ("timeout", "文件读取失败，readFile 收到 PermissionError", "readFile")]
        self.assertEqual(raw_rank.select(data, "如何排查文件读取失败", 3, "readFile"), data[1:2])
        self.assertEqual(raw_rank.select(data, "permission", 1), data[1:2])
        self.assertEqual(raw_rank.select(data, "未知名词", 3, "readFile"), [])

    def test_excerpt_keeps_units_near_hit(self):
        row = plan_b.excerpt({"content": "x" * 900 + "每小时 35,000 行"}, "每小时")
        self.assertIn("每小时 35,000", row["body_preview"])
        self.assertTrue(row["check_units_in_source"])

    def test_canonical_client_only_retries_definite_miss(self):
        data = plan_b.canonical_body("DESIGN.md", STAMP)
        row = ("DESIGN.md", data, receipt(data)["content_hash"])
        calls = []

        def handler(req):
            calls.append(req.url.path)
            return httpx.Response(409, json={"status": "error"})

        with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(RuntimeError):
                raw_canonical.publish(client, row)
        self.assertEqual(calls, ["/api/raw/canonical/status"])


if __name__ == "__main__":
    unittest.main()
