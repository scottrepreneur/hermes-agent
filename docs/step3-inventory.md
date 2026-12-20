# Step-3 inventory: delivery hunks in the local delta

> Phase 1 of [delivery-policy-extraction](../../../.hermes/plans/2026-12-20_164148-delivery-policy-extraction.md).
> Read-only survey. Base: `origin/main` @ `02b8f335346` → `refactor/delivery-policy-out`
> (tip `c3a1272228f`, 17 commits, 61 files, +6548/−263). Every delivery hunk in that
> diff is classified **A** generic seam / **B** policy → plugin / **C** call-site glue /
> **D** unrelated. Method: per-file diff review, commit→file map (`git log -- <file>`),
> and repo-wide caller grep for `build_wallabag_ingress` / `report_delivery`, plus the
> installed direct callers on this host.

## Summary counts

| Category | Files | Insertions (approx) |
| --- | --- | --- |
| A — generic seam (upstreamable) | 15 (+8 test files) | ~1100 |
| B — policy (must move to plugin) | 4 (+1 test file) | ~310 |
| C — call-site glue (minimize) | 3 | ~120 of their ~350 changed lines |
| D — unrelated fixes (leave alone) | ~20 (+10 test files) | ~5000 |

The plan's "~1060 insertions across cron/gateway/agent" holds: A+C in those trees is
the delivery seam + glue; B is thin (one module, one owners table, two hard imports);
D is the majority by line count and is out of scope.

## Category A — generic seam (stays in core; upstream as-is or near-asis)

Destination-neutral; no Build/Wallabag vocabulary (verified by grep, exceptions noted).

| File | What it is | Verdict |
| --- | --- | --- |
| `agent/report_delivery.py` (new, 383) | Envelope/Admission/Ticket DTOs, provider registry, lane journal, `prepare/start_native/finish_native/drain_pending`, `ReportDeliveryRetry`, `make_envelope`, `validate_settings`. | **Upstream as-is, minus one hunk:** `_attempt()` special-cases `target.transport == 'exclusive'` (local Build custody policy, commit 7ca1e04b73f). That branch is **B-in-A** — it must leave before U1, or the exclusive producers must be re-expressed via settings. Everything else is the seam the generic-hook proposal already specifies. |
| `gateway/platforms/base.py` (+4) | `SendResult.definitely_not_sent` field with honest-semantics comment. | Upstream as-is. |
| `hermes_cli/report_delivery_settings.py` (new, 43) | Generic `{mode, provider, options}` schema, `UNSET`, argparse converter; validation delegates to `agent.report_delivery.validate_settings`. | Upstream as-is — already the "generic opt-in storage" Phase 3.3 asks for; no provider keys live here. |
| `cron/report_delivery.py` (new, 297) | Cron adaptation: occurrence identity, canonical target, `_report_delivery_ticket`, `_report_special_target_preflight` (Bot Chat/Room authorization probes), `_deliver_native_report`, `_retain_report_retry`, `_record_delivery_verification`, `_unresolved_delivery_outcome`, `_should_wrap_cron_response`, `_cron_delivery_notify_enabled`. Grep: zero provider vocabulary. | **Shrink, then upstream.** This is the seam adapter, not policy, but it is 4× larger than the Phase-2 target "bounded build envelope → prepare → branch on action". `_record_delivery_verification`/`_unresolved_delivery_outcome`/`_should_wrap_cron_response` are pre-existing cron behavior relocated here (diff-move, not new policy) — they should move back or stay as-is; they are upstream-neutral either way. |
| `cron/delivery_queue.py` (+16) | `report_retry_after` column, claim filter, `_report_delivery_retry` retain-and-backoff branch, replay flags. | Upstream as-is (generic custody semantics, no provider knowledge). |
| `cron/jobs.py` (+12), `cron/job_definition.py` (+5), `cron/job_args.py` (+2) | `report_delivery` field on job records; validated at create/update/format. | Upstream as-is (generic opt-in). |
| `hermes_cli/cron.py` (+9), `hermes_cli/subcommands/cron.py` (+5), `hermes_cli/kanban.py` (+5), `hermes_cli/kanban_parser.py` (+3), `hermes_cli/kanban_db_notify.py` (+26) | CLI/tool surfaces: `--report-delivery` flag, list/detail display, subscription metadata encode/decode with validation-before-mutation. | Upstream as-is (generic opt-in storage; plugin-side keys validated by the plugin's `admission.validate_rule`). |
| `tools/cronjob_tools.py` (+9) | `report_delivery` param + `REPORT_DELIVERY_SCHEMA` on create/update. | Upstream as-is. |
| `hermes_cli/plugins_registrars.py` (+4), `hermes_cli/plugins_context.py` (+4), `hermes_cli/plugin_isolation.py` (+1), `hermes_cli/data/plugin_api.json` (+4) | `register_report_delivery_provider` registrar row, context method, host-isolation refusal, public-API allowlist entries. | Upstream as-is. |
| `gateway/kanban_watchers.py` (+61/−34) | `allowed_kanban_artifact_paths()` — pure refactor of the existing artifact-path resolution (media-policy filtered, staged/original dedup) into a reusable function; old inline body deleted. No policy content. | Upstream as-is (generic refactor; the report seam consumes it). |
| `cron/scheduler_delivery_standalone.py` (+27) | `_standalone_report_state`, `_attachment_loss_warning`, `report_native_state` tracking on pre-dispatch failures. Generic receipt honesty ("text receipt ≠ whole-report custody"). | Upstream as-is. |
| `apps/docs/.../developer-guide/report-delivery.md` (new), `.../user-guide/features/report-delivery.md` (new), `.../plugins/public-api.md` (+4) | Seam docs. Dev guide names `hermes-wallabag-delivery` as the concrete consumer and one sentence describes local legacy senders. | Upstream with one-word edits (consumer example → generic, or keep as "e.g."). |
| Tests: `tests/agent/test_report_delivery_boundary.py` (+179), `tests/cron/test_report_delivery_integration.py` (+631), `tests/cron/test_report_delivery_no_execution.py` (+500), `tests/gateway/test_report_delivery_integration.py` (+416), `tests/gateway/test_report_handoff.py` (+105), `tests/hermes_cli/test_report_delivery_settings_surfaces.py` (+283) | Seam parity tests against the ported suites. | Upstream as-is with the seam (U1 PR). `test_report_handoff.py` moves with Category B if handoff prep moves. |

## Category B — policy (must move to the plugin)

| File / hunk | What it is | Disposition |
| --- | --- | --- |
| `build_wallabag_ingress.py` (new, 198) | The whole local policy: Build route IDs + chat/group literals (`CRON`, `OPS`, `EVENTS`, `BUILD`, `EVENTS_GROUP`), redaction rules, outbox enqueue with conflict retention, kanban handoff enrichment (`handoff_block`, `pick_summary`, `extract_summary`), sweep/hopper CLI (`script_cli`). | **Delete from core.** The plugin already carries equivalents (provider/outbox/admission/sanitize/legacy). Migration note: the installed copy at `~/.local/lib/build-wallabag/build_wallabag_ingress.py` is md5-identical to this repo file but is a *separate deployment artifact* invoked by subprocess (see Callers) — removing the repo module does not affect those callers; the plugin's `legacy_ingress.py` replaces it on their schedule. |
| `cron/local_build_owners.py` (new, 13) | Hashed (home, job-id) → source allowlist for exclusive custody (`paperless-inbox`, `pihole-update`, `session-sweep`, `docker-hygiene`). | **Delete via plugin.** Job-ID knowledge is pure local policy. |
| `cron/scheduler_delivery.py`: `_exclusive_build_result()` + the `lookup()` gate at the top of `_deliver_result` (commits 7ca1e04b73f, c3a1272228f) | Rewrites opted Build jobs into a synthetic `transport: exclusive` replace admission; refuses attachments pre-custody. | **Move to plugin** — express as a registered provider that claims these producers (the exclusive branch in `agent/report_delivery._attempt` goes with it, or the plugin consumes the generic copy/replace path). |
| `cron/scheduler_delivery.py`: per-target Build block inside `_deliver_result` — `from build_wallabag_ingress import CRON, OPS, Conflict, cron` + `CRON.get(job.id) in OPS` gate + enqueue/continue (commit c3a1272228f) | **The worst offender**: hard import of a local policy module into an upstream-owned file. | **Replace with the registered-provider path** (Phase 3.1). After the move, this file's delta must be C only. |
| `gateway/kanban_watchers_notifier.py`: `send_ping` Build block — `from build_wallabag_ingress import kanban, AdmissionError`, `_enqueue_build_kanban` call, `skip_native` on build_id (commit c3a1272228f) | **The other hard import**; policy runs before the seam even exists. | **Replace with provider admission** — the plugin's kanban provider already accepts `board/task/event_seq/kind`. |
| `gateway/report_handoff/preparation.py` (new, 85) + `__init__.py` | Producer-side handoff enrichment: authorized-path intersection against kanban attachment rows, id/size metadata, `.md/.txt` summary extraction. Reads `hermes_cli.kanban_db` (local schema knowledge). | **Move behind the plugin's attachment-summary/summary fields** (Phase 3.2). The generic envelope already has `Attachment.id/size` + `Summary` slots; the *selection and reading* is policy. `tests/gateway/test_report_handoff.py` moves with it. |
| `tests/cron/test_local_exclusive.py` (+36) | Tests the exclusive Build custody path (wallabag provider fixture, `chat_id=='wallabag'`). | Moves to the plugin's test suite with the exclusive path. |

## Category C — call-site glue (minimize, don't delete)

Target shape (Phase 2): one bounded "build envelope → prepare → branch on
`continue/accepted/retry`" call per target disposition, reading no local policy.

| File | Glue hunks | Notes |
| --- | --- | --- |
| `cron/scheduler_delivery.py` (~205 changed; ~85 of them B) | Ticket creation per target; `start_native`/`finish_native` checkpoints on each native lane (bot chat / room / inbox / local / live+standalone); `deferred_report_thread` (open thread only after native permission); `report_native_state` plumbing in `_live_send_text`/`_deliver_via_live_adapter`/`_deliver_standalone`; `_retain_report_retry` call at the end of `_deliver_result`; occurrence bookkeeping pops. | After B moves out, this should reduce to the Phase-3.4 glue budget. `_deliver_native_report` (in `cron/report_delivery.py`) is the largest single piece; a Phase-2 decision on whether ticket-branching lives here or in the adapter is worth an ADR line. |
| `gateway/kanban_watchers_notifier.py` (~61 changed; ~20 of them B) | `report_settings` pop from delivery metadata; envelope build + `reports.prepare/start_native/finish_native`; `ReportDeliveryRetry` → `self.rewind()` (no drop counters); uncertain-native hold on false `SendResult` (gated on `definitely_not_sent` and absence of message IDs). | The rewind/no-drop-counter semantics are seam-generic; keep, minimized. |
| `cron/scheduler.py` (+2) | `drain_pending()` call in the `drain_delivery_queue` housekeeping tick. | 2 lines; irreducible glue. |

## Category D — unrelated local fixes (leave alone; not delivery)

Verified against the commit list; none of these touch delivery vocabulary:

- **Writer quiesce cluster** (commits 72e63144377, 8ad42c7e723, c1f7e481496):
  `hermes_cli/writer_quiesce.py` (new, 599), `hermes_cli/update_cmd_fleet.py` (+36),
  `hermes_cli/main_dashboard.py` (+21, `_try_stop_systemd_service`),
  `persistence/sqlite/_state/dbfile.py` (+16, holder-PID error text),
  `tests/hermes_cli/test_writer_quiesce_barrier.py`, `test_update_writer_custody.py`.
- **Message-sequence / tool-bridge cluster** (2b9a297708f, cff8e5b20fd):
  `session_rules/turns.py` (+100), `agent/agent_runtime_helpers.py` (+70),
  `agent/session_persistence.py` (2), `tools/deferral.py` (+32),
  plus their 6 test files.
- **Placeholder/punctuation reply guards**: `agent/turn_empty_response.py` (+6),
  `agent/turn_final_response.py` (+37), and 3 test files.
- **Route-aware stale-thinking estimates** (e9fd589b602): `agent/context_breakdown.py` (+13).
- **Signal SSE listener restarts** (b6f29e59fe0): `plugins/platforms/signal/adapter.py` (+42).
- **Plugin lock order** (e60e5edc00a): `hermes_cli/plugins.py` (+5, YAML_ENV_LOCK before
  discovery lock). Not delivery policy — but note the delivery registrar depends on the
  plugin manager lease machinery; keep the fix regardless.
- **Compact kanban summaries** (d7dcd0fb338): `hermes_cli/kanban_db.py` (+33, `list_*_count`),
  `tools/kanban_tools.py` (+89), `tools/kanban_tools_schemas.py` (+25),
  `tests/tools/test_kanban_tools.py` (+122).
- **Kanban task summaries doc/test residuals**: `tests/contracts/conversation/test_messages.py` (+20)
  belongs to the sequence cluster.

## Callers (complete map, including direct sweep/Hopper)

Core-tree callers of the seam (grep-verified; only two files import `build_wallabag_ingress`):

1. `gateway/kanban_watchers_notifier.py` — kanban terminal-event notifications (B+C above).
2. `cron/scheduler_delivery.py::_deliver_result` — every cron result/failure delivery (B+C above).
3. `cron/delivery_queue.py::drain` — replay of retained report retries (A).
4. `cron/scheduler.py::drain_delivery_queue` — gateway housekeeping `drain_pending()` (C).

Installed direct callers (bypass core entirely; subprocess to the **installed** ingress copy):

- `~/.hermes/scripts/kanban-sweep-close.py:302` → `/usr/bin/python3 -I ~/.local/lib/build-wallabag/build_wallabag_ingress.py sweep …`
- `~/.hermes/profiles/coder/scripts/tamabot3000_pr_review.py:86` → same module, `hopper` / `hopper_error` (PR review + error alert branches).

Both invoke `/home/scoot/.local/lib/build-wallabag/build_wallabag_ingress.py`, which is
md5-identical to the repo's `build_wallabag_ingress.py` today but is a separate file on
disk. Deleting the repo module in Phase 3 does **not** break them; the plugin's
`legacy_ingress.py` (with `--control`/`--inbox` args) is the replacement they migrate to,
per the plugin's `docs/callers.md` rehearsal (12 cases, PASS, socket-denied).
**Phase-4 fixture 6 must cover both installed callers against the plugin path before
either script is repointed** — that repointing is an operator step outside this repo.

Plugin-side consumers: `~/.hermes/plugins/wallabag-delivery/wallabag_delivery/provider.py`
(implements `ReportDeliveryProvider.admit`), registered via
`ctx.register_report_delivery_provider`.

## Findings that change the Phase 3 order

1. **`agent/report_delivery.py` is not 100% neutral.** The `transport == 'exclusive'`
   branch in `_attempt()` (and the `persisted` Ticket field it motivated) is local Build
   custody policy inside the would-be-upstream file. Phase 2 must decide: generalize the
   branch (upstreamable as "provider-claimed producers") or delete it with the exclusive
   producers. U1 is not clean until this resolves.
2. **B is smaller than feared.** Only 2 hard imports, 2 new policy modules, and the
   handoff prep. The bulk of cron/gateway delta is genuinely seam + glue.
3. **`cron/report_delivery.py` is the shrink target**, not a policy file — its size comes
   from relocated pre-existing cron logic (`_record_delivery_verification`,
   `_unresolved_delivery_outcome`, `_should_wrap_cron_response`), which can move back to
   `scheduler_delivery.py` untouched if that reduces the U1 review surface.
4. **The installed ingress copy is deployment state, not repo state.** Phase 5 cutover
   must not assume deleting the repo file deprecates the installed one; the two sweep/Hopper
   scripts keep working off `~/.local/lib/...` until an operator repoints them.
5. **D is ~76% of the diff by lines** and stays as focused commits — consistent with the
   plan's "conflict surface should be the non-delivery fixes only" rehearsal target.