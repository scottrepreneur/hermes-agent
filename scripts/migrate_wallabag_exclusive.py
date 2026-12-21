#!/usr/bin/env python3
"""Move B: migrate Wallabag exclusive custody from the owner gate to settings.

Run this in the SAME window as deploying the gate-deletion commit
(`f607b689c0` or later). Neither half is safe alone:

  * migrate the data but keep the gate  -> inert, harmless
  * delete the gate but keep the data  -> the four jobs post to Telegram again

Order inside one window: stop the gateway, migrate, deploy, start.

Targets:
  * ~/.hermes/cron/jobs.json  - add report_delivery to the four ops jobs
  * ~/.hermes/config.yaml     - retarget 4 provider_rules + 4 legacy_bindings

The legacy tuple every existing entry matches:
  {platform: report-provider, chat_id: wallabag, thread_id: "", scope_id: "",
   user_id: "", user_id_alt: "", transport: "exclusive"}
The new shape is per-job: chat_id becomes the job id and transport is empty.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

# (job id, source) pairs, taken from the deleted local_build_owners.OWNERS
# allowlist. The mapping is by job id, so it does not depend on the sha256
# selectors the allowlist used.
JOBS = {
    "8b552c559662": "paperless-inbox",
    "a94c7cf8cbf7": "pihole-update",
    "c88172d74b6b": "session-sweep",
    "42c2c7f799f0": "docker-hygiene",
}

LEGACY_TARGET = {
    "platform": "report-provider",
    "chat_id": "wallabag",
    "thread_id": "",
    "scope_id": "",
    "user_id": "",
    "user_id_alt": "",
    "transport": "exclusive",
}


def new_target(job_id: str) -> dict:
    return {**LEGACY_TARGET, "chat_id": job_id, "transport": ""}


def is_legacy(entry: dict) -> bool:
    return entry.get("target") == LEGACY_TARGET


def migrate_jobs(path: Path, apply: bool) -> list[str]:
    data = json.loads(path.read_text())
    jobs = data.get("jobs", data)
    items = jobs if isinstance(jobs, list) else list(jobs.values())
    changed = []
    for job in items:
        jid = job.get("id")
        if jid not in JOBS:
            continue
        existing = job.get("report_delivery")
        if existing:
            changed.append(f"SKIP {jid}: already has report_delivery {existing!r}")
            continue
        job["report_delivery"] = {
            "mode": "replace",
            "provider": "wallabag",
            "options": {"exclusive": True, "source": JOBS[jid], "job_id": jid},
        }
        changed.append(f"ADD  {jid}: source={JOBS[jid]}")
    if apply:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(path, path.with_suffix(f".json.pre-moveb-{stamp}"))
        path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return changed


def migrate_config(path: Path, apply: bool) -> list[str]:
    """Surgical line edit, not a YAML round-trip.

    Re-dumping a 1400-line config to change eight dicts reflows the whole file
    (quoting, block style, ordering). This edits only the two fields that must
    change and leaves every other byte untouched.
    """
    lines = path.read_text().splitlines(keepends=True)
    changed: list[str] = []
    # Each target block is followed (within a few lines) by its job_id.
    block_start = None
    job_seen: dict[int, str] = {}
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "target:":
            block_start = i
            job_seen = {}
            continue
        if block_start is not None and stripped.startswith("chat_id:"):
            job_seen["chat"] = i
        if block_start is not None and stripped.startswith("transport:"):
            job_seen["transport"] = i
        if block_start is not None and stripped.startswith("job_id:"):
            jid = stripped.split(":", 1)[1].strip().strip("'\"")
            if jid not in JOBS:
                changed.append(f"SKIP target above job {jid}: not one of the four ops jobs")
                block_start = None
                continue
            if "chat" not in job_seen or "transport" not in job_seen:
                changed.append(f"SKIP job {jid}: target block missing chat_id/transport")
                block_start = None
                continue
            lines[job_seen["chat"]] = _set_field(lines[job_seen["chat"]], "chat_id", jid)
            lines[job_seen["transport"]] = _set_field(lines[job_seen["transport"]], "transport", "")
            changed.append(f"RETARGET job {jid}: chat_id={jid}, transport=''" )
            block_start = None
    if apply:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(path, path.with_suffix(f".yaml.pre-moveb-{stamp}"))
        path.write_text("".join(lines))
    return changed


def _set_field(line: str, key: str, value: str) -> str:
    """Rewrite one `key: value` line, preserving its indent and line ending."""
    indent = line[: len(line) - len(line.lstrip())]
    ending = "\n" if line.endswith("\n") else ""
    rendered = "''" if value == "" else value
    return f"{indent}{key}: {rendered}{ending}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default=os.path.expanduser("~/.hermes"))
    ap.add_argument("--apply", action="store_true", help="write; default is dry-run")
    args = ap.parse_args()

    home = Path(args.home)
    jobs_path = home / "cron" / "jobs.json"
    config_path = home / "config.yaml"
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"=== move B {mode}: {home}")

    for label, fn, path in (
        ("jobs.json", migrate_jobs, jobs_path),
        ("config.yaml", migrate_config, config_path),
    ):
        print(f"\n-- {label}")
        if not path.exists():
            print(f"   MISSING {path}")
            return 1
        for line in fn(path, args.apply):
            print("  ", line)
        if not args.apply:
            print("   (not written)")
    print(f"\n=== {mode} complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())