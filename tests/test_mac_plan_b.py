"""Use only temporary Mac fixtures. No real job manager or installed plist."""
from __future__ import annotations

import json
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import unittest

MAC = Path(__file__).resolve().parents[1] / "deploy/mac"
CAPSULE = "com.kg-hub.capsule-watch"
TRIAGE = "com.kg-hub.triage-digest"
FEEDBACK = "com.kg-hub.feedback-digest"
CAMPAIGN = "com.kg-hub.campaign-recovery.fake"
DEFAULT = {p.stem for p in (MAC / "agents").glob("*.plist")}
OPTIONAL = {p.stem for p in (MAC / "optional").glob("*.plist")}
ACTIVE = DEFAULT - {CAPSULE, TRIAGE}


class MacPolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.mac = self.home / "fixture/deploy/mac"
        shutil.copytree(MAC, self.mac)
        self.target = self.home / "Library/LaunchAgents"
        self.target.mkdir(parents=True)
        self.loaded = self.home / "loaded.txt"
        self.log = self.home / "reloads"
        self.dotenv = self.home / ".env"
        self.dotenv.write_text("")
        lib = self.home / "stub.sh"
        lib.write_text("""launchd_label() {
  python3 -B -c 'import sys, plistlib; print(plistlib.load(open(sys.argv[1], "rb"))["Label"])' "$1"
}
launchd_reload() { basename "$1" .plist >> "$HOME/reloads"; }
""")
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home),
                    "KG_HUB_GIT_REPO": str(self.home / "fixture"),
                    "KG_HUB_ENV_FILE": str(self.dotenv),
                    "FLEET_OPS_LAUNCHD_LIB": str(lib), "LC_ALL": "en_US.UTF-8"}

    def call(self, *command, code=0):
        done = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(done.returncode, code, (done.stdout, done.stderr))
        self.assertNotIn("fixture-secret", done.stdout + done.stderr)
        return done.stdout

    def install(self, *labels, code=0):
        return self.call("bash", str(self.mac / "install.sh"), *labels, code=code)

    def snapshot(self, labels):
        self.loaded.write_text("PID\tStatus\tLabel\n" + "".join(f"-\t0\t{name}\n" for name in sorted(labels)))

    def audit(self, *, code=0, missing=False):
        args = () if missing else ("--loaded-list", str(self.loaded))
        text = self.call("python3", "-B", str(self.mac / "plan_b.py"), "audit", *args, code=code)
        return json.loads(text) if text else None

    def test_default_off_shadow_preserve_full_install_and_optional_selection(self):
        self.env["KG_HUB_FEISHU_WEBHOOK"] = "fixture-secret"
        for mode in (None, "off", "shadow"):
            if mode:
                self.env["KG_HUB_PLAN_B"] = mode
            self.install()
            self.assertEqual(set(self.log.read_text().splitlines()), DEFAULT)
            self.log.unlink()
            self.install("--check")
            self.assertFalse(self.log.exists())
        self.install(*sorted(OPTIONAL))
        self.assertEqual(set(self.log.read_text().splitlines()), OPTIONAL)

    def test_active_never_loads_reports_even_by_explicit_selection(self):
        self.dotenv.write_text("KG_HUB_PLAN_B=active\n")
        for label in (CAPSULE, TRIAGE, CAMPAIGN):
            self.install(FEEDBACK, label, code=2)
            self.assertFalse(self.log.exists())
            self.assertFalse(list(self.target.iterdir()))
        self.install()
        self.assertEqual(set(self.log.read_text().splitlines()), ACTIVE)
        self.assertIn(FEEDBACK, ACTIVE)
        self.install("--check")
        self.install(*sorted(OPTIONAL))
        self.assertEqual(set(self.log.read_text().splitlines()), ACTIVE | OPTIONAL)

    def test_active_reports_stale_definition_without_rendering_or_mutating_it(self):
        self.env["KG_HUB_PLAN_B"] = "active"
        stale = self.target / (CAPSULE + ".plist")
        stale.write_text("fixture-secret")
        self.install("--check", CAPSULE, code=1)
        self.install(code=1)
        self.assertEqual(stale.read_text(), "fixture-secret")
        self.assertEqual(set(self.log.read_text().splitlines()), ACTIVE)

    def test_invalid_or_conflicting_configuration_does_not_start_any_job(self):
        self.env["KG_HUB_PLAN_B"] = "off"
        for lines in ("KG_HUB_PLAN_B=active", "KG_HUB_PLAN_B=off\nKG_HUB_PLAN_B=off",
                      "KG_HUB_PLAN_B=fixture-secret", "export KG_HUB_PLAN_B=active"):
            self.dotenv.write_text(lines + "\n")
            self.install(FEEDBACK, code=2)
            self.assertFalse(self.log.exists())

    def test_misnamed_template_cannot_start_retired_job(self):
        self.env["KG_HUB_PLAN_B"] = "active"
        template = self.mac / "agents" / (FEEDBACK + ".plist")
        template.write_text(template.read_text().replace(FEEDBACK, TRIAGE))
        self.install(FEEDBACK, code=1)
        self.assertFalse(self.log.exists())

    def test_offline_inventory_reports_unknown_loaded_retired_and_campaign_jobs(self):
        self.env["KG_HUB_PLAN_B"] = "active"
        self.install()
        before = {p.name: p.read_bytes() for p in self.target.iterdir()}
        self.assertFalse(self.audit(code=1, missing=True)["loaded_snapshot"])
        self.snapshot(ACTIVE)
        self.assertTrue(self.audit()["matches"])
        self.snapshot(ACTIVE | {CAPSULE, CAMPAIGN})
        result = self.audit(code=1)
        self.assertEqual(result["campaign_recovery"]["loaded"], 1)
        self.assertFalse(next(r for r in result["jobs"] if r["label"] == CAPSULE)["matches"])
        self.assertEqual({p.name: p.read_bytes() for p in self.target.iterdir()}, before)
        self.assertEqual(len(self.log.read_text().splitlines()), len(ACTIVE))

    def test_audit_detects_installed_retired_and_rejects_unreadable_inventory(self):
        self.env["KG_HUB_PLAN_B"] = "active"
        self.install()
        self.snapshot(ACTIVE)
        stale = self.target / (TRIAGE + ".plist")
        stale.write_bytes(plistlib.dumps({"Label": TRIAGE, "ProgramArguments": ["fixture-secret"]}))
        self.assertFalse(self.audit(code=1)["matches"])
        stale.write_text("fixture-secret")
        self.audit(code=2)
        stale.unlink()
        self.loaded.write_text("fixture-secret")
        self.audit(code=2)


if __name__ == "__main__":
    unittest.main()
