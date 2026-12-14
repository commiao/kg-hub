"""Exercise the release and abort paths without touching Docker or SSH."""

import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
PLAN = """
source deploy/nas/release.sh
on_nas() {
    case "$1" in
        *" ps -a "*) [ "$STATES" != unavailable ] || return 1
                     printf '%s\\n' "$STATES" ;;
        *" stop -t 30 "*) echo "stop ${1##*30 }" ;;
        *" start "*) echo "start ${1##*start }" ;;
        *) exit 99 ;;
    esac
}
plan_background_jobs
echo "$SERVICES"
stop_running_producers
restore_producers
restore_producers
"""


class BackgroundJobsTests(unittest.TestCase):
    def plan(self, states, services="", *, fails=False):
        result = subprocess.run(
            ["bash", "-c", PLAN], cwd=ROOT, capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "STATES": states, "KG_HUB_SERVICES": services},
        )
        self.assertEqual(result.returncode != 0, fails, result.stderr)
        return result.stdout.splitlines()

    def test_existing_stopped_services_stay_down_even_on_abort(self):
        self.assertEqual(self.plan("ingester exited\nrefinery exited\njournal_prune created"),
                         ["kg_hub_server device_liveness watchdog weekly_report"])

    def test_partial_and_missing(self):
        self.assertEqual(self.plan("ingester running\nrefinery exited"),
                         ["kg_hub_server device_liveness watchdog ingester journal_prune weekly_report",
                          "stop ingester", "start ingester"])

    def test_explicit_scope_never_restores_previously_stopped_jobs(self):
        self.assertEqual(self.plan("ingester running\nrefinery exited", "kg_hub_server refinery"),
                         ["kg_hub_server refinery"])

    def test_normal_and_first_install(self):
        self.assertEqual(self.plan("ingester running\nrefinery running")[1:],
                         ["stop ingester refinery", "start ingester refinery"])
        self.assertIn("ingester refinery journal_prune", self.plan("")[0])

    def test_unknown_states_abort_before_stopping(self):
        for state in ("unavailable", "refinery paused", "ingester running\ningester exited"):
            with self.subTest(state=state):
                self.assertEqual(self.plan(state, fails=True), [])


if __name__ == "__main__":
    unittest.main()
