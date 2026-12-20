"""Producer-prepared, recipient-filtered handoffs for the generic report DTO.

Only the already-authorized path intersection may disclose IDs, sizes or excerpts.
Providers never receive paths, DB handles, or permission to read file contents.
"""

import re
import sqlite3
from contextlib import closing
from heapq import nlargest
from pathlib import Path

from agent.report_delivery import Summary

_SUMMARY = re.compile(r"(?im)^#{1,4}\s*(summary|outcome|verdict|result|tl;?dr)\b.*$")


def extract_summary(text, limit=1500):
    match = _SUMMARY.search(text)
    if match:
        rest = text[match.end() :]
        end = re.search(r"(?m)^#{1,4}\s", rest)
        body = (rest[: end.start()] if end else rest).strip()
        if body:
            return body[:limit] + ("\n[truncated]" if len(body) > limit else "")
    body = re.sub(r"(?m)^#\s.*\n+", "", text, count=1).strip()
    return body[:limit] + ("\n[truncated]" if len(body) > limit else "")


def prepare_handoff(paths, rows, root):
    """Pure authorization intersection before bounded producer file reads."""
    root = Path(root).resolve()
    allowed = {Path(p).resolve(): str(p) for p in paths[:20]}
    files = []
    details = {}
    # list_attachments is oldest-first. Historical rows must not consume the
    # output budget before the authorized intersection is known. Metadata scanning
    # performs no content reads; retain at most 20 newest eligible rows.
    eligible = (row for row in rows
                if Path(row.stored_path).resolve() in allowed
                and Path(row.stored_path).resolve().is_relative_to(root)
                and type(row.id) is int and row.id > 0 and row.size >= 0)
    for row in nlargest(20, eligible, key=lambda row: (row.created_at, row.id)):
        path = Path(row.stored_path).resolve()
        details[allowed[path]] = {"id": row.id, "size": row.size}
        files.append((row, path))
    candidates = [
        (r, p)
        for r, p in files
        if Path(r.filename).suffix.lower() in {".md", ".txt"} and 0 < r.size <= 200000
    ]
    preferred = [
        (r, p)
        for r, p in candidates
        if any(
            word in r.filename.lower()
            for word in ("review", "summary", "report", "handoff")
        )
    ]
    if not candidates:
        return details, None
    row, path = max(preferred or candidates, key=lambda item: item[0].created_at)
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            text = extract_summary(stream.read(200000))
    except OSError:
        return details, None
    return details, Summary(path.name, text) if text else None


def kanban_handoff(paths, board, task_id):
    """Read existing board metadata as producer, without materializing any board."""
    if not paths:
        return {}, None
    from hermes_cli import kanban_db as kb

    try:
        uri = kb.kanban_db_path(board=board).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            rows = kb.list_attachments(conn, task_id)
        return prepare_handoff(paths, rows, kb.attachments_root(board=board))
    except (OSError, sqlite3.Error, ValueError):
        # No metadata is safer than inferring an attachment or opening another board.
        return {}, None
