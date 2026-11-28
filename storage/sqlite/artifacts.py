import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS ticket_messages (
    message_id TEXT PRIMARY KEY, sequence_number INTEGER NOT NULL, conversation_id TEXT,
    ticket_id TEXT NOT NULL REFERENCES tickets, role TEXT NOT NULL, actor_id TEXT NOT NULL,
    content TEXT NOT NULL, created_at TEXT NOT NULL, attachments TEXT NOT NULL,
    UNIQUE(ticket_id,sequence_number)
);
CREATE TABLE IF NOT EXISTS ticket_images (
    attachment_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets,
    relative_path TEXT NOT NULL, mime_type TEXT NOT NULL, sha256 TEXT NOT NULL,
    uploaded_at TEXT NOT NULL, uploaded_by TEXT NOT NULL, content BLOB NOT NULL,
    analysis TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_pending (
    ticket_id TEXT PRIMARY KEY REFERENCES tickets, failures INTEGER NOT NULL DEFAULT 0
);
"""


def dirty(conn, ticket_id):
    if ticket_id:
        conn.execute("INSERT OR IGNORE INTO audit_pending(ticket_id) VALUES(?)", (ticket_id,))


def message(conn, ticket_id, conversation_id, role, actor, content, now, attachments=(), message_id=None):
    message_id = message_id or uuid4().hex
    conn.execute(
        """INSERT INTO ticket_messages SELECT ?,COALESCE(MAX(sequence_number),0)+1,?,?,?,?,?,?,?
        FROM ticket_messages WHERE ticket_id=? ON CONFLICT(message_id) DO NOTHING""",
        (
            message_id,
            conversation_id,
            ticket_id,
            role,
            actor,
            content,
            now.isoformat(),
            json.dumps(list(attachments)),
            ticket_id,
        ),
    )
    dirty(conn, ticket_id)
    return message_id


def evidence(conn, ticket_id):
    return [
        dict(row)
        for row in conn.execute(
            """SELECT ticket_id,attachment_id,relative_path,mime_type,sha256,uploaded_at,uploaded_by,analysis
        FROM ticket_images WHERE ticket_id=? ORDER BY uploaded_at,rowid""",
            (ticket_id,),
        )
    ]


def collect(conn, ticket_id):
    records = {}
    for filename, table, ordering, fields in (
        ("conversation", "ticket_messages", "sequence_number", ("attachments",)),
        ("assessments", "assessments", "version", ("rule_ids", "evidence_ids")),
        ("quotes", "quotes", "quote_type,version", ("line_items", "price_rule_ids")),
        ("events", "events", "rowid", ("detail",)),
    ):
        records[filename] = [
            dict(row)
            for row in conn.execute(
                f"SELECT * FROM {table} WHERE ticket_id=? ORDER BY {ordering}", (ticket_id,)
            )
        ]
        for row in records[filename]:
            for key in fields:
                row[key] = json.loads(row[key])
    records["evidence"] = evidence(conn, ticket_id)
    by_id = {item["attachment_id"]: item for item in records["evidence"]}
    for row in records["conversation"]:
        row["attachments"] = [by_id[aid] for aid in row["attachments"] if aid in by_id]
    for item in records["evidence"]:
        item["analysis"] = json.loads(item["analysis"])
    return records


def _replace(path, content):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(content)
        os.replace(tmp, path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def sync(conn, root):
    for (ticket_id,) in conn.execute("SELECT ticket_id FROM audit_pending").fetchall():
        if not ticket_id.startswith("T-") or not ticket_id[2:].isalnum():
            continue
        folder = root / ticket_id
        try:
            for relative, content in conn.execute(
                "SELECT relative_path,content FROM ticket_images WHERE ticket_id=?", (ticket_id,)
            ):
                path = folder / relative
                if not path.is_file():
                    _replace(path, content)
            for name, values in collect(conn, ticket_id).items():
                _replace(folder / (name + ".json"), json.dumps(values, ensure_ascii=False, indent=2).encode())
        except OSError:
            conn.execute("UPDATE audit_pending SET failures=failures+1 WHERE ticket_id=?", (ticket_id,))
        else:
            conn.execute("DELETE FROM audit_pending WHERE ticket_id=?", (ticket_id,))
