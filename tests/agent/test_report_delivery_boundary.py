"""Destination-neutral admission and durable lane state (no remote transports)."""

import dataclasses
import threading

import pytest

from agent import report_delivery as rd


@pytest.fixture(autouse=True)
def scoped_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    rd._reset_for_tests()
    yield
    rd._reset_for_tests()


def envelope(home, event="1", target="a"):
    return rd.ReportEnvelope(
        1,
        str(home),
        "cron",
        event,
        (("platform", "fake"), ("chat_id", target), ("thread_id", "")),
        "report",
        (),
        False,
    )


class Provider(rd.ReportDeliveryProvider):
    name = "fake"

    def __init__(self, action="accepted", delay=0):
        self.action, self.delay, self.calls = action, delay, []
        self.release, self.finished = threading.Event(), threading.Event()
        if not delay:
            self.release.set()

    def admit(self, envelope, options):
        self.calls.append((envelope, options))
        assert self.release.wait(5)
        self.finished.set()
        return rd.Admission(
            self.action, "durable-key" if self.action != "retry" else None
        )


def settings(mode="replace"):
    return {"mode": mode, "provider": "fake", "options": {}}


def test_replace_is_durable_custody_not_receipt(tmp_path):
    p = Provider()
    rd.register_provider(p, scope=str(tmp_path))
    ticket = rd.prepare(settings(), envelope(tmp_path))
    assert ticket.action == "accepted"
    assert rd.prepare(settings(), envelope(tmp_path)).action == "accepted"
    assert len(p.calls) == 1
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.calls[0][0].text = "changed"


def test_default_does_not_create_state(tmp_path):
    assert rd.prepare(None, envelope(tmp_path)).action == "native"
    assert not (tmp_path / "report_delivery").exists()


def test_missing_provider_retains_replace_and_copy_independently(tmp_path):
    assert rd.prepare(settings(), envelope(tmp_path)).action == "retry"
    ticket = rd.prepare(settings("copy"), envelope(tmp_path, "2"))
    assert ticket.action == "native"
    assert rd.start_native(ticket)
    rd.finish_native(ticket)
    p = Provider()
    rd.register_provider(p, scope=str(tmp_path))
    rd.drain_pending(home=tmp_path)
    assert len(p.calls) == 1  # only copy is independent; replace stays at caller
    copy = rd.prepare(settings("copy"), envelope(tmp_path, "2"))
    assert not rd.start_native(copy)  # no native resend after durable success
    assert rd.prepare(settings(), envelope(tmp_path)).action == "accepted"


def test_timeout_late_result_retries_same_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(rd, "ADMISSION_TIMEOUT", 0.01)
    p = Provider(delay=0.05)
    rd.register_provider(p, scope=str(tmp_path))
    assert rd.prepare(settings(), envelope(tmp_path)).action == "retry"
    p.release.set()
    assert p.finished.wait(5)
    assert rd.prepare(settings(), envelope(tmp_path)).action == "accepted"
    assert p.calls[0] == p.calls[1]


def test_target_and_profile_isolation_and_content_conflict(tmp_path):
    p = Provider()
    rd.register_provider(p, scope=str(tmp_path))
    assert rd.prepare(settings(), envelope(tmp_path)).action == "accepted"
    assert rd.prepare(settings(), envelope(tmp_path, target="b")).action == "accepted"
    assert rd.prepare(settings(), envelope(tmp_path / "other")).action == "retry"
    assert (
        rd.prepare(
            settings(), dataclasses.replace(envelope(tmp_path), text="changed")
        ).action
        == "retry"
    )
    assert len(p.calls) == 2


def test_native_uncertain_is_held_not_repeated(tmp_path):
    ticket = rd.prepare(settings("copy"), envelope(tmp_path))
    assert rd.start_native(ticket)
    with pytest.raises(rd.ReportDeliveryRetry):
        rd.start_native(rd.prepare(settings("copy"), envelope(tmp_path)))


def test_exclusive_and_native_claims_fence_each_other(tmp_path):
    native = rd.prepare(settings("copy"), envelope(tmp_path))
    assert rd.start_native(native)
    provider = Provider()
    rd.register_provider(provider, scope=str(tmp_path))
    exclusive = {**settings(), "options": {"exclusive": True}}
    assert rd.prepare(exclusive, envelope(tmp_path, target="b")).action == "retry"
    assert not provider.calls

    assert rd.prepare(exclusive, envelope(tmp_path, "2", "b")).action == "accepted"
    assert rd.prepare(exclusive, envelope(tmp_path, "2", "c")).action == "retry"
    native = rd.prepare(settings("copy"), envelope(tmp_path, "2"))
    with pytest.raises(rd.ReportDeliveryRetry):
        rd.start_native(native)


def test_settings_are_bounded_and_rollback():
    assert rd.validate_settings(None)["mode"] == "default"
    for bad in [
        {"mode": "weird"},
        {"mode": "replace", "provider": "fake", "options": {"exclusive": 1}},
        {"mode": "copy", "provider": "fake", "options": {"exclusive": True}},
        {"mode": "replace", "provider": "", "options": {}},
        {"mode": "default", "provider": "fake", "options": {}},
        {"mode": "copy", "provider": "fake", "options": {"big": "x" * 17000}},
    ]:
        with pytest.raises(ValueError):
            rd.validate_settings(bad)


def test_replace_rows_cannot_starve_independent_copy_lane(tmp_path):
    for i in range(24):
        assert rd.prepare(settings(), envelope(tmp_path, str(i))).action == "retry"
    copy = rd.prepare(settings("copy"), envelope(tmp_path, "copy"))
    assert copy.action == "native"
    p = Provider()
    rd.register_provider(p, scope=str(tmp_path))
    assert rd.drain_pending(limit=1) == 1
    assert len(p.calls) == 1 and p.calls[0][0].event_id == "copy"


def test_journal_failure_never_falls_back_or_calls_provider(tmp_path, monkeypatch):
    p = Provider()
    rd.register_provider(p, scope=str(tmp_path))

    def unavailable(*args, **kwargs):
        raise OSError("fixture unavailable storage")

    monkeypatch.setattr(rd, "_db", unavailable)
    for mode in ("copy", "replace"):
        assert rd.prepare(settings(mode), envelope(tmp_path)).action == "retry"
    assert p.calls == []


def test_profile_context_is_copied_into_bounded_provider_worker(tmp_path):
    from hermes_constants import (
        hermes_home_key,
        set_hermes_home_override,
        reset_hermes_home_override,
    )

    seen = []

    class ScopedProvider(rd.ReportDeliveryProvider):
        name = "fake"

        def admit(self, envelope, options):
            seen.append(hermes_home_key())
            assert envelope.profile_home == hermes_home_key()
            return rd.Admission("accepted")

    owner = tmp_path / "secondary"
    token = set_hermes_home_override(owner)
    try:
        rd.register_provider(ScopedProvider(), scope=str(owner))
        assert rd.prepare(settings(), envelope(owner)).action == "accepted"
    finally:
        reset_hermes_home_override(token)
    assert seen == [str(owner)]
    assert rd.prepare(settings(), envelope(tmp_path)).action == "retry"
