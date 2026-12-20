"""Regression: bridge/punctuation rows must never reach the durable transcript.

The parallel-tool bridge (content ".") is in-memory scaffolding, but copy paths
(underscore-key sweeps on wire copies; resume/compaction replays that re-feed
them) can strip the ``_merge_consecutive_tools_bridge`` marker. Session
20260916_231444_480251 leaked three such rows into state.db, where they replay
as fake agent messages and teach imitative models (Qwen3.8) the "." habit.

Contract: a "."-only assistant row with no tool calls and no reasoning is
scaffolding regardless of marker state.
"""

from agent.session_persistence import _is_ephemeral_scaffolding


def test_bridge_row_with_marker_is_scaffolding():
    assert _is_ephemeral_scaffolding({
        "role": "assistant", "content": ".", "_merge_consecutive_tools_bridge": True,
    })


def test_bridge_row_with_marker_stripped_is_still_scaffolding():
    assert _is_ephemeral_scaffolding({"role": "assistant", "content": "."})


def test_model_prelude_with_tool_calls_is_not_scaffolding():
    # A real model turn that narrates "." before tool calls must persist.
    assert not _is_ephemeral_scaffolding({
        "role": "assistant", "content": ".",
        "tool_calls": [{"id": "t1", "type": "function",
                        "function": {"name": "terminal", "arguments": "{}"}}],
    })


def test_reasoning_only_dot_row_is_not_scaffolding():
    assert not _is_ephemeral_scaffolding({
        "role": "assistant", "content": ".", "reasoning": "thinking...",
    })


def test_prose_and_tool_rows_are_not_scaffolding():
    assert not _is_ephemeral_scaffolding({"role": "assistant", "content": "Done."})
    assert not _is_ephemeral_scaffolding({"role": "tool", "tool_call_id": "t1", "content": "."})
