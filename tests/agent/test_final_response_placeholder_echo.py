"""Regression: a model reply that is only the wire-repair placeholder.

The pre-call sanitizer heals payloadless assistant rows into
"[response interrupted]" so strict providers don't 400. A local model
(Qwen3.8-27B on llama.cpp) echoed that marker back verbatim as its entire
reply (out=1, finish_reason=stop); because it is non-empty text it passed the
final-response gate and was delivered as the cron job's answer
(session cron_synthetic_fixture, delivered to Telegram).

Contract: a marker-only final response is classified as empty so the
empty-response ladder (post-tool nudge → retry → fallback → sentinel) decides
the turn; the raw marker is never the delivered answer.
"""

from types import SimpleNamespace

from agent.agent_runtime_helpers import _INTERRUPTED_PLACEHOLDER
from agent.turn_final_response import finish_text_response
from run_agent import AIAgent


def _agent():
    agent = AIAgent.__new__(AIAgent)
    agent.model = "test-model"
    agent.provider = "test"
    agent.session_id = "test-session"
    agent._current_streamed_assistant_text = ""
    agent._last_content_with_tools = None
    agent._last_content_tools_all_housekeeping = False
    agent._post_tool_empty_retried = False
    agent._empty_content_retries = 0
    agent._thinking_prefill_retries = 0
    agent._mute_post_response = True
    agent.quiet_mode = True
    agent._fallback_chain = []
    agent.api_mode = "chat_completions"
    agent.valid_tool_names = set()
    # Keep the test independent of status plumbing / message-shape builders.
    agent._buffer_status = lambda message: None
    agent._build_assistant_message = lambda message, reason: {
        "role": "assistant", "content": "",
    }
    return agent


def _finish(agent, content, messages):
    return finish_text_response(
        agent,
        assistant_message=SimpleNamespace(content=content, tool_calls=None),
        response=None, finish_reason="stop", messages=messages,
        api_messages=[], conversation_history=[], user_message="go",
        api_call_count=1, active_system_prompt=None, final_response=None,
        _turn_exit_reason=None, _preflight_compression_blocked=False,
        codex_ack_continuations=0, truncated_response_parts=[],
        length_continue_retries=0, _pending_verification_response=None,
        _pending_verification_response_previewed=False,
        effective_task_id="test-task",
    )


def _post_tool_messages():
    return [
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "tc_1", "type": "function",
                         "function": {"name": "x", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "tc_1", "content": "result"},
    ]


def test_marker_only_reply_is_routed_to_the_empty_ladder():
    agent = _agent()
    messages = _post_tool_messages()

    verdict = _finish(agent, _INTERRUPTED_PLACEHOLDER, messages)

    # The post-tool nudge branch of the ladder claimed the turn.
    assert verdict.action == "continue"
    assert verdict.final_response != _INTERRUPTED_PLACEHOLDER
    # Upstream now carries the retry nudge out-of-band, not as synthetic rows.
    assert agent._post_tool_empty_retried
    assert agent._empty_response_retry_hint
    assert not any(row.get("_empty_recovery_synthetic") for row in messages)


def test_marker_only_reply_with_surrounding_whitespace_is_also_empty():
    agent = _agent()
    messages = _post_tool_messages()

    verdict = _finish(agent, f"  \n{_INTERRUPTED_PLACEHOLDER}\n ", messages)

    assert verdict.action == "continue"
    assert verdict.final_response != _INTERRUPTED_PLACEHOLDER


def test_punctuation_only_reply_is_routed_to_the_empty_ladder():
    """Regression for the "." echo (session 20260917_032526_da0dd3, delivered).

    The parallel-tool bridge carries content "." on the wire (echo-safe vs the
    interrupted-marker, per the earlier fix); Qwen3.8 learned that shape and
    twice emitted a bare "." as its ENTIRE final reply — which passed the
    non-empty gate and was delivered. A punctuation-only reply is not an
    answer: classify it as empty so the ladder decides the turn.
    """
    agent = _agent()
    messages = _post_tool_messages()

    verdict = _finish(agent, ".", messages)

    assert verdict.action == "continue"
    assert verdict.final_response != "."
    # Upstream now carries the retry nudge out-of-band, not as synthetic rows.
    assert agent._post_tool_empty_retried
    assert agent._empty_response_retry_hint
    assert not any(row.get("_empty_recovery_synthetic") for row in messages)


def test_ellipsis_and_dashes_are_empty_too_but_prose_is_not():
    for punct in ("...", "..", "\u2026", " - ", "*"):
        agent = _agent()
        messages = _post_tool_messages()
        verdict = _finish(agent, punct, messages)
        # The ladder claimed the turn (nudge, or terminal after throttling)…
        assert verdict.action in ("continue", "break"), punct
        # …and the raw punctuation was never delivered as the answer.
        assert verdict.final_response != punct.strip(), punct

    # Real prose answers must NOT be classified as empty.
    agent = _agent()
    messages = _post_tool_messages()
    verdict = _finish(agent, "Done — the panel switch is live.", messages)
    assert verdict.final_response == "Done — the panel switch is live."
