"""Producer-prepared, recipient-filtered handoffs for the generic report DTO.

Only the already-authorized path intersection may disclose IDs, sizes or excerpts.
Providers receive only redacted excerpts and basename metadata.
"""

import sqlite3
from contextlib import closing
from heapq import nlargest
from pathlib import Path

from agent import report_delivery as reports
from agent.redact import redact_sensitive_text


def prepare_handoff(paths, rows, root):
    """Pure authorization intersection before bounded producer file reads."""
    root = Path(root).resolve()
    allowed = {Path(p).resolve(): str(p) for p in paths[:20]}
    excerpts = []
    remaining = 200000
    details = {}
    # list_attachments is oldest-first. Historical rows must not consume the
    # output budget before the authorized intersection is known. Metadata scanning
    # performs no content reads; retain at most 20 newest eligible rows.
    resolved = ((row, Path(row.stored_path).resolve()) for row in rows)
    eligible = (
        (row, path) for row, path in resolved
        if path in allowed and path.is_relative_to(root)
        and type(row.id) is int and row.id > 0 and row.size >= 0
    )
    for row, path in nlargest(20, eligible, key=lambda item: (item[0].created_at, item[0].id)):
        details[allowed[path]] = {"id": row.id, "size": row.size}
        if not remaining or path.suffix.lower() not in {".md", ".txt"} or not 0 < row.size <= 200000:
            continue
        try:
            with path.open("rb") as stream:
                raw = stream.read(remaining)
        except OSError:
            continue
        remaining -= len(raw)
        text = redact_sensitive_text(raw.decode("utf-8", errors="replace"), force=True, redact_url_credentials=True)
        excerpts.append(reports.Summary(redact_sensitive_text(path.name, force=True), text))
    return details, tuple(excerpts)


def kanban_handoff(paths, board, task_id):
    """Read existing board metadata as producer, without materializing any board."""
    if not paths:
        return {}, ()
    from hermes_cli import kanban_db as kb

    try:
        uri = kb.kanban_db_path(board=board).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            rows = kb.list_attachments(conn, task_id)
        return prepare_handoff(paths, rows, kb.attachments_root(board=board))
    except (OSError, sqlite3.Error, ValueError):
        # No metadata is safer than inferring an attachment or opening another board.
        return {}, ()
