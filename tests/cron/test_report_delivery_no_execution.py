"""Cron report identity for occurrences without an execution id.

Regression coverage for the legacy identity contract: execution_id ->
scheduled_instant -> next_run_at, then a stable content-derived incident
identity. Also pins the custody truthfulness rule: a "pending" admission
answer may only claim retained output when the lane intent is durably
committed; a persistence failure must surface as an explicit failure.
"""

import hashlib
import json
import sqlite3
import subprocess
import sys
from unittest.mock import patch

import pytest

from agent import report_delivery as rd
from cron import delivery_queue
from cron.report_delivery import (
    _report_delivery_ticket,
    _report_occurrence,
    _retain_report_retry,
)


@pytest.fixture(autouse=True)
def scoped_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", tmp_path / "deliveries.db")
    rd._reset_for_tests()
    yield
    rd._reset_for_tests()


class Provider(rd.ReportDeliveryProvider):
    name = "fake-cron"

    def __init__(self, action="accepted"):
        self.action = action
        self.calls = []

    def admit(self, envelope, options):
        self.calls.append((envelope, options))
        return rd.Admission(self.action, "fixture-custody")


def settings(mode="replace"):
    return {"mode": mode, "provider": "fake-cron", "options": {}}


def job(**extra):
    return dict(
        id="synthetic-job",
        deliver="discord:synthetic",
        report_delivery=settings(),
        **extra,
    )


TARGET = {
    "platform": "discord",
    "chat_id": "synthetic",
    "thread_id": "",
    "scope_id": "",
    "user_id": "",
    "user_id_alt": "",
    "transport": "native",
}


def ticket_for(j, text="Synthetic report", for_failure=False):
    errors, unverified = [], []
    ticket = _report_delivery_ticket(
        j, TARGET, text, [], for_failure, errors, unverified
    )
    return ticket, errors, unverified


# --- _report_occurrence: legacy identity chain ------------------------------


@pytest.mark.parametrize("for_failure", [False, True])
@pytest.mark.parametrize("source", ["scheduled_instant", "next_run_at", "incident"])
@pytest.mark.parametrize("platform", ["bot-chat", "room", "local", "inbox"])
def test_refused_target_retains_original_before_admission(tmp_path, monkeypatch, source, platform, for_failure):
    from cron import scheduler_delivery as sd, scheduler
    from gateway.config import GatewayConfig

    provider = Provider()
    rd.register_provider(provider, scope=str(tmp_path))
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: GatewayConfig())
    monkeypatch.setattr(sd, "_resolve_delivery_targets", lambda *a, **k: [{"platform": platform, "chat_id": "synthetic"}])
    monkeypatch.setattr(sd, "_report_special_target_preflight", lambda *a: "refused")
    monkeypatch.setattr("cron.jobs.update_job", lambda *a, **k: None)
    j = job(**({source: "2026-01-01T00:00:00Z"} if source != "incident" else {}))
    original = "Original report bytes\n\nwith formatting"
    error = sd._deliver_result(j, original, for_failure=for_failure)
    assert "not authorized/resolved" in error
    key = j["_report_delivery_queue_key"]
    row = delivery_queue.get_status(key)
    assert row["status"] == "pending" and row["content"] == original
    assert bool(row["for_failure"]) is for_failure
    assert json.loads(row["job_json"])["id"] == j["id"]
    assert not provider.calls
    assert not (tmp_path / "report_delivery/lanes.db").exists()
    assert scheduler.drain_delivery_queue({}, None) == 1
    row = delivery_queue.get_status(key)
    assert row["status"] == "pending" and row["content"] == original
    assert not provider.calls


def test_refused_target_queue_failure_never_claims_retained(tmp_path, monkeypatch):
    from cron import scheduler_delivery as sd
    from gateway.config import GatewayConfig

    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: GatewayConfig())
    monkeypatch.setattr(sd, "_resolve_delivery_targets", lambda *a, **k: [{"platform": "bot-chat", "chat_id": "synthetic"}])
    monkeypatch.setattr(sd, "_report_special_target_preflight", lambda *a: "refused")
    monkeypatch.setattr(delivery_queue, "enqueue", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("readonly")))
    monkeypatch.setattr("cron.jobs.update_job", lambda *a, **k: None)
    error = sd._deliver_result(job(scheduled_instant="2026-01-01T00:00:00Z"), "Original")
    assert "no durable custody remains" in error
    assert "output retained" not in error


def test_execution_id_wins():
    j = job(execution_id="run-7", scheduled_instant="2026-01-01T00:00:00Z")
    assert _report_occurrence(j, "text") == "run-7"


def test_scheduled_instant_before_next_run_at():
    j = job(scheduled_instant="2026-01-01T00:00:00Z", next_run_at="2026-01-02T00:00:00Z")
    assert _report_occurrence(j, "text") == "2026-01-01T00:00:00Z"


def test_next_run_at_when_no_execution_or_instant():
    j = job(next_run_at="2026-01-02T00:00:00Z")
    assert _report_occurrence(j, "text") == "2026-01-02T00:00:00Z"


def test_incident_fallback_is_stable_and_content_derived():
    j = job()
    text = "Synthetic alarm body"
    expected = "incident-" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert _report_occurrence(j, text) == expected
    # Repeat instances of the same alarm are one occurrence.
    assert _report_occurrence(job(), text) == expected
    # A changed alarm gets a fresh identity.
    assert _report_occurrence(job(), text + " changed") != expected


def test_empty_string_sources_fall_through():
    j = job(execution_id="", scheduled_instant="", next_run_at="")
    assert _report_occurrence(j, "text").startswith("incident-")


# --- _report_delivery_ticket: custody keys for every occurrence -------------


def test_no_execution_gets_nonempty_event_id_and_extended_attributes():
    provider = Provider()
    rd.register_provider(provider, scope=str(rd.hermes_home_key()))
    j = job(scheduled_instant="2026-01-01T00:00:00Z")
    ticket, errors, _ = ticket_for(j)
    assert ticket.action == "accepted"
    assert not errors
    envelope = provider.calls[0][0]
    assert envelope.event_id == (
        "synthetic-job:2026-01-01T00:00:00Z:result"
    )
    attrs = dict(envelope.attributes)
    assert attrs["job_id"] == "synthetic-job"
    assert attrs["execution_id"] == ""
    assert attrs["scheduled_instant"] == "2026-01-01T00:00:00Z"
    assert attrs["next_run_at"] == ""
    assert attrs["kind"] == "report"
    # The occurrence is stored for retry custody.
    assert j["_report_delivery_occurrence"] == "2026-01-01T00:00:00Z"


def test_execution_id_event_id_unchanged():
    provider = Provider()
    rd.register_provider(provider, scope=str(rd.hermes_home_key()))
    j = job(execution_id="run-7")
    ticket_for(j)
    assert provider.calls[0][0].event_id == "synthetic-job:run-7:result"


def test_incident_occurrence_event_id_is_content_derived():
    provider = Provider()
    rd.register_provider(provider, scope=str(rd.hermes_home_key()))
    text = "Synthetic alarm body"
    expected = "incident-" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    j = job()
    ticket_for(j, text, for_failure=True)
    assert provider.calls[0][0].event_id == f"synthetic-job:{expected}:failure"


def test_distinct_occurrences_get_distinct_custody_keys():
    provider = Provider()
    rd.register_provider(provider, scope=str(rd.hermes_home_key()))
    first = job(scheduled_instant="2026-01-01T00:00:00Z")
    second = job(scheduled_instant="2026-01-02T00:00:00Z")
    first_ticket, _, _ = ticket_for(first)
    second_ticket, _, _ = ticket_for(second)
    assert first_ticket.key != second_ticket.key


def test_repeated_delivery_of_one_occurrence_is_idempotent():
    provider = Provider()
    rd.register_provider(provider, scope=str(rd.hermes_home_key()))
    j = job(next_run_at="2026-01-02T00:00:00Z")
    first, _, _ = ticket_for(j)
    second, _, _ = ticket_for(dict(j))
    assert first.key == second.key
    assert first.action == second.action == "accepted"
    # The provider saw the occurrence only once; the lane row deduplicates.
    assert len(provider.calls) == 1


def test_pending_retry_only_when_custody_committed():
    provider = Provider(action="retry")
    rd.register_provider(provider, scope=str(rd.hermes_home_key()))
    j = job(scheduled_instant="2026-01-01T00:00:00Z")
    ticket, errors, _ = ticket_for(j)
    assert ticket.action == "retry"
    assert ticket.persisted is True
    assert j["_report_delivery_retry"] is True
    assert j["_report_delivery_persisted"] is True
    assert errors == ["Report admission pending; original output retained"]
    # The lane intent really is committed.
    home = rd.hermes_home_key()
    with sqlite3.connect(f"{home}/report_delivery/lanes.db") as db:
        assert db.execute("SELECT count(*) FROM lanes").fetchone()[0] == 1


def test_persistence_failure_is_explicit_not_pending():
    provider = Provider(action="retry")
    rd.register_provider(provider, scope=str(rd.hermes_home_key()))
    j = job(scheduled_instant="2026-01-01T00:00:00Z")
    with patch.object(rd, "_db", side_effect=sqlite3.OperationalError("readonly")):
        ticket, errors, _ = ticket_for(j)
    assert ticket.action == "retry"
    assert ticket.persisted is False
    assert j["_report_delivery_retry"] is True
    assert j["_report_delivery_persisted"] is False
    assert errors == [
        "Report admission failed; no durable report custody committed"
    ]


def test_persistence_failure_never_falls_back_to_native():
    j = job(scheduled_instant="2026-01-01T00:00:00Z")
    with patch.object(rd, "_db", side_effect=sqlite3.OperationalError("readonly")):
        ticket, errors, _ = ticket_for(j)
    assert ticket.action == "retry"
    assert "failed" in errors[0].lower()


# --- _retain_report_retry: queue custody without an execution id ------------


@pytest.mark.parametrize("for_failure", [False, True])
@pytest.mark.parametrize("source", ["scheduled_instant", "next_run_at", "incident"])
@pytest.mark.parametrize("persisted", [False, True])
def test_fallback_retry_custody_is_job_scoped(source, for_failure, persisted):
    provider = Provider(action="retry")
    rd.register_provider(provider, scope=str(rd.hermes_home_key()))
    queued = []
    for job_id in ("synthetic-job-A", "synthetic-job-B"):
        j = job(**({source: "2026-01-01T00:00:00Z"} if source != "incident" else {}))
        j["id"] = job_id
        # Equal incident text deliberately yields equal fallback occurrences.
        text = "Synthetic identical alarm" if source == "incident" else f"Original {job_id}"
        if persisted:
            ticket, errors, unverified = ticket_for(j, text, for_failure)
        else:
            with patch.object(rd, "_db", side_effect=sqlite3.OperationalError("readonly")):
                ticket, errors, unverified = ticket_for(j, text, for_failure)
        assert ticket.action == "retry"
        assert ticket.persisted is persisted
        assert j["_report_delivery_persisted"] is persisted
        errors.clear()
        _retain_report_retry(j, text, for_failure, errors, unverified)
        assert not errors
        assert "report admission pending (original output queued)" in unverified
        queued.append((j, text))

    first, second = queued
    assert first[0]["_report_delivery_occurrence"] == second[0]["_report_delivery_occurrence"]
    assert first[0]["_report_delivery_queue_key"] != second[0]["_report_delivery_queue_key"]
    for j, text in queued:
        key = j["_report_delivery_queue_key"]
        row = delivery_queue.get_status(key)
        assert row["status"] == "pending"
        assert row["content"] == text
        assert json.loads(row["job_json"])["id"] == j["id"]
        assert bool(row["for_failure"]) is for_failure
        # Retry of the same occurrence is still idempotent and preserves bytes.
        _retain_report_retry(dict(j), text, for_failure, [], [])
    with sqlite3.connect(delivery_queue.DELIVERY_DB) as db:
        assert db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 2


def test_retry_custody_uses_occurrence_identity():
    j = job(scheduled_instant="2026-01-01T00:00:00Z")
    j["_report_delivery_retry"] = True
    j["_report_delivery_occurrence"] = "2026-01-01T00:00:00Z"
    j["_report_delivery_persisted"] = True
    errors, unverified = [], []
    _retain_report_retry(j, "Synthetic report", False, errors, unverified)
    assert j["_report_delivery_queue_key"] == (
        "report:synthetic-job:2026-01-01T00:00:00Z:result"
    )
    assert errors == []
    status = delivery_queue.get_status("report:synthetic-job:2026-01-01T00:00:00Z:result")
    assert status is not None
    assert status["status"] == "pending"
    assert "report admission pending (original output queued)" in unverified


def test_retry_custody_incident_identity():
    text = "Synthetic alarm body"
    expected = "incident-" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    j = job()
    j["_report_delivery_retry"] = True
    j["_report_delivery_occurrence"] = expected
    j["_report_delivery_persisted"] = True
    errors, unverified = [], []
    _retain_report_retry(j, text, True, errors, unverified)
    retry_id = f"report:synthetic-job:{expected}:failure"
    assert j["_report_delivery_queue_key"] == retry_id
    assert delivery_queue.get_status(retry_id) is not None


@pytest.mark.parametrize("for_failure", [False, True])
def test_execution_id_retry_key_unchanged(for_failure):
    j = job(execution_id="run-7", scheduled_instant="different-fallback")
    j["_report_delivery_retry"] = True
    j["_report_delivery_occurrence"] = "run-7"
    j["_report_delivery_persisted"] = True
    errors, unverified = [], []
    kind = "failure" if for_failure else "result"
    key = f"report:run-7:{kind}"
    # A queue row from the previous producer must be reused, not renamed.
    delivery_queue.enqueue(key, j, "Synthetic original", for_failure=for_failure)
    _retain_report_retry(j, "Synthetic report", for_failure, errors, unverified)
    assert j["_report_delivery_queue_key"] == key
    assert delivery_queue.get_status(key)["content"] == "Synthetic original"
    assert delivery_queue.claim_next(execution_id=key)
    with patch.object(delivery_queue, "MAX_TERMINAL_DELIVERIES", 0):
        assert delivery_queue._finish(key, error=None)
    _retain_report_retry(j, "Synthetic report", for_failure, [], [])
    assert delivery_queue.get_status(key)["status"] == "delivered"
    with sqlite3.connect(delivery_queue.DELIVERY_DB) as db:
        assert db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
        assert db.execute("SELECT execution_id FROM delivery_tombstones").fetchall() == [(key,)]


def test_replay_does_not_requeue():
    j = job(scheduled_instant="2026-01-01T00:00:00Z")
    j["_report_delivery_retry"] = True
    j["_report_delivery_occurrence"] = "2026-01-01T00:00:00Z"
    j["_report_delivery_replay"] = True
    errors, unverified = [], []
    _retain_report_retry(j, "Synthetic report", False, errors, unverified)
    assert "_report_delivery_queue_key" not in j
    assert delivery_queue.get_status("report:synthetic-job:2026-01-01T00:00:00Z:result") is None


# Fresh interpreters exercise the real SQLite queue/drain, not module reloads.
# Only the provider, send callback and job outcome bookkeeping are synthetic.
_RESTART_QUEUE = r'''
import json, sqlite3, sys
from pathlib import Path
from unittest.mock import patch
from agent import report_delivery as rd
from cron import delivery_queue as q
from cron.report_delivery import _report_delivery_ticket, _retain_report_retry

root, phase, source, failure = sys.argv[1:]
root = Path(root)
for_failure = failure == "True"
q.DELIVERY_DB = root / "restart.db"
q.MAX_TERMINAL_DELIVERIES = 0
receipt_path = root / "fake-receipts.json"
receipts = json.loads(receipt_path.read_text()) if receipt_path.exists() else []
class Provider(rd.ReportDeliveryProvider):
    name = "fake-cron"
    def admit(self, envelope, options):
        if phase == "retry":
            return rd.Admission("retry", "synthetic-custody")
        receipts.append([envelope.event_id, envelope.text])
        return rd.Admission("accepted", "synthetic-custody")
rd.register_provider(Provider(), scope=str(rd.hermes_home_key()))
target = {"platform": "discord", "chat_id": "synthetic", "transport": "native"}

def retain(j, text):
    errors, unverified = [], []
    with patch.object(rd, "_db", side_effect=sqlite3.OperationalError("readonly")):
        ticket = _report_delivery_ticket(j, target, text, [], for_failure, errors, unverified)
    assert ticket.action == "retry" and not ticket.persisted
    errors.clear()
    _retain_report_retry(j, text, for_failure, errors, unverified)
    assert not errors
    return j["_report_delivery_queue_key"]

jobs = []
for suffix in ("A", "B"):
    j = {"id": "synthetic-job-" + suffix,
         "report_delivery": {"mode": "replace", "provider": "fake-cron", "options": {}}}
    if source != "incident":
        j[source] = "2026-01-01T00:00:00Z"
    text = "Synthetic equal alarm" if source == "incident" else "Synthetic original " + suffix
    jobs.append((j, text))

if phase == "produce":
    keys = [retain(j, text) for j, text in jobs]
    assert len(set(keys)) == 2
elif phase == "reenqueue":
    keys = [retain(j, text) for j, text in jobs]
    assert [q.get_status(k)["status"] for k in keys] == ["delivered", "pending"]
else:
    # The retry backoff belongs to the real queue; expire only synthetic fixtures.
    with sqlite3.connect(q.DELIVERY_DB) as db:
        db.execute("UPDATE deliveries SET report_retry_after=0")
    def send(j, content, failure):
        assert j["_report_delivery_replay"]
        original_key = j["_report_delivery_queue_key"]
        j.pop("_report_delivery_retry", None)
        errors, unverified = [], []
        ticket = _report_delivery_ticket(j, target, content, [], failure, errors, unverified)
        _retain_report_retry(j, content, failure, errors, unverified)
        assert j["_report_delivery_queue_key"] == original_key
        assert ticket.action == ("retry" if phase == "retry" else "accepted")
        return None
    with patch("cron.delivery_outcome.record_delivery_result"), patch("cron.delivery_outcome.settle_quietly"):
        processed = q.drain(send, limit=1 if phase in ("retry", "first") else 20)
    assert processed == (0 if phase == "empty" else 1)

with q._transaction() as db:
    rows = [dict(r) for r in db.execute("SELECT execution_id,job_json,content,for_failure,status FROM deliveries ORDER BY execution_id")]
    tombstones = [dict(r) for r in db.execute("SELECT * FROM delivery_tombstones ORDER BY execution_id")]
receipt_path.write_text(json.dumps(receipts))
print(json.dumps({"rows": rows, "tombstones": tombstones, "receipts": receipts}))
'''


@pytest.mark.parametrize("source", ["scheduled_instant", "next_run_at", "incident"])
@pytest.mark.parametrize("for_failure", [False, True])
def test_fallback_retry_survives_process_restart_and_tombstones(tmp_path, source, for_failure):
    def run(phase):
        child = subprocess.run(
            [sys.executable, "-c", _RESTART_QUEUE, str(tmp_path), phase, source, str(for_failure)],
            text=True, capture_output=True, timeout=60, check=True,
        )
        return json.loads(child.stdout)

    produced = run("produce")
    assert len(produced["rows"]) == 2
    assert produced["receipts"] == produced["tombstones"] == []
    originals = {r["execution_id"]: r for r in produced["rows"]}
    retried = run("retry")
    assert retried["rows"] == produced["rows"]
    assert retried["receipts"] == []
    first = run("first")
    assert len(first["receipts"]) == len(first["tombstones"]) == len(first["rows"]) == 1
    # A's tombstone neither resurrects A nor suppresses B at the same instant.
    assert run("reenqueue")["rows"] == first["rows"]
    final = run("last")
    assert final["rows"] == []
    assert {t["execution_id"] for t in final["tombstones"]} == set(originals)
    assert all(t["terminal_status"] == "delivered" for t in final["tombstones"])
    kind = "failure" if for_failure else "result"
    assert all(bool(r["for_failure"]) is for_failure for r in produced["rows"])
    expected_receipts = set()
    for row in originals.values():
        queued_job = json.loads(row["job_json"])
        event = f"{queued_job['id']}:{queued_job['_report_delivery_occurrence']}:{kind}"
        expected_receipts.add((event, row["content"]))
    assert len(final["receipts"]) == len(expected_receipts) == 2
    assert {tuple(r) for r in final["receipts"]} == expected_receipts
    assert run("empty") == final


def test_queue_failure_message_reflects_persisted_state():
    j = job(scheduled_instant="2026-01-01T00:00:00Z")
    j["_report_delivery_retry"] = True
    j["_report_delivery_occurrence"] = "2026-01-01T00:00:00Z"
    j["_report_delivery_persisted"] = False
    errors, unverified = [], []
    with patch.object(
        delivery_queue, "enqueue", side_effect=OSError("disk full")
    ):
        _retain_report_retry(j, "Synthetic report", False, errors, unverified)
    assert errors == [
        "Could not queue report retry; no durable custody remains"
    ]