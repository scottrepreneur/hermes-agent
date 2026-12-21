"""Real Kanban send-event/ping pipeline with local adapter and cursor boundaries."""

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent import report_delivery as reports
from gateway.kanban_watchers_notifier import _KanbanNotification
from gateway.platforms.base import BasePlatformAdapter, SendResult


class RecordingProvider(reports.ReportDeliveryProvider):
    name = "integration"

    def __init__(self, action="accepted"):
        self.action = action
        self.calls = []

    def admit(self, envelope, options):
        self.calls.append((envelope, options))
        return reports.Admission(self.action, "fixture-custody")


@pytest.fixture
def notification_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("{}\n")
    reports._reset_for_tests()
    provider = RecordingProvider()
    reports.register_provider(provider, scope=str(tmp_path))
    runner = SimpleNamespace(
        _kanban_rewind=Mock(),
        _kanban_advance=Mock(),
        _kanban_unsub=Mock(),
        _kanban_sub_op=Mock(),
        _deliver_kanban_artifacts=AsyncMock(),
    )
    adapter = SimpleNamespace(
        send=AsyncMock(
            return_value=SimpleNamespace(success=True, message_id="native-fixture")
        ),
        extract_local_files=BasePlatformAdapter.extract_local_files,
    )
    failures = {}

    def make(
        mode="replace",
        *,
        chat="chat-a",
        thread="thread-a",
        kind="completed",
        metadata=None,
    ):
        delivery_metadata = {
            "report_delivery": {"mode": mode, "provider": "integration", "options": {}}
        }
        if mode == "default":
            delivery_metadata = {}
        if metadata:
            delivery_metadata.update(metadata)
        sub = {
            "task_id": "task-1",
            "platform": "discord",
            "chat_id": chat,
            "thread_id": thread,
            "delivery_metadata": delivery_metadata,
        }
        event = SimpleNamespace(id=7, kind=kind, payload={"summary": "Handoff"})
        task = SimpleNamespace(
            title="Fixture task", assignee="worker", result="Handoff", status="done"
        )
        data = {
            "sub": sub,
            "task": task,
            "events": [event],
            "board": "fixture-board",
            "cursor": 7,
            "old_cursor": 0,
        }
        notice = _KanbanNotification(
            runner, data, platform_cls=str, sub_fail_counts=failures
        )
        notice.adapter = adapter
        return notice, event

    yield SimpleNamespace(
        home=tmp_path,
        provider=provider,
        runner=runner,
        adapter=adapter,
        failures=failures,
        make=make,
    )
    reports._reset_for_tests()


def lanes(env):
    with sqlite3.connect(env.home / "report_delivery" / "lanes.db") as conn:
        return conn.execute(
            "SELECT alternate,native,payload FROM lanes ORDER BY key"
        ).fetchall()


@pytest.mark.asyncio
async def test_default_native_ping_and_artifact_behavior_unchanged(notification_env):
    env = notification_env
    notice, event = env.make("default")
    assert await notice._send_pings() is True
    env.adapter.send.assert_awaited_once()
    assert env.adapter.send.call_args.kwargs["metadata"] == {"thread_id": "thread-a"}
    env.runner._deliver_kanban_artifacts.assert_awaited_once()
    assert (
        env.runner._deliver_kanban_artifacts.call_args.kwargs["event_payload"]
        is event.payload
    )
    env.runner._kanban_sub_op.assert_called_once_with(
        "fixture-board", "record_notify_ping", notice.sub, event_id=7
    )
    assert env.provider.calls == []
    assert not (env.home / "report_delivery" / "lanes.db").exists()


@pytest.mark.asyncio
async def test_replace_suppresses_text_and_artifacts_after_custody(notification_env):
    env = notification_env
    notice, event = env.make()
    artifact = env.home / "handoff.pdf"
    artifact.write_bytes(b"PRIVATE FILE CONTENT")
    event.payload["artifacts"] = [str(artifact)]
    assert await notice._send_pings() is True
    env.adapter.send.assert_not_awaited()
    env.runner._deliver_kanban_artifacts.assert_not_awaited()
    env.runner._kanban_sub_op.assert_called_once()
    envelope = env.provider.calls[0][0]
    assert envelope.event_id == "fixture-board:task-1:7:completed"
    assert envelope.attachments == (
        reports.Attachment("handoff.pdf", "application/pdf"),
    )
    assert lanes(env)[0][:2] == ("accepted", "pending")


@pytest.mark.asyncio
async def test_policy_suppression_never_runs_hook_or_native_or_ping_checkpoint(
    notification_env,
):
    env = notification_env
    (env.home / "config.yaml").write_text(
        "display: {suppress_warning_notifications: true}\n"
    )
    notice, event = env.make(kind="crashed")
    assert await notice._send_event(event, "Engine crashed") is False
    assert await notice._send_pings() is True
    assert env.provider.calls == []
    env.adapter.send.assert_not_awaited()
    env.runner._deliver_kanban_artifacts.assert_not_awaited()
    env.runner._kanban_sub_op.assert_not_called()
    assert not (env.home / "report_delivery" / "lanes.db").exists()


@pytest.mark.asyncio
async def test_unavailable_replace_rewinds_without_spending_failure_budget(
    notification_env,
):
    env = notification_env
    reports._reset_for_tests()
    notice, event = env.make()
    env.failures[notice.sub_key] = 3
    with pytest.raises(reports.ReportDeliveryRetry):
        await notice._send_event(event, notice.format_event(event))
    for _ in range(5):
        assert await notice._send_pings() is False
    assert env.failures == {notice.sub_key: 3}
    assert env.runner._kanban_rewind.call_count == 5
    env.runner._kanban_sub_op.assert_not_called()
    env.runner._kanban_unsub.assert_not_called()
    env.adapter.send.assert_not_awaited()
    assert lanes(env)[0][:2] == ("pending", "pending")
    reports.register_provider(env.provider, scope=str(env.home))
    assert await notice._send_pings() is True
    assert env.failures == {}
    env.runner._kanban_sub_op.assert_called_once()


@pytest.mark.asyncio
async def test_subscriber_chat_thread_and_transport_ids_are_independent(
    notification_env,
):
    env = notification_env
    for chat, thread in [
        ("chat-a", "thread-a"),
        ("chat-b", "thread-a"),
        ("chat-a", "thread-b"),
    ]:
        notice, event = env.make(
            chat=chat,
            thread=thread,
            metadata={
                "scope_id": "team",
                "user_id": "creator",
                "parent_chat_id": "parent",
            },
        )
        assert await notice._send_event(event, "Identical handoff") is True
    envelopes = [call[0] for call in env.provider.calls]
    assert len({e.target for e in envelopes}) == 3
    assert {e.event_id for e in envelopes} == {"fixture-board:task-1:7:completed"}
    assert {
        (dict(e.target)["chat_id"], dict(e.target)["thread_id"]) for e in envelopes
    } == {("chat-a", "thread-a"), ("chat-b", "thread-a"), ("chat-a", "thread-b")}
    assert all(
        dict(e.target)["scope_id"] == "team" and dict(e.target)["user_id"] == "creator"
        for e in envelopes
    )
    assert len(lanes(env)) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["accepted", "retry", "continue"])
async def test_copy_native_success_survives_registry_reset_and_sqlite_reopen(
    notification_env, action
):
    env = notification_env
    env.provider.action = action
    notice, event = env.make("copy")
    assert await notice._send_event(event, "Handoff") is True
    env.adapter.send.assert_awaited_once()
    env.runner._deliver_kanban_artifacts.assert_awaited_once()
    assert lanes(env)[0][1] == "sent"
    reports._reset_for_tests()
    replacement = RecordingProvider()
    reports.register_provider(replacement, scope=str(env.home))
    restarted, replay = env.make("copy")
    assert await restarted._send_event(replay, "Handoff") is True
    env.adapter.send.assert_awaited_once()
    env.runner._deliver_kanban_artifacts.assert_awaited_once()
    assert len(replacement.calls) == (1 if action == "retry" else 0)
    assert lanes(env)[0][1] == "sent"


@pytest.mark.asyncio
async def test_uncertain_native_send_is_held_without_failure_count_or_resend(
    notification_env,
):
    env = notification_env
    notice, _event = env.make("copy")
    env.adapter.send.side_effect = RuntimeError("transport outcome unknown")
    assert await notice._send_pings() is False
    assert env.failures[notice.sub_key] == 1
    assert lanes(env)[0][1] == "sending"
    env.adapter.send.reset_mock(side_effect=True)
    reports._reset_for_tests()
    reports.register_provider(env.provider, scope=str(env.home))
    restarted, _ = env.make("copy")
    assert await restarted._send_pings() is False
    env.adapter.send.assert_not_awaited()
    assert env.failures[notice.sub_key] == 1
    assert env.runner._kanban_rewind.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_false_native_result_holds_unknown_delivery_across_reopen(
    notification_env, partial
):
    env = notification_env
    notice, _ = env.make("copy")
    visible = []

    async def ambiguous_send(*args, **kwargs):
        visible.append("first chunk" if partial else "whole report")
        return SendResult(
            success=False,
            error="later chunk failed" if partial else "response lost after acceptance",
            retryable=True,  # Retryability says nothing about remote acceptance.
            message_id="first-chunk" if partial else None,
            continuation_message_ids=("earlier-chunk",) if partial else (),
        )

    env.adapter.send.side_effect = ambiguous_send
    env.failures[notice.sub_key] = 2
    assert await notice._send_pings() is False
    assert lanes(env)[0][:2] == ("accepted", "sending")
    assert env.failures == {notice.sub_key: 2}
    reports._reset_for_tests()
    reports.register_provider(env.provider, scope=str(env.home))
    restarted, _ = env.make("copy")
    env.adapter.send.side_effect = None
    env.adapter.send.return_value = SendResult(
        success=True, message_id="would-duplicate"
    )
    for _ in range(5):
        assert await restarted._send_pings() is False
    assert visible == ["first chunk" if partial else "whole report"]
    env.adapter.send.assert_awaited_once()
    assert len(env.provider.calls) == 1
    assert env.failures == {notice.sub_key: 2}
    assert env.runner._kanban_rewind.call_count == 6
    env.runner._kanban_unsub.assert_not_called()
    env.runner._kanban_sub_op.assert_not_called()
    env.runner._deliver_kanban_artifacts.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_existing_policy_allowed_attachment_metadata_reaches_provider(
    notification_env,
):
    env = notification_env
    notice, event = env.make()
    allowed = env.home / "public.pdf"
    denied = env.home / ".env"
    allowed.write_bytes(b"PRIVATE CONTENT NEVER IN DTO")
    denied.write_text("fixture=secret")
    event.payload["artifacts"] = [
        str(allowed),
        str(denied),
        str(env.home / "missing.pdf"),
        str(allowed),
    ]
    assert await notice._send_event(event, "Handoff") is True
    envelope = env.provider.calls[0][0]
    assert envelope.attachments == (
        reports.Attachment("public.pdf", "application/pdf"),
    )
    payload = json.loads(lanes(env)[0][2])
    assert payload["attachments"] == [
        {"name": "public.pdf", "media_type": "application/pdf"}
    ]
    assert "PRIVATE CONTENT" not in json.dumps(payload)
    assert str(allowed) not in json.dumps(payload)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ids", [{"message_id": "part"}, {"continuation_message_ids": ("part",)}]
)
async def test_no_send_claim_with_delivery_ids_is_held(notification_env, ids):
    env = notification_env
    notice, _ = env.make("copy")
    env.adapter.send.return_value = SendResult(
        success=False, definitely_not_sent=True, **ids
    )
    for _ in range(3):
        assert await notice._send_pings() is False
    env.adapter.send.assert_awaited_once()
    assert lanes(env)[0][1] == "sending"
    assert env.failures == {}
    env.runner._kanban_unsub.assert_not_called()


@pytest.mark.asyncio
async def test_default_false_native_result_keeps_legacy_failure_retry(notification_env):
    env = notification_env
    notice, _ = env.make("default")
    env.adapter.send.return_value = SendResult(success=False, error="legacy failure")
    assert await notice._send_pings() is False
    assert env.failures[notice.sub_key] == 1
    assert not (env.home / "report_delivery" / "lanes.db").exists()
    env.adapter.send.return_value = SendResult(success=True, message_id="legacy retry")
    assert await notice._send_pings() is True
    assert env.adapter.send.await_count == 2
    assert env.failures == {}
    assert env.provider.calls == []


@pytest.mark.asyncio
async def test_known_failed_native_receipt_allows_retry_without_re_admission(
    notification_env,
):
    env = notification_env
    notice, _ = env.make("copy")
    env.adapter.send.return_value = SendResult(
        success=False,
        error="local validation refused before transport handoff",
        definitely_not_sent=True,
    )
    assert await notice._send_pings() is False
    assert env.failures[notice.sub_key] == 1
    assert lanes(env)[0][:2] == ("accepted", "pending")
    env.runner._kanban_sub_op.assert_not_called()
    env.runner._deliver_kanban_artifacts.assert_not_awaited()
    env.adapter.send.return_value = SimpleNamespace(
        success=True, message_id="retried-native"
    )
    assert await notice._send_pings() is True
    assert env.adapter.send.await_count == 2
    assert len(env.provider.calls) == 1
    assert lanes(env)[0][:2] == ("accepted", "sent")
    assert env.failures == {}

@pytest.mark.asyncio
async def test_handoff_metadata_after_recipient_filter(notification_env, monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    env = notification_env
    board = 'default'
    with kbc.connect(board=board) as conn:
        task_id = kb.create_task(conn, title='Synthetic', assignee='worker')
        attachment_id = kb.store_attachment_bytes(conn, task_id, 'review.md', b'## Summary\nSafe excerpt\npassword=synthetic-secret', board=board)
        allowed = kb.list_attachments(conn, task_id)[0].stored_path
        denied = kb.attachments_root(board=board) / 'private.md'
        denied.write_text('DENIED EXCERPT')
        kb.add_attachment(conn, task_id, filename='private.md', stored_path=str(denied), size=14)
    notice, event = env.make()
    notice.board_slug, notice.task_id = board, task_id
    event.payload['artifacts'] = [allowed, str(denied)]
    monkeypatch.setattr(BasePlatformAdapter, 'filter_local_delivery_paths', staticmethod(lambda paths: [p for p in paths if p == allowed]))
    assert await notice._send_event(event, 'Result') is True
    envelope = env.provider.calls[0][0]
    assert envelope.attachments[0].id == attachment_id
    excerpt, = envelope.handoff_excerpts
    assert excerpt.name == 'review.md'
    assert '## Summary\nSafe excerpt' in excerpt.text
    raw = lanes(env)[0][2]
    assert 'DENIED EXCERPT' not in raw and 'synthetic-secret' not in raw
    assert str(denied) not in raw and allowed not in raw
