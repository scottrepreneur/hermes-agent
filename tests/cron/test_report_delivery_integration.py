"""Production cron routing and durable queue; only outbound transport is replaced."""

import asyncio
import json
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agent import report_delivery as reports
from cron import delivery_queue, scheduler
from cron.scheduler_delivery import _deliver_result
from gateway.config import GatewayConfig, Platform, PlatformConfig


class RecordingProvider(reports.ReportDeliveryProvider):
    name = "integration"

    def __init__(self, action="accepted"):
        self.action = action
        self.calls = []

    def admit(self, envelope, options):
        self.calls.append((envelope, options))
        return reports.Admission(self.action, "fixture-custody")


@pytest.fixture
def delivery_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("_HERMES_CRON_EXTERNAL_WORKER", raising=False)
    monkeypatch.setattr(
        delivery_queue, "DELIVERY_DB", tmp_path / "cron" / "deliveries.db"
    )
    monkeypatch.setattr(delivery_queue, "_ACTIVE_DELIVERIES", set())
    (tmp_path / "config.yaml").write_text("cron: {wrap_response: false}\n")
    config = GatewayConfig()
    config.platforms[Platform.DISCORD] = PlatformConfig(enabled=True)
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: config)
    sent = []

    async def send(platform, pconfig, chat_id, content, **kwargs):
        sent.append((platform.value, chat_id, content, kwargs))
        return {"success": True, "message_id": f"fixture-{len(sent)}"}

    monkeypatch.setattr("gateway.outbound.send._send_to_platform", send)
    reports._reset_for_tests()
    provider = RecordingProvider()
    reports.register_provider(provider, scope=str(tmp_path))
    yield SimpleNamespace(home=tmp_path, sent=sent, provider=provider)
    reports._reset_for_tests()


def job(mode="replace", **overrides):
    value = {
        "id": "digest",
        "execution_id": "execution-1",
        "deliver": "discord:chat-a",
        "report_delivery": {
            "mode": mode,
            "provider": "integration",
            "options": {"label": "fixture"},
        },
    }
    value.update(overrides)
    return value


def lanes(env):
    # A fresh SQLite connection proves the outcome is durable, not a cached ticket.
    with sqlite3.connect(env.home / "report_delivery" / "lanes.db") as conn:
        return conn.execute(
            "SELECT alternate,native,payload FROM lanes ORDER BY key"
        ).fetchall()


@pytest.mark.parametrize("explicit", [False, True])
def test_default_preserves_native_text_and_files_without_provider(
    delivery_env, explicit
):
    env = delivery_env
    attachment = env.home / "report.pdf"
    attachment.write_bytes(b"fixture file")
    value = job()
    value.pop("report_delivery")
    if explicit:
        value["report_delivery"] = {"mode": "default", "provider": "", "options": {}}
    assert _deliver_result(value, f"Digest\nMEDIA:{attachment}") is None
    assert len(env.sent) == 1
    assert "Digest" in env.sent[0][2]
    assert env.sent[0][3]["media_files"] == [(str(attachment), False)]
    assert env.provider.calls == []
    assert not (env.home / "report_delivery" / "lanes.db").exists()


def test_replace_acceptance_suppresses_native_text_and_files(delivery_env):
    env = delivery_env
    attachment = env.home / "report.pdf"
    attachment.write_bytes(b"not passed to provider")
    assert _deliver_result(job(), f"Digest\nMEDIA:{attachment}") is None
    assert env.sent == []
    envelope, options = env.provider.calls[0]
    assert envelope.producer == "cron"
    assert envelope.event_id == "digest:execution-1:result"
    assert options == {"label": "fixture"}
    assert envelope.attachments == (
        reports.Attachment("report.pdf", "application/pdf"),
    )
    assert lanes(env)[0][:2] == ("accepted", "pending")


def test_configured_cron_admits_without_legacy_ingress(delivery_env, monkeypatch):
    monkeypatch.setitem(sys.modules, "build_wallabag_ingress", None)
    assert _deliver_result(job(), "Digest") is None
    assert len(delivery_env.provider.calls) == 1
    assert delivery_env.sent == []


def test_failure_policy_suppresses_before_provider_hook(delivery_env):
    env = delivery_env
    (env.home / "config.yaml").write_text(
        "display: {suppress_warning_notifications: true}\n"
    )
    value = job()
    assert _deliver_result(value, "Automatic failure", for_failure=True) is None
    assert value["_notification_all_targets_suppressed"] is True
    assert env.provider.calls == env.sent == []
    assert not (env.home / "report_delivery" / "lanes.db").exists()


def test_unavailable_replace_retains_output_without_native_fallback(delivery_env):
    env = delivery_env
    reports._reset_for_tests()
    value = job()
    assert "admission pending" in _deliver_result(value, "Original digest").lower()
    assert value["_report_delivery_retry"] is True
    assert env.sent == []
    assert lanes(env)[0][:2] == ("pending", "pending")
    assert json.loads(lanes(env)[0][2])["text"] == "Original digest"


def test_targets_and_failure_category_have_distinct_identities(delivery_env):
    env = delivery_env
    value = job(deliver="discord:chat-a,discord:chat-b")
    assert _deliver_result(value, "Digest") is None
    assert _deliver_result(value, "Failure", for_failure=True) is None
    envelopes = [call[0] for call in env.provider.calls]
    assert {dict(e.target)["chat_id"] for e in envelopes} == {"chat-a", "chat-b"}
    assert {e.event_id for e in envelopes} == {
        "digest:execution-1:result",
        "digest:execution-1:failure",
    }
    assert len({(e.event_id, e.target) for e in envelopes}) == 4
    assert all(e.diagnostic == e.event_id.endswith(":failure") for e in envelopes)
    assert len(lanes(env)) == 4


@pytest.mark.parametrize("action", ["accepted", "retry", "continue"])
def test_copy_reopen_and_registry_reset_never_resends_native(delivery_env, action):
    env = delivery_env
    env.provider.action = action
    value = job("copy")
    assert _deliver_result(value, "Digest") is None
    assert len(env.sent) == 1
    assert lanes(env)[0][1] == "sent"
    reports._reset_for_tests()
    replacement = RecordingProvider()
    reports.register_provider(replacement, scope=str(env.home))
    assert _deliver_result(job("copy"), "Digest") is None
    assert len(env.sent) == 1
    assert len(replacement.calls) == (1 if action == "retry" else 0)
    assert lanes(env)[0][1] == "sent"


def test_copy_unavailable_alternate_drains_independently(delivery_env):
    env = delivery_env
    reports._reset_for_tests()
    assert _deliver_result(job("copy"), "Digest") is None
    assert len(env.sent) == 1
    assert lanes(env)[0][:2] == ("pending", "sent")
    reports.register_provider(env.provider, scope=str(env.home))
    assert reports.drain_pending() == 1
    assert reports.drain_pending() == 0
    assert lanes(env)[0][:2] == ("accepted", "sent")
    assert len(env.sent) == 1


def test_attachment_dto_contains_only_allowed_metadata(delivery_env):
    env = delivery_env
    allowed = env.home / "safe.pdf"
    denied = env.home / ".env"
    allowed.write_bytes(b"PRIVATE CONTENT NEVER IN DTO")
    denied.write_text("sensitive=fixture")
    # Denied-prefix and missing-file handling are real BasePlatformAdapter policy.
    _deliver_result(
        job(),
        f"Digest\nMEDIA:{allowed}\nMEDIA:{denied}\nMEDIA:{env.home / 'missing.pdf'}",
    )
    envelope = env.provider.calls[0][0]
    assert envelope.attachments == (reports.Attachment("safe.pdf", "application/pdf"),)
    payload = json.loads(lanes(env)[0][2])
    assert payload["attachments"] == [
        {"name": "safe.pdf", "media_type": "application/pdf"}
    ]
    assert "PRIVATE CONTENT" not in json.dumps(payload)
    assert str(allowed) not in json.dumps(payload)


def test_external_worker_enqueue_actual_drain_retry_and_restart_replay(
    delivery_env, monkeypatch
):
    env = delivery_env
    reports._reset_for_tests()
    monkeypatch.setenv("_HERMES_CRON_EXTERNAL_WORKER", "execution-1")
    # Avoid a five-minute wait, not the production enqueue/claim/drain implementation.
    monkeypatch.setattr(
        delivery_queue, "poll_until", lambda check, timeout, interval: check()
    )
    assert _deliver_result(job(), "Retained worker result") is None
    assert delivery_queue.get_status("execution-1")["status"] == "pending"
    assert env.sent == []
    monkeypatch.delenv("_HERMES_CRON_EXTERNAL_WORKER")
    retry_started = time.time()
    assert scheduler.drain_delivery_queue({}, None) == 1
    pending = delivery_queue.get_status("execution-1")
    assert pending["status"] == "pending"
    assert pending["content"] == "Retained worker result"
    assert json.loads(pending["job_json"])["report_delivery"]["mode"] == "replace"
    assert pending["finished_at"] is None
    assert retry_started + 60 <= pending["report_retry_after"] <= time.time() + 60
    assert scheduler.drain_delivery_queue({}, None) == 0
    # Simulate the next gateway process and elapsed minute; all connections reopen.
    monkeypatch.setattr(delivery_queue, "_PROCESS_ID", "restarted-fixture-gateway")
    reports._reset_for_tests()
    reports.register_provider(env.provider, scope=str(env.home))
    with sqlite3.connect(delivery_queue.queue_path()) as conn:
        conn.execute(
            "UPDATE deliveries SET report_retry_after=0 WHERE execution_id='execution-1'"
        )
    assert scheduler.drain_delivery_queue({}, None) == 1
    settled = delivery_queue.get_status("execution-1")
    assert settled["status"] == "delivered"
    assert settled["content"] == "" and settled["job_json"] == "{}"
    assert (
        delivery_queue.enqueue("execution-1", job(), "Retained worker result")["status"]
        == "delivered"
    )
    assert scheduler.drain_delivery_queue({}, None) == 0
    assert len(env.provider.calls) == 1
    assert env.sent == []


@pytest.fixture
def transport_loop():
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def run():
        asyncio.set_event_loop(loop)
        loop.call_soon(ready.set)
        loop.run_forever()

    thread = threading.Thread(target=run)
    thread.start()
    assert ready.wait(5)
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        assert not thread.is_alive()
        loop.close()


@pytest.mark.parametrize("mode", ["default", "replace", "copy"])
def test_live_adapter_pipeline_obeys_report_mode(delivery_env, transport_loop, mode):
    env = delivery_env
    native = []

    async def send(chat_id, text, metadata=None):
        native.append((chat_id, text, metadata))
        return {"success": True, "message_id": "live-fixture"}

    adapter = SimpleNamespace(send=send)
    value = job(mode)
    if mode == "default":
        value["report_delivery"] = {"mode": "default", "provider": "", "options": {}}
    assert (
        _deliver_result(
            value,
            "Live digest",
            adapters={Platform.DISCORD: adapter},
            loop=transport_loop,
        )
        is None
    )
    assert len(native) == (0 if mode == "replace" else 1)
    assert len(env.provider.calls) == (0 if mode == "default" else 1)
    assert env.sent == []  # no standalone fallback
    if mode == "copy":
        reports._reset_for_tests()
        assert (
            _deliver_result(
                value,
                "Live digest",
                adapters={Platform.DISCORD: adapter},
                loop=transport_loop,
            )
            is None
        )
        assert len(native) == 1


def test_queue_multi_target_partial_admission_replay_skips_sent_native(
    delivery_env, monkeypatch
):
    env = delivery_env

    class PartialProvider(RecordingProvider):
        def admit(self, envelope, options):
            self.calls.append((envelope, options))
            return reports.Admission(
                "continue" if dict(envelope.target)["chat_id"] == "chat-a" else "retry"
            )

    partial = PartialProvider()
    reports.register_provider(partial, scope=str(env.home))
    value = job(deliver="discord:chat-a,discord:chat-b")
    delivery_queue.enqueue("execution-1", value, "Digest")
    assert scheduler.drain_delivery_queue({}, None) == 1
    assert delivery_queue.get_status("execution-1")["status"] == "pending"
    assert [send[1] for send in env.sent] == ["chat-a"]
    assert {row[:2] for row in lanes(env)} == {
        ("continue", "sent"),
        ("pending", "pending"),
    }
    assert scheduler.drain_delivery_queue({}, None) == 0
    reports._reset_for_tests()
    reports.register_provider(env.provider, scope=str(env.home))
    monkeypatch.setattr(delivery_queue, "_PROCESS_ID", "replacement-gateway")
    with sqlite3.connect(delivery_queue.queue_path()) as conn:
        conn.execute("UPDATE deliveries SET report_retry_after=0")
    assert scheduler.drain_delivery_queue({}, None) == 1
    assert delivery_queue.get_status("execution-1")["status"] == "delivered"
    assert [send[1] for send in env.sent] == ["chat-a"]
    assert [dict(call[0].target)["chat_id"] for call in env.provider.calls] == [
        "chat-b"
    ]


@pytest.mark.parametrize("outcome", ["relay-response-loss", "native-response-loss", "failure", "partial", "none"])
def test_native_uncertainty_survives_real_queue_replay(delivery_env, monkeypatch, outcome):
    from cron import scheduler_delivery as sd

    env = delivery_env
    env.provider.action = "continue"
    accepts = []
    relay = outcome == "relay-response-loss"

    def prepared(value, target, **kwargs):
        return SimpleNamespace(
            job=value, platform_name="discord", chat_id="chat-a", thread_id=None,
            is_relay=relay, where="synthetic", deferred_report_thread=False,
            live_adapter_ready=outcome.endswith("response-loss"), standalone_in_flight=False,
            live_error=None, live_retryable=None,
        )

    def live(t, text, media, **kwargs):
        accepts.append(text)
        kwargs["target_errors"].append("response lost after remote acceptance")
        return False

    def standalone(t, text, media):
        if outcome != "none":
            accepts.append(text)
        return {"success": False, "delivery": outcome if outcome in ("none", "partial") else "uncertain",
                "error": "synthetic send failure"}, None

    monkeypatch.setattr(sd, "_prepare_target_delivery", prepared)
    monkeypatch.setattr(sd, "_deliver_via_live_adapter", live)
    monkeypatch.setattr(sd, "_standalone_send", standalone)
    monkeypatch.setattr(sd, "record_cron_delivery", lambda *a, **k: None)
    delivery_queue.enqueue("execution-1", job(), "Original uncertain output")
    for attempt in range(2):
        assert scheduler.drain_delivery_queue({}, None) == 1
        row = delivery_queue.get_status("execution-1")
        assert row["status"] == "pending"
        assert row["content"] == "Original uncertain output"
        assert lanes(env)[0][1] == ("pending" if outcome == "none" else "sending")
        with sqlite3.connect(delivery_queue.queue_path()) as conn:
            conn.execute("UPDATE deliveries SET report_retry_after=0")
    assert len(accepts) == (0 if outcome == "none" else 1)
    assert env.sent == []


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("receipt", [
    {"success": True, "message_id": None, "delivery_unconfirmed": "media sent but acknowledgement lost"},
    {"success": True, "message_id": "text-receipt", "warnings": ["media attachment not delivered"]},
    {"success": True, "message_id": "text-receipt", "warnings": ["MEDIA attachments were omitted for synthetic"]},
    {"success": True, "message_id": "text-receipt"},
    {"success": True, "message_id": "file-receipt", "warnings": ["Message was longer than the split cap; sent it as a file"]},
    {"success": True, "message_id": "text-receipt", "warnings": ["Failed to send media /synthetic/report.pdf: upload failed"]},
    {"success": True, "message_id": "text-receipt", "media_delivered": False},
    {"success": True, "message_id": "text-receipt", "delivery": "partial"},
    {"success": True, "message_id": "text-receipt", "warnings": ["informational transport notice"]},
])
def test_standalone_whole_report_receipt_controls_real_queue(delivery_env, monkeypatch, direct, receipt):
    env = delivery_env
    env.provider.action = "continue"
    accepts = []
    async def send(*args, **kwargs):
        accepts.append(args)
        return receipt
    monkeypatch.setattr("gateway.outbound.send._send_to_platform", send)
    value = job()
    attachment = env.home / "report.pdf"
    attachment.write_bytes(b"original attachment bytes")
    content = f"Original report for reconciliation\nMEDIA:{attachment}"
    incomplete = (bool(receipt.get("delivery_unconfirmed")) or receipt.get("media_delivered") is False
                  or receipt.get("delivery") == "partial" or any(
                      "not delivered" in w or "omitted" in w or "Failed to send media" in w
                      for w in receipt.get("warnings", [])))
    key = "report:execution-1:result" if direct else "execution-1"
    if direct:
        _deliver_result(value, content)
    else:
        delivery_queue.enqueue(key, value, content)
        assert scheduler.drain_delivery_queue({}, None) == 1
    if incomplete:
        for attempt in range(2):
            row = delivery_queue.get_status(key)
            assert row and row["status"] == "pending" and row["content"] == content
            assert lanes(env)[0][1] == "sending"
            with sqlite3.connect(delivery_queue.queue_path()) as conn:
                conn.execute("UPDATE deliveries SET report_retry_after=0")
            reports._reset_for_tests()
            reports.register_provider(env.provider, scope=str(env.home))
            assert scheduler.drain_delivery_queue({}, None) == 1
        assert len(accepts) == 1  # text may already be visible; reconciliation is not replay
    else:
        assert lanes(env)[0][1] == "sent"
        if not direct:
            assert delivery_queue.get_status(key)["status"] == "delivered"
        else:
            assert delivery_queue.get_status(key) is None
        assert len(accepts) == 1


@pytest.mark.parametrize("partial", [False, True])
def test_actual_live_failure_never_falls_back_or_replays(delivery_env, transport_loop, monkeypatch, partial):
    from gateway.platforms.base import SendResult

    env = delivery_env
    env.provider.action = "continue"
    accepts = []

    async def send(*args, **kwargs):
        accepts.append("remote accepted first chunk")
        return SendResult(success=False, error="response lost", message_id="chunk-1" if partial else None,
                          raw_response={"delivered_chunks": 1, "total_chunks": 2} if partial else None)

    adapter = SimpleNamespace(send=send)
    value = job()
    delivery_queue.enqueue("execution-1", value, "Original live output")
    for attempt in range(2):
        assert scheduler.drain_delivery_queue({Platform.DISCORD: adapter}, transport_loop) == 1
        row = delivery_queue.get_status("execution-1")
        assert row and row["status"] == "pending" and row["content"] == "Original live output"
        assert lanes(env)[0][1] == "sending"
        with sqlite3.connect(delivery_queue.queue_path()) as conn:
            conn.execute("UPDATE deliveries SET report_retry_after=0")
    assert len(accepts) == 1
    assert env.sent == []


def test_direct_script_delivery_retains_a_real_retry_queue_owner(delivery_env):
    env = delivery_env
    reports._reset_for_tests()
    value = job(no_agent=True)
    assert _deliver_result(value, "Direct script output")
    row = delivery_queue.get_status("report:execution-1:result")
    assert row["status"] == "pending" and row["content"] == "Direct script output"
    assert (
        value["last_delivery_queued"]["report:execution-1:result"]["status"] == "queued"
    )
    reports.register_provider(env.provider, scope=str(env.home))
    assert scheduler.drain_delivery_queue({}, None) == 1
    assert (
        delivery_queue.get_status("report:execution-1:result")["status"] == "delivered"
    )
    assert env.sent == []


def test_bot_chat_target_policy_precedes_provider_admission(delivery_env, monkeypatch):
    env = delivery_env
    monkeypatch.setattr(
        "cron.scheduler_delivery._resolve_delivery_targets",
        lambda *args, **kwargs: [
            {"platform": "bot-chat", "chat_id": "", "thread_id": None}
        ],
    )
    (env.home / "config.yaml").write_text(
        "display: {suppress_warning_notifications: true}\n"
    )
    assert _deliver_result(job(), "Failure diagnostic", for_failure=True) is None
    assert env.provider.calls == env.sent == []
    assert not (env.home / "report_delivery" / "lanes.db").exists()


def test_replace_does_not_open_native_continuation_thread(
    delivery_env, transport_loop, monkeypatch
):
    from unittest.mock import Mock

    env = delivery_env
    opened = Mock(return_value="fresh-native-thread")
    monkeypatch.setattr("cron.scheduler_delivery._open_continuable_cron_thread", opened)
    adapter = SimpleNamespace(send=None)
    value = job(
        attach_to_session=True, origin={"platform": "discord", "chat_id": "chat-a"}
    )
    assert (
        _deliver_result(
            value, "Digest", adapters={Platform.DISCORD: adapter}, loop=transport_loop
        )
        is None
    )
    opened.assert_not_called()
    assert dict(env.provider.calls[0][0].target)["thread_id"] == ""


def test_copy_native_thread_and_delivery_not_recreated_on_replay(
    delivery_env, transport_loop, monkeypatch
):
    from unittest.mock import Mock, AsyncMock

    env = delivery_env
    opened = Mock(return_value="fresh-native-thread")
    monkeypatch.setattr("cron.scheduler_delivery._open_continuable_cron_thread", opened)
    adapter = SimpleNamespace(
        send=AsyncMock(return_value={"success": True, "message_id": "receipt"})
    )
    value = job(
        "copy",
        attach_to_session=True,
        origin={"platform": "discord", "chat_id": "chat-a"},
    )
    assert (
        _deliver_result(
            value, "Digest", adapters={Platform.DISCORD: adapter}, loop=transport_loop
        )
        is None
    )
    assert (
        _deliver_result(
            value, "Digest", adapters={Platform.DISCORD: adapter}, loop=transport_loop
        )
        is None
    )
    opened.assert_called_once()
    adapter.send.assert_awaited_once()
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("crash", [False, True])
def test_actual_process_restart_never_resends_known_native_success(
    delivery_env, monkeypatch, crash
):
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = delivery_env
    code = r"""
import os
import socket
from pathlib import Path
from unittest.mock import patch
from hermes_constants import get_hermes_home
from agent import report_delivery as reports
from cron.scheduler_delivery import _deliver_result
from gateway.config import GatewayConfig, Platform, PlatformConfig
class Provider(reports.ReportDeliveryProvider):
    name = 'restart'
    def admit(self, envelope, options):
        return reports.Admission('accepted', 'durable')
home = get_hermes_home()
reports.register_provider(Provider(), scope=str(home))
config = GatewayConfig()
config.platforms[Platform.DISCORD] = PlatformConfig(enabled=True)
async def send(*args, **kwargs):
    with (home / 'native.log').open('a') as stream:
        stream.write('one-native-send\n')
    if os.environ.get('CRASH_AFTER_NATIVE'):
        (home / 'uncertain.marker').touch()
        os._exit(23)
    return {'success': True, 'message_id': 'fixture'}
job = {'id': 'restart-job', 'execution_id': 'stable-execution', 'deliver': 'discord:chat',
       'report_delivery': {'mode': 'copy', 'provider': 'restart', 'options': {}}}
with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')), \
     patch('gateway.config.load_gateway_config', return_value=config), \
     patch('gateway.outbound.send._send_to_platform', send):
    result = _deliver_result(job, 'Unchanged report')
    assert bool(result) == (home / 'uncertain.marker').exists()
"""
    root = Path(__file__).resolve().parents[2]
    # The process guard only needs the launcher name, not a manifest probe above
    # this disposable checkout (which happens to live below the real Hermes home).
    monkeypatch.setattr("pm.environments.own_cli_command_name", lambda: "hermes")
    child_env = {
        "HOME": str(env.home / "empty-user"),
        "HERMES_HOME": str(env.home),
        "HERMES_DISABLE_LAZY_INSTALLS": "1",
        "PATH": os.defpath,
        "PYTHONPATH": str(root),
    }
    for attempt in range(2):
        if crash and attempt == 0:
            child_env["CRASH_AFTER_NATIVE"] = "1"
        else:
            child_env.pop("CRASH_AFTER_NATIVE", None)
        result = subprocess.run(
            [sys.executable, "-c", code],
            check=False,
            env=child_env,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == (23 if crash and attempt == 0 else 0), (
            result.stdout + result.stderr
        )
    assert (env.home / "native.log").read_text().splitlines() == ["one-native-send"]
