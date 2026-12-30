"""Exercise real release helpers against inert service and .env fixtures."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.nas.plan_b import check_archive, check_denied, check_storage, validate, wait_for_sync
from deploy.nas import check_task_writer

BASE = "kg_hub_server device_liveness watchdog"
RAW = '["python","-m","tools.raw_sync"]'
LEGACY = '["sh","-c","sleep 40; python -m kg_refinery"]'
PRIOR = "a" * 12
PLAN = """
source deploy/nas/release.sh
PREV=aaaaaaaaaaaa
SHA=bbbbbbbbbbbb
on_nas() { /bin/sh -c "$1"; }
load_service_policy
echo "policy $PLAN_B $RAW_SYNC $PRUNE_POLICY $FROZEN"
on_nas() {
    case "$1" in
        *"plan-b-sync-enabled"*) [ "$PREVIOUSLY_ENABLED" = 0 ] ;;
        *" --sync-ready "*) echo "start-verified-sync" ;;
        *" ps -a "*) printf '%s\\n' "$STATES" ;;
        *'.Config.Cmd'*) printf '%s\\n' "$CMD" ;;
        *' update --restart=no '*' && '*' stop -t 30 '*) echo "disable-stop ${1##*30 }" ;;
        *' update --restart=no '*) echo "disable ${1##*restart=no }" ;;
        *' stop -t 30 '*) echo "stop ${1##*30 }" ;;
        *' start '*) echo "start ${1##*start }" ;;
        *'touch '*) echo freeze ;;
        *'io.kg-hub.plan-b'*) [ "$COMPAT" = 1 ] ;;
        *'.Destination'*'/raw-store'*) echo volume:kg-hub-raw-v1:true ;;
        *' --storage-check') : ;;
        *' up -d '*) echo "up ${1##*--no-build }" ;;
        *'.HostConfig.RestartPolicy'*) echo "$RESTART" ;;
        *'.Image}}'*|*'.Id}}'*) echo image ;;
        *) echo "unexpected $1" >&2; exit 99 ;;
    esac
}
plan_background_jobs
echo "up-plan $SERVICES"
echo "rollback-plan $ROLLBACK_SERVICES"
case "$OP" in
    abort) stop_running_producers; restore_producers; restore_producers ;;
    revert)
        if [ "$RAW_SYNC" = 1 ] && [[ " $ROLLBACK_SERVICES " != *" refinery "* ]]; then
            sync_activating=1
            STATES="refinery running 444444444444"
        fi
        drain_note() { :; }
        wait_for_release_health() { :; }
        restore_refinery_window_env() { :; }
        verify_service_policy() { echo "verified $1"; }
        rollback_to_previous_image failure ;;
    verify) STATES=$AFTER; verify_service_policy "$PREV" ;;
esac
"""


class ReleasePolicyTests(unittest.TestCase):
    def test_raw_volume_lifecycle_uses_local_exclusive_storage_once(self):
        script = r"""
source deploy/nas/release.sh
SHA=bbbbbbbbbbbb
PROJECT=kg-hub
DATA=$SRC
DK=fake
on_nas() { bash -c "$(declare -f fake)
$1"; }
fake() {
    case "$*" in
        'volume ls '*) : ;;
        'volume create '*) echo created >&3 ;;
        'volume inspect '*) echo "$META" ;;
        'ps -a '*) echo "$USERS" ;;
        'run '*--storage-init) echo initialized ;;
        'run '*--storage-check) echo checked ;;
        'run '*--storage-deny) echo denied ;;
        *) exit 99 ;;
    esac
}
PLAN_B=$TEST_MODE
prepare_raw_store 3>&1
"""
        with tempfile.TemporaryDirectory() as tmp:
            def run(mode="shadow", meta="local:0:raw-v1:local", users="", ok=True):
                result = subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True,
                    text=True, env={"PATH": os.environ["PATH"], "KG_HUB_NAS_SRC": tmp,
                                    "META": meta, "USERS": users, "TEST_MODE": mode})
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                return result.stdout.splitlines()
            self.assertEqual(run("off"), [])
            run("active", ok=False)
            self.assertEqual(run(), ["created", "initialized", "denied"])
            self.assertEqual(run("active", users="kg-hub-server"), ["checked", "denied"])
            for info in ("", "local:1:raw-v1:local", "nfs:0:raw-v1:local"):
                self.assertNotIn("created", run(meta=info, ok=False))
            run(users="kg-hub-server\nunexpected", ok=False)

    def plan(self, states="", policy="KG_HUB_PLAN_B=active", services="", *, mode="release",
             op="abort", command=LEGACY, frozen=False, compat=True, fails=False, after="", restart="no",
             previously_enabled=False):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / ".env").write_text(policy + "\n")
            if frozen:
                (path / ".release-history").mkdir()
                (path / ".release-history/plan-b-active").touch()
            proc = subprocess.run(["bash", "-c", PLAN], cwd=ROOT, capture_output=True,
                                  text=True, env={"PATH": os.environ["PATH"], "STATES": states,
                                  "KG_HUB_SERVICES": services, "KG_HUB_NAS_SRC": tmp,
                                  "mode": mode, "OP": op, "CMD": command, "AFTER": after,
                                  "COMPAT": str(int(compat)), "RESTART": restart,
                                  "PREVIOUSLY_ENABLED": str(int(previously_enabled))})
        self.assertEqual(proc.returncode != 0, fails, (proc.stdout, proc.stderr))
        self.assertNotIn("unexpected", proc.stderr)
        return proc.stdout.splitlines()

    def test_off_existing_install_never_seeds_missing_or_stopped_jobs(self):
        for states in ("", "weekly_report exited\nrefinery created", "weekly_report created"):
            self.assertIn("up-plan " + BASE, self.plan(states, policy=""))

    def test_off_checkpoint_keeps_foreground_and_report_only(self):
        inventory = ("kg_hub_server running 111111111111 kg-hub-server managed\nwatchdog running\ndevice_liveness running\n"
                     "weekly_report running\ningester exited\nrefinery exited\njournal_prune exited\n"
                     "kg_hub_server running 222222222222 sidecar unmanaged")
        lines = self.plan(inventory, policy="")
        self.assertEqual(lines, ["policy off 0 preserve 0", "up-plan " + BASE + " weekly_report",
                                 "rollback-plan "])

    def test_shadow_keeps_only_running_background_jobs(self):
        lines = self.plan("ingester running 111111111111\nweekly_report exited 333333333333",
                          policy="KG_HUB_PLAN_B=shadow", services=BASE + " ingester weekly_report refinery")
        self.assertEqual(lines[1:], ["up-plan " + BASE + " ingester", "rollback-plan " + BASE + " ingester",
                                    "stop ingester", "start ingester"])

    def test_missing_stopped_and_explicitly_selected_jobs_stay_retired(self):
        scope = BASE + " refinery ingester weekly_report journal_prune"
        for states in ("", "ingester created 111111111111\nweekly_report exited 222222222222"):
            for mode in ("release", "rollback"):
                lines = self.plan(states, services=scope, mode=mode)
                self.assertEqual(lines[1:4], ["up-plan " + BASE, "rollback-plan " + BASE, "freeze"])
                self.assertFalse(any(l.startswith(("start ", "stop ")) for l in lines))
        self.assertIn("disable 111111111111 222222222222", lines)

    def test_retire_running_jobs_even_outside_explicit_selection(self):
        lines = self.plan("ingester running 111111111111\nweekly_report running 333333333333\n"
                          "refinery running 222222222222", services=BASE)
        self.assertEqual(lines[3:], ["freeze", "disable 111111111111 222222222222 333333333333",
                                    "stop 111111111111 222222222222 333333333333"])

    def test_prune_is_preserved_until_explicitly_retired(self):
        states = "journal_prune running 444444444444"
        self.assertIn("up-plan " + BASE + " journal_prune", self.plan(states))
        lines = self.plan(states, policy="KG_HUB_PLAN_B=active\nKG_HUB_PLAN_B_PRUNE=off")
        self.assertEqual(lines[-2:], ["disable 444444444444", "stop 444444444444"])

    def test_unknown_states_abort_before_any_stop_even_if_outside_scope(self):
        for states in ("weekly_report paused 111111111111", "refinery running invalid",
                       "ingester exited 111111111111\ningester running 222222222222"):
            self.assertEqual(len(self.plan(states, services=BASE, fails=True)), 1)
        self.plan(services=BASE + " falkordb", fails=True)

    def test_mode_typos_and_lost_mode_fail_closed(self):
        for policy in ("KG_HUB_PLAN_B=actve", "KG_HUB_PLAN_B=off\nKG_HUB_PLAN_B=active",
                       "export KG_HUB_PLAN_B=active", "KG_HUB_RAW_SYNC=1",
                       "KG_HUB_PLAN_B=active\nKG_HUB_RAW_TASK_WRITE_ONLY=on",
                       "KG_HUB_RAW_TASK_WRITE_ONLY=1\nKG_HUB_RAW_TASK_WRITE_ONLY=0"):
            self.assertEqual(self.plan(policy=policy, fails=True), [])
        self.plan(policy="", frozen=True, fails=True)
        self.assertIn("up-plan " + BASE,
                      self.plan("ingester running 111111111111", policy="KG_HUB_PLAN_B=shadow",
                                mode="rollback", frozen=True))

    def test_only_an_explicit_raw_sync_release_can_start_a_new_worker(self):
        enabled = "KG_HUB_PLAN_B=active\nKG_HUB_RAW_SYNC=1"
        for states in ("", "refinery exited 333333333333", "refinery running 333333333333"):
            lines = self.plan(states, enabled, op="revert")
            self.assertIn("up-plan " + BASE + " refinery", lines)
            self.assertEqual(lines[-3:], ["disable-stop 444444444444", "up " + BASE, "verified " + PRIOR])
            self.plan(states, enabled, mode="rollback", fails=True)
        restored = self.plan("refinery running 333333333333", enabled, mode="rollback",
                             command=RAW, op="revert")
        self.assertEqual(restored[-3:], ["up " + BASE, "start-verified-sync", "verified " + PRIOR])
        self.plan("refinery exited 333333333333", enabled, previously_enabled=True, fails=True)
        self.plan("", enabled, previously_enabled=True, fails=True)

    def test_interrupted_activation_cannot_retry_or_change_operator_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            original = "KG_HUB_PLAN_B=active\nKG_HUB_RAW_SYNC=1\nKG_HUB_RAW_TOKEN=fixture-secret\n"
            settings = path / ".env"
            settings.write_text(original)
            (path / ".release-history").mkdir()

            def run(step):
                script = """
                    source deploy/nas/release.sh
                    PREV=aaaaaaaaaaaa SHA=bbbbbbbbbbbb
                    on_nas() { /bin/sh -c "$1"; }
                    load_service_policy
                """
                return subprocess.run(["bash", "-c", script + step], cwd=ROOT, capture_output=True,
                                      text=True, env={"PATH": os.environ["PATH"], "KG_HUB_NAS_SRC": tmp})

            self.assertEqual(run("begin_sync_activation").returncode, 0)
            self.assertNotEqual(run("begin_sync_activation").returncode, 0)
            self.assertEqual(settings.read_text(), original)
            settings.write_text(original.replace("SYNC=1", "SYNC=0"))
            self.assertEqual(run("finish_sync_activation").returncode, 0)
            settings.write_text(original)
            self.assertEqual(run("begin_sync_activation").returncode, 0)
            log = (path / ".release-history/drain.log").read_text()
            self.assertIn("RAW_SYNC=1", log)
            self.assertNotIn("fixture-secret", log)

    def test_incompatible_image_never_runs(self):
        lines = self.plan(op="revert", compat=False, fails=True)
        self.assertFalse(any(l.startswith("up ") for l in lines))

    def test_server_requires_its_compose_identity_even_with_shared_service_labels(self):
        app = "kg_hub_server running 111111111111 kg-hub-server managed"
        aux = "kg_hub_server running 222222222222 sidecar unmanaged"
        other = "watchdog running 333333333333\ndevice_liveness running 444444444444"
        for mode in ("shadow", "active"):
            policy = "KG_HUB_PLAN_B=" + mode
            for rows in ([app, aux], [aux, app], [app]):
                self.plan(policy=policy, op="verify", after="\n".join([*rows, other]))
            for rows in ([aux], [app, aux.replace("unmanaged", "managed")],
                         [app.replace(" managed", " unmanaged")], [app.replace("running", "exited"), aux],
                         [app.replace("kg-hub-server", "wrong")], [app, app]):
                self.plan(policy=policy, op="verify", after="\n".join([*rows, other]), fails=True)
        self.plan(op="verify", after="\n".join([app, other, "refinery running 555555555555 sidecar unmanaged"]),
                  fails=True)

    def test_provider_ambiguity_stops_before_creating_storage(self):
        script = r"""
source deploy/nas/release.sh
PLAN_B=shadow
PREV=aaaaaaaaaaaa
SHA=bbbbbbbbbbbb
on_nas() {
    case "$1" in
        *" ps -a "*".Names"*"com.docker.compose.config-hash"*) printf '%s\n' "$STATES" ;;
        *" ps -a "*) return 1 ;;
        *) : ;;
    esac
}
prepare_raw_store() { echo initialized; }
check_plan_b_candidate
"""
        app = "kg_hub_server running 111111111111 kg-hub-server managed"
        aux = "kg_hub_server running 222222222222 sidecar unmanaged"
        for rows, ok in (([app, aux], True), ([aux], False), ([app, app], False),
                         ([app, aux.replace("unmanaged", "managed")], False), ([], False)):
            proc = subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True, text=True,
                                  env={"PATH": os.environ["PATH"], "STATES": "\n".join(rows)})
            self.assertEqual(proc.returncode == 0, ok, proc.stderr)
            self.assertEqual(proc.stdout.splitlines(), ["initialized"] if ok else [])

    def test_live_verification_requires_matching_worker_and_stopped_legacy(self):
        enabled = "KG_HUB_PLAN_B=active\nKG_HUB_RAW_SYNC=1"
        after = "kg_hub_server running 111111111111 kg-hub-server managed\n" + "\n".join(
            f"{s} running {i:012x}" for i, s in enumerate(("device_liveness", "watchdog", "refinery"), 2))
        self.plan(policy=enabled, op="verify", command=RAW, after=after)
        self.plan(policy=enabled, op="verify", command=LEGACY, after=after, fails=True)
        self.plan(policy=enabled, op="verify", command=RAW, after=after+"\ningester running 111111111111",
                  fails=True)
        self.plan(policy=enabled, op="verify", command=RAW, after=after+"\ningester exited 111111111111",
                  restart="always", fails=True)


    def run_main(self, drain="true", failure=""):
        # Keep all calls local. Source release.sh and replace only external IO.
        script = r"""
source deploy/nas/release.sh
acquire_lock() { :; }
recover_pending_refinery_window_transaction() { :; }
prune_orphans() { :; }
apply_image_retention() { :; }
refresh_drift_verdict() { :; }
drain_note() { :; }
set_drain() { if [ "$1" = 0 ]; then echo undrain; fi; }
sleep() { exit 94; }
git() {
    case "$*" in
        *' show '*'deploy/nas/check_task_writer.py') cat deploy/nas/check_task_writer.py ;;
        'rev-parse --short='*) echo bbbbbbbbbbbb ;;
        *) : ;;
    esac
}
ssh() {
    if [[ "$*" = *curl* ]]; then
        printf '{"active_extractions":0,"draining":%s,"drain_seconds_left":100}' "$DRAIN"
    fi
}
failed=0
refinery=running
if [ -n "$FAILURE" ]; then refinery=exited; fi
on_nas() {
    case "$1" in
        *"awk -F="*) if [ -n "$FAILURE" ]; then echo "active 0 preserve 1"; else echo "active 1 preserve 0"; fi ;;
        *" --live '0'"|*" --policy '0'"*) : ;;
        *" --live '1'")
            echo "live $failed"
            [ "$failed:$FAILURE" != 1:live ] ;;
        *" --policy '1'"*)
            # Exercise the actual remote shell loop, including quoting and both image tags.
            /bin/sh -ec '
                docker_test() {
                    case "$*" in
                        compose*) echo "{}" ;;
                        *" -B deploy/nas/plan_b.py "*|*" --policy 1") cat >/dev/null ;;
                        *"kg-hub-server:bbbbbbbbbbbb -IB"*" --image active") echo candidate ;;
                        *"kg-hub-server:aaaaaaaaaaaa -IB"*" --image active") echo previous; test "$FAILURE" != previous ;;
                        *) exit 95 ;;
                    esac
                }
            '"$1" ;;
        *" --before-active") echo before-active ;;
        *" --archive-ready") echo canary-verified ;;
        *'then echo frozen'*) echo frozen ;;
        *'marker='*'raw-store-v1'*) : ;;
        *'.Destination'*'/raw-store'*) echo volume:kg-hub-raw-v1:true ;;
        *' --sync-ready '*) echo synced ;;
        *' up -d '*)
            if [ -n "$FAILURE" ] && [ "$failed" = 0 ]; then
                failed=1
                echo candidate-exited
                return 1
            fi
            echo "provider ${1##*--no-build }" ;;
        *"grep '^KG_HUB_IMAGE_TAG_PREV="*) echo bbbbbbbbbbbb ;;
        *"grep '^KG_HUB_IMAGE_TAG="*) echo aaaaaaaaaaaa ;;
        *" ps -a "*) printf '%s\n' "kg_hub_server running 111111111111 kg-hub-server managed" \
                       "watchdog running 222222222222" "device_liveness running 333333333333" \
                       "refinery $refinery 444444444444" "weekly_report exited 555555555555" ;;
        *'.Config.Cmd'*) echo '["python","-m","tools.raw_sync"]' ;;
        *'.HostConfig.RestartPolicy'*) echo no ;;
        test*'.Id}}'*) [ "$FAILURE" != drift ] ;;
        *'.Image}}'*|*'.Id}}'*) printf 'sha256:%064d\n' 1 ;;
        *'curl -fsS -m 5'*)
            if [ -n "$FAILURE" ]; then
                echo '{"status":"ok","plan_b":"active","raw_sync":false,"background_frozen":true}'
            else
                echo '{"status":"ok","plan_b":"active","raw_sync":true,"background_frozen":true}'
            fi ;;
        *) : ;;
    esac
}
if [ -n "$FAILURE" ]; then main; else main --rollback; fi
"""
        return subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True, text=True,
                              timeout=10, env={"PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
                                               "KG_HUB_DOCKER": "docker_test", "KG_HUB_NAS_SRC": str(ROOT),
                                               "FAILURE": failure, "DRAIN": drain, "PYTHONDONTWRITEBYTECODE": "1"})

    def test_real_rollback_main_starts_worker_after_verified_provider_only(self):
        for drain in ("true", "false"):
            proc = self.run_main(drain)
            if drain == "true":
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.splitlines(), ["before-active", "provider " + BASE, "canary-verified", "undrain", "synced"])
            else:
                self.assertIn("排空窗口已失效", proc.stderr)
                self.assertNotIn("provider", proc.stdout)

    def test_distinct_image_recovers_in_same_release_after_candidate_exit(self):
        for failure in ("previous", "drift", "live", "up"):
            with self.subTest(failure=failure):
                proc = self.run_main(failure=failure)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("candidate\nprevious\n", proc.stdout, proc.stderr)
                self.assertEqual("candidate-exited" in proc.stdout, failure != "previous", proc.stderr)
                self.assertEqual("provider " + BASE in proc.stdout, failure in ("live", "up"), proc.stderr)
                self.assertEqual("live 1" in proc.stdout, failure in ("live", "up"), proc.stderr)
                self.assertEqual("已回到 " + PRIOR in proc.stderr, failure == "up", proc.stderr)


class PlanBConfigTests(unittest.TestCase):
    def setUp(self):
        self.base = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
        self.active = yaml.safe_load((ROOT / "deploy/plan-b.override.yml").read_text())["services"]

    def test_task_probe_checks_intent_and_keeps_live_submission_impossible(self):
        from unittest.mock import MagicMock, patch
        env = dict(KG_HUB_RAW_TASK_WRITE_ONLY="1", KG_HUB_RAW_PROJECTS="kg-hub",
                   KG_HUB_RAW_READ_TOKEN="read", KG_HUB_RAW_TASK_TOKEN="writer")
        for values in ({"KG_HUB_RAW_TASK_WRITE_ONLY": "0"}, {"KG_HUB_RAW_PROJECTS": "kg-hub, task-hub"},
                       {"KG_HUB_RAW_READ_TOKEN": "writer"}, {"KG_HUB_RAW_TASK_TOKEN": ""}):
            with self.assertRaises(ValueError):
                check_task_writer.verify_policy({**env, **values}, "1")
        with patch.dict(os.environ, env, clear=True), patch.object(check_task_writer, "HTTPConnection") as connect:
            conn = connect.return_value
            for bad in (0, 1, 2, 3, None):
                conn.reset_mock()
                responses = [MagicMock(status=200 if i == bad else code)
                             for i, code in enumerate((404, 403, 403, 403))]
                responses[0].read.return_value = b'{"status":"missing"}'
                conn.getresponse.side_effect = responses
                if bad is None:
                    check_task_writer.live("1")
                else:
                    with self.assertRaises(ValueError):
                        check_task_writer.live("1")
                self.assertEqual(conn.close.call_count, conn.request.call_count)
                for request in conn.request.call_args_list:
                    self.assertIn(request.args[1], ("/api/raw/task/status", "/api/raw/search"))
            connect.assert_called_with("127.0.0.1", 8080, timeout=10)

    def test_task_image_probe_runs_without_live_secrets_or_network(self):
        source = (ROOT / "deploy/nas/check_task_writer.py").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "kg_hub_server.py").symlink_to(ROOT / "kg_hub_server.py")
            for mode in ("shadow", "active"):
                proc = subprocess.run([sys.executable, "-IB", "-c", source, "--image", mode],
                                      cwd=tmp, env={"PATH": os.environ["PATH"]},
                                      capture_output=True, text=True, timeout=45)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("fake-task", proc.stdout + proc.stderr)

    def test_guard_protects_unqualified_base_and_retired_services(self):
        for name in ("ingester", "weekly_report", "refinery"):
            guard = self.base[name]["entrypoint"]
            for mode in ("off", "shadow", "active", "invalid"):
                result = subprocess.run([arg.replace("$$", "$") for arg in guard] + ["echo", "ran"],
                                        env={"KG_HUB_PLAN_B": mode}, capture_output=True, text=True)
                self.assertEqual(result.stdout == "ran\n", mode in ("off", "shadow"))
        for name in ("ingester", "weekly_report"):
            self.assertEqual(self.active[name]["restart"], "no")
            self.assertEqual(self.active[name]["entrypoint"], ["/bin/false"])

    def test_worker_credentials_and_volume_are_isolated(self):
        raw = self.active["refinery"]
        self.assertEqual(json.dumps(raw["command"], separators=(",", ":")), RAW)
        self.assertEqual(raw["environment"]["KG_HUB_API_TOKEN"], "")
        self.assertEqual(raw["environment"]["KG_HUB_RAW_STATE"], "/state")
        self.assertIn("/raw-sync-state:/state", raw["volumes"][0])
        self.assertIn("/raw-sync-state:/raw-sync-state:ro", self.active["watchdog"]["volumes"][0])
        self.assertIn("/claude-mem:/data/claude-mem:ro", " ".join(self.base["refinery"]["volumes"]))
        self.assertNotIn("refinery", yaml.safe_load(
            (ROOT / "deploy/model-gateway-network.override.yml").read_text())["services"])

    def test_optional_credentials_are_not_read_or_required_by_drift_check(self):
        sys.path.insert(0, str(ROOT / "deploy/nas"))
        import check_env_drift as drift
        secrets = {v.partition("=")[0] for v in self.base["kg_hub_server"]["environment"]
                   if v.startswith("KG_HUB_RAW_") and "_TOKEN=" in v}
        self.assertEqual(len(secrets), 5)
        self.assertEqual(drift.readable_keys(list(secrets)), [])
        self.assertFalse(drift.REQUIRED_SECRET_KEYS & secrets)

    def test_canary_checks_only_the_local_server_and_never_follows_redirects(self):
        from unittest.mock import patch
        for mode, before, code, body, ok in (
            ("off", True, 200, b'{"status":"ok"}', False),
            ("shadow", True, 200, b'{"status":"ok"}', True),
            ("shadow", True, 302, b'{"status":"ok"}', False),
            ("shadow", True, 503, b'{"status":"error"}', False),
            ("shadow", False, 200, b'{"status":"ok"}', False),
            ("active", True, 503, b'{}', True),
            ("active", False, 200, b'{"status":"ok"}', True),
            ("active", False, 200, b'{"status":"missing"}', False),
        ):
            with self.subTest(mode=mode, before=before, code=code), patch.dict(
                os.environ, KG_HUB_PLAN_B=mode, KG_HUB_API_TOKEN="fixture"
            ), patch("deploy.nas.plan_b.HTTPConnection") as connect:
                conn = connect.return_value
                response = conn.getresponse.return_value
                response.status, response.read.return_value = code, body
                if ok:
                    check_archive(before)
                else:
                    with self.assertRaises(ValueError):
                        check_archive(before)
                if mode == "active" and before:
                    connect.assert_not_called()
                elif connect.called:
                    connect.assert_called_once_with("127.0.0.1", 8080, timeout=6)
                    conn.request.assert_called_once_with("GET", "/api/archive-probe",
                                                         headers={"Authorization": "Bearer fixture"})
                    conn.close.assert_called_once()
        for service in ("watchdog", "kg_hub_server"):
            self.assertEqual(self.active[service]["environment"]["KG_HUB_BACKGROUND_FROZEN"], "1")

    def test_worker_acceptance_requires_a_new_successful_pass(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.json"
            good = dict(component="raw_sync", status="ok", pending_id=None, updated_at_epoch=110)
            path.write_text(json.dumps(good))
            wait_for_sync(110, path)
            for change in ({"status": "error"}, {"pending_id": 10}, {"updated_at_epoch": 109},
                           {"status": "running"}, {"component": "other"}):
                with self.subTest(change=change), patch("time.sleep"), patch(
                        "time.monotonic", side_effect=[0, 1, 200]), self.assertRaises((ValueError, TimeoutError)):
                    path.write_text(json.dumps({**good, **change}))
                    wait_for_sync(110, path)

    def test_release_secrets_are_outside_the_docker_build_context(self):
        ignored = set((ROOT / ".dockerignore").read_text().splitlines())
        self.assertTrue({".env", "**/.env.*", ".release-*", ".release.*", ".rel-stage.*"} <= ignored)

    def test_resolved_config_rejects_shared_credentials(self):
        server = {"KG_HUB_PLAN_B": "shadow", "KG_HUB_RAW_SYNC": "0", "KG_HUB_RAW_PROJECTS": "kg-hub",
                  "KG_HUB_RAW_TOKEN": "write", "KG_HUB_RAW_READ_TOKEN": "read"}
        server["KG_HUB_INGEST_BACKUP_PATH"] = "/backup/ingest-backup.jsonl"
        mount = {"type": "bind", "source": "/data/ingest-backup", "target": "/backup"}
        storage = yaml.safe_load((ROOT / "deploy/raw-storage.override.yml").read_text())
        raw, = storage["services"]["kg_hub_server"]["volumes"]
        config = {"volumes": storage["volumes"], "services": {
            "kg_hub_server": {"environment": server, "volumes": [mount, raw]},
            "watchdog": {"environment": server}, "refinery": {}}}
        validate(config, "shadow", "0", "preserve", "/data")
        server["KG_HUB_RAW_TASK_WRITE_ONLY"] = "1"
        with self.assertRaises(ValueError):
            validate(config, "shadow", "0", "preserve", "/data")
        server["KG_HUB_RAW_TASK_TOKEN"] = "task"
        validate(config, "shadow", "0", "preserve", "/data")
        for key, val in (("KG_HUB_RAW_PROJECTS", "kg-hub, task-hub"),
                         ("KG_HUB_RAW_TASK_TOKEN", "read"),
                         ("KG_HUB_RAW_TASK_WRITE_ONLY", "yes")):
            saved = server[key]
            server[key] = val
            with self.assertRaises(ValueError):
                validate(config, "shadow", "0", "preserve", "/data")
            server[key] = saved
        del server["KG_HUB_RAW_TASK_WRITE_ONLY"], server["KG_HUB_RAW_TASK_TOKEN"]
        for field, val in (("read_only", True), ("target", "/backup/raw"),
                           ("type", "bind"), ("volume", {}), ("source", "other")):
            config["services"]["kg_hub_server"]["volumes"] = [mount, dict(raw, **{field: val})]
            with self.assertRaises(ValueError):
                validate(config, "shadow", "0", "preserve", "/data")
        config["services"]["kg_hub_server"]["volumes"] = [mount, raw]
        config["services"]["refinery"]["volumes"] = [raw]
        with self.assertRaises(ValueError):
            validate(config, "shadow", "0", "preserve", "/data")
        config["services"]["refinery"].clear()
        for key in ("KG_HUB_API_TOKEN", "KG_HUB_MODEL_GATEWAY_TOKEN", "KG_HUB_RAW_VPS_TOKEN"):
            server[key] = "write"
            with self.assertRaises(ValueError):
                validate(config, "shadow", "0", "preserve", "/data")
            del server[key]

    def test_private_storage_never_adopts_legacy_or_recreates_lost_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, legacy = Path(tmp) / "volume", Path(tmp) / "old"
            root.mkdir()
            with self.assertRaises(FileNotFoundError):
                check_storage(False, root, legacy)
            legacy.symlink_to("broken")
            with self.assertRaises(ValueError):
                check_storage(True, root, legacy)
            legacy.unlink()
            check_storage(True, root, legacy)
            check_storage(False, root, legacy)
            with self.assertRaises(ValueError):
                check_denied(root)
            with self.assertRaises(ValueError):
                check_storage(True, root, legacy)
            db = root / "raw" / "raw-archive.sqlite3"
            db.touch(mode=0o600)
            check_storage(False, root, legacy)
            db.chmod(0o644)
            with self.assertRaises(ValueError):
                check_storage(False, root, legacy)
            db.unlink()
            db.symlink_to("broken")
            with self.assertRaises(ValueError):
                check_storage(False, root, legacy)
            (root / "raw").chmod(0o755)
            with self.assertRaises(ValueError):
                check_storage(False, root, legacy)


if __name__ == "__main__":
    unittest.main()
