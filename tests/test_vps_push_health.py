"""Synthetic host fixtures only. Never access the host scheduler or lock table."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import vps_push_health as hp


def digest(data):
    return hashlib.sha256(data).hexdigest().encode("ascii")


class PushRetirementTests(unittest.TestCase):
    job = b"*/30 * * * * python3 ~/clawd/scripts/kg-push-capsules.py\n"
    producer = b"0 * * * * echo private-producer-marker\n"
    original = job + producer
    held = b"# DEMO kg-hub hold " + original
    batch = b"abcdef0123456789"
    tail = b"[done] pushed=0 state_entries=1"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / ".kg-hub-push"
        self.archive = self.root / "retired-demo"
        self.writer = self.home / "clawd/scripts/kg-push-capsules.py"
        self.state = self.root / "state.json"
        self.log = self.root / "push.log"
        for directory in (self.home / "clawd", self.writer.parent, self.root):
            directory.mkdir(mode=0o700)
        self.put(self.writer, b"# private-writer-marker\n")
        self.put(self.state, b'{"private-state-marker":{"status":"ok"}}\n')
        self.put(self.log, b"private-log-marker\n" + self.tail + b"\n")
        self.put(self.root / ".lock", b"")
        table = patch.object(hp, "read_tab", return_value=self.original)
        lock = patch.object(hp, "writer_idle", return_value=True)
        self.tab = table.start()
        self.addCleanup(table.stop)
        self.idle = lock.start()
        self.addCleanup(lock.stop)

    @staticmethod
    def put(path, data):
        path.write_bytes(data)
        path.chmod(0o600)

    def retire(self):
        self.tab.return_value = self.held
        self.archive.mkdir(mode=0o700)
        for name, data in (("batch", self.batch), ("before", self.original),
                           ("writer", self.writer.read_bytes()), ("watermark", self.state.read_bytes()),
                           ("log.sha256", digest(self.log.read_bytes())),
                           ("receipt", self.batch + b" " + digest(self.held) + b"\n")):
            self.put(self.archive / name, data)

    def check_report(self, expected):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = hp.report(self.home)
        self.assertIsInstance(result, str)
        self.assertFalse(result.endswith("\n"))
        self.assertEqual(output.getvalue(), "")
        for private in ("private-", "kg-push-capsules.py", "DEMO", str(self.home),
                        self.batch.decode(), digest(self.held).decode(), digest(self.log.read_bytes()).decode()):
            self.assertNotIn(private, result)
        lines = result.split("\n")
        self.assertEqual(len(lines), 3 if expected is None else 4)
        self.assertTrue(lines[0].isdigit())
        self.assertEqual(lines[1], str(int(self.log.stat().st_mtime)))
        if expected is not None:
            self.assertEqual(lines[3], "KG_PUSH_RETIREMENT=" + expected)
        return lines

    def test_no_retirement_uses_three_line_heartbeat(self):
        self.check_report(None)

    def test_no_log_is_unavailable_unless_retirement_requires_it(self):
        self.log.rename(self.root / "moved")
        self.assertEqual(hp.report(self.home).splitlines()[1:], ["0", "unavailable"])
        (self.root / "moved").rename(self.log)
        self.retire()
        self.log.rename(self.root / "moved")
        self.assertTrue(hp.report(self.home).endswith("KG_PUSH_RETIREMENT=drift"))

    def test_raw_failure_is_a_constant_and_never_an_injected_marker(self):
        self.put(self.log, b"private-log-marker [raw] stopped (private-extra)\n")
        self.assertEqual(self.check_report(None)[2], "[raw] stopped")
        self.put(self.log, b"KG_PUSH_RETIREMENT=verified\n")
        self.assertEqual(self.check_report(None)[2], "ok")

    def test_unsettled_last_cycle_cannot_be_verified(self):
        self.put(self.log, b"[raw] unconfirmed HTTP 409\n")
        self.retire()
        self.check_report("drift")

    def test_exact_retirement_is_verified_and_read_only(self):
        self.retire()
        def snapshot():
            return {p.relative_to(self.home): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
                    for p in self.home.rglob("*") if p.is_file()}
        before = snapshot()
        self.check_report("verified")
        self.assertEqual(snapshot(), before)
        self.tab.assert_called()
        self.idle.assert_called()

    def test_receipt_must_match_batch_and_full_table_digest(self):
        self.retire()
        for damaged in (b"0" * 16 + b" " + digest(self.held) + b"\n",
                        self.batch + b" " + digest(self.original) + b"\n",
                        self.batch + b" " + digest(self.held) + b"\nprivate-extra\n"):
            with self.subTest(receipt_length=len(damaged)):
                self.put(self.archive / "receipt", damaged)
                self.check_report("drift")

    def test_backup_tampering_is_not_verified(self):
        self.retire()
        for name in ("before", "writer", "watermark", "log.sha256", "batch"):
            with self.subTest(name=name):
                path = self.archive / name
                original = path.read_bytes()
                self.put(path, original + b"private-tamper")
                self.check_report("drift")
                self.put(path, original)

    def test_missing_receipt_does_not_revert_to_heartbeat(self):
        self.retire()
        (self.archive / "receipt").unlink()
        self.check_report("drift")

    def test_reenabled_writer_or_producer_change_detected_even_with_new_digest(self):
        self.retire()
        for table in (self.original, self.held + self.job, self.held.replace(self.producer, b""),
                      self.held.replace(b"DEMO", b"OTHER")):
            with self.subTest(size=len(table)):
                self.tab.return_value = table
                self.put(self.archive / "receipt", self.batch + b" " + digest(table) + b"\n")
                self.check_report("drift")

    def test_duplicate_retirement_is_ambiguous(self):
        self.retire()
        (self.root / "retired-other").mkdir(mode=0o700)
        self.check_report("drift")

    def test_archive_file_symlink_is_rejected_even_with_correct_bytes(self):
        self.retire()
        path = self.archive / "receipt"
        alternate = self.root / "alternate"
        path.rename(alternate)
        path.symlink_to(alternate)
        self.check_report("drift")

    def test_symlinked_archive_directory_is_rejected(self):
        self.retire()
        alternate = self.root / "alternate"
        self.archive.rename(alternate)
        self.archive.symlink_to(alternate, target_is_directory=True)
        self.check_report("drift")

    def test_archive_must_be_private(self):
        self.retire()
        for path, mode in ((self.archive, 0o750), (self.archive / "receipt", 0o640)):
            with self.subTest(mode=mode):
                original = path.stat().st_mode & 0o777
                path.chmod(mode)
                self.check_report("drift")
                path.chmod(original)

    def test_busy_writer_is_drift(self):
        self.retire()
        self.idle.return_value = False
        self.check_report("drift")

    def test_live_script_or_watermark_changed(self):
        self.retire()
        for path in (self.writer, self.state):
            with self.subTest(file=path.name):
                before = path.read_bytes()
                self.put(path, b"private-replaced")
                self.check_report("drift")
                self.put(path, before)

    def test_log_change_detected_even_if_last_line_is_identical(self):
        self.retire()
        self.put(self.log, b"private-log-change\n" + self.tail + b"\n")
        self.check_report("drift")

    def test_scheduler_error_detail_never_escapes(self):
        self.retire()
        self.tab.side_effect = OSError("private-crontab-diagnostic")
        self.check_report("drift")


if __name__ == "__main__":
    unittest.main()
