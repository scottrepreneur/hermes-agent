# Phase 3 handoff — delivery policy extraction

> Continues the delivery-policy-extraction ADR (`2026-12-20_164148-delivery-policy-extraction.md`,
> kept on scoot.claw at `~/.hermes/plans/`; not vendored into this repo).
> Phase 0–2 are complete and recorded there; the Phase 1 hunk inventory is vendored here as
> [step3-inventory.md](step3-inventory.md).
>
> **Revised 2026-12-21** after D5.1, D5.3 and the D5.5 glue reduction landed. This brief now
> covers **only what remains**: D5.2, Phase 4, Phase 5. Read "Done" first so you don't redo it.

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

This is the last Phase 3 step and the only thing blocking U1. Current state, verified 2026-12-21:

- `agent/report_delivery.py:211` — `if dict(envelope.target).get('transport') == 'exclusive':`
  is still there. This is the B-in-A branch Phase 1 flagged; U1 is not clean until it goes.
- `cron/scheduler_delivery.py:1861` — `_exclusive_build_result()` still present.
- `cron/scheduler_delivery.py:1896` — `from cron.local_build_owners import lookup` still present.
- `cron/local_build_owners.py` (13 lines) still present: a hard-coded sha256(home+job_id) → owner
  allowlist for 4 jobs.
- `tests/cron/test_report_delivery_integration.py:116` still monkeypatches
  `sys.modules["build_wallabag_ingress"] = None`, vestigial now that the module is deleted.
  Harmless as a "no legacy import" guard, but worth cleaning up.

### Three coordinated migrations, not one code change

The ADR (D3) describes this as a code change plus a byte-compatibility constraint. Executing it
surfaces **two live data migrations the plan does not account for**. Land the code without them
and behavior changes *silently* — no error, just wrong delivery.

#### (a) The 4 ops jobs carry NO `report_delivery` settings today

Verified in `~/.hermes/cron/jobs.json` (re-checked 2026-12-21, still `None`):

| job id | name | deliver | report_delivery |
| --- | --- | --- | --- |
| `8b552c559662` | Paperless Inbox Refinement | `telegram:-1003777905790:3` | **None** |
| `a94c7cf8cbf7` | pi.hole Monthly Safeguarded Update | `telegram:-1003777905790:107` | **None** |
| `c88172d74b6b` | Session artifact sweep (daily) | `telegram:-1003777905790:1` | **None** |
| `42c2c7f799f0` | Docker Image Hygiene (s2h.home) | `telegram:-1003777905790:107` | **None** |

Their exclusivity is **entirely synthesized at runtime** by `_exclusive_build_result()` plus
`local_build_owners.lookup()`. D3's "the 4 ops jobs become pure data" is a **live jobs.json
migration** and a prerequisite, not a cleanup.

**Hazard:** delete the `lookup()` gate before these records carry settings and all four jobs fall
through to plain native Telegram delivery — messaging the chat again instead of taking durable
custody. Silent; visible only as "why is this posting to Telegram again".

#### (b) The plugin's rules and bindings are keyed on the target D3 deletes

`~/.hermes/config.yaml` → `plugins.entries.wallabag-delivery.settings` holds 4 `provider_rules`
and 4 `legacy_bindings`, **every one** keyed on:
```json
{"platform": "report-provider", "chat_id": "wallabag", "thread_id": "",
 "scope_id": "", "user_id": "", "user_id_alt": "", "transport": "exclusive"}
```
`provider.py` matches on **exact** target equality (`rule["target"] == target`; `provider_payload`
requires `matches == [expected]`). D3 kills exactly this tuple and the magic `transport` string.

**Hazard:** once core stops emitting it, all 8 entries stop matching, `admit()` falls through to
`Admission(action="continue")`, and native delivery resumes for every exclusive job — no error
anywhere. Migrate the config in the same cutover as the code.

Also `exclusive_control: /home/scoot/.config/build-wallabag/routes` — the control-marker directory.
`provider.py` already reads `settings['exclusive_control']`, so that half is done.

#### (c) The lanes.db constraint is about fixtures, not live custody

D3 calls lane-key/`_payload()` byte-compatibility **hard** so "existing lanes.db rows remain
replayable". Verified: **there is no production `lanes.db`.** `~/.hermes/report_delivery/` does not
exist. The only ones are `~/.hermes/cache/scratch/tmpmvac6l7g/report_delivery/lanes.db` (8 rows,
`alternate='accepted'`/`native='pending'`, synthetic `*:fixture:*` ids) and three fixture copies
under `~/.hermes/profiles/coder/cache/scratch/diag-sandbox-r3/proof/roots/`.

So there is no live custody to migrate — the risk is lower than the ADR implies. **Write F7 anyway**:
the constraint is still correct as a format guarantee, and those scratch rows are the only concrete
examples of the old shape. "No production data" is not a reason to skip the fixture.

### Sequencing

1. Add the reserved `options.exclusive` setting + validation in `agent/report_delivery.py` (core
   validates the reserved key; plugin validates that only its own rules use it).
2. Generalize `_attempt()` at line 211: replace the `transport == 'exclusive'` special case with
   the settings-driven mechanism — skip resolution, two-phase claim/reconcile keyed on
   `(home, producer, event_id)`, prior-native-lane guard, `accepted`+`external_key` finalizes.
   **Keep lane-key derivation and `_payload()` byte-identical.**
3. Move the attachment refusal plugin-side (`admit` sees `envelope.attachments` → `retry`).
4. Migrate the plugin config (8 entries) **and** the 4 jobs.json records — **together**.
5. Only then delete `_exclusive_build_result()`, `cron/local_build_owners.py`, and the
   `local_build_owners` import at `scheduler_delivery.py:1896`.
6. Write fixtures F7/F8/F9 (D6) and clean up the vestigial monkeypatch.

Steps 1–3 are safe to land independently. **Steps 4 and 5 must not be separated by a deploy.**

### Owner constraint for this step

D5.2 touches live delivery. Do steps 1–3 autonomously, but **stop before step 4** — the
config/jobs.json migration is the owner's to run, with the owner watching. Do not edit
`~/.hermes/config.yaml` or `~/.hermes/cron/jobs.json` without explicit sign-off.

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