"""Destination-neutral, profile-local report admission.

Acceptance is durable custody, never a remote receipt. Only opted-in records use
this journal. Providers must be idempotent on the complete immutable envelope:
a timed-out callback may still finish. Native in-flight rows are held, not replayed.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
import sqlite3
import threading
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from agent.provider_registry import ProviderRegistry
from hermes_constants import hermes_home_key


@dataclass(frozen=True)
class Attachment:
    name: str
    media_type: str
    id: int | None = None
    size: int | None = None


@dataclass(frozen=True)
class Summary:
    name: str
    text: str


@dataclass(frozen=True)
class ReportEnvelope:
    schema_version: int
    profile_home: str
    producer: str
    event_id: str
    target: tuple[tuple[str, str], ...]
    text: str
    attachments: tuple[Attachment, ...]
    diagnostic: bool
    attributes: tuple[tuple[str, str], ...] = ()
    summary: Summary | None = None
    handoff_excerpts: tuple[Summary, ...] = ()


@dataclass(frozen=True)
class Admission:
    action: Literal["continue", "accepted", "retry"]
    external_key: str | None = None


class ReportDeliveryProvider(ABC):
    """Trusted plugin admission of authorized DTO data without adapter or path access."""

    @property
    @abstractmethod
    def name(self) -> str: ...

    @abstractmethod
    def admit(self, envelope: ReportEnvelope, options: dict) -> Admission: ...


_registry = ProviderRegistry(
    label="Report delivery",
    provider_cls=ReportDeliveryProvider,
    logger=logging.getLogger(__name__),
)
register_provider = _registry.register
snapshot_registration = _registry.snapshot_registration
restore_registration = _registry.restore_registration
get_provider = _registry.get_provider
_reset_for_tests = _registry.reset_for_tests
ADMISSION_TIMEOUT = 2.0
_slots = threading.BoundedSemaphore(4)


class ReportDeliveryRetry(RuntimeError):
    """No acknowledgement: retain original event without adapter drop accounting."""


def validate_settings(value):
    if value is None:
        return {"mode": "default", "provider": "", "options": {}}
    if not isinstance(value, dict) or set(value) != {"mode", "provider", "options"}:
        raise ValueError("report_delivery requires mode, provider and options")
    mode, provider, options = value["mode"], value["provider"], value["options"]
    if mode not in ("default", "copy", "replace") or not isinstance(options, dict):
        raise ValueError("invalid report delivery mode/options")
    exclusive = options.get("exclusive", False)
    if type(exclusive) is not bool or (exclusive and mode != "replace"):
        raise ValueError("exclusive must be boolean and requires replace delivery")
    if not isinstance(provider, str) or (
        mode != "default" and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", provider)
    ):
        raise ValueError("invalid report delivery provider")
    if mode == "default" and (provider or options):
        raise ValueError("default delivery has no provider/options")
    try:
        raw = json.dumps(value, sort_keys=True, allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("options must be bounded JSON") from exc
    if len(raw.encode()) > 16384:
        raise ValueError("report delivery settings exceed 16 KiB")
    return json.loads(raw)


@dataclass(frozen=True)
class Ticket:
    action: Literal["native", "accepted", "retry"]
    key: str = ""
    home: str = ""
    # True once the lane intent is durably committed. A "retry" answer may only
    # claim retained custody when this is set; without it the caller must report
    # an explicit admission failure instead of a false "pending".
    persisted: bool = False


@contextmanager
def _db(home):
    from hermes_cli.sqlite_util import open_db

    path = Path(home) / "report_delivery" / "lanes.db"
    conn = open_db(path, db_label="report delivery", synchronous_full=True)
    path.chmod(0o600)
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS lanes (
          key TEXT PRIMARY KEY, payload TEXT NOT NULL, settings TEXT NOT NULL,
          alternate TEXT NOT NULL DEFAULT 'pending', native TEXT NOT NULL DEFAULT 'pending',
          external_key TEXT, due REAL NOT NULL DEFAULT 0)""")
        conn.commit()
        yield conn
        conn.commit()
    finally:
        conn.close()


def _bounded(provider, envelope, options):
    if provider is None or not _slots.acquire(blocking=False):
        return Admission("retry")
    done = threading.Event()
    result = []

    def run():
        try:
            result.append(provider.admit(envelope, options))
        except BaseException:
            # Isolate even a provider's SystemExit inside its bounded worker.
            result.append(Admission("retry"))
        finally:
            _slots.release()
            done.set()

    threading.Thread(
        target=contextvars.copy_context().run,
        args=(run,),
        daemon=True,
        name="report-admission",
    ).start()
    if not done.wait(ADMISSION_TIMEOUT):
        return Admission("retry")
    answer = result[0]
    if not isinstance(answer, Admission) or answer.action not in (
        "continue",
        "accepted",
        "retry",
    ):
        return Admission("retry")
    if answer.external_key is not None and (
        not isinstance(answer.external_key, str) or len(answer.external_key) > 4096
    ):
        return Admission("retry")
    return answer


def _payload(envelope):
    # Omit absent additions: old pending lane bytes remain replay-compatible.
    data = asdict(envelope)
    if data["summary"] is None:
        del data["summary"]
    if not data["handoff_excerpts"]:
        del data["handoff_excerpts"]
    for item in data["attachments"]:
        for key in ("id", "size"):
            if item[key] is None:
                del item[key]
    return json.dumps(data, sort_keys=True, allow_nan=False)


def _envelope(payload):
    data = json.loads(payload)
    data["target"] = tuple(tuple(pair) for pair in data["target"])
    data["attributes"] = tuple(tuple(pair) for pair in data.get("attributes", ()))
    data["attachments"] = tuple(Attachment(**item) for item in data["attachments"])
    if data.get("summary") is not None:
        data["summary"] = Summary(**data["summary"])
    data["handoff_excerpts"] = tuple(Summary(**item) for item in data.get("handoff_excerpts", ()))
    return ReportEnvelope(**data)


def _sibling_lane(conn, key, predicate):
    return conn.execute(f"""SELECT 1 FROM lanes AS sibling JOIN lanes AS current
        ON sibling.key <> current.key
        AND json_extract(sibling.payload, '$.producer') = json_extract(current.payload, '$.producer')
        AND json_extract(sibling.payload, '$.event_id') = json_extract(current.payload, '$.event_id')
        WHERE current.key = ? AND ({predicate}) LIMIT 1""", (key,)).fetchone()


def _attempt(home, key, payload, settings):
    provider = _registry.snapshot_registration(settings["provider"], scope=home)
    envelope = _envelope(payload)
    exclusive = settings["options"].get("exclusive", False)
    if exclusive:
        if provider is None:
            return Admission("retry")
        with _db(home) as conn:
            conn.execute("BEGIN IMMEDIATE")
            # An accepted sibling is a possible prior delivery even when no external
            # key was recorded, so test the mode alone: `external_key <> ''` is
            # NULL-propagating and would let a keyless accept slip past the guard.
            if _sibling_lane(conn, key, """sibling.native IN ('sending','sent')
                OR sibling.alternate = 'reconcile'
                OR (sibling.alternate = 'accepted'
                    AND json_extract(sibling.settings, '$.mode') = 'replace')"""):
                return Admission("retry")
            if not conn.execute("UPDATE lanes SET alternate='reconcile' WHERE key=? AND alternate='pending' AND native='pending'", (key,)).rowcount:
                return Admission("retry")
    answer = _bounded(provider, envelope, settings["options"])
    if exclusive and (answer.action != "accepted" or not answer.external_key):
        return Admission("retry")
    if answer.action != "retry":
        with _db(home) as conn:
            conn.execute("UPDATE lanes SET alternate=?, external_key=? WHERE key=? AND alternate=?",
                         (answer.action, answer.external_key, key, "reconcile" if exclusive else "pending"))
    return answer


def prepare(settings, envelope: ReportEnvelope) -> Ticket:
    """Persist immutable intent before plugin/native I/O. Failure never authorizes fallback.

    Copy admits independent retry custody in this core journal, then permits native
    delivery even if its plugin is unavailable. Replace retains the caller on retry.
    """
    persisted = False
    try:
        settings = validate_settings(settings)
        if settings["mode"] == "default":
            return Ticket("native")
        if not envelope.event_id or envelope.schema_version != 1 or not envelope.target:
            return Ticket("retry")
        home = hermes_home_key(envelope.profile_home)
        # Callers must bind this profile; do not grant a provider arbitrary homes.
        if home != hermes_home_key():
            return Ticket("retry")
        payload = _payload(envelope)
        if len(payload.encode()) > 2 * 1024 * 1024:
            return Ticket("retry")
        identity = [home, envelope.producer, envelope.event_id, envelope.target]
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        config = json.dumps(settings, sort_keys=True)
        with _db(home) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO lanes(key,payload,settings) VALUES (?,?,?)",
                (key, payload, config),
            )
            if settings["options"].get("exclusive"):
                legacy = {**settings, "options": {k: v for k, v in settings["options"].items() if k != "exclusive"}}
                conn.execute("UPDATE lanes SET settings=? WHERE key=? AND payload=? AND settings=? AND native='pending' AND NOT (alternate='accepted' AND COALESCE(external_key,'')<>'')",
                             (config, key, payload, json.dumps(legacy, sort_keys=True)))
            row = conn.execute(
                "SELECT payload,settings,alternate FROM lanes WHERE key=?", (key,)
            ).fetchone()
        # The lane intent is durable from here on, before any plugin/native I/O:
        # every later "retry" answer has real custody to point at.
        persisted = True
        if row[0] != payload or row[1] != config:
            return Ticket(
                "retry", key, home, True
            )  # conflict: retain both producer and old intent
        alternate = row[2]
        if alternate == "pending":
            alternate = _attempt(home, key, payload, settings).action
        action = (
            "native"
            if settings["mode"] == "copy" or (alternate == "continue" and not settings["options"].get("exclusive"))
            else "accepted"
            if alternate == "accepted"
            else "retry"
        )
        return Ticket(action, key, home, True)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return Ticket("retry", persisted=persisted)


def start_native(ticket: Ticket) -> bool:
    """Claim native lane. False = already known success; uncertain sends are held."""
    if not ticket.key:
        return True
    with _db(ticket.home) as conn:
        conn.execute("BEGIN IMMEDIATE")
        state, exclusive = conn.execute(
            "SELECT native, json_extract(settings, '$.options.exclusive') FROM lanes WHERE key=?",
            (ticket.key,),
        ).fetchone()
        if state == "sent":
            return False
        if exclusive or state != "pending" or _sibling_lane(conn, ticket.key, """sibling.alternate = 'reconcile'
            OR (sibling.alternate = 'accepted' AND json_extract(sibling.settings, '$.options.exclusive') = 1)"""):
            raise ReportDeliveryRetry(
                "Native report delivery outcome uncertain; reconciliation required"
            )
        conn.execute("UPDATE lanes SET native='sending' WHERE key=?", (ticket.key,))
    return True


def finish_native(ticket: Ticket, *, failed=False):
    """Checkpoint success, or reset ONLY on positive evidence nothing was sent.

    A false adapter result/exception/retryable flag is not such evidence. Leave
    ambiguous lanes in ``sending`` so subsequent attempts require reconciliation.
    """
    if ticket.key:
        with _db(ticket.home) as conn:
            conn.execute(
                "UPDATE lanes SET native=? WHERE key=?",
                ("pending" if failed else "sent", ticket.key),
            )


def drain_pending(*, home=None, limit=20):
    """Retry ONLY the independent alternate copy lane. Never invokes native sends.

    Gateway housekeeping binds each served profile before invoking this function.
    Pending replace events remain owned by their original cursor/cron queue.
    """
    import time

    home = hermes_home_key(home)
    if (
        home != hermes_home_key()
        or not (Path(home) / "report_delivery" / "lanes.db").exists()
    ):
        return 0
    with _db(home) as conn:
        rows = conn.execute(
            "SELECT key,payload,settings FROM lanes WHERE alternate='pending' AND due<=? "
            "AND json_extract(settings, '$.mode')='copy' ORDER BY due,key LIMIT ?",
            (time.time(), limit),
        ).fetchall()
    count = 0
    for key, payload, config in rows:
        settings = json.loads(config)
        if settings["mode"] != "copy":
            continue
        # Backoff before callback so retries also remain bounded on process death.
        with _db(home) as conn:
            conn.execute("UPDATE lanes SET due=? WHERE key=?", (time.time() + 60, key))
        _attempt(home, key, payload, settings)
        count += 1
    return count


def make_envelope(
    producer, event_id, target, text, paths=(), *, diagnostic=False, attributes=None,
    attachment_details=None, summary=None, handoff_excerpts=()
):
    """Build the public DTO only after callers have authorized targets and paths."""
    import mimetypes
    from agent.redact import redact_sensitive_text

    attachments = tuple(
        Attachment(
            redact_sensitive_text(Path(path).name, force=True),
            mimetypes.guess_type(str(path))[0] or "application/octet-stream",
            **(attachment_details or {}).get(str(path), {}),
        )
        for path in paths[:20]
    )
    names = {a.name for a in attachments}
    return ReportEnvelope(
        1,
        hermes_home_key(),
        producer,
        event_id,
        tuple(sorted((str(k), str(v or "")) for k, v in target.items())),
        redact_sensitive_text(text, force=True, redact_url_credentials=True),
        attachments,
        diagnostic,
        tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items())),
        Summary(
            redact_sensitive_text(summary.name, force=True, redact_url_credentials=True),
            redact_sensitive_text(summary.text[:1512], force=True, redact_url_credentials=True),
        ) if summary is not None and summary.name in names else None,
        tuple(item for item in handoff_excerpts if item.name in names),
    )
