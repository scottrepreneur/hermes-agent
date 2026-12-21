# Phase 3 handoff — delivery policy extraction

> Continues the delivery-policy-extraction ADR (`2026-12-20_164148-delivery-policy-extraction.md`,
> kept on scoot.claw at `~/.hermes/plans/`; not vendored into this repo).
> Phase 0–2 are complete and recorded there; the Phase 1 hunk inventory is vendored here as
> [step3-inventory.md](step3-inventory.md).
>
> **Revised 2026-12-21** after D5.1, D5.3 and the D5.5 glue reduction landed. This brief now
> records completed work and the owner-gated D5.2 cutover, Phase 4 and Phase 5.

## Where the work is

Three checkouts, and it matters which is which:

| what | where | branch | role |
| --- | --- | --- | --- |
| Working clone | `~/Repos/hermes-agent` (scoot.claw **and** the Mac) | `refactor/delivery-policy-out` | do your work here |
| Upstream fork | `github.com/scottrepreneur/hermes-agent` | `main`, `patched`, `refactor/delivery-policy-out` | sync/push target |
| Live checkout | `~/.hermes/hermes-agent` (scoot.claw) | `patched` | **never touch until Phase 5** |

- The old scratch clone `~/Repos/hermes-step3-scratch` is **stale** (last commit
  `a1c0a7b2c4e`, 2026-12-20). Use `~/Repos/hermes-agent` instead; it has the current tip.
- On scoot.claw the fork's `main` is synced to upstream (`5070b56ea9`) and `patched` is pushed
  (`c3a1272228f`). The fork was pruned to 4 branches on 2026-12-20; the deleted-branch manifest
  is at `~/Repos/hermes-agent-fork-branches-20261220.tsv` if anything needs restoring.
- Recovery refs still pinned: `patched-pre-step3-20261220_164459`, `pre-manual-cutover`,
  `pre-rebase-apply-20261220_162725`, `pre-exclusive-cutover-operator-6vPt0ZZ6`.

## The plugin now has its own repo

`~/.hermes/plugins/wallabag-delivery` is **now a git working copy** tracking
`github.com/scottrepreneur/hermes-wallabag-delivery` (public, `main` @ `e21cd5d`, 39 files),
and `git status` there is clean — the live directory matches the repo exactly.

**Do not "fix" or re-init the plugin's git state.** It was previously unversioned (the old note
here said to back it up by copying); that is no longer true. Commit plugin changes in the repo
and let the live directory be the checkout.

Plugin test harness gotcha: the plugin dir is hyphenated, so pytest tries to collect its
`__init__.py` as a package and every test errors with *"attempted relative import with no known
parent package"*. Run from a copy with `__init__.py` removed and `PYTHONPATH` set to that copy:

```bash
rm -rf /tmp/pluginchk && cp -r ~/.hermes/plugins/wallabag-delivery /tmp/pluginchk
rm -rf /tmp/pluginchk/.git /tmp/pluginchk/__init__.py /tmp/pluginchk/.pytest_cache
cd /tmp/pluginchk && PYTHONPATH=$PWD python3 -m pytest tests/ -q   # 27 passed, 18 subtests
```

Bare `pytest` in the plugin dir fails identically before and after any change — it is a harness
artifact, not a regression.

## Baseline

`scripts/run_tests.sh` on the 11 delivery suites (never bare `pytest` — the runner enforces
per-file subprocess isolation and a hermetic env):

- **Linux (scoot.claw): 300 passed / 0 failed.**
- **macOS: 298 passed + 2 skipped** — the 2 are platform skips, not failures.

The 11 files:
```
tests/cron/test_report_delivery_integration.py
tests/cron/test_report_delivery_no_execution.py
tests/cron/test_local_exclusive.py
tests/gateway/test_report_delivery_integration.py
tests/gateway/test_report_handoff.py
tests/hermes_cli/test_report_delivery_settings_surfaces.py
tests/agent/test_report_delivery_boundary.py
tests/agent/test_message_sequence_repair.py
tests/agent/test_context_breakdown.py
tests/hermes_cli/test_writer_quiesce_barrier.py
tests/hermes_cli/test_update_writer_custody.py
```

## Done — do not redo

1. `a5c5b03952a` — **D5.1** notifier hard import removed; admission is provider-only.
2. `a1c0a7b2c4e` — **D4** helper move-back; `cron/report_delivery.py` is now 202 lines of glue.
3. `e46dddeb1f` — **D5.3** Kanban handoff summarization moved into the plugin. Core journals only
   recipient-authorized redacted excerpts, with a shared 200,000-byte read budget per handoff.
4. `593495ae51` — **D5.5 (partial)** `build_wallabag_ingress.py` (198 lines) deleted from core and
   the scheduler's direct *nonexclusive* ingress removed. Nonexclusive jobs now need matching
   provider settings before cutover. **The exclusive path is deliberately retained.**

Diff vs the plan base `02b8f335346`: **6,737 insertions / 206 deletions** (was 7,002 at Phase 3
start). Note ~76% of that is Category D (unrelated local fixes; `hermes_cli/writer_quiesce.py`
alone is 599 lines). Judge progress on the cron/gateway/agent slice, not the headline number.

## What remains: D5.2 — the exclusive-custody generalization

The four ops jobs lack `report_delivery` settings: `8b552c559662` (Paperless, topic 3),
`a94c7cf8cbf7` (pi.hole, topic 107), `c88172d74b6b` (session sweep, topic 1) and
`42c2c7f799f0` (Docker hygiene, topic 107), all under `telegram:-1003777905790`.
The profile-bound `local_build_owners.lookup()` gate still assigns their custody through
`_exclusive_build_result()`. All four provider rules and four legacy bindings match this tuple:
`{"platform":"report-provider","chat_id":"wallabag","thread_id":"","scope_id":"","user_id":"","user_id_alt":"","transport":"exclusive"}`.
Keep the owner gate and tuple until the owner migrates both data files together. Without the
coordinated migration the jobs can resume native Telegram delivery.

The plugin already reads the `exclusive_control` marker directory. The production
`report_delivery/lanes.db` did not exist when checked on 2026-12-21. The historical
synthetic-target rows are fixtures, including eight accepted rows in
`~/.hermes/cache/scratch/tmpmvac6l7g/report_delivery/lanes.db`. Keep F7 as a format guarantee.

### D5.2 steps 1–3 complete

Hermes validates `options.exclusive: true` for replace delivery, skips native resolution,
and claims custody per profile, producer and event. The existing owner lookup still uses
the legacy tuple. An explicitly configured exclusive cron job uses `platform: report-provider`,
`chat_id: <job_id>`, and empty remaining target fields. Lane keys and payload serialization
are unchanged. Plugin commit `f6fff3b` enforces exclusive rules, control markers, legacy
bindings and attachment refusal while preserving the historical outbox owner record.
Use that plugin revision with the new Hermes code. Linux verification passed 308 Hermes
tests and 28 plugin tests via `scripts/run_tests.sh`.

### Owner gate and remaining sequence

4. With explicit owner sign-off, migrate the eight plugin entries in `~/.hermes/config.yaml`
   and four jobs in `~/.hermes/cron/jobs.json` together.
5. Then delete `_exclusive_build_result()`, `cron/local_build_owners.py`, and the scheduler
   import. Steps 4 and 5 must not be separated by a deploy.
6. Write fixtures F7/F8/F9 (D6) and clean up the vestigial monkeypatch.

## Then Phase 4 (nothing written yet)

Fixtures 1–6 from the ADR, plus F7/F8/F9 from D6:

1. Build completion + review with attachments → one Wallabag entry, correct redaction.
2. Disabled/unmatched route → native send only, byte-identical to upstream.
3. Duplicate events → exactly one report.
4. Unavailable outbox → retry without loss or double-send (rewind, no drop counter).
5. Crash between native send and ACK → honest ambiguity, no exactly-once promise.
6. Selected cron routes + direct sweep/Hopper callers.

Fixture 6 matters because two installed scripts subprocess the *installed* copy at
`~/.local/lib/build-wallabag/build_wallabag_ingress.py` (`~/.hermes/scripts/kanban-sweep-close.py:302`
and `~/.hermes/profiles/coder/scripts/tamabot3000_pr_review.py:86`). Deleting the **repo** module
in `593495ae51` did **not** break them — the installed copy is separate deployment state.
Repointing them to the plugin's `scripts/legacy_ingress.py` is an operator step gated by this fixture.

## Then Phase 5

Owner diff review → cutover (fast-forward `patched`, restart gateway, watch one real cron route)
→ patch-registry update → rehearse the next rebase and record the measured delta.

## Standing rules

- **Invariant:** `git diff --stat 02b8f335346..HEAD` shrinks monotonically. No commit may add
  delivery policy to an upstream-owned file beyond glue.
- Never touch `~/.hermes/hermes-agent` (live, on `patched`) until Phase 5.
- No upstream PRs this session; issues-with-patches is the plan once the delta is clean (D2/U1).
- `build_wallabag_ingress.py` is gone from the repo but the installed copy stays until fixture 6.
- Category D (~76% of the diff) is unrelated local fixes — leave alone.

## Definition of done for Phase 3

- No Wallabag/Build vocabulary or hard import in cron/gateway core files.
- `agent/report_delivery.py:211`'s exclusive special case generalized or removed.
- Diff shrunk monotonically vs `02b8f335346`.
- All 11 baseline suites green on Linux; F7/F8/F9 added and green.
- Phase 3 record appended to the plan. Phase 4 still gates any cutover.