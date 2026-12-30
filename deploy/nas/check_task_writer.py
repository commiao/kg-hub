"""Release-side task isolation probe. Also runs against older rollback images."""

import asyncio
import hashlib
from http.client import HTTPConnection
import json
import logging
import os
from pathlib import Path
import sys
import uuid


def require(ok):
    if not ok:
        raise ValueError("task writer verification failed")


def task():
    key = "T-" + str(uuid.uuid4().int)
    return dict(name="task-hub-" + key, source_obs_id=key + "@release-probe",
                source_description="task-hub", origin_tool="task-hub",
                episode_body="release-probe", reference_time="2026-01-01T00:00:00Z")


def verify_policy(env, expected):
    require(expected in ("0", "1") and env.get("KG_HUB_RAW_TASK_WRITE_ONLY", "0") == expected)
    if expected == "1":
        require("task-hub" not in {p.strip() for p in env["KG_HUB_RAW_PROJECTS"].split(",")})
        require(env["KG_HUB_RAW_TASK_TOKEN"].strip() and env["KG_HUB_RAW_READ_TOKEN"].strip()
                and env["KG_HUB_RAW_TASK_TOKEN"] != env["KG_HUB_RAW_READ_TOKEN"])


def live(expected):
    """Use the loopback API for status and denial only. Never send a task submission."""
    verify_policy(os.environ, expected)
    if expected == "0":
        return

    def post(path, role, body, code):
        conn = HTTPConnection("127.0.0.1", 8080, timeout=10)
        try:
            token = os.environ["KG_HUB_RAW_" + role]
            conn.request("POST", "/api/raw/" + path, json.dumps(body),
                         {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            response = conn.getresponse()
            require(response.status == code)
            if code == 404:
                require(json.loads(response.read(1024)) == {"status": "missing"})
        finally:
            conn.close()

    item = task()
    post("task/status", "TASK_TOKEN", item, 404)
    post("task/status", "READ_TOKEN", item, 403)
    for role in ("READ_TOKEN", "TASK_TOKEN"):
        post("search", role, dict(project="task-hub", q="release-probe"), 403)


async def image(mode):
    """The isolated image has no mounts, real environment, network or persistence."""
    from unittest.mock import AsyncMock, patch
    import httpx

    require(mode in ("active", "shadow"))
    require(not os.path.lexists(".env"))
    os.environ.clear()
    os.environ.update(KG_HUB_ENV_FILE="/dev/null", KG_HUB_PLAN_B=mode, KG_HUB_BACKGROUND_FROZEN="1",
                      KG_HUB_RAW_SYNC="0", KG_HUB_RAW_PROJECTS="kg-hub", KG_HUB_RAW_TASK_WRITE_ONLY="1",
                      KG_HUB_API_TOKEN="fake-api", KG_HUB_RAW_TASK_TOKEN="fake-task",
                      KG_HUB_RAW_READ_TOKEN="fake-read", KG_HUB_INGEST_BACKUP_PATH="/fixture/data.jsonl",
                      EMBEDDING_DIM="384", HF_HUB_OFFLINE="1", HOME="/nonexistent", OMP_NUM_THREADS="1")
    logging.disable(logging.CRITICAL)
    sys.path.insert(0, str(Path.cwd()))
    import kg_hub_server as server
    from utils import plan_b, raw_archive

    item = task()
    receipt = dict(status="ok", episode_uuid=str(uuid.uuid4()),
                   content_hash=hashlib.sha256(item["episode_body"].encode()).hexdigest())
    with patch.object(server, "get_status_driver", return_value=object()), \
            patch.object(plan_b, "_observe_task_search", AsyncMock(), create=True), \
            patch.object(raw_archive, "archive", AsyncMock(return_value=receipt)) as write, \
            patch.object(raw_archive, "status", AsyncMock(return_value=None)) as status:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url="http://fixture.invalid/api/raw/", trust_env=False) as client:
            async def post(path, role, body, code):
                r = await client.post(path, json=body, headers={"Authorization": "Bearer fake-" + role})
                require(r.status_code == code)
                return r.json()

            for role in ("read", "task"):
                await post("search", role, dict(project="task-hub", q="release-probe"), 403)
            await post("task", "read", item, 403)
            await post("task", "task", dict(item, origin_project="kg-hub"), 403)
            require(await post("task/status", "task", item, 404) == {"status": "missing"})
            require(await post("task", "task", item, 200) == receipt)
            for fn in (status, write):
                require(fn.await_count == 1 and fn.await_args.args[1].origin_project == "task-hub")


if __name__ == "__main__":
    try:
        op, expected = sys.argv[1:]
        if op == "--live":
            live(expected)
        elif op == "--policy":
            verify_policy(json.load(sys.stdin)["services"]["kg_hub_server"]["environment"], expected)
        else:
            require(op == "--image")
            asyncio.run(image(expected))
    except Exception:
        # Exceptions, interpolated Compose, response bodies and tokens stay private.
        sys.exit("Task writer policy or isolation check failed")
