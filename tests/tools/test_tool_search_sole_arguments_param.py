"""Deferred tools whose only parameter is named ``arguments`` (e.g. Gramps MCP tools).

The bridge envelope is {name, arguments}; models send one level and the envelope
strips it, so the call was rejected as missing ``arguments``. The bridge now re-wraps.
"""

import tools.registry as tr
from tools import deferral as v


class _FakeRegistry:
    def __init__(self, params):
        self._params = params

    def get_definitions(self, names, quiet=True):
        return [{"type": "function", "function": {"name": "x", "parameters": self._params}}]

    def get_schema(self, name):
        return None


def _use(monkeypatch, params):
    monkeypatch.setattr(tr, "registry", _FakeRegistry(params))


SOLE = {"type": "object", "properties": {"arguments": {"type": "object"}},
        "required": ["arguments"]}


def test_single_level_args_are_wrapped(monkeypatch):
    _use(monkeypatch, SOLE)
    assert v.wrap_sole_arguments_param("x", {"type": "person"}) == {"arguments": {"type": "person"}}


def test_already_nested_args_untouched(monkeypatch):
    _use(monkeypatch, SOLE)
    args = {"arguments": {"type": "person"}}
    assert v.wrap_sole_arguments_param("x", args) == args


def test_normal_tool_untouched(monkeypatch):
    _use(monkeypatch, {"type": "object", "properties": {"type": {"type": "string"}},
                       "required": ["type"]})
    args = {"type": "person"}
    assert v.wrap_sole_arguments_param("x", args) == args


def test_optional_arguments_param_untouched(monkeypatch):
    _use(monkeypatch, {"type": "object",
                       "properties": {"arguments": {"type": "object"}, "other": {"type": "string"}}})
    args = {"other": "a"}
    assert v.wrap_sole_arguments_param("x", args) == args


def test_gramps_shape_with_handler_property(monkeypatch):
    _use(monkeypatch, {"type": "object", "required": ["arguments"],
                       "properties": {"arguments": {"type": "object"}, "handler": {"type": "string"}}})
    assert v.wrap_sole_arguments_param("x", {"type": "person"}) == {"arguments": {"type": "person"}}
    assert v.wrap_sole_arguments_param("x", {"type": "person", "handler": "h"}) == \
        {"handler": "h", "arguments": {"type": "person"}}
    assert v.wrap_sole_arguments_param("x", {}) == {"arguments": {}}


def test_registry_failure_fails_open(monkeypatch):
    class Boom:
        def get_definitions(self, *a, **k):
            raise RuntimeError("boom")
    monkeypatch.setattr(tr, "registry", Boom())
    args = {"type": "person"}
    assert v.wrap_sole_arguments_param("x", args) == args
