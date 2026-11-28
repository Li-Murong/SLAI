import json
from maintenance.domain.technician import timestamp
from storage.catalog import rows
from storage.sqlite import artifacts, billing, incidents, scheduling


SCHEMA = scheduling.SCHEMA + billing.SCHEMA + artifacts.SCHEMA + incidents.SCHEMA


def prepare(conn):
    definitions = {
        "quotes": {"purpose": "TEXT NOT NULL DEFAULT 'REPAIR'"},
        "tickets": {
            "manual_target": "TEXT REFERENCES technicians",
            "responsibility": "TEXT NOT NULL DEFAULT 'UNDETERMINED'",
            "assessment_id": "TEXT",
            "human_control": "INTEGER NOT NULL DEFAULT 0",
            "owner_id": "TEXT",
            "related_ticket_id": "TEXT REFERENCES tickets",
            "self_service_at": "TEXT",
            "archive_at": "TEXT",
            "closure_code": "TEXT",
            "self_service_rule": "TEXT",
            "self_service_advice": "TEXT",
            "authorized": "INTEGER NOT NULL DEFAULT 0",
            "diagnosis_json": "TEXT",
            "inquiry_json": "TEXT",
            "incident_id": "TEXT",
            "legacy": "INTEGER NOT NULL DEFAULT 0",
        },
        "reviews": {
            "evidence_json": "TEXT NOT NULL DEFAULT '{}'",
            "category": "TEXT",
            "prior_status": "TEXT",
            "updated_at": "TEXT",
        },
        "device_models": {"reference_cost_cents": "INTEGER NOT NULL DEFAULT 0"},
    }
    for table, additions in definitions.items():
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in additions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")


def seed(conn, now):
    for _, tech, kind, qualification, warranty in rows(
        "people/technician_skills",
        ["skill_id", "technician_id", "device_type_id", "qualification", "warranty_eligible"],
    ):
        conn.execute(
            "INSERT OR IGNORE INTO technician_skills VALUES(?,?,?,?)",
            (tech, kind, qualification, int(warranty)),
        )
    for values in rows("pricing/repair_prices", billing.PRICE_FIELDS):
        for index in range(4, 9):
            values[index] = int(values[index]) if values[index] else None
        conn.execute(
            "INSERT OR IGNORE INTO repair_prices VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [value if value != "" else None for value in values],
        )
    if conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (2)").rowcount:
        conn.execute(
            """UPDATE tickets SET legacy=1 WHERE status='IN_PROGRESS'
            OR (status='ON_HOLD' AND held_from='IN_PROGRESS')"""
        )
        conn.execute(
            """UPDATE tickets SET human_control=1 WHERE EXISTS
            (SELECT 1 FROM reviews WHERE ticket_id=tickets.id AND status='PENDING')"""
        )
        scheduling.migrate_queue(conn, now)
        migrate_conversation_audit(conn, now)
        conn.execute("INSERT OR IGNORE INTO audit_pending(ticket_id) SELECT id FROM tickets")
    if conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (3)").rowcount:
        affected = conn.execute(
            """UPDATE quotes SET status='PENDING_CONFIRMATION'
               WHERE quote_type='ESTIMATED' AND status='NOT_REQUIRED' AND EXISTS (
                   SELECT 1 FROM tickets t WHERE t.id=quotes.ticket_id
                   AND t.status IN ('COLLECTING','SELF_SERVICE','UNASSIGNED','AWAITING_ESTIMATE_CONFIRMATION','AWAITING_REVIEW')
                   AND (t.authorized=0 OR NOT EXISTS (SELECT 1 FROM assignments a WHERE a.ticket_id=t.id)))
               RETURNING ticket_id"""
        ).fetchall()
        for row in affected:
            conn.execute("UPDATE tickets SET authorized=0 WHERE id=?", (row["ticket_id"],))
            artifacts.dirty(conn, row["ticket_id"])
        conn.execute(
            """UPDATE tickets SET status='AWAITING_ESTIMATE_CONFIRMATION'
               WHERE status IN ('COLLECTING','UNASSIGNED') AND EXISTS (SELECT 1 FROM quotes q
               WHERE q.ticket_id=tickets.id AND q.quote_type='ESTIMATED' AND q.status='PENDING_CONFIRMATION')"""
        )


def migrate_conversation_audit(conn, now):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_conversations'"
    ).fetchone():
        return
    for row in conn.execute("SELECT * FROM web_conversations").fetchall():
        try:
            payload = json.loads(row["payload"])
            session = payload["session"]
            request_id = session["request_id"]
        except (ValueError, KeyError, TypeError):
            continue
        ticket = conn.execute(
            "SELECT id, created_at FROM tickets WHERE request_id=?", (request_id,)
        ).fetchone()
        if not ticket:
            continue
        ticket_id = ticket["id"]
        owner = row["owner_id"] if "owner_id" in row.keys() else None
        session["ticket_id"] = ticket_id
        conn.execute(
            "UPDATE web_conversations SET payload=? WHERE id=?",
            (json.dumps(payload, ensure_ascii=False), row["id"]),
        )
        messages = payload.get("messages") or session.get("messages") or []
        for index, message in enumerate(messages):
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            role = message.get("role")
            if (
                not isinstance(content, str)
                or role not in {"user", "assistant"}
                or content == f"当前房号为 {row['unit_id']}房。"
            ):
                continue
            artifacts.message(
                conn,
                ticket_id,
                row["id"],
                "resident" if role == "user" else "assistant",
                (owner or "legacy-resident") if role == "user" else "agent",
                content,
                timestamp(ticket["created_at"]) or now,
                message_id=f"legacy:{row['id']}:{index}",
            )
        if owner:
            conn.execute("UPDATE tickets SET owner_id=COALESCE(owner_id,?) WHERE id=?", (owner, ticket_id))
