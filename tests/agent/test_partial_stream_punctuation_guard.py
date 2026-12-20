"""Partial-stream punctuation-echo guard.

The parallel-tool bridge carries "." on the wire; models that imitate it can stream a
bare "." before the connection dies. The partial-stream recovery rung of the
empty-response ladder then delivered that 1-char fragment as the ENTIRE final response
and ended the turn (repro session 20260922_043544_c1f3ee: four consecutive turns each
ended ``partial_stream_recovery`` delivering "." right after "Repaired 1 alternation
violation", forcing the user to say "continue"). Contract pinned here:

- a partial stream whose entire visible payload is punctuation-only (or the
  wire-repair placeholder) must NOT be recovered as the final response;
- the streamed buffer is dropped and the ladder falls through to the next rung
  (post-tool nudge → retry → ...), so the turn keeps going instead of ending on ".".
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.turn_empty_response import EmptyResponseVerdict, recover_empty_response


def _agent_with_streamed(streamed: str) -> MagicMock:
    agent = MagicMock()
    agent.model = "test/model"
    agent.provider = "test"
    agent._strip_think_blocks = lambda t: t
    agent._has_content_after_think_block = lambda t: bool(t and t.strip())
    agent._current_streamed_assistant_text = streamed
    agent._last_content_with_tools = None
    agent._last_content_tools_all_housekeeping = False
    agent._post_tool_empty_retried = False
    agent._empty_content_retries = 0
    agent._thinking_prefill_retries = 0
    return agent


def _recover(agent, messages):
    assistant_message = SimpleNamespace(content="", reasoning=None, reasoning_content=None)
    with (
        patch("agent.conversation_loop._EMPTY_TOOL_RESPONSE_NUDGE", "nudge"),
        patch("agent.conversation_loop._sync_failover_system_message"),
    ):
        return recover_empty_response(
            agent, assistant_message, None, "stop", final_response="",
            messages=messages, api_messages=[], conversation_history=[],
            active_system_prompt="sys", api_call_count=1,
            turn_exit_reason=None, preflight_compression_blocked=False,
        )


class TestPartialStreamPunctuationGuard:
    def test_punctuation_only_stream_is_dropped_not_delivered(self):
        """A '.' partial stream must not end the turn as partial_stream_recovery."""
        messages = [{"role": "tool", "content": "result"}]
        agent = _agent_with_streamed(".")
        verdict = _recover(agent, messages)

        assert verdict.action == "continue", (
            "A punctuation-only partial stream must fall through to the ladder "
            "(post-tool nudge), not end the turn."
        )
        assert verdict.turn_exit_reason != "partial_stream_recovery"
        assert verdict.final_response != "."
        assert agent._current_streamed_assistant_text == ""

    def test_placeholder_stream_is_dropped_not_delivered(self):
        """Same guard for the wire-repair marker echoed mid-stream."""
        from agent.agent_runtime_helpers import _INTERRUPTED_PLACEHOLDER
        agent = _agent_with_streamed(_INTERRUPTED_PLACEHOLDER)
        verdict = _recover(agent, [{"role": "tool", "content": "result"}])

        assert verdict.action == "continue"
        assert verdict.turn_exit_reason != "partial_stream_recovery"

    def test_substantive_partial_stream_still_recovers(self):
        """Real streamed content keeps the partial_stream_recovery contract."""
        agent = _agent_with_streamed("Reconciled 42 transactions so far")
        verdict = _recover(agent, [{"role": "tool", "content": "result"}])

        assert verdict.action == "break"
        assert verdict.turn_exit_reason == "partial_stream_recovery"
        assert verdict.final_response == "Reconciled 42 transactions so far"
