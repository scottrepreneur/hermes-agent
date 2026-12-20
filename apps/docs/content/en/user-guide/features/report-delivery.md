---
title: Per-record report delivery
description: Select default, copy or replace routing on individual cron jobs and Kanban subscriptions.
---

# Per-record report delivery settings

Cron jobs and Kanban notification subscriptions may opt into a registered report-delivery provider. These settings do not change the job's schedule, the subscription's native destination, or its notify/wake mode.

```json
{"mode":"copy","provider":"my-provider","options":{"folder":"Reports"}}
```

- `default`: native delivery only; `provider` must be `""` and `options` must be `{}`.
- `copy`: retain native delivery and send a copy through the provider.
- `replace`: use the provider instead of the native report message.
- `provider`: registered provider identifier, required and nonempty for copy/replace.
- `options`: bounded JSON object of provider-specific **non-secret settings**. Configure credentials through the provider's environment/configuration, never these persisted settings. Settings validation does not install, load, or contact a provider.

Omitting `report_delivery` preserves existing settings on edits; old records are not migrated. JSON `null` or `{"mode":"default","provider":"","options":{}}` restores native delivery. An invalid settings update is rejected before saving other changes in that update.

## Cron

```sh
hermes cron create 'every 2h' 'Prepare a report' --paused \
  --report-delivery '{"mode":"copy","provider":"my-provider","options":{"folder":"Reports"}}'
hermes cron edit JOB_ID --report-delivery '{"mode":"replace","provider":"my-provider","options":{}}'
hermes cron list --all
hermes cron edit JOB_ID --report-delivery null
```

The `cronjob_manage` tool exposes the named `report_delivery` object on `create` and `update`; `list` and returned job records include saved settings. Native jobs without saved settings retain their existing output shape. CLI create/edit acknowledgements and list output show saved settings.

Storage: the cron job JSON record has a top-level `report_delivery` key.

## Kanban subscriptions

Re-subscribe to the same task/platform/chat/thread tuple to edit its settings without removing routing metadata or resetting its event cursor:

```sh
hermes kanban notify-subscribe TASK_ID --platform telegram --chat-id CHAT_ID \
  --report-delivery '{"mode":"copy","provider":"my-provider","options":{"folder":"Reports"}}'
hermes kanban notify-list TASK_ID --json
hermes kanban notify-subscribe TASK_ID --platform telegram --chat-id CHAT_ID \
  --report-delivery null
```

Supply the same `--thread-id` when editing a thread subscription. Different destination tuples have independent settings. `notify-list` displays saved settings in both text and JSON output.

Subscription management deliberately remains a CLI surface; no new always-advertised model tool is added. Existing callers can use the subscription API with the same named settings.

Storage: subscription settings live at `subscription["delivery_metadata"]["report_delivery"]`; other metadata remains scalar-only, as before. No database schema migration is needed. Delivery/wake policy remains separate in `delivery_mode`.
See [provider semantics and crash/retry limits](/docs/developer-guide/report-delivery) before enabling a provider. No live migration or patch removal is authorized by this implementation.
