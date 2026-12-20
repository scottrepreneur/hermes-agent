"""Shared public settings schema and CLI JSON parser (no provider side effects)."""

from __future__ import annotations

import argparse
import json

UNSET = object()

REPORT_DELIVERY_SCHEMA = {
    "type": ["object", "null"],
    "description": "Per-record report delivery. Omit to preserve; null or default restores native delivery. Options are bounded JSON settings, never credentials; configure secrets in the provider's environment.",
    "properties": {
        "mode": {"type": "string", "enum": ["default", "copy", "replace"]},
        "provider": {
            "type": "string",
            "description": "Registered report-delivery provider; empty for default.",
        },
        "options": {
            "type": "object",
            "description": "Provider-specific non-secret JSON settings.",
        },
    },
    "required": ["mode", "provider", "options"],
    "additionalProperties": False,
}


def validate_report_delivery(value):
    # Late import keeps native-only commands independent of plugin loading.
    from agent.report_delivery import validate_settings

    if value is None:
        value = {"mode": "default", "provider": "", "options": {}}
    return validate_settings(value)


def parse_report_delivery(value: str):
    """argparse converter; JSON null is an explicit rollback, not omission."""
    try:
        return validate_report_delivery(json.loads(value))
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError(f"invalid report_delivery: {exc}") from exc
