import json
import sqlite3
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from maintenance.domain.dispatch import rank_candidates
from maintenance.domain.models import DEVICES, Report
from maintenance.domain.errors import AssetSelectionRequired, StorageError
from storage.sqlite import equipment
from storage.sqlite.return_migration import migrate_returns
from maintenance.domain.constants import RETURN_REASONS
from storage.catalog import employees, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS units (
    id TEXT PRIMARY KEY, region TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS technicians (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, skill TEXT NOT NULL,
    region TEXT NOT NULL, qualified INTEGER NOT NULL, available INTEGER NOT NULL,
    eta INTEGER NOT NULL, base_load INTEGER NOT NULL, capacity INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
    unit_id TEXT NOT NULL REFERENCES units(id), device TEXT NOT NULL,
    symptom TEXT NOT NULL, detail TEXT, reported_at TEXT, status TEXT NOT NULL,
    assignee TEXT REFERENCES technicians(id), reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id),
    technician_id TEXT NOT NULL REFERENCES technicians(id), outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, unit_id TEXT, device TEXT, symptom TEXT,
    detail TEXT NOT NULL, reason TEXT NOT NULL, urgent INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
    ticket_id TEXT REFERENCES tickets(id), decided_by TEXT, decision_note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, decided_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, request_id TEXT NOT NULL, ticket_id TEXT REFERENCES tickets(id),
    kind TEXT NOT NULL, detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

ACTIVE = ("PENDING_ACCEPTANCE", "ACCEPTED", "IN_PROGRESS")
TRANSITIONS = {
    "accept": ("PENDING_ACCEPTANCE", "ACCEPTED"),
    "start": ("ACCEPTED", "IN_PROGRESS"),
    "resolve": ("IN_PROGRESS", "RESOLVED"),
    "reject": ("PENDING_ACCEPTANCE", "UNASSIGNED"),
}


def one(conn, sql: str, params: tuple) -> dict | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.executescript(SCHEMA + equipment.SCHEMA)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(tickets)")}
            if "device_id" not in columns:
                conn.execute("ALTER TABLE tickets ADD COLUMN device_id TEXT REFERENCES unit_devices(device_id)")
            if "urgent" not in columns:
                conn.execute("ALTER TABLE tickets ADD COLUMN urgent INTEGER NOT NULL DEFAULT 0")
            for column in ("held_from", "hold_reason", "blocked_by"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE tickets ADD COLUMN {column} TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS tickets_device_id ON tickets(device_id)")
            for column in ("started_at", "completed_at", "closed_at", "repair_content"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE tickets ADD COLUMN {column} TEXT")
        with self.connection(write=True) as conn:
            conn.executemany("INSERT INTO units VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET region=excluded.region",
                             rows("housing/units", ["unit_id", "region"]))
            conn.executemany("""
                INSERT INTO technicians (id, name, skill, region, qualified, available, eta, base_load, capacity)
                VALUES (:employee_id, :name, :skill, :region, :qualified, :available, :eta_minutes, :base_load, :capacity)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name, skill=excluded.skill, region=excluded.region
            """, (person for person in employees() if person["role"] == "technician"))
            equipment.load_catalog(conn)
            migrate_returns(conn)
            for event in conn.execute("""SELECT e.id, e.request_id, e.detail, e.created_at FROM events e
                LEFT JOIN reviews r ON r.request_id=e.request_id WHERE e.kind='ESCALATED' AND r.id IS NULL"""):
                detail = json.loads(event["detail"])
                conn.execute("""INSERT INTO reviews (id, request_id, unit_id, detail, reason, urgent, created_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?)""", (event["id"], event["request_id"], detail.get("unit_id"),
                    "历史升级记录，请核实现场情况及处理结果。", detail.get("rule") or "历史紧急升级", event["created_at"]))


    @contextmanager
    def connection(self, write=False):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        except sqlite3.Error as exc:
            raise StorageError("本地数据存储操作失败") from exc
        finally:
            conn.close()

    def get_unit(self, unit_id: str) -> dict | None:
        with self.connection() as conn:
            return one(conn, "SELECT * FROM units WHERE id = ?", (unit_id,))

    def room_devices(self, unit_id):
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(equipment.ASSET_QUERY +
                " WHERE d.unit_id=? AND d.removed_on IS NULL ORDER BY d.device_id", (unit_id,))]

    def get_ticket(self, ticket_id: str) -> dict | None:
        with self.connection() as conn:
            return one(conn, "SELECT * FROM tickets WHERE id = ?", (ticket_id,))

    def get_technician(self, technician_id: str) -> dict | None:
        with self.connection() as conn:
            return one(conn, "SELECT id, name, skill, region, available, eta FROM technicians WHERE id = ?", (technician_id,))

    def snapshot(self, *, unit_id=None, technician_id=None) -> dict:
        """Return only the rows in an account's permitted scope."""
        where, params = "", ()
        if unit_id is not None:
            where, params = "WHERE k.unit_id = ?", (unit_id,)
        elif technician_id is not None:
            where, params = "WHERE k.assignee = ?", (technician_id,)
        with self.connection() as conn:
            tickets = [dict(row) for row in conn.execute(f"""
                SELECT k.*, t.name AS technician_name, t.eta, u.region, d.location AS asset_location, m.model_name AS asset_model
                FROM tickets k LEFT JOIN technicians t ON t.id = k.assignee
                JOIN units u ON u.id = k.unit_id
                LEFT JOIN unit_devices d ON d.device_id = k.device_id
                LEFT JOIN device_models m ON m.model_id = d.model_id {where}
                ORDER BY k.urgent DESC, k.created_at DESC, k.rowid DESC
            """, params)]
            if unit_id is not None:
                for ticket in tickets:
                    ticket.pop("blocked_by", None)
            ticket_ids = {ticket["id"] for ticket in tickets}
            events = []
            for row in conn.execute("SELECT * FROM events ORDER BY created_at, rowid"):
                event = {**dict(row), "detail": json.loads(row["detail"])}
                if not where or event["ticket_id"] in ticket_ids or (
                    unit_id is not None and event["kind"] == "ESCALATED" and event["detail"].get("unit_id") == unit_id
                ):
                    events.append(event)
            technicians = [dict(row) for row in conn.execute("SELECT id, name, skill, region, available, eta FROM technicians ORDER BY id")]
            units = [dict(row) for row in conn.execute("SELECT * FROM units ORDER BY id")]
            if unit_id is not None:
                units = [unit for unit in units if unit["id"] == unit_id]
                assignees = {ticket["assignee"] for ticket in tickets}
                technicians = [person for person in technicians if person["id"] in assignees]
            elif technician_id is not None:
                technicians = [person for person in technicians if person["id"] == technician_id]
                units = [unit for unit in units if unit["id"] in {ticket["unit_id"] for ticket in tickets}]
            reviews = []
            if technician_id is None:
                condition = "WHERE unit_id = ?" if unit_id is not None else ""
                reviews = [dict(row) for row in conn.execute(
                    f"SELECT * FROM reviews {condition} ORDER BY urgent DESC, created_at DESC, rowid DESC",
                    (unit_id,) if unit_id is not None else ())]
            return {"reviews": reviews, "tickets": tickets, "events": events, "technicians": technicians, "units": units}

    @staticmethod
    def find_open_tickets(conn, report: Report, device_id=None) -> dict | None:
        return one(
            conn,
            """SELECT * FROM tickets WHERE unit_id = ? AND device = ? AND symptom = ?
               AND device_id IS ? AND (symptom != 'other' AND device != 'other' OR detail IS ?)
               AND status NOT IN ('RESOLVED', 'CANCELLED') ORDER BY created_at, id LIMIT 1""",
            (report.unit_id, report.device, report.symptom, device_id, report.detail),
        )

    @staticmethod
    def find_technicians(conn, device: str, region: str, excluded: set[str], *, include_full=False) -> list[dict]:
        rows = conn.execute(
            """SELECT t.id, t.name, t.eta, t.capacity, t.base_load + (
                   SELECT COUNT(*) FROM tickets k WHERE k.assignee = t.id
                   AND k.status IN (?, ?, ?)
               ) AS workload
               FROM technicians t WHERE t.skill = ? AND t.region = ?
               AND t.qualified = 1 AND t.available = 1""",
            (*ACTIVE, device, region),
        )
        return [dict(row) for row in rows if row["id"] not in excluded and (include_full or row["workload"] < row["capacity"])]

    @staticmethod
    def record_event(conn, request_id, kind, detail, ticket_id=None, event_id=None):
        event_id = event_id or uuid4().hex
        conn.execute(
            """INSERT OR IGNORE INTO events (id, request_id, ticket_id, kind, detail)
               VALUES (?, ?, ?, ?, ?)""",
            (event_id, request_id, ticket_id, kind, json.dumps(detail, ensure_ascii=False)),
        )
        return event_id

    def escalate_to_human(self, request_id, rule, report, detail, urgent):
        review_id = f"E-{request_id}"
        with self.connection(write=True) as conn:
            unit = one(conn, "SELECT id FROM units WHERE id=?", (report.unit_id,))
            unit_id = unit["id"] if unit else None
            conn.execute("""INSERT INTO reviews(id, request_id, unit_id, device, symptom, detail, reason, urgent, original_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(request_id) DO NOTHING""",
                (review_id, request_id, unit_id, report.device, report.symptom, detail, rule, int(urgent), detail))
            self.record_event(conn, request_id, "ESCALATED", {"rule": rule, "unit_id": report.unit_id},
                              event_id=review_id)
        return review_id

    def decide_review(self, review_id, action, actor_id, note, *, unit_id=None, device=None, urgent=False, assignee=None):
        with self.connection(write=True) as conn:
            review = one(conn, "SELECT * FROM reviews WHERE id=?", (review_id,))
            if not review or review["status"] != "PENDING":
                raise ValueError("复核事项已处理或不存在")
            ticket_id = review["ticket_id"]
            priority = bool(review["urgent"] or urgent)
            unit_id = review["unit_id"] or unit_id
            if action == "review_dispatch":
                unit = one(conn, "SELECT region FROM units WHERE id=?", (unit_id,))
                if not unit or device not in DEVICES:
                    raise ValueError("请选择有效房间和维修专业")
                if ticket_id:
                    conn.execute("""UPDATE tickets SET symptom=CASE WHEN device=? THEN symptom ELSE 'other' END,
                        device_id=CASE WHEN device=? THEN device_id END, device=?, urgent=? WHERE id=?""",
                        (device, device, device, int(priority), ticket_id))
                else:
                    ticket_id = f"T-{uuid4().hex[:12]}"
                    conn.execute("""INSERT INTO tickets(id, request_id, unit_id, device, symptom, detail, status, reason, urgent, original_text)
                        VALUES (?, ?, ?, ?, ?, ?, 'UNASSIGNED', ?, ?, ?)""",
                        (ticket_id, review["request_id"], unit_id, device,
                         review["symptom"] if review["device"] == device and review["symptom"] else "other",
                         review["detail"], note, int(priority), review["original_text"]))
                    self.record_event(conn, review["request_id"], "create_ticket", {"reason": note}, ticket_id)
                ranked = self.assign_ticket(conn, ticket_id, review["request_id"], device, unit["region"], set(),
                                            urgent=priority, actor_id=actor_id, preferred=assignee)
                if not ranked:
                    raise ValueError("当前没有可接单的合格维修工，事项仍待复核，可稍后重试")
                conn.execute("UPDATE tickets SET manual_dispatch=1 WHERE id=?", (ticket_id,))
                status = "DISPATCHED"
            elif action == "review_close":
                if ticket_id:
                    conn.execute("UPDATE tickets SET status='CANCELLED', reason=?, closed_at=CURRENT_TIMESTAMP WHERE id=?",
                                 (note, ticket_id))
                status = "CLOSED"
            else:
                raise ValueError("未知复核操作")
            conn.execute("""UPDATE reviews SET status=?, ticket_id=?, decided_by=?, decision_note=?,
                decided_at=CURRENT_TIMESTAMP, unit_id=?, urgent=? WHERE id=?""",
                (status, ticket_id, actor_id, note, unit_id, int(priority), review_id))
            self.record_event(conn, review["request_id"], "review_decision",
                              {"action": action, "actor_id": actor_id, "note": note, "review_id": review_id}, ticket_id)
            return one(conn, "SELECT * FROM reviews WHERE id=?", (review_id,))

    def create_ticket(self, request_id: str, report: Report, resolved=False, *, device_id=None, original_text=None) -> tuple[dict, list[dict], bool]:
        with self.connection(write=True) as conn:
            existing = one(conn, "SELECT * FROM tickets WHERE request_id = ?", (request_id,))
            if existing:
                return existing, [], True
            duplicate = one(conn, """SELECT t.* FROM events e JOIN tickets t ON t.id=e.ticket_id
                WHERE e.id=? AND e.kind='additional_report'""", (f"additional-report-{request_id}",))
            if duplicate:
                return duplicate, [], True
            candidates = list(conn.execute(equipment.ASSET_QUERY +
                " WHERE d.unit_id=? AND m.device_type_id=? AND removed_on IS NULL ORDER BY device_id",
                (report.unit_id, report.device)))
            if device_id == "":
                device_id = None
            elif device_id is None and len(candidates) > 1:
                options = "、".join(f"{row['location']}（{row['device_id']}）" for row in candidates)
                raise AssetSelectionRequired(f"请选择要报修的设备：{options}。请在确认指令后加空格和设备编号，清单外的设备可填「未登记」。")
            elif device_id is not None and device_id not in [row["device_id"] for row in candidates]:
                raise AssetSelectionRequired("该设备与本次报修不匹配，请重新选择。")
            existing = self.find_open_tickets(conn, report, device_id)
            if existing:
                if original_text:
                    event_id = f"additional-report-{request_id}"
                    self.record_event(conn, request_id, "additional_report", {}, existing["id"], event_id)
                    if original_text != existing["original_text"]:
                        existing["original_text"] = "\n\n".join(filter(None, (existing["original_text"], original_text)))
                        conn.execute("UPDATE tickets SET original_text=? WHERE id=?", (existing["original_text"], existing["id"]))
                        conn.execute("UPDATE reviews SET original_text=? WHERE ticket_id=? AND status='PENDING'",
                                     (existing["original_text"], existing["id"]))
                return existing, [], True
            unit = one(conn, "SELECT * FROM units WHERE id = ?", (report.unit_id,))
            if unit is None:
                raise ValueError("房号不存在")
            ticket_id = f"T-{uuid4().hex[:12]}"
            status = "RESOLVED" if resolved else "UNASSIGNED"
            reason = "租户确认已恢复" if resolved else "等待匹配"
            conn.execute(
                """INSERT INTO tickets (id, request_id, unit_id, device, symptom, detail, reported_at, status, reason, device_id, original_text)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (ticket_id, request_id, report.unit_id, report.device, report.symptom, report.detail,
                 report.reported_at, status, reason, device_id, original_text),
            )
            self.record_event(conn, request_id, "create_ticket", {"status": status, "reason": reason}, ticket_id)
            ranked = [] if resolved else self.assign_ticket(
                conn, ticket_id, request_id, report.device, unit["region"], set(),
            )
        return self.get_ticket(ticket_id), ranked, False

    def assign_ticket(self, conn, ticket_id, request_id, device, region, excluded, *, urgent=False, actor_id=None, preferred=None):
        if preferred:
            if not one(conn, "SELECT id FROM technicians WHERE id=?", (preferred,)):
                raise ValueError("选择的维修工不存在")
            excluded = excluded | {row[0] for row in conn.execute("SELECT id FROM technicians WHERE id<>?", (preferred,))}
        ranked = rank_candidates(self.find_technicians(conn, device, region, excluded))
        if urgent and not ranked:
            candidates = self.find_technicians(conn, device, region, excluded, include_full=True)
            for candidate in rank_candidates(candidates):
                if candidate["workload"] != candidate["capacity"]:
                    continue
                victim = one(conn, """SELECT * FROM tickets WHERE assignee=? AND urgent=0
                    AND status IN (?, ?, ?) ORDER BY CASE status WHEN 'PENDING_ACCEPTANCE' THEN 0
                    WHEN 'ACCEPTED' THEN 1 ELSE 2 END, created_at DESC, id LIMIT 1""",
                    (candidate["id"], *ACTIVE))
                if victim:
                    self.hold_ticket(conn, victim, "紧急工单优先处理", actor_id, blocked_by=ticket_id)
                    ranked = [candidate]
                    break
        person = ranked[0] if ranked else None
        if person:
            status, assignee = "PENDING_ACCEPTANCE", person["id"]
            reason = f"{person['name']}，模拟 ETA {person['eta']} 分钟，当前负载 {person['workload']}，评分 {person['score']:.3f}"
            conn.execute("INSERT INTO assignments (ticket_id, technician_id, outcome) VALUES (?, ?, ?)",
                         (ticket_id, assignee, status))
        else:
            status, assignee, reason = "UNASSIGNED", None, "无满足约束的可用人员，等待人工协调"
        conn.execute("UPDATE tickets SET status = ?, assignee = ?, reason = ? WHERE id = ?",
                     (status, assignee, reason, ticket_id))
        self.record_event(conn, request_id, "assign_ticket", {"old": "UNASSIGNED", "new": status, "reason": reason}, ticket_id)
        return ranked

    def hold_ticket(self, conn, ticket, note, actor_id, *, blocked_by=None):
        if ticket["status"] not in ACTIVE or not note.strip():
            raise ValueError("仅可挂起待接单或处理中的工单，并须填写原因")
        conn.execute("""UPDATE tickets SET status='ON_HOLD', held_from=status, hold_reason=?, blocked_by=?
                        WHERE id=?""", (note, blocked_by, ticket["id"]))
        conn.execute("""UPDATE assignments SET outcome='ON_HOLD' WHERE ticket_id=?
            AND technician_id=? AND outcome=?""", (ticket["id"], ticket["assignee"], ticket["status"]))
        self.record_event(conn, ticket["request_id"], "update_ticket",
                          {"old": ticket["status"], "new": "ON_HOLD", "action": "hold", "note": note,
                           "actor_id": actor_id}, ticket["id"])

    def update_ticket(self, ticket_id: str, action: str, *, note: str = "",
                      completed_at: str | None = None, technician_id: str | None = None,
                      unit_id: str | None = None, actor_id: str | None = None) -> dict:
        if action in {"return", "reject"}:
            raise ValueError("退单需要选择原因并通过退单复判流程提交")
        if action not in {*TRANSITIONS, "cancel", "note", "hold", "resume"}:
            raise ValueError("未知工单操作")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connection(write=True) as conn:
            ticket = one(conn, "SELECT * FROM tickets WHERE id = ?", (ticket_id,))
            if ticket is None:
                raise ValueError("工单不存在")
            if technician_id is not None and ticket["assignee"] != technician_id:
                raise ValueError("工单已改派，请刷新后重试")
            if unit_id is not None and ticket["unit_id"] != unit_id:
                raise ValueError("无法操作其他房号的工单")
            previous = ticket["status"]
            if action == "hold":
                self.hold_ticket(conn, ticket, note, actor_id)
                return one(conn, "SELECT * FROM tickets WHERE id=?", (ticket_id,))
            if action == "resume":
                allowed, status = {"ON_HOLD"}, ticket["held_from"]
                if previous != "ON_HOLD" or status not in ACTIVE:
                    raise ValueError("当前工单未挂起")
                blocker = one(conn, "SELECT status, assignee FROM tickets WHERE id=?", (ticket["blocked_by"],))
                if blocker and blocker["assignee"] == ticket["assignee"] and blocker["status"] in ACTIVE:
                    raise ValueError("优先工单仍在处理，请稍后恢复")
                unit = one(conn, "SELECT region FROM units WHERE id=?", (ticket["unit_id"],))
                eligible = self.find_technicians(conn, ticket["device"], unit["region"], set())
                if ticket["assignee"] not in {row["id"] for row in eligible}:
                    raise ValueError("当前维修人员不可用或容量已满")
            elif action == "cancel":
                allowed, status = {*ACTIVE, "ON_HOLD", "UNASSIGNED", "AWAITING_REVIEW"}, "CANCELLED"
            elif action == "note":
                allowed, status = {"ACCEPTED", "IN_PROGRESS"}, previous
            else:
                expected, status = TRANSITIONS[action]
                allowed = {expected}
            if previous not in allowed:
                raise ValueError("工单不存在或当前状态不允许此操作")
            if action == "resolve":
                end = datetime.fromisoformat(completed_at) if completed_at else datetime.now(timezone.utc)
                if end.tzinfo is None:
                    raise ValueError("完成时间必须包含时区")
                start = datetime.fromisoformat(ticket["started_at"] or ticket["created_at"]).replace(tzinfo=timezone.utc)
                if end < start or end > datetime.now(timezone.utc):
                    raise ValueError("完成时间不能早于开工时间或晚于当前时间")
                completed_at = end.astimezone(timezone.utc).isoformat(timespec="seconds")
            conn.execute(
                """UPDATE assignments SET outcome = ? WHERE ticket_id = ? AND technician_id = ? AND outcome = ?""",
                (status, ticket_id, ticket["assignee"], previous),
            )
            conn.execute("UPDATE tickets SET status = ?, reason = ? WHERE id = ?", (status, f"维修操作：{action}", ticket_id))
            if previous == "ON_HOLD":
                conn.execute("UPDATE tickets SET held_from=NULL, hold_reason=NULL, blocked_by=NULL WHERE id=?", (ticket_id,))
            if action == "start":
                conn.execute("UPDATE tickets SET started_at = ? WHERE id = ?", (now, ticket_id))
            if action == "resolve":
                conn.execute("UPDATE tickets SET completed_at = ?, repair_content = ? WHERE id = ?",
                             (completed_at, note or ticket["repair_content"], ticket_id))
            if action == "note":
                conn.execute("UPDATE tickets SET repair_content = ? WHERE id = ?", (note, ticket_id))
            if action == "cancel":
                conn.execute("""UPDATE reviews SET status='CLOSED', decided_at=CURRENT_TIMESTAMP, decided_by=?,
                    decision_note='住户结束报修' WHERE ticket_id=? AND status='PENDING'""", (actor_id, ticket_id))
                conn.execute("UPDATE tickets SET closed_at = ? WHERE id = ?", (now, ticket_id))
            self.record_event(conn, ticket["request_id"], "update_ticket",
                              {"old": previous, "new": status, "action": action, "note": note,
                               "technician_id": technician_id, "unit_id": unit_id,
                               "completed_at": completed_at, "actor_id": actor_id}, ticket_id)
        return self.get_ticket(ticket_id)

    def apply_return(self, ticket, technician_id, actor_id, reason, note, report, review, urgent):
        """Commit one rejection and its routing outcome after the model call, checking ownership again."""
        ticket_id = ticket["id"]
        with self.connection(write=True) as conn:
            current = one(conn, "SELECT * FROM tickets WHERE id=?", (ticket_id,))
            if not current or current["manual_dispatch"]:
                raise ValueError("人工派单不能退回")
            if (not technician_id or current["assignee"] != technician_id or current["status"] not in (*ACTIVE, "ON_HOLD")
                    or current["status"] != ticket["status"] or current["hold_reason"] != ticket["hold_reason"]
                    or current["return_count"] != ticket["return_count"] or current["original_text"] != ticket["original_text"]):
                raise ValueError("工单已变更，请刷新后重试")
            count = current["return_count"] + 1
            if count >= 2:
                review = "累计退回两次，需管理员派单"
            if reason not in RETURN_REASONS:
                raise ValueError("请选择有效的退回原因")
            request = current["request_id"]
            conn.execute("""UPDATE assignments SET outcome='REJECTED'
                WHERE ticket_id=? AND technician_id=? AND outcome=?""", (ticket_id, technician_id, current["status"]))
            conn.execute("""UPDATE tickets SET status='UNASSIGNED', assignee=NULL, return_count=?,
                held_from=NULL, hold_reason=NULL, blocked_by=NULL WHERE id=?""", (count, ticket_id))
            self.record_event(conn, request, "update_ticket", {"action":"return", "old":current["status"],
                "new":"UNASSIGNED", "return_reason": reason, "note":note, "return_count":count,
                "technician_id":technician_id, "actor_id":actor_id}, ticket_id)
            if not review:
                conn.execute("""UPDATE tickets SET device_id=CASE WHEN device=? THEN device_id END,
                    device=?, symptom=? WHERE id=?""", (report.device, report.device, report.symptom, ticket_id))
                self.record_event(conn, request, "reassessed", {"device": report.device, "symptom": report.symptom,
                    "previous_device":current["device"], "previous_symptom":current["symptom"]}, ticket_id)
                excluded = {row[0] for row in conn.execute(
                    "SELECT technician_id FROM assignments WHERE ticket_id=? AND outcome='REJECTED'", (ticket_id,))}
                region = conn.execute("SELECT region FROM units WHERE id=?", (current["unit_id"],)).fetchone()[0]
                if not self.assign_ticket(conn, ticket_id, request, report.device, region, excluded, urgent=bool(current["urgent"])):
                    review = "退单复判后暂无合适维修工"
            if review:
                conn.execute("UPDATE tickets SET status='AWAITING_REVIEW', reason=?, urgent=MAX(urgent,?) WHERE id=?",
                             (review, int(urgent), ticket_id))
                conn.execute("""INSERT INTO reviews(id, request_id, unit_id, device, symptom, detail, original_text,
                    reason, urgent, ticket_id) SELECT ?, request_id, unit_id, device, symptom, COALESCE(original_text, detail, ''),
                    original_text, reason, urgent, id FROM tickets WHERE id=?""", (f"E-{request}", ticket_id))
                self.record_event(conn, request, "ESCALATED", {"reason":review, "unit_id":current["unit_id"]}, ticket_id)
            return one(conn, "SELECT * FROM tickets WHERE id=?", (ticket_id,))
