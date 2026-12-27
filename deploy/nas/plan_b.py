"""Validate resolved Compose on the NAS. Never print interpolated credentials."""

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import stat
import sys
import time


def validate(config, mode, sync, prune, data_root):
    services = config["services"]
    server = services["kg_hub_server"]["environment"]
    watcher = services["watchdog"]["environment"]
    for env in (server, watcher):
        if env["KG_HUB_PLAN_B"] != mode or env["KG_HUB_RAW_SYNC"] != sync:
            raise ValueError("mode mismatch")
    tokens = [value for key, value in server.items() if key.endswith("_TOKEN") and value]
    if (not all(server[k].strip() for k in ("KG_HUB_RAW_PROJECTS", "KG_HUB_RAW_TOKEN",
                                            "KG_HUB_RAW_READ_TOKEN"))
            or len(set(tokens)) != len(tokens)
            or any(not re.fullmatch(r"[!-~]+", token) for token in tokens)):
        raise ValueError("missing or overlapping credentials")
    task_only = server.get("KG_HUB_RAW_TASK_WRITE_ONLY", "0")
    if task_only not in ("0", "1"):
        raise ValueError("invalid task writer policy")
    if task_only == "1" and (
            not server.get("KG_HUB_RAW_TASK_TOKEN", "").strip()
            or "task-hub" in {v.strip() for v in server["KG_HUB_RAW_PROJECTS"].split(",")}):
        raise ValueError("isolated task writer needs a dedicated token and no shared read grant")

    def bind(service, target, source, read_only):
        mounts = [v for v in services[service]["volumes"] if v["target"] == target]
        if (len(mounts) != 1 or mounts[0]["type"] != "bind"
                or mounts[0]["source"] != f"{data_root}/{source}"
                or mounts[0].get("read_only", False) != read_only):
            raise ValueError("wrong state mount")

    bind("kg_hub_server", "/backup", "ingest-backup", False)
    if server["KG_HUB_INGEST_BACKUP_PATH"] != "/backup/ingest-backup.jsonl":
        raise ValueError("unmounted archive")
    volumes = config.get("volumes", {})
    raw = volumes.get("raw_store", {})
    if (raw.get("external") is not True or raw.get("name") != "kg-hub-raw-v1"
            or raw.get("driver_opts") or raw.get("driver")):
        raise ValueError("missing dedicated archive volume")
    users = []
    for name, service in services.items():
        for mount in service.get("volumes", []):
            target = mount["target"]
            if (mount.get("source") == "raw_store"
                    or volumes.get(mount.get("source"), {}).get("name") == raw["name"]
                    or target == "/raw-store" or target.startswith("/raw-store/")):
                if (mount["type"] != "volume" or mount.get("source") != "raw_store"
                        or target != "/raw-store" or mount.get("read_only")
                        or mount.get("volume") != {"nocopy": True}):
                    raise ValueError("unsafe archive mount")
                users.append(name)
    if users != ["kg_hub_server"]:
        raise ValueError("archive must be exclusive to the server")
    if mode == "shadow" and not services["refinery"].get("profiles"):
        return
    if any(env["KG_HUB_BACKGROUND_FROZEN"] != "1" for env in (server, watcher)):
        raise ValueError("missing freeze policy")
    for name in ("ingester", "weekly_report"):
        retired = services[name]
        if (retired["entrypoint"] != ["/bin/false"] or retired["restart"] != "no"
                or retired["profiles"] != ["retired"]):
            raise ValueError("legacy job can start")
    if services["journal_prune"]["environment"]["KG_HUB_PLAN_B_PRUNE"] != prune:
        raise ValueError("maintenance policy mismatch")
    bind("watchdog", "/raw-sync-state", "raw-sync-state", True)
    bind("refinery", "/state", "raw-sync-state", False)
    bind("refinery", "/data/claude-mem", "claude-mem", True)
    raw = services["refinery"]
    worker = raw["environment"]
    if (raw["command"] != ["python", "-m", "tools.raw_sync"]
            or raw["read_only"] is not True or raw["entrypoint"][:2] != ["sh", "-ec"]
            or raw["entrypoint"][-1] != "raw-sync"
            or any(v["target"] != "/state" and not v.get("read_only") for v in raw["volumes"])
            or worker["KG_HUB_URL"] != "http://kg_hub_server:8080"
            or worker["KG_HUB_REFINERY_DB"] != "/data/claude-mem/claude-mem.db"
            or raw["profiles"] != ["raw-sync"] or set(raw["networks"]) != {"default"}
            or worker["KG_HUB_RAW_STATE"] != "/state"
            or any(v and k.endswith(("_TOKEN", "_PASSWORD", "_KEY")) and k != "KG_HUB_RAW_TOKEN"
                   for k, v in worker.items())
            or any(worker[k] != server[k] for k in ("KG_HUB_PLAN_B", "KG_HUB_RAW_SYNC",
                                                  "KG_HUB_RAW_TOKEN", "KG_HUB_RAW_PROJECTS"))):
        raise ValueError("unsafe worker")
    if sync == "1":
        start = worker["KG_HUB_RAW_START_ID"]
        if (not re.fullmatch(r"[0-9]{1,19}", start) or int(start) >= 2**63
                or any(not re.fullmatch(r"[\w.-]+", p.strip()) or p.strip().lower() == "unknown"
                       for p in server["KG_HUB_RAW_PROJECTS"].split(","))):
            raise ValueError("invalid lower bound or projects")


def check_storage(initialize=False, root=Path("/raw-store"), legacy=Path("/backup/raw")):
    if os.path.lexists(legacy):
        raise ValueError("review existing archive before migration")
    directory = root / "raw"
    if initialize:
        if any(root.iterdir()):
            raise ValueError("expected empty volume")
        directory.mkdir(mode=0o700)
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != os.geteuid()):
        raise ValueError("unsafe receipt directory")
    for entry in directory.iterdir():
        info = entry.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError("unsafe receipt file")


def check_denied(root=Path("/raw-store")):
    # The unprivileged process must not be able to replace the directory
    # or list/access receipts. A missing directory is not a passing test.
    directory = root / "raw"
    if (os.geteuid() == 0 or not root.is_dir() or os.access(root, os.W_OK)
            or any(os.access(directory, flag) for flag in (os.R_OK, os.W_OK, os.X_OK))):
        raise ValueError("unprivileged access to archive")
    try:
        os.listdir(directory)
    except PermissionError:
        return
    raise ValueError("unprivileged listing of archive")


def check_archive(before_activation):
    """Run inside the current server. No proxy, redirects, token argv or body output."""
    mode = os.environ["KG_HUB_PLAN_B"]
    if before_activation and mode == "active":
        return
    expected = "shadow" if before_activation else "active"
    token = os.environ["KG_HUB_API_TOKEN"]
    if mode != expected or not token:
        raise ValueError("incompatible archive mode")
    conn = HTTPConnection("127.0.0.1", 8080, timeout=6)
    try:
        conn.request("GET", "/api/archive-probe", headers={"Authorization": f"Bearer {token}"})
        response = conn.getresponse()
        if response.status != 200 or json.loads(response.read(1024)).get("status") != "ok":
            raise ValueError("missing verified canonical canary")
    finally:
        conn.close()


def wait_for_sync(started, path=Path("/state/status.json"), timeout=120):
    """Run inside the worker. Neither a stale OK nor a sleeping error is ready."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            status = json.loads(path.read_text())
            if status["component"] == "raw_sync" and status["updated_at_epoch"] >= started:
                if status["status"] == "ok" and status["pending_id"] is None:
                    return
                if status["status"] != "running":
                    raise ValueError("sync failed")
        time.sleep(1)
    raise TimeoutError("sync not confirmed")


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--storage-deny":
            check_denied()
        elif sys.argv[1] in ("--storage-init", "--storage-check"):
            check_storage(sys.argv[1] == "--storage-init")
        elif sys.argv[1] in ("--before-active", "--archive-ready"):
            check_archive(sys.argv[1] == "--before-active")
        elif sys.argv[1] == "--sync-ready":
            wait_for_sync(int(sys.argv[2]))
        else:
            validate(json.load(sys.stdin), *sys.argv[1:])
    except Exception:
        # No traceback. Errors like JSONDecodeError can include the input.
        sys.exit("Plan B verification failed, check mode, canary, credentials, mounts and sync boundary")
