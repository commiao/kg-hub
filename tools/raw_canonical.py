"""One-shot publication of explicitly selected, committed canonical documents."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
from datetime import datetime
from urllib.parse import urlsplit

import httpx

from utils.plan_b import ROOT, DOCS, canonical_body


def prepare(revision, paths):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args])

    if not re.fullmatch(r"[0-9a-f]{40}", revision) or git("rev-parse", "HEAD").decode().strip() != revision:
        raise ValueError("a full frozen HEAD revision is required")
    stamp = git("show", "-s", "--format=%cI", revision).decode().strip()
    datetime.fromisoformat(stamp)
    for path in paths:
        if path not in DOCS:
            raise ValueError("unregistered document")
        body = canonical_body(path, stamp)
        data = body["episode_body"].encode()
        if git("show", revision + ":" + path) != data:
            raise ValueError("document changed after commit")
        yield path, body, hashlib.sha256(data).hexdigest()


def publish(client, row):
    path, body, digest = row
    response = client.post("/api/raw/canonical/status", json=body)
    if response.status_code == 404 and response.json().get("status") == "missing":
        response = client.post("/api/raw/canonical", json=body)
    if response.status_code != 200:
        raise RuntimeError("unconfirmed document, HTTP " + str(response.status_code))
    receipt = response.json()
    if (receipt.get("status") not in ("ok", "skipped") or not receipt.get("episode_uuid")
            or receipt.get("content_hash") != digest):
        raise RuntimeError("mismatched document receipt")
    print(path, digest, receipt["episode_uuid"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("paths", nargs="+", choices=list(DOCS))
    args = parser.parse_args()
    rows = list(prepare(args.revision, args.paths))
    if not args.apply:
        for path, _, digest in rows:
            print(path, digest)
        return
    root = os.environ["KG_HUB_URL"].rstrip("/")
    token = os.environ["KG_HUB_RAW_CANONICAL_TOKEN"].strip()
    url = urlsplit(root)
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.path or url.query or url.fragment or not token or token == os.getenv("KG_HUB_API_TOKEN")):
        raise ValueError("dedicated raw publication settings required")
    with httpx.Client(base_url=root, headers={"Authorization": "Bearer " + token},
                      follow_redirects=False, trust_env=False, timeout=30) as client:
        for row in rows:
            publish(client, row)


if __name__ == "__main__":
    main()
