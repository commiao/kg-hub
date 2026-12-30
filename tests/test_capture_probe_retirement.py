"""The push job can retire independently of the session producer."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import capture_probe as probe


NOW = 1_700_000_000
HOUR = 3600
VERIFIED = "KG_PUSH_RETIREMENT=verified"
DRIFT = "KG_PUSH_RETIREMENT=drift"


def report(age=12 * HOUR, line="[raw] confirmed=0", marker=None):
    rows = [str(NOW), str(NOW - age), line]
    if marker is not None:
        rows.append(marker)
    return "\n".join(rows)


class PushRetirement(unittest.TestCase):
    def sample(self, output, error=None):
        responses = [(f"{NOW}\n{NOW - 5}", None), (output, error)]
        with patch.object(probe, "sh", side_effect=responses) as remote, \
                patch.object(probe.Path, "exists", return_value=False):
            nodes = probe.probe_openclaw("fixture")
        self.assertEqual(remote.call_count, 2)
        producer, push = nodes
        self.assertEqual((producer["id"], producer["state"]), ("tool:openclaw", probe.GREEN))
        self.assertEqual(push["id"], "sync:openclaw")
        return push

    def test_verified_retirement_only_affects_push(self):
        for age in (5, 3 * HOUR, 12 * HOUR):
            with self.subTest(age=age):
                push = self.sample(report(age, marker=VERIFIED))
                self.assertEqual(push["state"], probe.GREY)
                self.assertRegex(push["detail"], r"退役|停用|停推|已关闭|retired")

    def test_drift_is_red_even_with_fresh_heartbeat(self):
        for age in (1, 3 * HOUR, 12 * HOUR):
            with self.subTest(age=age):
                self.assertEqual(self.sample(report(age, marker=DRIFT))["state"], probe.RED)

    def test_retirement_never_masks_an_unresolved_receipt(self):
        for message in ("[raw] stopped (TimeoutError)", "[raw] unconfirmed HTTP 409"):
            for age in (1, 12 * HOUR):
                with self.subTest(message=message, age=age):
                    node = self.sample(report(age, "prefix " + message, VERIFIED))
                    self.assertEqual(node["state"], probe.RED)

    def test_unmarked_heartbeat_thresholds_are_unchanged(self):
        for age, state in ((1, probe.GREEN), (2 * HOUR, probe.GREEN),
                           (2 * HOUR + 1, probe.AMBER), (6 * HOUR, probe.AMBER),
                           (6 * HOUR + 1, probe.RED)):
            with self.subTest(age=age):
                self.assertEqual(self.sample(report(age))["state"], state)

    def test_last_line_is_data_even_if_it_looks_like_a_marker(self):
        for line in (VERIFIED, "prefix " + VERIFIED, DRIFT):
            with self.subTest(line=line):
                self.assertEqual(self.sample(report(12 * HOUR, line))["state"], probe.RED)
                self.assertEqual(self.sample(report(1, line))["state"], probe.GREEN)

    def test_unavailable_or_incomplete_report_cannot_confirm_retirement(self):
        for output, error in (
            ("", "unreachable"), ("", None), (VERIFIED, None),
            (report(marker=VERIFIED), "exit 1"),
            (f"invalid\n{NOW}\nlast\n{VERIFIED}", None),
            (f"{NOW}\ninvalid\nlast\n{VERIFIED}", None),
            (report(marker=VERIFIED + "\n" + VERIFIED), None),
            (report(marker=DRIFT + "\n" + VERIFIED), None),
            (report(marker=VERIFIED + "\nextra"), None),
            (report(marker=VERIFIED + "-invalid"), None),
        ):
            with self.subTest(output=output, error=error):
                node = self.sample(output, error)
                self.assertIn(node["state"], (probe.GREY, probe.RED))
                if node["state"] == probe.GREY:
                    self.assertNotRegex(node["detail"], r"已退役|已停用|已停推|已关闭|\bretired\b")


if __name__ == "__main__":
    unittest.main()
