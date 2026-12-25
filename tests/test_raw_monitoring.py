"""Offline watchdog and capture tests for planned inactivity and raw sync."""
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import capture_probe as probe
from tools import watchdog


NOW = 1_800_000_000


def snapshot(**extra):
    return {**dict(component="raw_sync", status="ok", interval_sec=900, updated_at_epoch=NOW,
                   last_id=50, source_max_id=50, pending_id=None, error=None,
                   source_event_at="2027-01-15T07:59:00Z"), **extra}


class ArchiveWatchdogTests(unittest.TestCase):
    def setUp(self):
        scope = ExitStack()
        self.addCleanup(scope.close)
        self.root = Path(scope.enter_context(tempfile.TemporaryDirectory()))
        self.file = self.root / "status.json"
        scope.enter_context(patch.dict(os.environ, KG_HUB_PLAN_B="active", KG_HUB_RAW_SYNC="0",
                                      KG_HUB_RAW_STATE=str(self.root)))
        scope.enter_context(patch.object(watchdog, "KG_HUB_TOKEN", "private-token"))
        self.state = {"last_run": "started", "anomalies": {}}
        self.clock = scope.enter_context(patch.object(watchdog.time, "time", return_value=NOW))
        self.mock = {}
        for name, result in dict(
                load_notify_config={}, check_disk_temp=(None, ""), check_health=(True, "ok"),
                check_queue=({"pending": 0}, "ok"), check_refinery_halt=None,
                check_gateway_monitor={name: False for name in watchdog.GATEWAY_ALERTS},
                check_capture_chain=watchdog.CaptureDecision([], []),
                check_model_gateway_consumer_contract="ok", emit_alert=True).items():
            self.mock[name] = scope.enter_context(patch.object(watchdog, name, return_value=result))
        scope.enter_context(patch.object(watchdog, "load_state", side_effect=lambda: self.state.copy()))
        scope.enter_context(patch.object(watchdog, "save_state", side_effect=self.state.update))
        self.get = scope.enter_context(patch.object(watchdog.httpx, "get"))
        self.get.return_value.status_code = 200
        self.get.return_value.json.return_value = {"status": "ok"}
        scope.enter_context(redirect_stdout(io.StringIO()))

    def check(self, elapsed=0):
        self.clock.return_value = NOW + elapsed
        self.assertEqual(watchdog.main(), 0)
        return self.state["anomalies"]

    def test_frozen_shadow_keeps_old_jobs_retired(self):
        with patch.dict(os.environ, KG_HUB_PLAN_B="shadow", KG_HUB_BACKGROUND_FROZEN="1"):
            self.assertFalse(self.check()["refinery_stalled"])
            self.mock["check_refinery_halt"].assert_not_called()

    def test_archive_probe_is_private_read_only_and_retains_other_monitors(self):
        self.mock["check_disk_temp"].return_value = (60, "too hot")
        result = self.check()
        self.assertTrue(result["disk_temp_high"])
        self.assertFalse(result["refinery_stalled"])
        self.assertFalse(result["raw_sync_unhealthy"])
        self.mock["check_refinery_halt"].assert_not_called()
        for name in ("check_capture_chain", "check_gateway_monitor", "check_model_gateway_consumer_contract"):
            self.mock[name].assert_called_once()
        self.get.assert_called_once()
        self.assertTrue(self.get.call_args.args[0].endswith("/api/archive-probe"))
        self.assertIsNone(self.get.call_args.kwargs["params"])
        self.assertEqual(self.get.call_args.kwargs["headers"]["Authorization"], "Bearer private-token")
        self.get.return_value.status_code = 409
        self.assertTrue(self.check()["falkordb_unreachable"])
        self.assertFalse(any("/api/search" in c.args[0] for c in self.get.call_args_list))

    def test_hourly_scan_holds_alerts_and_samples_even_if_scan_fails(self):
        queue = self.mock["check_queue"]
        bad = {"pending": watchdog.BACKLOG_THRESHOLD + 5, "errored_total": 21}
        queue.side_effect = [(bad, "ok"), (None, "timeout"), ({"pending": 0}, "ok")]
        for elapsed in (0, 90, 900, 2700, 3599, 3600, 3690, 7199):
            state = self.check(elapsed)
            self.assertTrue(state["queue_backlog"])
            self.assertTrue(state["extraction_failing"])
            self.assertEqual(self.state["last_stats"], bad)
            self.assertEqual(queue.call_count, 1 if elapsed < 3600 else 2)
            self.assertEqual(state["queue_stats_unavailable"], elapsed >= 3600)
        self.assertFalse(any(c.args[0] == "clear" for c in self.mock["emit_alert"].call_args_list))
        result = self.check(7200)
        self.assertFalse(result["queue_backlog"])
        self.assertFalse(result["extraction_failing"])
        self.assertFalse(result["queue_stats_unavailable"])
        self.assertEqual(queue.call_count, 3)

    def test_active_sync_alerts_on_stale_unreadable_or_error_until_good_round(self):
        os.environ["KG_HUB_RAW_SYNC"] = "1"
        self.assertTrue(self.check()["raw_sync_unhealthy"])
        for item in ("bad", [], snapshot(status="error"), snapshot(updated_at_epoch=NOW - 1900),
                     snapshot(updated_at_epoch=NOW + 30), snapshot(component="refinery"),
                     snapshot(last_id=51), snapshot(pending_id=51), snapshot(status="running")):
            self.file.write_text(json.dumps(item))
            self.assertTrue(self.check()["raw_sync_unhealthy"], item)
        self.file.write_text(json.dumps(snapshot()))
        self.assertFalse(self.check()["raw_sync_unhealthy"])

    def test_idle_sync_cannot_prove_a_fresh_source(self):
        os.environ["KG_HUB_RAW_SYNC"] = "1"
        self.file.write_text(json.dumps(snapshot(source_event_at="2026-10-25T14:00:00Z")))
        result = self.check()
        self.assertTrue(result["raw_source_quiet"])
        self.assertFalse(result["raw_sync_lag"])
        self.file.write_text(json.dumps(snapshot(updated_at_epoch=NOW + 901)))
        self.assertFalse(self.check(905)["raw_source_quiet"])

    def test_lag_requires_distinct_completed_cycles_and_recovers(self):
        os.environ["KG_HUB_RAW_SYNC"] = "1"
        self.file.write_text(json.dumps(snapshot(last_id=10)))
        self.assertFalse(self.check()["raw_sync_lag"])
        self.assertFalse(self.check(500)["raw_sync_lag"])
        self.file.write_text(json.dumps(snapshot(updated_at_epoch=NOW + 901, last_id=15)))
        self.assertTrue(self.check(950)["raw_sync_lag"])
        self.file.write_text(json.dumps(snapshot(status="running", updated_at_epoch=NOW + 1000)))
        self.assertTrue(self.check(1010)["raw_sync_lag"])
        self.file.write_text(json.dumps(snapshot(updated_at_epoch=NOW + 1100)))
        self.assertFalse(self.check(1120)["raw_sync_lag"])

    def test_legacy_mode_keeps_old_frequency_and_route(self):
        os.environ["KG_HUB_PLAN_B"] = "shadow"
        self.check()
        self.check(90)
        self.assertEqual(self.mock["check_queue"].call_count, 2)
        self.assertEqual(self.mock["check_refinery_halt"].call_count, 2)
        self.assertTrue(self.get.call_args.args[0].endswith("/api/search"))


class MacCaptureTests(unittest.TestCase):
    def inspect(self, enabled, containers=(), *, command=True, status=None, ps_error=None):
        raw = "\n".join((
            "size=123", "integ=ok", "max=50", f"mtime={NOW}", "status_begin",
            json.dumps(snapshot() if status is None else status), "status_end",
            "raw_command=ok" if command else "",
            *(f"kg-hub-{name}|Up 2 hours" for name in containers),
        ))
        health = dict(status="ok", plan_b="active", raw_sync=enabled)
        with patch.object(probe, "http_json", side_effect=[(health, None), ({"nodes": 1}, None)]):
            observed = probe.probe_kghub("http://nas", "secret")[0]["metrics"]
        with patch.object(probe, "sh", return_value=(raw, ps_error)) as sh, \
             patch.object(probe.time, "time", return_value=NOW):
            nodes = probe.probe_nas_chain("nas", 50, health=observed)
        cmd = sh.call_args.args[0][-1]
        self.assertIn(probe.NAS_RAW_STATUS, cmd)
        self.assertNotIn(probe.NAS_REFINERY_STATUS, cmd)
        self.assertIn("json .Config.Cmd", cmd)
        self.assertNotIn("secret", cmd)
        return {node["id"]: node["state"] for node in nodes}

    def test_recent_vps_failure_is_not_a_healthy_push(self):
        for outcome, expected in (("stopped (TimeoutError)", probe.RED),
                                  ("unconfirmed HTTP 409", probe.RED),
                                  ("confirmed=0", probe.GREEN)):
            output = f"{NOW}\n{NOW - 1}\n[raw] {outcome}"
            with patch.object(probe, "sh", return_value=(output, None)), \
                 patch.object(probe.Path, "exists", return_value=False):
                self.assertEqual(probe.probe_openclaw("fixture")[1]["state"], expected)

    def test_planned_stops_are_not_blockers_but_resurrection_is(self):
        stopped = self.inspect(False)
        self.assertEqual(stopped["nasdb"], probe.GREEN)
        for node in ("refinery", "ingester", "weekly_report"):
            self.assertEqual(stopped[node], probe.GREY)
        self.assertEqual(self.inspect(False, ["refinery"])["refinery"], probe.RED)
        self.assertEqual(self.inspect(False, ["ingester"])["ingester"], probe.RED)
        self.assertEqual(self.inspect(False, ["weekly-report"])["weekly_report"], probe.RED)
        self.assertEqual(self.inspect(False, ps_error="permission denied")["refinery"], probe.RED)

    def test_active_requires_real_raw_command_worker_freshness_and_health(self):
        self.assertEqual(self.inspect(True)["refinery"], probe.RED)
        self.assertEqual(self.inspect(True, ["refinery"])["refinery"], probe.GREEN)
        self.assertEqual(self.inspect(True, ["refinery"], command=False)["refinery"], probe.RED)
        self.assertEqual(self.inspect(True, ["refinery"], status=snapshot(last_id=45))["refinery"], probe.AMBER)
        for status in ({}, snapshot(status="error"), snapshot(updated_at_epoch=NOW - 1900)):
            self.assertEqual(self.inspect(True, ["refinery"], status=status)["refinery"], probe.RED)
        self.assertEqual(self.inspect("false", ["refinery"])["refinery"], probe.RED)


if __name__ == "__main__":
    unittest.main()
