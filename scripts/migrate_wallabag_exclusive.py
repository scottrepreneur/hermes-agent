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
    import yaml

    raw = path.read_text()
    data = yaml.safe_load(raw)
    entry = data["plugins"]["entries"]["wallabag-delivery"]
    settings = entry["settings"]
    changed = []
    for section in ("provider_rules", "legacy_bindings"):
        rows = settings.get(section, [])
        for row in rows:
            if not is_legacy(row):
                changed.append(f"SKIP {section}: unexpected target {row.get('target')!r}")
                continue
            # legacy_bindings carry a job_id; provider_rules carry a job_id too.
            jid = row.get("job_id")
            if not jid:
                changed.append(f"SKIP {section}: no job_id to derive a target from")
                continue
            row["target"] = new_target(jid)
            changed.append(f"RETARGET {section}: job {jid} -> chat_id={jid}")
    if apply:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(path, path.with_suffix(f".yaml.pre-moveb-{stamp}"))
        path.write_text(yaml.safe_dump(data, sort_keys=False))
    return changed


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