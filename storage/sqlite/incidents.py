from datetime import timedelta
from uuid import uuid4

from maintenance.domain.rule_config import read_rule

RULES = read_rule("group_incidents")
SCHEMA = """
CREATE TABLE IF NOT EXISTS fault_reports (
    ticket_id TEXT PRIMARY KEY REFERENCES tickets, building TEXT NOT NULL, unit_id TEXT NOT NULL REFERENCES units,
    fault_type TEXT NOT NULL, reported_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS group_incidents (
    incident_id TEXT PRIMARY KEY, building TEXT NOT NULL, fault_type TEXT NOT NULL,
    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, lead_ticket_id TEXT REFERENCES tickets
);
CREATE UNIQUE INDEX IF NOT EXISTS open_incident ON group_incidents(building,fault_type)
    WHERE status IN ('ALERT','CONFIRMED','IN_PROGRESS');
CREATE TABLE IF NOT EXISTS incident_reports (
    incident_id TEXT NOT NULL REFERENCES group_incidents, ticket_id TEXT NOT NULL REFERENCES tickets,
    PRIMARY KEY(incident_id,ticket_id)
);
"""


def register(conn, ticket, scope, now):
    fault = f"{ticket['device']}_{ticket['symptom']}"
    ticket_id = ticket["id"]
    if scope not in {"UNIT", "PUBLIC"} or fault not in RULES["faults"]:
        conn.execute("UPDATE fault_reports SET active=0 WHERE ticket_id=?", (ticket_id,))
        return None, []
    conn.execute(
        """INSERT INTO fault_reports VALUES (?,'A',?,?,?,1)
        ON CONFLICT(ticket_id) DO UPDATE SET active=1,
        reported_at=CASE WHEN active=0 OR fault_type!=excluded.fault_type THEN excluded.reported_at ELSE reported_at END,
        fault_type=excluded.fault_type""",
        (ticket_id, ticket["unit_id"], fault, now.isoformat()),
    )
    incident = conn.execute(
        """SELECT incident_id FROM group_incidents WHERE building='A' AND fault_type=?
        AND status IN ('ALERT','CONFIRMED','IN_PROGRESS')""",
        (fault,),
    ).fetchone()
    threshold = (now - timedelta(minutes=RULES["window_minutes"])).isoformat()
    recent = conn.execute(
        """SELECT ticket_id,unit_id FROM fault_reports
        WHERE building='A' AND fault_type=? AND reported_at>=? AND active=1""",
        (fault, threshold),
    ).fetchall()
    if incident:
        iid = incident[0]
        linked = [ticket_id]
    elif len({row["unit_id"] for row in recent}) >= RULES["minimum_units"]:
        iid = f"G-{uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO group_incidents VALUES (?,'A',?,'ALERT',?,?,NULL)",
            (iid, fault, now.isoformat(), now.isoformat()),
        )
        linked = [row["ticket_id"] for row in recent]
    else:
        return None, []
    new_links = []
    for tid in linked:
        if conn.execute("INSERT OR IGNORE INTO incident_reports VALUES (?,?)", (iid, tid)).rowcount:
            new_links.append(tid)
    return iid, new_links
