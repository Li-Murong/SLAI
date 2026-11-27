"""Preserve assignment provenance and recover quoted reports from saved conversations."""
import json


def migrate_returns(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(tickets)")}
    if "manual_dispatch" in columns:
        return
    conn.execute("ALTER TABLE tickets ADD COLUMN manual_dispatch INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE tickets ADD COLUMN return_count INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE tickets ADD COLUMN original_text TEXT")
    conn.execute("ALTER TABLE reviews ADD COLUMN original_text TEXT")
    conn.execute("""UPDATE tickets SET return_count=(SELECT COUNT(*) FROM assignments a
        WHERE a.ticket_id=tickets.id AND outcome='REJECTED'), manual_dispatch=EXISTS(
        SELECT 1 FROM reviews r WHERE r.ticket_id=tickets.id AND r.status='DISPATCHED')""")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_conversations'").fetchone():
        for row in conn.execute("SELECT unit_id,payload FROM web_conversations"):
            try:
                saved = json.loads(row["payload"])
                session = saved["session"]
                request_id = session["request_id"]
                words = [m["content"] for m in session["messages"] if m["role"] == "user"]
                if words and words[0] == f"当前房号为 {row['unit_id']}房。":
                    words.pop(0)
                if saved.get("state") == "ESCALATED":
                    # The safety shortcut can run before the latest message enters session history.
                    latest = next((m["content"] for m in reversed(saved["messages"]) if m["role"] == "user"), None)
                    if latest and (not words or words[-1] != latest):
                        words.append(latest)
                original = "\n".join(words)
            except (ValueError, KeyError, TypeError):
                continue
            if original:
                for table in ("tickets", "reviews"):
                    conn.execute(f"UPDATE {table} SET original_text=? WHERE request_id=? AND unit_id=?",
                                 (original, request_id, row["unit_id"]))
    for ticket in conn.execute("""SELECT * FROM tickets WHERE return_count>=2 AND manual_dispatch=0
            AND status NOT IN ('RESOLVED','CANCELLED')"""):
        conn.execute("""INSERT INTO reviews(id,request_id,unit_id,device,symptom,detail,original_text,reason,urgent,ticket_id)
            VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(request_id) DO NOTHING""",
            (f"E-{ticket['request_id']}", ticket["request_id"], ticket["unit_id"], ticket["device"], ticket["symptom"],
             ticket["original_text"] or ticket["detail"] or "", ticket["original_text"], "历史工单累计退回两次", ticket["urgent"], ticket["id"]))
        conn.execute("""UPDATE assignments SET outcome='AWAITING_REVIEW' WHERE ticket_id=?
            AND outcome IN ('PENDING_ACCEPTANCE','ACCEPTED','IN_PROGRESS','ON_HOLD')""", (ticket["id"],))
        conn.execute("""UPDATE tickets SET status='AWAITING_REVIEW', assignee=NULL, held_from=NULL,
            hold_reason=NULL, blocked_by=NULL WHERE id=?""", (ticket["id"],))
