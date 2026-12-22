# Patch registry — `patched` vs upstream

Last measured: 2026-12-21 against `upstream/main` = `3445786b39`.
Local tip: `259bcff55e` on `patched`. Merge-base: `02b8f33534` (37 commits ahead).

This is the input to the next rebase. It exists to answer one question per local commit:
**can this be dropped, and what would have to be true first?**

## The headline

Of 66 files changed locally, upstream changed 951 since the base. **Six overlap**, and every
one of them traces to a Category D commit:

| overlap file | local commits touching it |
| --- | --- |
| `agent/agent_runtime_helpers.py` | `cff8e5b20f` |
| `agent/session_persistence.py` | `cff8e5b20f` |
| `session_rules/turns.py` | `cff8e5b20f` |
| `hermes_cli/plugins.py` | `e60e5edc00` |
| `hermes_cli/update_cmd_fleet.py` | `c1f7e48149`, `8ad42c7e72`, `72e6314437` |
| `tools/deferral.py` | `2b9a297708` |

**No delivery file appears.** That is the measured result of the extraction: the remaining
rebase surface is entirely unrelated local fixes.

Note this is partly a property of the current window — upstream happened not to touch the
delivery files. The durable claim is narrower and stronger: delivery policy now lives mostly in
files upstream does not own at all.

## Category D — unrelated local fixes (the entire risk surface)

These are ~76% of the diff by volume. **Leave alone** unless upstream independently fixes the
same thing.

| commit | subject | upstream status | drop criteria |
| --- | --- | --- | --- |
| `cff8e5b20f` | mesh parallel tool bridges with upstream recovery and ordering | upstream owns all 3 files; no equivalent found | upstream lands equivalent bridge/recovery ordering in `agent_runtime_helpers.py` |
| `e60e5edc00` | acquire YAML environment lock before plugin discovery lock | upstream owns `plugins.py`; no equivalent found | upstream orders those two locks the same way |
| `c1f7e48149`, `8ad42c7e72`, `72e6314437` | writer-quiesce / stopped-writer custody | `hermes_cli/writer_quiesce.py` **does not exist upstream** — local-only file, so only `update_cmd_fleet.py` can conflict | upstream gains any writer-quiesce barrier of its own; then these become a straight drop |
| `2b9a297708` | preserve required nested arguments for deferred tools | upstream owns `tools/deferral.py`; no equivalent found | upstream preserves nested args in deferral |
| `b6f29e59fe` | restart stale Signal SSE listener tasks | `plugins/platforms/signal/adapter.py` — **not in the overlap set**, upstream did not touch it | n/a while upstream leaves that file alone |
| `d7dcd0fb33` | restore compact kanban task summaries | kanban files not in the overlap set | n/a |
| `e9fd589b60` | restore route-aware stale thinking context estimates | `agent/context_breakdown.py` not in the overlap set | n/a |

Three of the seven are already conflict-free by construction, because the files they touch are
local-only or untouched upstream.

## Delivery-policy commits

Split by whether upstream owns the file. **Local-only files never conflict** — upstream has no
version of them.

| file | upstream owns? |
| --- | --- |
| `agent/report_delivery.py` | no |
| `cron/report_delivery.py` | no |
| `gateway/report_handoff/preparation.py` | no |
| `hermes_cli/report_delivery_settings.py` | no |
| `cron/scheduler_delivery.py` | **yes** |
| `cron/jobs.py` | **yes** |
| `cron/scheduler.py` | **yes** |
| `cron/delivery_queue.py` | **yes** |

Footprint on the four upstream-owned files (the part that can actually conflict):

| | insertions | deletions |
| --- | --- | --- |
| pre-Phase-3 `c3a1272228f` | 149 | **86** |
| post-Phase-3 `259bcff55e` | 155 | **29** |

Insertions did **not** shrink (+6). What shrank is upstream-line deletion, 86 → 29, a 66% cut —
which is what causes conflicts. 98 lines of policy moved into the local-only files.

**Drop criteria for this group:** U1 lands. The three scoped issue units are
`agent/report_delivery.py` + `cron/report_delivery.py` (generic mechanism),
the `cron/scheduler_delivery.py` glue, and the settings surface. If upstream accepts the generic
hook, the four upstream-owned files become near-vanilla and this whole group drops.

If U1 is declined (U2 fallback), none of this drops; the tax is bounded at today's level, which
is the worst case and is no regression.

## Process commits

Docs and fixtures for the extraction itself. Not upstream candidates — they describe *this*
fork's cutover.

`fc3dbcce4a`, `48a501ddb6`, `43d7d8eac3`, `8ba8043351`, `faf431f64b`, `243219e7f1`,
`e8db571c2a`, `e1f3b961e3`, `8ca3b24137`, `259bcff55e`, plus `ae0fb5d33e` (F7/F9 fixtures).

**Drop criteria:** none. They are the audit trail for a one-time cutover; keep them even after
the code lands, because the ordering hazards they record are not recoverable from the code.

## Migration scripts

`18b969dabf`, `bf6191f8fd` — `scripts/migrate_wallabag_exclusive.py`.

**Drop criteria:** drop once no deployment needs migrating. The live box is migrated, so this is
now a rollback tool rather than a forward tool. Keep until the `pre-moveb` backups are retired.

## Standing rules

- Never add delivery policy to an upstream-owned file beyond glue. The invariant is about
  upstream-line churn, not raw line count — see the rebase rehearsal in
  `docs/step3-phase3-handoff.md`.
- Re-run this measurement after any upstream sync; the overlap set is window-dependent.
- Category D is not this project's to fix. If upstream fixes one, drop ours; do not adapt ours
  to upstream's new shape.
