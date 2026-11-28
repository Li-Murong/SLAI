import json
from uuid import uuid4
from datetime import timedelta, timezone

from maintenance.domain.responsibility import assess, RULES

PRICE_FIELDS = """price_id model_id device_type_id fault_type_id visit_fee_cents labor_fee_cents parts_fee_cents
    estimated_diagnosis_minutes estimated_repair_minutes suggested_parts effective_from effective_to""".split()
CHARGES = ("visit_fee_cents", "labor_fee_cents", "parts_fee_cents")


def business_date(now):
    return now.astimezone(timezone(timedelta(hours=8))).date().isoformat()


SCHEMA = """
CREATE TABLE IF NOT EXISTS repair_prices (
    price_id TEXT PRIMARY KEY, model_id TEXT REFERENCES device_models, device_type_id TEXT REFERENCES device_types,
    fault_type_id TEXT NOT NULL, visit_fee_cents INTEGER, labor_fee_cents INTEGER, parts_fee_cents INTEGER,
    estimated_diagnosis_minutes INTEGER NOT NULL CHECK(estimated_diagnosis_minutes>0), estimated_repair_minutes INTEGER,
    suggested_parts TEXT, effective_from TEXT NOT NULL, effective_to TEXT
);
CREATE TABLE IF NOT EXISTS assessments (
    assessment_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets, version INTEGER NOT NULL,
    previous_responsibility TEXT NOT NULL, current_responsibility TEXT NOT NULL, rule_ids TEXT NOT NULL,
    evidence_ids TEXT NOT NULL, assessment_summary TEXT NOT NULL, assessed_by TEXT NOT NULL,
    created_at TEXT NOT NULL, change_reason TEXT NOT NULL, phase TEXT NOT NULL, UNIQUE(ticket_id,version)
);
CREATE TABLE IF NOT EXISTS quotes (
    quote_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets, quote_type TEXT NOT NULL,
    version INTEGER NOT NULL, payer TEXT NOT NULL, line_items TEXT NOT NULL, total_amount_cents INTEGER NOT NULL,
    resident_payable_cents INTEGER NOT NULL, assessment_id TEXT NOT NULL REFERENCES assessments,
    price_rule_ids TEXT NOT NULL, status TEXT NOT NULL, created_by TEXT NOT NULL, created_at TEXT NOT NULL,
    confirmed_by TEXT, confirmed_at TEXT, confirmation_message_id TEXT,
    purpose TEXT NOT NULL DEFAULT 'REPAIR' CHECK(purpose IN ('REPAIR','DIAGNOSIS')),
    UNIQUE(ticket_id,quote_type,version)
);
"""


def price_for(conn, ticket, today):
    row = conn.execute(
        """SELECT p.* FROM repair_prices p LEFT JOIN unit_devices d ON d.device_id=?
        WHERE p.fault_type_id=? AND (p.model_id=d.model_id OR p.model_id IS NULL AND p.device_type_id=?)
        AND p.effective_from<=? AND (p.effective_to IS NULL OR p.effective_to>=?)
        ORDER BY p.model_id IS NULL,p.effective_from DESC,p.price_id LIMIT 1""",
        (ticket["device_id"], f"{ticket['device']}_{ticket['symptom']}", ticket["device"], today, today),
    ).fetchone()
    return dict(row) if row else None


def active_price_catalog(conn, today):
    rows = conn.execute(
        """SELECT p.*, m.model_name, COALESCE(p.device_type_id, m.device_type_id) AS catalog_device
           FROM repair_prices p LEFT JOIN device_models m USING(model_id)
           WHERE p.effective_from<=? AND (p.effective_to IS NULL OR p.effective_to>=?)
           ORDER BY catalog_device,p.fault_type_id,p.model_id,p.effective_from DESC,p.price_id""",
        (today, today),
    )
    current = {}
    for row in rows:
        key = (row["fault_type_id"], row["model_id"], row["catalog_device"])
        current.setdefault(key, dict(row))
    return list(current.values())


def valid_line_items(items):
    return (
        isinstance(items, dict)
        and set(items) == set(CHARGES)
        and all(type(value) is int and 0 <= value <= 10_000_000 for value in items.values())
    )


def resident_evidence(conn, ticket):
    messages = conn.execute(
        "SELECT message_id,content FROM ticket_messages WHERE ticket_id=? AND role='resident' ORDER BY sequence_number",
        (ticket["id"],),
    ).fetchall()
    words = "\n".join(filter(None, [ticket["original_text"], *(m["content"] for m in messages)]))
    return words, [m["message_id"] for m in messages]


def assessment(
    conn,
    ticket,
    asset,
    now,
    *,
    actor="agent",
    reason="新增报修证据",
    phase="PRELIMINARY",
    override=None,
    words=None,
    conflict=False,
    observed_damage=False,
    onsite_cause="",
    evidence=(),
):
    payer, rule, summary = assess(
        asset,
        ticket["symptom"],
        words or ticket["original_text"] or "",
        business_date(now),
        conflict=conflict,
        observed_damage=observed_damage,
        onsite_cause=onsite_cause,
    )
    if phase == "PRELIMINARY" and payer == "RESIDENT" and observed_damage and ticket["symptom"] in {"damage", "tap_damage"}:
        summary = "住户说明本人造成损坏，照片显示对应部位破损。本次责任和预估费用仅针对该处破损"
    if override:
        payer, rule, summary = override, RULES["manual_rule"], reason
    aid = f"A-{uuid4().hex}"
    conn.execute(
        """INSERT INTO assessments SELECT ?,?,COALESCE(MAX(version),0)+1,?,?,?,?,?,?,?,?,?
        FROM assessments WHERE ticket_id=?""",
        (
            aid,
            ticket["id"],
            ticket["responsibility"],
            payer,
            json.dumps([rule]),
            json.dumps(list(evidence), ensure_ascii=False),
            summary,
            actor,
            now.isoformat(),
            reason,
            phase,
            ticket["id"],
        ),
    )
    if ticket["responsibility"] != payer:
        supersede(conn, ticket["id"])
    conn.execute("UPDATE tickets SET responsibility=?,assessment_id=? WHERE id=?", (payer, aid, ticket["id"]))
    return payer, aid


def supersede(conn, ticket_id, quote_type=None):
    conn.execute(
        """UPDATE quotes SET status='SUPERSEDED' WHERE ticket_id=? AND status!='SUPERSEDED'
                    AND quote_type=COALESCE(?,quote_type)""",
        (ticket_id, quote_type),
    )


def latest(conn, ticket_id, quote_type):
    row = conn.execute(
        "SELECT * FROM quotes WHERE ticket_id=? AND quote_type=? ORDER BY version DESC LIMIT 1",
        (ticket_id, quote_type),
    ).fetchone()
    return dict(row) if row else None


def quote_assessment(conn, assessment_id):
    return conn.execute(
        "SELECT assessment_summary, rule_ids FROM assessments WHERE assessment_id=?", (assessment_id,)
    ).fetchone()


def present_quote(conn, quote):
    basis = quote_assessment(conn, quote["assessment_id"])
    summary = basis["assessment_summary"] if basis else None
    if quote["purpose"] == "DIAGNOSIS":
        summary = "本次费用用于管理员安排的现场诊断，维修费用归属将在核实后另行说明。"
    return {**quote, "line_items": json.loads(quote["line_items"]), "responsibility_basis": summary}


def quote(conn, ticket, quote_type, line_items, rules, now, actor, *, purpose="REPAIR", payer_override=None):
    total = sum(line_items.values())
    payer = payer_override or ticket["responsibility"]
    payable = total if payer == "RESIDENT" else 0
    current = latest(conn, ticket["id"], quote_type)
    items = json.dumps(line_items, sort_keys=True)
    if (
        current
        and current["status"] not in {"SUPERSEDED", "DISPUTED"}
        and current["line_items"] == items
        and current["payer"] == payer
        and current["purpose"] == purpose
        and quote_type == "ESTIMATED"
        and quote_assessment(conn, current["assessment_id"]) == quote_assessment(conn, ticket["assessment_id"])
    ):
        return current
    supersede(conn, ticket["id"], quote_type)
    if quote_type == "ESTIMATED":
        conn.execute("UPDATE tickets SET authorized=0 WHERE id=?", (ticket["id"],))
    conn.execute(
        """INSERT INTO quotes(quote_id,ticket_id,quote_type,version,payer,line_items,total_amount_cents,
        resident_payable_cents,assessment_id,price_rule_ids,status,created_by,created_at,purpose) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            f"Q-{uuid4().hex}",
            ticket["id"],
            quote_type,
            current["version"] + 1 if current else 1,
            payer,
            items,
            total,
            payable,
            ticket["assessment_id"],
            json.dumps(rules),
            "PENDING_CONFIRMATION" if quote_type == "ESTIMATED" or payer == "RESIDENT" else "NOT_REQUIRED",
            actor,
            now.isoformat(),
            purpose,
        ),
    )
    return latest(conn, ticket["id"], quote_type)
