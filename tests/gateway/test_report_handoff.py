"""Handoff summarizers receive bounded, redacted, recipient-authorized text."""

import json
from types import SimpleNamespace

from agent import report_delivery as reports
from gateway.report_handoff.preparation import prepare_handoff


def test_authorized_handoff_after_historical_rows(tmp_path):
    allowed = tmp_path / "review.md"
    allowed.write_text("Safe result\npassword=synthetic-secret")
    denied = tmp_path / ".env"
    denied.write_text("DENIED EXCERPT")
    rows = [
        SimpleNamespace(id=i + 1, stored_path=str(denied), size=16, created_at=i)
        for i in range(25)
    ]
    rows.append(SimpleNamespace(id=26, stored_path=str(allowed), size=37, created_at=26))

    paths = [str(allowed)]
    details, excerpts = prepare_handoff(paths, rows, tmp_path)
    assert len(excerpts) == 1
    assert excerpts[0].name == "review.md"
    assert "Safe result" in excerpts[0].text
    assert "synthetic-secret" not in excerpts[0].text
    envelope = reports.make_envelope(
        "kanban", "event", {"chat_id": "test"}, "Result", paths,
        attachment_details=details, handoff_excerpts=excerpts,
    )
    assert envelope.attachments[0].id == 26
    assert envelope.attachments[0].size == 37
    assert envelope.summary is None
    payload = reports._payload(envelope)
    assert str(allowed) not in payload
    assert "DENIED EXCERPT" not in payload
    assert reports._envelope(payload) == envelope


def test_handoff_bounds_reads_and_denies_symlink_escape(tmp_path):
    root = tmp_path / "attachments"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("PRIVATE OUTSIDE")
    link = root / "review.md"
    link.symlink_to(outside)
    row = SimpleNamespace(id=9, stored_path=str(link), size=15, created_at=1)
    assert prepare_handoff([str(link)], [row], root) == ({}, ())

    link.unlink()
    link.write_text("x" * 200001)
    # The file grew after its metadata was recorded.
    _, excerpts = prepare_handoff([str(link)], [row], root)
    assert len(excerpts[0].text) == 200000


def test_defaults_keep_legacy_journal_payload_and_reconstruction():
    envelope = reports.make_envelope("cron", "id", {"chat_id": "test"}, "Result")
    encoded = reports._payload(envelope)
    assert {"summary", "handoff_excerpts"}.isdisjoint(json.loads(encoded))
    assert reports._envelope(encoded) == envelope
    assert reports.Attachment("file.pdf", "application/pdf").id is None
