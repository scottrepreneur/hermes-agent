---
title: Report delivery providers
description: Bounded, profile-scoped durable admission for cron and Kanban reports.
---

# Report delivery providers

This optional boundary has a concrete external consumer, `hermes-wallabag-delivery`.
Core contains no service-specific import, credential handling, rendering or HTTP API.
Nothing is enabled for existing records. This is a local reviewable implementation,
not rollout authorization or permission to remove any existing delivery patch.

## Public provider contract

Implement `agent.report_delivery.ReportDeliveryProvider` and register an instance
with `ctx.register_report_delivery_provider(provider)`. The registration is leased
by the existing plugin manager: unload/replacement restores the previous slot.
Lookup is exact to the owning profile, with no global/other-profile fallback.
The current adapter requires `plugins.isolation: in_process`; host isolation explicitly
refuses registration rather than pretending dataclass RPC interoperability.

`admit(envelope, options) -> Admission` receives a frozen version-1 DTO:

- Owning profile/home, producer (`cron` or `kanban`), stable original event ID.
- Canonical destination including chat/thread, route identity and logical transport.
- Redacted text; **only policy-permitted attachment names and MIME types**, at most
  twenty. Optional `Attachment.id` and `Attachment.size` describe only existing
  staged attachments in that authorized path intersection; absent values stay `None`.
- Optional `Summary(name, text)` is a producer-prepared excerpt of one authorized
  staged `.md`/`.txt` attachment (at most 200,000 characters read, 1,500 excerpt
  characters plus a truncation marker). Selection prefers review/summary/report/
  handoff names, then newest. Denied files cannot supply metadata or excerpts.
  This explicitly permits that bounded excerpt, not arbitrary file bytes or private
  task DB/file access by a provider. No filesystem paths, adapters or credentials
  are granted. The producer reads existing board metadata read-only and sanitizes
  the DTO before admission. Missing optional fields are omitted from journal JSON
  so old name/MIME-only pending envelopes remain byte-compatible.
- Diagnostic category and immutable producer attributes: board/task/event sequence/
  actual lifecycle kind, or job/execution/actual result-or-failure category.
- A separate JSON copy of the selected provider's non-secret per-record options.

Actions:

- `continue`: the provider declines; continue native delivery.
- `accepted`: provider acknowledges durable custody, **not remote delivery receipt**.
  Optional opaque `external_key` is recorded. Replace suppresses both text and files;
  copy still permits native delivery. Core, not provider policy, owns copy/replace.
- `retry`: no acknowledgement. Exceptions, invalid responses, unavailable providers,
  an exhausted admission pool and deadline expiry all have this meaning.

The callback wait is two seconds, with at most four outstanding daemon workers.
ContextVars are copied into the worker, including the subscriber/job's bound profile
and secret scope. A timeout is **not cancellation**: a late callback can publish.
Providers must deduplicate the full original envelope, not mint an ID on retry.
SQLite contention has its own finite busy timeout; a blocked filesystem/fsync cannot
be made cancellable by a Python deadline.

## Delivery ownership

The boundary runs after warning policy, permitted-file filtering and resolved target/
transport authorization, before native text or files. Kanban uses the existing owning
subscriber runtime scope. Cron's external workers defer *before* invoking the provider;
the gateway's ordinary delivery function invokes it during actual replay. Both live
and standalone platform transport lanes share the same boundary.

Per-profile `<home>/report_delivery/lanes.db` uses FULL SQLite synchronization and
stores immutable intent, alternate disposition and independent native-lane state.
No journal is opened for missing/explicit-default settings. Records are intentionally
not automatically pruned: deleting the journal destroys replay evidence.

- **Replace retry:** Kanban rewinds without spending adapter drop counters. Cron
  keeps the durable worker queue pending with a minute retry backoff. Direct cron
  results, including no-agent script output and failure notices, get a durable
  `report:<execution>:<result|failure>` queue owner; admission failure remains an
  error, original output is retained, and queued/unverified status is visible.
- **Copy retry:** durable *core* journal custody is established before native delivery.
  Gateway housekeeping independently drains only pending copy alternates in each
  profile. A missing provider does not require re-sending native output. Copy retries
  are selected before applying the batch limit, so pending replace rows cannot starve
  them. Provider admission/outbox failure never counts as provider acceptance.
- Native lane transitions `pending -> sending -> sent`; a known successful native
  operation is never repeated on replay, even across a real subprocess restart.
  Only positive evidence of **no delivery** can reset the lane. For Kanban, an
  adapter must return `SendResult(success=False, definitely_not_sent=True)` with
  no message/continuation IDs, guaranteeing no chunk or internal attempt was
  accepted. Existing adapters do not opt in: their false results (including
  response loss, partial chunks and `retryable=True`) remain held in `sending`,
  rewind without subscriber-drop accounting, and require reconciliation. Error
  text or failure classification alone is never evidence of non-delivery.
  Native defaults without report routing retain historical retry behavior.
- Standalone `success=True` acknowledges text, not necessarily the whole report.
  Explicit `delivery_unconfirmed`, `media_delivered=False`, partial/uncertain
  delivery, and legacy media-loss diagnostics (`Failed to send media ...`,
  `MEDIA attachments were omitted ...`, or attachments `not delivered`) keep the
  native lane in `sending` and original cron queue content in reconciliation
  custody. They never authorize automatic text replay. Informational warnings,
  including successful long-message file fallback, are not media-loss evidence.
  New senders should use explicit receipt fields rather than invent warning prose.
- Opening a continuation thread is a native operation: opted-in jobs key admission
  on the stable configured destination first, and open a thread only after native
  permission. A replacement or replay of a known success opens no native thread.
- Cron records provider/copy custody as unverified until an external receipt exists.
  No remote receipt adapter is implemented here; a successful queue drain is not
  proof of remote Wallabag delivery.

Bot Chat diagnostics check the *destination* profile's warning policy before any
provider disclosure, and require a resolved canonical owner. Room destinations are
probed for the actual store/owner before disclosure. Local FIFO/Inbox targets have
no independent authorized outbound-report target in this version: an explicitly
selected alternate is refused/retained, not silently exported. Native defaults and
Kanban wake-only/non-push paths retain their historical behavior; report routing is
for passive report messages, not permission to replace an active wake turn.

## Identity, conflicts and crash windows

Kanban identity includes board, task, event sequence/kind and subscription route;
cron includes job, execution, result/failure category and resolved route. Profiles,
subscribers and threads do not deduplicate into each other. Missing stable identity
refuses alternate admission. A content/settings change under an existing key is a
conflict: original intent remains and the new attempt is retained for reconciliation,
not silently sent under a different key. In particular, changing task presentation or
removing files while retrying can create a retained conflict; retry must not substitute
new content for the original accepted intent.

There is deliberately **no exactly-once claim**. Process death after native handoff
but before the `sent` checkpoint is uncertain; the lane is held rather than blindly
re-sent. Death after durable provider enqueue but before core ACK is safe only when
the provider's stable-key admission is idempotent. Existing upstream provisional cursor
claims and at-most-once abandoned cron queue fencing retain their own crash windows.
Losing either the lane journal or the provider consumer's in-flight intent database is
unsafe. Filesystem/power-loss semantics beyond SQLite's FULL barrier were not fault-
injected; the restart tests cover process exit, not arbitrary hardware failure.

Changing settings to default rolls back **future** admission to native behavior; it
does not recall accepted external reports or erase independently admitted copy retries.
Reconcile old uncertain/pending intents before explicit replay or removal. Legacy
source/ident/kind keys require an operator-reviewed mapping for a sole authorized
alternate target. There is no automatic migration or live route change. Direct legacy
positional sweep/PR-review senders bypass this API and remain unchanged.

## Verification

Use the repository's `scripts/run_tests.sh` with a test interpreter:

```sh
HERMES_PYTHON="$PWD/.venv/bin/python" scripts/run_tests.sh \
 tests/agent/test_report_delivery_boundary.py \
 tests/cron/test_report_delivery_integration.py \
 tests/gateway/test_report_delivery_integration.py \
 tests/cron/test_delivery_queue.py tests/cron/test_warning_transport_contract.py -q
```

The settings commit adds
`tests/hermes_cli/test_report_delivery_settings_surfaces.py` to that command.
Tests use real core entry points and stores with fake transport edges, including
multi-target partial replay, per-subscriber IDs, deferred queue delivery, timeout/
late completion, blocked storage, source/destination warning policies, profile-bound
callbacks, continuation threads, real subprocess restart and death after native send.
The external plugin supplies a socket-denied core-to-provider-to-existing-consumer
probe using a FakeAPI, plus explicit-CLI and consumer ambiguity tests. No live sends,
installed plugin changes, deployment, release or patch removal are part of verification.
