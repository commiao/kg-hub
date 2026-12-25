"""Run the standalone VPS client against disposable files and a fake transport."""
from contextlib import ExitStack
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import vps_push_capsules as vps


class RawVpsTests(unittest.TestCase):
    def setUp(self):
        scope = ExitStack()
        self.addCleanup(scope.close)
        self.root = Path(scope.enter_context(tempfile.TemporaryDirectory()))
        self.legacy = self.root / "state.json"
        self.legacy.write_text('{"untouched":true}')
        self.ledger = self.root / "raw.json"
        self.relative = "capsules/CAPSULE-first.md"
        self.text = "**来源**: MEMORY.md\n" + "private body " * 150
        self.write(self.relative)
        self.seed()
        scope.enter_context(patch.multiple(
            vps, CLAWD=self.root, STATE_DIR=self.root, STATE_FILE=self.legacy,
            LOG_FILE=self.root / "push.log", LOCK_FILE=self.root / ".lock"))
        scope.enter_context(patch.dict(os.environ, dict(
            KG_HUB_URL="http://nas:8080", KG_HUB_PLAN_B="active",
            KG_HUB_RAW_VPS_TOKEN="dedicated-token", KG_HUB_RAW_VPS_STATE=str(self.ledger),
            KG_HUB_TOKEN="legacy-token"), clear=True))
        self.legacy_send = scope.enter_context(patch.object(vps, "legacy_push", return_value=17))
        self.logs = scope.enter_context(patch.object(vps, "log"))
        self.send = scope.enter_context(patch.object(vps, "post_raw", side_effect=self.reply))
        self.responses = []

    def seed(self, allow=None):
        self.ledger.write_text(json.dumps(dict(version=1, after_epoch=1700000000,
                                               allow=allow or [self.relative], receipts={})))

    def state(self):
        return json.loads(self.ledger.read_text())

    def write(self, rel, text=None, stamp=1700000001):
        path = self.root / rel
        path.parent.mkdir(exist_ok=True, parents=True)
        content = (text or self.text).encode()
        path.write_bytes(gzip.compress(content) if rel.endswith(".gz") else content)
        os.utime(path, (stamp, stamp))

    def reply(self, url, token, body, *, status=False):
        self.assertEqual(url, "http://nas:8080")
        self.assertEqual(token, "dedicated-token")
        sha = hashlib.sha256(body["episode_body"].encode()).hexdigest()
        self.assertEqual(self.state()["pending"]["content_hash"], sha)
        response = self.responses.pop(0) if self.responses else (200, {})
        if isinstance(response, BaseException):
            raise response
        code, overrides = response
        return code, dict({"status": "ok", "content_hash": sha, "episode_uuid": "confirmed"}, **overrides)

    def test_default_legacy_only_and_active_never_falls_back(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(vps.main(), 17)
        for key in ("KG_HUB_URL", "KG_HUB_RAW_VPS_STATE", "KG_HUB_RAW_VPS_TOKEN"):
            with self.subTest(key=key), patch.dict(os.environ, {key: ""}):
                self.assertEqual(vps.main(), 1)
        with patch.dict(os.environ, {"KG_HUB_RAW_VPS_STATE": str(self.legacy)}):
            self.assertEqual(vps.main(), 1)
        with patch.dict(os.environ, {"KG_HUB_RAW_VPS_TOKEN": "legacy-token"}):
            self.assertEqual(vps.main(), 1)
        self.ledger.write_text("{}")
        self.assertEqual(vps.main(), 1)
        self.ledger.unlink()
        self.assertEqual(vps.main(), 1)
        self.send.assert_not_called()
        self.legacy_send.assert_called_once()
        self.assertFalse(self.ledger.exists())

    def test_cutover_exact_list_revision_and_gzip(self):
        other = "notes/capsule-second.md.gz"
        self.write(other, self.text.replace("MEMORY.md", "memory/verified.md"))
        self.write("notes/CAPSULE-unlisted.md")
        self.write(self.relative, stamp=1700000000)
        self.seed([self.relative, other])
        self.responses = [(200, {"status": "skipped"})]
        self.assertEqual(vps.main(), 0)
        self.assertEqual(vps.main(), 0)
        self.send.assert_called_once()
        body = self.send.call_args.args[2]
        self.assertEqual(body["origin_project"], "openclaw")
        self.assertEqual(body["origin_tool"], "openclaw")
        self.assertEqual(body["source_obs_id"], other)
        self.assertEqual(body["source_description"], "openclaw-vps: " + other)
        self.assertEqual(body["name"], "openclaw-capsule-capsule-second")
        self.assertEqual(set(self.state()["receipts"]), {other})
        self.write(other, self.text + "updated")
        self.assertEqual(vps.main(), 0)
        self.assertEqual(self.send.call_count, 2)
        self.assertNotIn("private body", self.ledger.read_text())
        self.assertEqual(self.legacy.read_text(), '{"untouched":true}')
        self.legacy_send.assert_not_called()

    def test_non_firsthand_or_unsourced_kb_or_unsafe_paths_never_leave_vps(self):
        for source in ("", "**来源**: https://example.org", "**来源**: 文章《公开》",
                       "**来源**: MEMORY.md\n**来源**: 公众号文章《二手》",
                       "**来源**: memory/social-search/xhs.md",
                       "**来源**: MEMORY.md\n## 来源\n- 知乎", "**来源**: memory/../secret",
                       "**来源**: MEMORY.md\nSource: https://example.org"):
            with self.subTest(source=source):
                self.write(self.relative, source + "\n" + "x" * 1500)
                self.assertEqual(vps.main(), 1)
                self.assertNotIn("pending", self.state())
        for rel in ("notes/standards/guide.md", "notes/../CAPSULE-a.md", "/tmp/CAPSULE-a.md",
                    "internal/CAPSULE-a.md", "capsules/CAPSULE-a.txt"):
            self.seed([rel])
            self.assertEqual(vps.main(), 1)
        link = self.root / "capsules/CAPSULE-link.md"
        link.symlink_to(self.root / self.relative)
        self.seed(["capsules/CAPSULE-link.md"])
        self.assertEqual(vps.main(), 1)
        self.send.assert_not_called()

    def test_unknown_status_stops_then_missing_permits_exact_retry(self):
        self.responses = [TimeoutError("private body dedicated-token"), (409, {}),
                          (404, {}), (202, {}), (200, {"content_hash": "bad"}),
                          (200, {"episode_uuid": ""}), (200, {"status": "quarantined"}),
                          (404, {"status": "missing"}), (200, {})]
        for i in range(7):
            self.assertEqual(vps.main(), 1)
            self.assertEqual(self.send.call_args.kwargs["status"], i > 0)
            self.assertEqual(self.state()["pending"]["rel"], self.relative)
            self.assertEqual(self.state()["receipts"], {})
        self.assertEqual(vps.main(), 0)
        self.assertNotIn("pending", self.state())
        self.assertEqual(self.send.call_args_list[0].args, self.send.call_args.args)
        self.assertFalse(self.send.call_args.kwargs.get("status", False))
        self.assertNotIn("private body", repr(self.logs.mock_calls))
        self.assertNotIn("dedicated-token", repr(self.logs.mock_calls))

    def test_changed_pending_held_recovered_version_checked_before_newer_files(self):
        self.responses = [(503, {}), (200, {"status": "skipped"})]
        self.assertEqual(vps.main(), 1)
        original = self.state()
        self.write(self.relative, self.text + "edited")
        self.assertEqual(vps.main(), 1)
        self.assertEqual(self.state(), original)
        self.send.assert_called_once()
        self.write(self.relative, stamp=1700000010)
        self.assertEqual(vps.main(), 0)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args_list[0].args, self.send.call_args.args)
        self.assertTrue(self.send.call_args.kwargs["status"])
        self.assertEqual(self.state()["receipts"][self.relative]["status"], "skipped")


class RawTransportTests(unittest.TestCase):
    def test_raw_paths_only_and_missing_response_body(self):
        with patch.object(vps.urllib.request, "build_opener") as opener:
            for status, route in ((True, "/api/raw/vps/status"), (False, "/api/raw/vps")):
                error = HTTPError("http://nas", 404, "missing", {}, io.BytesIO(b'{"status":"missing"}'))
                opener.return_value.open.side_effect = error
                self.assertEqual(vps.post_raw("http://nas", "raw-token", {"text": "测试"}, status=status),
                                 (404, {"status": "missing"}))
                req = opener.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, "http://nas" + route)
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual(req.get_header("Authorization"), "Bearer raw-token")
                self.assertEqual(json.loads(req.data), {"text": "测试"})
                self.assertIsInstance(opener.call_args.args[1], vps._NoRedirect)


if __name__ == "__main__":
    unittest.main()
