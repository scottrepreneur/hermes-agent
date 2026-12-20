"""Cron adaptation of the destination-neutral report provider API.

Policy/identity preparation only; transport and cursor ownership remain in cron.
"""

import hashlib
import logging
import sqlite3
from typing import Any, Optional
from agent import report_delivery as reports

logger = logging.getLogger(__name__)

def _report_occurrence(job, text):
    """Stable identity for one cron occurrence, following the legacy cron contract.

    Identity sources, in order: execution_id, scheduled_instant, next_run_at.
    Occurrences with none of these (preflight/incident alarms) fall back to a
    content-derived incident identity hashed over the already-redacted delivery
    text: repeat instances of the same alarm stay one occurrence, a changed
    alarm gets a fresh identity, and redelivery of one occurrence stays
    idempotent. Only these legacy sources are read; consulting any other key
    would diverge from the legacy identity of the same occurrence.
    """
    identity = (
        job.get("execution_id")
        or job.get("scheduled_instant")
        or job.get("next_run_at")
    )
    if identity:
        return str(identity)
    return "incident-" + hashlib.sha256(text.encode("utf-8")).hexdigest()

def _report_special_target_preflight(target, for_failure):
    """No report disclosure before the internal destination's own read-only checks.

    Native-only jobs keep their existing checks. Local FIFO and Inbox are not
    report destinations yet: they have no independently authorized outbound target.
    """
    from hermes_constants import get_hermes_home
    from cron.scheduler_delivery import (
        BOT_CHAT_PLATFORM,
        BOT_CHAT_POLICY_PLATFORM,
        ROOM_PLATFORM,
    )

    if target["platform"] == BOT_CHAT_PLATFORM:
        from hermes_cli.profiles import get_profile_dir, profile_exists
        from hermes_cli.config_effective import load_user_config_effective
        from gateway.warning_notifications import warning_notifications_enabled
        from bots.live_delivery import find_canonical_live_owner

        profile = target["chat_id"]
        if profile and not profile_exists(profile):
            return "refused"
        home = get_profile_dir(profile) if profile else get_hermes_home()
        if for_failure and not warning_notifications_enabled(
            BOT_CHAT_POLICY_PLATFORM, load_user_config_effective(home / "config.yaml")
        ):
            return "suppressed"
        return "allowed" if find_canonical_live_owner(home) is not None else "refused"
    if target["platform"] == ROOM_PLATFORM:
        from cron.scheduler_delivery_room import _ROOM_TOKEN_RE, _find_room_store
        from hermes_cli.profiles import profile_exists

        match = _ROOM_TOKEN_RE.fullmatch(target["chat_id"])
        if match is None:
            return "refused"
        profile = match.group("profile")
        if profile and not profile_exists(profile):
            return "refused"
        return (
            "allowed" if _find_room_store(match.group("room"), profile) else "refused"
        )
    return "refused"

def _report_delivery_ticket(
    job, target, text, media_files, for_failure, errors, unverified
):
    settings = job.get("report_delivery")
    if not settings or settings.get("mode") == "default":
        return reports.Ticket("native")
    # Legacy identity contract (execution_id -> scheduled_instant -> next_run_at,
    # then a stable content-derived incident identity) so every occurrence gets a
    # non-empty custody key, not just runs with an execution id.
    occurrence = _report_occurrence(job, text)
    job["_report_delivery_occurrence"] = occurrence
    event_id = f"{job['id']}:{occurrence}:{'failure' if for_failure else 'result'}"
    canonical = {
        key: target.get(key) or ""
        for key in (
            "platform",
            "chat_id",
            "thread_id",
            "scope_id",
            "user_id",
            "user_id_alt",
            "transport",
        )
    }
    envelope = reports.make_envelope(
        "cron",
        event_id,
        canonical,
        text,
        [path for path, _ in media_files],
        diagnostic=for_failure,
        attributes={
            "job_id": job["id"],
            "execution_id": str(job.get("execution_id") or ""),
            "scheduled_instant": str(job.get("scheduled_instant") or ""),
            "next_run_at": str(job.get("next_run_at") or ""),
            "kind": "failure" if for_failure else "report",
        },
    )
    ticket = reports.prepare(settings, envelope)
    if settings.get("mode") == "copy":
        unverified.append("report copy custody (remote receipt pending)")
    if ticket.action == "native":
        try:
            if not reports.start_native(ticket):
                return reports.Ticket("accepted", ticket.key, ticket.home)
        except reports.ReportDeliveryRetry:
            ticket = reports.Ticket("retry", ticket.key, ticket.home, ticket.persisted)
    if ticket.action == "retry":
        job["_report_delivery_retry"] = True
        job["_report_delivery_persisted"] = ticket.persisted
        errors.append(
            "Report admission pending; original output retained"
            if ticket.persisted
            else "Report admission failed; no durable report custody committed"
        )
    elif ticket.action == "accepted":
        unverified.append("report provider custody (remote receipt pending)")
    return ticket

def _deliver_native_report(t, ticket, text, media, errors, unverified):
    """Checkpoint only full success; retain uncertain sends without replay/fallback."""
    from cron import scheduler_delivery as sd

    t.report_native_state = "uncertain" if t.live_adapter_ready else "none"
    target_errors = []
    delivered = False
    try:
        if t.live_adapter_ready:
            delivered = sd._deliver_via_live_adapter(
                t, text, media, target_errors=target_errors,
                delivery_errors=errors, unverified_targets=unverified)
        if not delivered and t.report_native_state == "none":
            t.report_native_state = "uncertain"
            delivered = bool(sd._deliver_standalone(t, text, media, target_errors, errors))
        elif not delivered:
            errors.extend(target_errors)
    except Exception:
        # A raised call is not proof that no chunk reached the remote target.
        t.report_native_state = "uncertain"
    if t.report_native_state == "delivered":
        reports.finish_native(ticket)
    else:
        if t.report_native_state == "none" and not delivered:
            reports.finish_native(ticket, failed=True)
        t.job["_report_delivery_retry"] = True
        t.job["_report_delivery_persisted"] = True
        errors.append("Native report pending; reconciliation required" if t.report_native_state != "none"
                      else "Native report not sent; retry retained")
    return bool(delivered)

def _retain_report_retry(
    job, content, for_failure, delivery_errors, unverified_targets
):
    # Retry custody follows the same occurrence identity as admission, so a
    # no-execution occurrence keeps its original output queued instead of
    # reporting pending with nothing retained.
    identity = job.get("execution_id") or job.get("_report_delivery_occurrence")
    if (
        job.get("_report_delivery_retry")
        and identity
        and not job.get("_report_delivery_replay")
    ):
        from cron.delivery_queue import enqueue

        # enqueue is idempotent, including while drain owns this same row. The full
        # original is retained; target journals prevent replay of known native success.
        try:
            # Execution IDs already identify runs globally: preserve their existing
            # queue/tombstone keys. Fallback instants and incident hashes are only
            # unique within a job, just like the admission event_id above.
            retry_identity = (
                identity if job.get("execution_id") else f"{job['id']}:{identity}"
            )
            retry_id = f"report:{retry_identity}:{'failure' if for_failure else 'result'}"
            enqueue(retry_id, job, content, for_failure=for_failure)
            job["_report_delivery_queue_key"] = retry_id
            unverified_targets.append(
                "report admission pending (original output queued)"
            )
        except (OSError, sqlite3.Error):
            delivery_errors.append(
                "Could not queue report retry; output remains in report journal"
                if job.get("_report_delivery_persisted")
                else "Could not queue report retry; no durable custody remains"
            )
