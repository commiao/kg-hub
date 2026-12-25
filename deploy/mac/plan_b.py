"""Mac scheduling policy and an offline comparison with a supplied job list.

No launchd commands, config changes, or service actions. Only the installer
asks for the effective policy. An audit always previews the active target.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import re
import sys

ROOT = Path(__file__).resolve().parent
RETIRED = {"com.kg-hub.capsule-watch", "com.kg-hub.triage-digest"}
CAMPAIGN = "com.kg-hub.campaign-recovery."
KEPT = {"com.claude-mem.worker", "com.kg-hub.feedback-digest", "com.kg-hub.capture-probe",
        "com.kg-hub.claude-mem-guard", "com.kg-hub.claude-mem-upgrade-acceptance",
        "com.kg-hub.source-drift"}
OPTIONAL = {"com.claude-mem.capture-next", "com.kg-hub.claude-mem-dual-ingest"}


def install_policy(path):
    """An old Mac without a mode keeps the original installation plan."""
    entries = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if path.is_symlink() or os.getenv("KG_HUB_ENV_FILE"):
            raise
        text = ""
    for line in text.splitlines():
        if re.match(r"^\s*(?:export\s+)?KG_HUB_PLAN_B\b", line):
            setting = re.fullmatch(r"KG_HUB_PLAN_B=(off|shadow|active)", line)
            if not setting or entries:
                raise ValueError
            entries.append(setting[1])
    if "KG_HUB_PLAN_B" in os.environ:
        entries.append(os.environ["KG_HUB_PLAN_B"])
    if len(set(entries)) > 1 or set(entries) - {"off", "shadow", "active"}:
        raise ValueError
    return sorted(RETIRED) if "active" in entries else []


def labels(directory, *, templates=False):
    result = set()
    for path in directory.iterdir():
        if path.suffix != ".plist" or not path.stem.startswith(("com.kg-hub.", "com.claude-mem.")):
            continue
        doc = plistlib.loads(path.read_bytes())
        label = doc["Label"]
        if label != path.stem or label in result or not doc.get("ProgramArguments"):
            raise ValueError
        if templates and label.startswith(CAMPAIGN):
            raise ValueError
        result.add(label)
    return result


def loaded_snapshot(path):
    if not path:
        return None
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].split() != ["PID", "Status", "Label"]:
        raise ValueError
    jobs = set()
    for line in lines[1:]:
        if not line.strip():
            continue
        pid, status, label = line.split(maxsplit=2)
        if (not re.fullmatch(r"-|[0-9]+", pid) or not re.fullmatch(r"-|-?[0-9]+", status)
                or label in jobs):
            raise ValueError
        jobs.add(label)
    return jobs


def audit(directory, snapshot):
    default = labels(ROOT / "agents", templates=True)
    optional = labels(ROOT / "optional", templates=True)
    if default != RETIRED | KEPT or optional != OPTIONAL:
        raise ValueError
    installed = labels(directory)
    loaded = loaded_snapshot(snapshot)
    rows = []
    for name in sorted(default | optional):
        present = name in installed
        live = None if loaded is None else name in loaded
        if name in RETIRED:
            action, ready = "retire", not present and live is False
        elif name in optional:
            action, ready = "preserve_optional", present == live
        else:
            action, ready = "keep", present and live is True
        rows.append(dict(label=name, policy=action, installed=present, loaded=live, matches=ready))
    campaigns = dict(installed=sum(label.startswith(CAMPAIGN) for label in installed),
                     loaded=None if loaded is None else sum(label.startswith(CAMPAIGN) for label in loaded))
    return dict(target="active", loaded_snapshot=snapshot is not None, jobs=rows,
                campaign_recovery=campaigns,
                matches=all(r["matches"] for r in rows) and not any(campaigns.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install-policy").add_argument("env_file", type=Path)
    check = commands.add_parser("audit")
    check.add_argument("--installed-dir", type=Path, default=Path.home() / "Library/LaunchAgents")
    check.add_argument("--loaded-list", type=Path, help="existing PID / Status / Label snapshot")
    args = parser.parse_args()
    try:
        if args.command == "install-policy":
            print(" ".join(install_policy(args.env_file)))
            return 0
        report = audit(args.installed_dir, args.loaded_list)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["matches"] else 1
    except Exception:
        # A parser exception can contain private plist, .env or command output.
        print("Mac 方案 B 核对失败，请检查模式、服务定义和加载清单。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
