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

## What remains: D5.2 steps 4–6 — the owner-gated migration

Steps 1–3 (the code) are **done**; see below. What remains is the live data migration and the
deleteries that depend on it. **These are the owner's to run.** Do not edit
`~/.hermes/config.yaml` or `~/.hermes/cron/jobs.json` without explicit sign-off.

### Why the migration is a prerequisite, not a cleanup

The ADR (D3) describes exclusive custody as a code change plus a byte-compatibility constraint.
Executing it surfaced **two live data migrations the plan does not account for**. Land the code
without them and behavior changes *silently* — no error, just wrong delivery.

#### (a) The 4 ops jobs carry NO `report_delivery` settings today

Verified in `~/.hermes/cron/jobs.json` (re-checked 2026-12-21, still `None`):

| job id | name | deliver | report_delivery |
| --- | --- | --- | --- |
| `8b552c559662` | Paperless Inbox Refinement | `telegram:-1003777905790:3` | **None** |
| `a94c7cf8cbf7` | pi.hole Monthly Safeguarded Update | `telegram:-1003777905790:107` | **None** |
| `c88172d74b6b` | Session artifact sweep (daily) | `telegram:-1003777905790:1` | **None** |
| `42c2c7f799f0` | Docker Image Hygiene (s2h.home) | `telegram:-1003777905790:107` | **None** |

Their exclusivity is **entirely synthesized at runtime** by `_exclusive_build_result()` plus
`local_build_owners.lookup()` (a sha256(home+job_id) allowlist, `cron/local_build_owners.py`,
13 lines). D3's "the 4 ops jobs become pure data" is a **live jobs.json migration**.

**Hazard:** delete the `lookup()` gate and `_exclusive_build_result()` *before* these records
carry settings and all four jobs fall through to plain native Telegram delivery — messaging the
chat again instead of taking durable custody. Silent; visible only as "why is this posting to
Telegram again".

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

Also `exclusive_control: /home/scoot/.config/build-wallabag/routes` — the control-marker
directory. `provider.py` already reads `settings['exclusive_control']`, so that half is done.

#### (c) The lanes.db constraint is about fixtures, not live custody

D3 calls lane-key/`_payload()` byte-compatibility **hard** so "existing lanes.db rows remain
replayable". Verified: **there is no production `lanes.db`.** `~/.hermes/report_delivery/` does
not exist. The only ones are `~/.hermes/cache/scratch/tmpmvac6l7g/report_delivery/lanes.db`
(8 rows, `alternate='accepted'`/`native='pending'`, synthetic `*:fixture:*` ids) and three
fixture copies under `~/.hermes/profiles/coder/cache/scratch/diag-sandbox-r3/proof/roots/`.

So there is no live custody to migrate — the risk is lower than the ADR implies. **Write F7
anyway**: the constraint is still correct as a format guarantee, and those scratch rows are the
only concrete examples of the old shape. "No production data" is not a reason to skip the fixture.

### Steps 1–3 are complete (`80618d74ed` + plugin `f6fff3b`)

- `validate_settings` rejects non-bool `exclusive`, and `exclusive` with any mode other than
  `replace`.
- The magic `transport == 'exclusive'` branch is **gone** from `_attempt()` — replaced by
  `settings["options"].get("exclusive")`. That was the B-in-A branch blocking U1.
- `_sibling_lane()` generalizes the prior-lane guard and is deliberately **broader** than the old
  inline check: it also blocks on a sibling in `reconcile`, or `accepted` with an empty
  `external_key` under `replace`.
- `prepare()` rewrites legacy lane rows to strip `exclusive` from stored settings, so pre-migration
  rows stay readable. Lane keys and `_payload()` are untouched.
- Plugin `f6fff3b` derives exclusivity as `options.exclusive OR target.transport == 'exclusive'`,
  so it works against **both** the old and new core, and enforces rule/mode/platform match,
  control markers, legacy bindings, and attachment refusal. **It is deployed and live** at
  `~/.hermes/plugins/wallabag-delivery` (fast-forwarded to `f6fff3b`, 28 tests green).

Note the plugin revision is now *ahead* of the live core: the live checkout is still `patched`
(old core, still using the legacy tuple), which `f6fff3b` explicitly supports. That pairing is
intentional and safe — do not "fix" it by reverting the plugin.

### Invariant exception for D5.2

The monotonic-shrink rule does **not** hold for this step, and that is expected rather than a
regression: code-only insertions vs `02b8f335346` went **6430 → 6463 (+33)**, because the
mechanism (validation, sibling-lane guard, legacy-row rewrite) costs more than the narrow branch
it replaces. `agent/report_delivery.py` grew 389 → 401 lines against base.

The shrink resumes at **step 5**, when `_exclusive_build_result()` and `local_build_owners.py`
are deleted. Judge the invariant across steps 4–6 as a unit, not per commit.

### Remaining sequence — the ordering the brief had wrong

The earlier version of this brief said to migrate `config.yaml` + `jobs.json` together as step 4,
then delete the gate as step 5. **That is unsafe.** The two halves of "step 4" have opposite timing
requirements, proven against the plugin's own fixtures:

```
config.yaml has LEGACY tuple (today)   -> admit(legacy target) = accepted
config.yaml MIGRATED to new shape      -> admit(legacy target) = retry
```

While the owner gate is present, core synthesizes the **legacy tuple** target at runtime and
*overwrites* `job['report_delivery']` wholesale — so the jobs' stored settings are not what drives
their behavior. Migrate `config.yaml` first and the old core keeps emitting the legacy tuple, no
rule matches, and `f6fff3b` returns `retry` for unmatched exclusive. **All four jobs would stop
delivering immediately.** (Note the failure mode is a silent retry loop, not the silent Telegram
posting described in hazard (a) above — `f6fff3b` hardened that path.)

Migrating `jobs.json` alone, by contrast, is **inert**: the old core ignores `options.exclusive`
and the gate short-circuits first.

| move | safe now? | must coincide with |
| --- | --- | --- |
| `jobs.json` settings | inert, harmless | nothing — stage early |
| core cutover to `80618d74ed` | safe | gate still present, config unchanged |
| `config.yaml` rules → new shape | **breaks all 4 jobs** | **gate deletion** |
| delete gate + `local_build_owners.py` | **breaks all 4 jobs** | config migration |

So the atomic pair is **config.yaml migration + gate deletion**, not "steps 4 and 5".

**Staging `jobs.json` early is unnecessary — drop it.** The stored settings only take effect once
the gate is gone: with the gate present, `_exclusive_build_result()` overwrites `job['report_delivery']`
wholesale, so the staged values are discarded. Since the settings must be in place *before* the gate
deletion anyway, they belong **in** the atomic step, not ahead of it.

Staging also is not quite inert. `cron/delivery_queue.py:349` sets `_report_delivery_replay = True`
whenever `mode` is `copy`/`replace`, and `cron/report_delivery.py:273` skips the retry re-enqueue
when that flag is set. So on the queue-drain retry path a staged job stops re-enqueuing. That is
probably the *desired* behavior for a replace-mode job, but it is a behavior change, and it buys
nothing early.

Correct order — two moves, not three:

**A. Cut the live core over to `80618d74ed` with the gate intact and `config.yaml` unchanged.**
Safe and reversible: the gate still synthesizes the legacy tuple, which `config.yaml` still matches.
Already covered by `tests/cron/test_local_exclusive.py` — its `legacy=True` case asserts
`chat_id == 'wallabag'`, i.e. the legacy target survives on the new core. Verify the four jobs
reach custody on the legacy tuple after the gateway restart.

**B. One atomic deploy:** write the four `jobs.json` settings **and** migrate the eight `config.yaml`
entries **and** delete `_exclusive_build_result()` (`cron/scheduler_delivery.py:1861`),
`cron/local_build_owners.py`, and the `local_build_owners` import at `scheduler_delivery.py:1896`.
No intermediate state.

Note the new target shape is `chat_id: <job_id>` with `transport: ''` (core canonicalizes to all
seven keys, blank-filling the rest), so the four rules must become **four distinct job-specific
targets**, not one shared tuple.

Use the supported update API, not a hand edit: `cron/jobs.py:2111` validates `report_delivery` on
update. Writes are atomic (tmp + `atomic_replace` + dir fsync) with a shrink-merge loop that merges
rather than clobbers concurrent disk edits — but the gateway rewrites this file during ordinary runs,
so prefer the API and re-read after writing.

Both moves are Phase 5 cutover events and need owner sign-off. Phase 4 fixtures 1–6 do not exist yet.

### Move A is DONE (2026-12-21)

Executed with owner sign-off.

- Live checkout `~/.hermes/hermes-agent`, branch `patched`: `c3a1272228f` → **`faf431f64b`**
  (clean fast-forward, 11 commits).
- Recovery ref: **`patched-pre-step3-cutover-20261221_163801`** → `c3a1272228f`.
- `hermes-gateway.service` stopped cleanly (SIGTERM, pid 562772) and restarted on the new code
  (pid 1285024, **0 restarts**, no errors from the new pid).
- Linux verification in an isolated worktree: **320 passed / 0 failed** across the 12 suites.
- `config.yaml` and `jobs.json` untouched; the 4 gated jobs still carry `report_delivery: None`.

**Gotcha worth remembering:** running the suite from *inside* `~/.hermes/hermes-agent` produces
6 spurious `home_io_guard` failures (`pm/environments.py` reads the real `~/.hermes/manifest.json`).
The same commit passes in a `/tmp` worktree. Run delivery tests from an isolated checkout, not the
live one, or you will chase a phantom regression.

The stale `.git/hermes-update-*` marker (Nov 20, `ea2c08466`) makes the gateway print an
"interrupted update" warning at startup. Pre-existing and unrelated to this cutover; the gateway
starts and serves normally regardless.

### Move B is DONE (2026-12-21)

Executed in one window after move A was confirmed. Live checkout `patched` is now at
**`bf6191f8fda`** (gate deleted), gateway pid 1291961, 0 restarts, no errors.

Move A was confirmed **side-effect free** rather than by triggering a real job: the real
`config.yaml` rules were run against the real core envelope shape with `admit_legacy` stubbed, so
no Wallabag entry and no durable legacy-owner claim were created. All four jobs returned
`accepted`. That was strictly better than a live job run, which would have done real inbox work
and polluted the outbox.

Both halves were verified *before* going live, in both directions:

- legacy tuple + real config → `accepted` (move A)
- new-core target + migrated config → `accepted` (move B)

Live end state: 4 jobs carry `report_delivery` with `exclusive: true` and their per-job source;
all 8 config entries retargeted to `chat_id: <job_id>`, `transport: ''`.

Backups: `~/.hermes/config.yaml.pre-moveb-20261221_165321` and
`~/.hermes/cron/jobs.json.pre-moveb-20261221_165321`. Recovery ref
`patched-pre-step3-cutover-20261221_163801` → `c3a1272228f`.

The config migration is a **surgical line edit**, not a YAML round-trip: re-dumping reflowed the
1421-line file to 1457 lines. The line edit changes exactly 16 lines, all `chat_id`/`transport`.

### End-to-end confirmation (2026-12-21 17:07Z)

The wiring checks above prove configuration, not outcome, so a real run was forced. The Paperless
job suppresses ~94% of the time (4 delivered / 63 runs), so triggering it alone proved nothing —
the first trigger returned `delivery_outcome = suppressed` and never reached `report_delivery`.
A synthetic probe document (Paperless id 1673, tagged Inbox) gave it something to report.

Result: **`delivery_outcome = delivered`**, Wallabag inbox 58 → 59 files, claims 1 → 2, lane rows
1 → 2, and **nothing sent to Telegram**.

`lanes.db` now holds both shapes side by side, which is the transition demonstrated in production
data rather than fixtures:

| lane | target | `settings.options` | when |
| --- | --- | --- | --- |
| `862ee8e4a91f` | `chat_id='wallabag'`, `transport='exclusive'` | `{job_id, source}` — no `exclusive` | 05:30Z, pre-move-B |
| `b5632d8073eb` | `chat_id='8b552c559662'`, `transport=''` | `{exclusive: True, job_id, source}` | 17:07Z, post-move-B |

Both `accepted / pending` with real external keys, and the new lane's `external_key`
(`090a15ad1432…`) is the filename of the inbox entry it created.

The legacy lane's key still matches the legacy derivation, and the new core derives a *different*
key for the new target — so the old row is orphaned, not collided with. F7's byte-compatibility
constraint held against real production data, not just synthetic fixtures.

**Test residue:** Paperless doc 1673 was processed by the job (title rewritten, tag 6 → 152 `test`,
document_type 12), then **deleted at the owner's instruction** (HTTP 204; the archive is back to
1648 documents). One Wallabag inbox entry and one durable claim dotfile remain by design — claims
are never auto-removed, they are inert dotfiles the consumer ignores, and the entry is the custody
record this run was meant to create.

### Move B history (prepared, then executed)

The code half is committed as **`f607b689c0`** (`cron: remove the local build-owner gate
(MOVE B - DATA-GATED)`), which deletes `_exclusive_build_result()`, `cron/local_build_owners.py`
and the `lookup` import. Its commit message carries the deploy gate, since deploying that commit
alone sends the four jobs back to native Telegram.

The data half is scripted: **`scripts/migrate_wallabag_exclusive.py`**. Dry-run by default,
`--apply` to write, timestamped backups of both files, and idempotent (a second run SKIPs).

Verified against copies of the real files on 2026-12-21, **live files untouched**:

- finds all 4 jobs and all 8 config entries, deriving each target from the job's own `job_id`;
- `--apply` produces `chat_id: <job_id>`, `transport: ""` per job;
- second run SKIPs everything;
- **the migrated rule target is byte-identical to what the new core canonicalizes and emits for
  each job** — checked by replicating `cron/report_delivery.py`'s seven-key canonicalization.

Also landed separately as `61cd663da3` (safe to deploy independently of move B): the
NULL-propagation fix in the sibling guard and the legacy-row migration.

**Hold the live window until move A is confirmed.** No gated job has run since the restart, so
stacking B on top would leave any breakage unattributable.

Next observation windows for move A's correctness, on the legacy tuple:

| job | next run (UTC) |
| --- | --- |
| Paperless Inbox Refinement | 2026-12-22T04:00 |
| Session artifact sweep | 2026-12-22T05:30 |
| pi.hole / Docker hygiene | 2026-12-27T10:00 |

### F7/F8/F9 status

- **F7** (lane byte-compatibility) and **F9** (generic prior-lane guard) are written in
  `tests/agent/test_exclusive_parity_fixtures.py` — 12 tests, green.
  Verified non-vacuous: run against the pre-generalization core (`593495ae51`) **4 fail**, and the
  failures are exactly the new-behavior ones (the sibling guard states and the settings upgrade).
  The pure byte-compat assertions — key derivation and `_payload()` bytes — **pass against both**
  cores, which is the point of a parity fixture.
- **F8** (plugin-side attachment refusal) is already covered plugin-side by
  `test_exclusive_requires_a_matching_replace_rule_and_refuses_attachments` in
  `hermes-wallabag-delivery`, which asserts attachment → `retry`. No core fixture needed.
- Still outstanding: the vestigial `sys.modules["build_wallabag_ingress"]` monkeypatch at
  `tests/cron/test_report_delivery_integration.py:116`.

### A gap F9 surfaced

The sibling guard's `external_key <> ''` term is NULL-propagating in SQLite, so a sibling that is
`accepted` with a **NULL** key does not match and does not suppress a later exclusive claim for the
same event. Exclusive lanes can never reach that state (`prepare()` retries a keyless accept), so
it is only reachable from a non-exclusive replace lane — i.e. a mixed copy/replace configuration.
F9 pins the current behavior rather than endorsing it. Worth a decision before the config migration,
not after.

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

## Rebase rehearsal — measured (2026-12-21)

Run in a throwaway worktree against `upstream/main` = **`3445786b39`** (upstream moved again;
the fork's `main` is still `5070b56ea9`). Merge-base is unchanged at `02b8f33534`; `patched` is
36 commits and 7412 insertions ahead of it.

**A full `git rebase upstream/main` stops at commit 2/36** on `agent/agent_runtime_helpers.py`
and `session_rules/turns.py`. Both are **Category D** — unrelated local fixes. No delivery file
was implicated.

### The conflict surface

Of our 66 changed files, upstream changed 951 since the base. **Overlap: 6 files**, none of them
delivery:

```
agent/agent_runtime_helpers.py   hermes_cli/plugins.py        session_rules/turns.py
agent/session_persistence.py     hermes_cli/update_cmd_fleet.py  tools/deferral.py
```

### What the extraction actually bought

Split the delivery footprint by ownership. Local-only files never conflict with upstream at all;
upstream-owned files are the real risk surface.

| | upstream-owned (4 files) | local-only (4 files) |
| --- | --- | --- |
| pre-Phase-3 `c3a1272228f` | 149 ins, **86 del** | 808 ins |
| post-Phase-3 `8ca3b24137a` | 155 ins, **29 del** | 710 ins |

**Read this honestly: raw insertions did NOT shrink** (149 → 155, i.e. +6). What shrank is the
*deletion of upstream code* — 86 → 29, a 66% cut. That is the number that matters for rebasing,
because conflicts come from rewriting or removing upstream's lines, not from appending ours. 98
lines of policy left the upstream-owned files and moved into the local-only ones.

So the invariant "the diff shrinks monotonically" is **true of upstream-line churn, not of raw
line count**. Anyone reading `--shortstat` alone will think the refactor made things worse and
should be told why that reading is wrong.

### Caveat

Upstream touched *none* of the 21 delivery files in this particular window, so "zero delivery
collisions" is partly a property of this window, not a permanent guarantee. The durable part is
that policy now lives in files upstream does not own at all.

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