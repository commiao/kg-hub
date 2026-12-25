"""Mode B NAS consumer. No live databases, sockets, environment files or models."""
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import raw_sync as sync


class RawSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "mirror #1.db"
        self.state = self.root / "raw"
        self.env = dict(KG_HUB_REFINERY_DB=str(self.source), KG_HUB_RAW_STATE=str(self.state),
                        KG_HUB_RAW_START_ID="10", KG_HUB_RAW_PROJECTS="kg-hub, project-b",
                        KG_HUB_URL="http://server:8080/", KG_HUB_RAW_TOKEN="test-raw-token",
                        KG_HUB_API_TOKEN="other-token")
        with patch.dict(os.environ, self.env, clear=True):
            self.cfg = sync.Config.from_env()
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript("""
                CREATE TABLE observations (
                    id INTEGER PRIMARY KEY, memory_session_id TEXT DEFAULT 's',
                    project TEXT DEFAULT 'kg-hub', type TEXT DEFAULT 'decision', title TEXT,
                    subtitle TEXT, facts TEXT DEFAULT '["confirmed"]', narrative TEXT,
                    concepts TEXT, files_read TEXT, files_modified TEXT, created_at TEXT
                    DEFAULT '2026-12-25T00:00:00Z', content_hash TEXT, generated_by_model TEXT,
                    relevance_count INTEGER, merged_into_project TEXT, metadata TEXT,
                    is_quarantined INTEGER DEFAULT 0
                );
                CREATE TABLE sdk_sessions (memory_session_id TEXT PRIMARY KEY, project TEXT,
                                           platform_source TEXT, is_private INTEGER DEFAULT 0);
                INSERT INTO sdk_sessions VALUES ('s','kg-hub','codex',0), ('private','kg-hub','codex',1),
                                                ('b','project-b','claude',0);
            """)
        self.add(10)
        self.requests = []
        self.responses = []

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute(query, args)

    def add(self, oid, **overrides):
        row = dict(id=oid, title=f"secret title {oid}", narrative="验证了故障原因。" * 20,
                   generated_by_model="upstream", content_hash=f"source-digest-{oid}")
        row.update(overrides)
        self.sql(f"INSERT INTO observations({','.join(row)}) VALUES({','.join('?' * len(row))})",
                 tuple(row.values()))

    def respond(self, request):
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.headers["Authorization"], "Bearer test-raw-token")
        self.assertIn(request.url.path, ("/api/raw/ingest", "/api/raw/status"))
        payload = json.loads(request.content)
        self.requests.append((request.url.path, payload))
        response = self.responses.pop(0) if self.responses else (200, {})
        if isinstance(response, BaseException):
            raise response
        code, extra = response
        receipt = {"status": "ok", "episode_uuid": "uuid-" + payload["name"],
                   "content_hash": hashlib.sha256(payload["episode_body"].encode()).hexdigest()}
        return httpx.Response(code, json={**receipt, **extra})

    def run_sync(self, limit=100, cfg=None):
        cfg = cfg or self.cfg
        with sync.locked_state(cfg) as db, httpx.Client(
            transport=httpx.MockTransport(self.respond), base_url=cfg.url,
            headers={"Authorization": "Bearer " + cfg.token},
        ) as client:
            sync.run_once(cfg, db, client, limit)
            return dict(sync.progress(db))

    def ledger(self):
        with closing(sqlite3.connect(self.state / "raw-sync.sqlite3")) as db:
            return db.execute("SELECT id,outcome FROM decisions ORDER BY id").fetchall()

    def test_initial_activation_requires_fresh_post_boundary_observation(self):
        now = sync.datetime.fromisoformat("2026-12-25T12:00:00+00:00")
        with self.assertRaisesRegex(sync.SyncError, "no_post_cutover"):
            sync.check_first_activation(self.cfg, now)
        self.add(11)
        sync.check_first_activation(self.cfg, now)
        self.sql("UPDATE observations SET created_at='2026-10-25T12:00:00Z'")
        with self.assertRaisesRegex(sync.SyncError, "replica_freshness"):
            sync.check_first_activation(self.cfg, now)
        self.assertFalse(self.state.exists())

    def test_required_explicit_config_no_legacy_token_or_url_fallback(self):
        for key in self.env.keys() - {"KG_HUB_API_TOKEN"}:
            with self.subTest(key=key), patch.dict(os.environ, self.env, clear=True):
                del os.environ[key]
                with self.assertRaises(sync.SyncError):
                    sync.Config.from_env()
        for key, value in (("KG_HUB_RAW_PROJECTS", "*"), ("KG_HUB_RAW_START_ID", "-1"),
                           ("KG_HUB_RAW_TOKEN", "other-token"), ("KG_HUB_URL", "http://server/api/ingest")):
            with self.subTest(key=key), patch.dict(os.environ, {**self.env, key: value}, clear=True):
                with self.assertRaises(sync.SyncError):
                    sync.Config.from_env()

    def test_exclusive_start_sparse_ids_limit_no_mutation_or_replay(self):
        for oid in range(11, 51, 2):
            self.add(oid, type=" [bugfix] ")
        before = self.source.read_bytes()
        self.assertEqual(self.run_sync(limit=2)["last_id"], 13)
        self.assertEqual(self.run_sync()["last_id"], 49)
        self.assertEqual(self.run_sync()["source_max_id"], 49)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(len(self.requests), 20)
        self.assertTrue(all(r[0] == "/api/raw/ingest" for r in self.requests))
        body = self.requests[0][1]
        self.assertEqual(body["name"], "claude-mem-obs-11")
        self.assertEqual(body["source_description"], "claude-mem obs id=11 project=kg-hub type=bugfix platform=codex")
        self.assertEqual(body["source_obs_id"], "claude-mem-id-11")
        self.assertEqual(body["origin_tool"], "claude-mem")
        self.assertEqual(body["origin_project"], "kg-hub")
        self.assertEqual(body["reference_time"], "2026-12-25T00:00:00Z")
        self.assertFalse(body["sync"])
        self.assertIn("[BUGFIX] secret title 11", body["episode_body"])
        self.assertNotIn(b"secret title", (self.state / "raw-sync.sqlite3").read_bytes())

    def test_filters_are_explicit_and_never_leave_the_machine(self):
        cases = [({"project": "other"}, "project"), ({"type": "feature"}, "type"),
                 ({"memory_session_id": "orphan"}, "unverified_source"),
                 ({"memory_session_id": "b"}, "unverified_source"),
                 ({"merged_into_project": "other"}, "unverified_source"),
                 ({"created_at": None}, "unverified_source"),
                 ({"memory_session_id": "private"}, "quarantined"),
                 ({"metadata": '{"quarantined": true}'}, "quarantined"),
                 ({"is_quarantined": 1}, "quarantined"),
                 ({"narrative": "short"}, "filter_hard_gate"),
                 ({"generated_by_model": "template"}, "filter_hard_gate")]
        for i, (values, _) in enumerate(cases, 11):
            self.add(i, **values)
        self.add(32, memory_session_id="b", project="project-b")
        self.responses = [(200, {"status": "skipped"})]
        with patch.object(sync, "load_config", return_value={**sync.load_config(), "shadow_mode": True}):
            self.assertEqual(self.run_sync()["last_id"], 32)
        self.assertEqual(self.ledger(), [(i, why) for i, (_, why) in enumerate(cases, 11)] + [(32, "skipped")])
        self.assertEqual(len(self.requests), 1)

    def test_bad_receipt_or_timeout_stops_prefix_and_reconciles_in_place(self):
        self.add(11)
        self.add(12)
        self.add(13)
        self.responses = [(200, {}), httpx.ReadTimeout("never log this")]
        with self.assertRaises(httpx.ReadTimeout):
            self.run_sync()
        self.assertEqual(self.ledger(), [(11, "ok"), (12, "pending")])
        for response in [(202, {}), (503, {}), (404, {}), (200, {"status": "accepted"}),
                         (200, {"status": "quarantined"}), (200, {"episode_uuid": "   "}),
                         (200, {"content_hash": ""}), (200, {"status": "skipped", "content_hash": "bad"})]:
            with self.subTest(response=response):
                self.responses = [response]
                with self.assertRaises(sync.SyncError):
                    self.run_sync()
                self.assertEqual(self.requests[-1], ("/api/raw/status", self.requests[1][1]))
                self.assertEqual(self.ledger(), [(11, "ok"), (12, "pending")])
        self.responses = [(200, {"status": "skipped"})]
        self.assertEqual(self.run_sync()["last_id"], 13)
        self.assertEqual(self.ledger(), [(11, "ok"), (12, "skipped"), (13, "ok")])
        self.assertEqual(sum(path == "/api/raw/ingest" for path, _ in self.requests), 3)

    def test_crash_after_dispatch_resends_only_after_explicit_missing(self):
        self.add(11)
        self.responses = [SystemExit(), (404, {"status": "missing"}), (200, {})]
        with self.assertRaises(SystemExit):
            self.run_sync()
        self.assertEqual(self.ledger(), [(11, "pending")])
        self.assertIsNone(self.run_sync()["pending_id"])
        self.assertEqual([path for path, _ in self.requests],
                         ["/api/raw/ingest", "/api/raw/status", "/api/raw/ingest"])
        self.assertEqual(self.requests[0][1], self.requests[-1][1])

    def test_pending_cannot_be_skipped_by_config_change_or_source_rewrite(self):
        self.add(11)
        self.add(12)
        self.responses = [(503, {})]
        with self.assertRaises(sync.SyncError):
            self.run_sync()
        with self.assertRaisesRegex(sync.SyncError, "pending_no_longer_admitted"):
            self.run_sync(cfg=replace(self.cfg, projects=frozenset({"project-b"})))
        self.sql("UPDATE observations SET title='different' WHERE id=11")
        with self.assertRaisesRegex(sync.SyncError, "pending_request_changed"):
            self.run_sync()
        self.sql("DELETE FROM observations WHERE id=11")
        with self.assertRaisesRegex(sync.SyncError, "missing_pending_observation"):
            self.run_sync()
        self.assertEqual(len(self.requests), 1)

    def test_source_regression_even_above_cursor_and_reused_ids_fail_closed(self):
        self.add(11)
        self.add(12)
        self.assertEqual(self.run_sync(limit=1)["last_id"], 11)
        self.sql("DELETE FROM observations WHERE id=12")
        with self.assertRaisesRegex(sync.SyncError, "source_rolled_back"):
            self.run_sync()
        self.add(12, title="replacement source")
        self.add(13)
        with self.assertRaisesRegex(sync.SyncError, "source_anchor_changed"):
            self.run_sync()
        with self.assertRaisesRegex(sync.SyncError, "source_or_cutover_changed"):
            self.run_sync(cfg=replace(self.cfg, start_id=12))
        self.assertEqual(len(self.requests), 1)

    def test_exclusive_lock_lost_ledger_and_legacy_watermark(self):
        self.state.mkdir()
        old = self.state / "watermark.json"
        old.write_text("do not modify")
        with self.assertRaisesRegex(sync.SyncError, "legacy_state"):
            self.run_sync()
        self.assertEqual(old.read_text(), "do not modify")
        old.rename(self.root / "original.json")
        with sync.locked_state(self.cfg):
            with self.assertRaises(BlockingIOError):
                self.run_sync()
        (self.state / "raw-sync.sqlite3").unlink()
        with self.assertRaisesRegex(sync.SyncError, "missing_ledger"):
            self.run_sync()

    def test_cli_error_is_sanitized_and_reports_pending_id(self):
        self.add(11)
        output = io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(output), redirect_stderr(output), \
             patch.object(httpx.Client, "post", side_effect=httpx.ReadTimeout("secret title test-raw-token")):
            self.assertEqual(sync.main(["--once"]), 1)
        status = json.loads((self.state / "status.json").read_text())
        self.assertEqual((status["status"], status["last_id"], status["source_max_id"],
                          status["pending_id"], status["error"]), ("error", 10, 11, 11, "ReadTimeout"))
        self.assertNotIn("secret title", output.getvalue())
        self.assertNotIn("test-raw-token", output.getvalue())

    def test_direct_and_module_cli_idle_do_not_load_model_clients(self):
        for invocation in (["tools/raw_sync.py"], ["-m", "tools.raw_sync"]):
            proc = subprocess.run([sys.executable, "-B", *invocation, "--once"], cwd=ROOT, env=self.env,
                                  timeout=10, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout.splitlines()[-1])["status"], "ok")
        proc = subprocess.run([sys.executable, "-B", "-c",
                               "import sys, tools.raw_sync; print(','.join(sys.modules))"],
                              cwd=ROOT, env=self.env, timeout=10, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse({"graphiti_core", "model_gateway_client", "openai", "anthropic", "kg_hub_server"}
                         & set(proc.stdout.strip().split(",")))


if __name__ == "__main__":
    unittest.main()
