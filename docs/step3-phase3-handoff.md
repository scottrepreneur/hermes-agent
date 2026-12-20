# Phase 3 handoff — delivery policy extraction

> Continues the delivery-policy-extraction ADR (`2026-12-20_164148-delivery-policy-extraction.md`,
> kept on scoot.claw at `~/.hermes/plans/`; not vendored into this repo).
> Phase 0–2 are complete and recorded there; the Phase 1 hunk inventory is vendored here as
> [step3-inventory.md](step3-inventory.md). This brief covers **Phase 3 only**.
> Written 2026-12-20 after two Phase 3 commits landed and the full baseline was re-verified green.

## Where the work is

- **Host:** `scoot.claw` (ssh alias configured; `scoot@100.70.49.123`).
- **Scratch clone:** `~/Repos/hermes-step3-scratch`, branch `refactor/delivery-policy-out`.
  - Remotes: `local` → `~/.hermes/hermes-agent` (the live checkout), `origin` → GitHub (`blob:none`).
  - Git identity is already set in this clone (`Local deployment <local@localhost>`).
- **Live checkout `~/.hermes/hermes-agent` must NOT be touched.** It stays on `patched`, clean,
  until the Phase 5 cutover. All Phase 3 work happens in the scratch clone.
- **Recovery refs** (verified intact in Phase 0): `patched-pre-step3-20261220_164459`,
  `pre-manual-cutover`, `pre-rebase-apply-20261220_162725`,
  `pre-exclusive-cutover-operator-6vPt0ZZ6`.
- **Plugin (separate, NOT under git):** `~/.hermes/plugins/wallabag-delivery`.
  Back this up before editing — it has no version control.

## Baseline (re-verified after the two commits below)

`scripts/run_tests.sh` on the 11 delivery-relevant suites, TZ=UTC clean env:
**300 passed / 0 failed**, 27.1s wall (8 workers). Identical to the Phase 0 baseline count.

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
Always run these via `scripts/run_tests.sh` (never bare `pytest`; the runner enforces
per-file subprocess isolation and a hermetic env).

## Already done (committed on the branch)

1. `a5c5b03952a` — **Notifier hard import removed (Phase 3.1 / D5.1).**
   `gateway/kanban_watchers_notifier.py` no longer imports `build_wallabag_ingress`.
   The `send_ping` Build block (enqueue + `skip_native` on build_id) is gone; admission is
   now provider-only via the subscription's `report_delivery` settings.
2. `a1c0a7b2c4e` — **D4 helper move-back.** `_record_delivery_verification`,
   `_unresolved_delivery_outcome`, `_should_wrap_cron_response` and
   `_cron_delivery_notify_enabled` moved from `cron/report_delivery.py` back to
   `cron/scheduler_delivery.py` (their upstream home). `cron/report_delivery.py` is now
   202 lines of seam glue only (was 297). The `cron.report_delivery` import list in
   `scheduler_delivery.py` shrank to the five functions that actually live in the adapter.

## Remaining Phase 3 work (D5 order)

- **3.2 — D3 exclusive generalization.** The big one. See "D3 is bigger than the ADR says" below.
- **3.3 — Handoff enrichment.** `gateway/report_handoff/preparation.py` (+85) behind the
  plugin's summary fields; core passes bounded authorized text only.
  `tests/gateway/test_report_handoff.py` moves with it.
- **3.4 — Settings surfaces.** Phase 1 found these already generic; verify reserved-key
  validation only (`hermes_cli/report_delivery_settings.py`, `admission.validate_rule`). No shrink needed.
- **3.5 — Reduce `scheduler_delivery.py` to glue; drop Category-A per U1.**
  After 3.2 the two hard imports are gone and `_exclusive_build_result`/`local_build_owners` delete.

Invariant throughout: `git diff --stat origin/main..HEAD` shrinks monotonically. No commit may
add delivery policy to an upstream-owned file beyond glue.

## D3 is bigger than the ADR says — three coordinated migrations, not one

The ADR (D3) describes the exclusive generalization as a code change with a byte-compatibility
constraint. Executing it surfaced **two live data migrations the plan does not account for**.
If the code lands without them, behavior changes *silently* — no error, just wrong delivery.

### (a) The 4 ops jobs carry NO `report_delivery` settings today

Verified in `~/.hermes/cron/jobs.json`:

| job id | name | deliver | report_delivery |
| --- | --- | --- | --- |
| `8b552c559662` | Paperless Inbox Refinement | `telegram:-1003777905790:3` | **None** |
| `a94c7cf8cbf7` | pi.hole Monthly Safeguarded Update | `telegram:-1003777905790:107` | **None** |
| `c88172d74b6b` | Session artifact sweep (daily) | `telegram:-1003777905790:1` | **None** |
| `42c2c7f799f0` | Docker Image Hygiene (s2h.home) | `telegram:-1003777905790:107` | **None** |

Their exclusivity is **entirely synthesized at runtime** by `_exclusive_build_result()` plus
`cron/local_build_owners.lookup()` (a hashed home+job-id allowlist). D3 says "the 4 ops jobs
become pure data: their job records carry ordinary `report_delivery` settings" — that is a
**live jobs.json migration**, and it is a prerequisite, not a cleanup.

**Hazard:** if 3.2 deletes the `lookup()` gate and `_exclusive_build_result()` *before* these
records carry settings, all four jobs fall through to plain native Telegram delivery. They
would start messaging the chat again instead of taking durable custody. Silent, and visible
only as "why is this posting to Telegram again".

### (b) The plugin's rules and bindings are keyed on the synthetic target that D3 deletes

`~/.hermes/config.yaml` → `plugins.entries.wallabag-delivery.settings` holds 4
`provider_rules` and 4 `legacy_bindings`, **every one** keyed on:
```json
{"platform": "report-provider", "chat_id": "wallabag", "thread_id": "",
 "scope_id": "", "user_id": "", "user_id_alt": "", "transport": "exclusive"}
```
`provider.py` matches on **exact** target equality (`rule["target"] == target`, and
`provider_payload` requires `matches == [expected]`). D3 kills exactly this target (the
synthetic `{platform: report-provider, chat_id: wallabag}` tuple and the magic
`transport: 'exclusive'` string).

**Hazard:** once core stops emitting that target, all 8 entries stop matching. `admit()`
falls through to `Admission(action="continue")` — i.e. native delivery resumes for every
exclusive job, with no error anywhere. The plugin config must be migrated in the same
cutover as the code.

Also note `exclusive_control: /home/scoot/.config/build-wallabag/routes` — the control-marker
directory. D3 moves the control-marker requirement plugin-side; it is already partly there
(`provider.py` reads `settings['exclusive_control']`).

### (c) The lanes.db byte-compat constraint is about fixtures, not live custody

D3 calls lane-key/`_payload()` byte-compatibility a **hard** constraint so "existing lanes.db
rows remain replayable". Verified: **there is no production `lanes.db`.**
`~/.hermes/report_delivery/` does not exist. The only lanes.db files on the box are:

- `~/.hermes/cache/scratch/tmpmvac6l7g/report_delivery/lanes.db` (8 rows, all
  `alternate='accepted'`, `native='pending'`, synthetic `*:fixture:*` event ids)
- three under `~/.hermes/profiles/coder/cache/scratch/diag-sandbox-r3/proof/roots/` (fixtures)

So F7 (old synthetic-target event reconciles after generalization) is testing against
**synthetic** data, and there is no live custody to migrate. That *lowers* the risk of the
key-derivation change considerably — but write F7 anyway, because the constraint is still
correct as a format guarantee, and because the scratch rows above are the only concrete
examples of the old shape. Do not let "there's no production data" become "skip the fixture".

## Suggested sequencing for 3.2

1. Add the reserved `options.exclusive` setting + validation in `agent/report_delivery.py`
   (core validates the reserved key; plugin validates that only its own rules use it).
2. Generalize `_attempt()`: replace the `transport == 'exclusive'` special case with the
   settings-driven mechanism (skip resolution, two-phase claim/reconcile keyed on
   `(home, producer, event_id)`, prior-native-lane guard, `accepted`+`external_key` finalizes).
   Keep lane-key derivation and `_payload()` shape byte-identical.
3. Move the attachment refusal plugin-side (`admit` sees `envelope.attachments` → `retry`).
4. Migrate the plugin config (8 entries) and the 4 jobs.json records — **together**.
5. Only then delete `_exclusive_build_result()`, `cron/local_build_owners.py`, and the
   remaining hard import in `cron/scheduler_delivery.py:1922`.
6. Write fixtures F7/F8/F9 (D6).

Steps 4 and 5 must not be separated by a deploy. Steps 1–3 are safe to land first.

## Other constraints worth not relearning

- `agent/report_delivery.py::_attempt` is the only non-neutral hunk in a Category-A file
  (Phase 1 finding 1). U1 is not clean until D3 resolves it.
- `build_wallabag_ingress.py` (198 lines) is deleted from core in Phase 3, but the
  **installed** copy at `~/.local/lib/build-wallabag/build_wallabag_ingress.py` is a separate
  deployment artifact invoked by subprocess from `~/.hermes/scripts/kanban-sweep-close.py:302`
  and `~/.hermes/profiles/coder/scripts/tamabot3000_pr_review.py:86`. Deleting the repo module
  does **not** break them. Repointing them to the plugin's `legacy_ingress.py` is an operator
  step, gated by Phase-4 fixture 6.
- Category D (~76% of the diff by lines) is unrelated local fixes. Leave alone.
- The plugin directory is not a git repo. Copy it before editing.

## Definition of done for Phase 3

- No Wallabag/Build vocabulary or hard import in cron/gateway core files.
- `git diff --stat origin/main..HEAD` shrunk vs. the 6902-insertion starting point, monotonically.
- All 11 baseline suites green; F7/F8/F9 added and green.
- Phase 3 record appended to the plan; Phase 4 (parity proof) still gates any cutover.