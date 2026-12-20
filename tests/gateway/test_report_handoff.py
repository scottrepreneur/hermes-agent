"""Disclosure-filtered producer handoff metadata, never private provider reads."""

import json
from dataclasses import asdict
from types import SimpleNamespace

from agent import report_delivery as reports
from gateway.report_handoff.preparation import prepare_handoff


def test_allowed_metadata_excerpt_and_denied_leakage(tmp_path):
    allowed = tmp_path / "review.md"
    denied = tmp_path / ".env"
    allowed.write_text(
        "# Review\n## Summary\nSafe result\npassword=synthetic-secret\n## Detail\nNot selected"
    )
    denied.write_text("DENIED EXCERPT")
    rows = [
        SimpleNamespace(
            id=7,
            filename="review.md",
            stored_path=str(allowed),
            size=allowed.stat().st_size,
            created_at=1,
        ),
        SimpleNamespace(
            id=8, filename=".env", stored_path=str(denied), size=16, created_at=2
        ),
    ]
    details, summary = prepare_handoff([str(allowed)], rows, tmp_path)
    envelope = reports.make_envelope(
        "kanban",
        "event",
        {"chat_id": "test"},
        "Result",
        [str(allowed)],
        attachment_details=details,
        summary=summary,
    )
    assert envelope.attachments[0].id == 7
    assert envelope.attachments[0].size == allowed.stat().st_size
    assert envelope.summary.name == "review.md"
    assert "Safe result" in envelope.summary.text
    serialized = json.dumps(asdict(envelope))
    assert "synthetic-secret" not in serialized
    assert "DENIED EXCERPT" not in serialized
    assert "Not selected" not in serialized
    assert str(allowed) not in serialized
    assert reports._envelope(reports._payload(envelope)) == envelope
    assert prepare_handoff([], rows, tmp_path) == ({}, None)
    denied_only = reports.make_envelope(
        "kanban",
        "denied",
        {"chat_id": "test"},
        "Result",
        [],
        attachment_details=details,
        summary=summary,
    )
    assert denied_only.attachments == () and denied_only.summary is None


def test_excerpt_bounded_and_symlink_escape_denied(tmp_path):
    root = tmp_path / "attachments"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("PRIVATE OUTSIDE")
    link = root / "review.md"
    link.symlink_to(outside)
    row = SimpleNamespace(
        id=9, filename="review.md", stored_path=str(link), size=15, created_at=1
    )
    assert prepare_handoff([str(link)], [row], root) == ({}, None)
    link.unlink()
    link.write_text("## Summary\n" + "x" * 3000)
    row.size = link.stat().st_size
    details, summary = prepare_handoff([str(link)], [row], root)
    assert details and len(summary.text) <= 1512


def test_defaults_keep_legacy_journal_payload_and_reconstruction():
    envelope = reports.make_envelope("cron", "id", {"chat_id": "test"}, "Result")
    encoded = reports._payload(envelope)
    assert "summary" not in json.loads(encoded)
    assert reports._envelope(encoded) == envelope
    assert reports.Attachment("file.pdf", "application/pdf").id is None
