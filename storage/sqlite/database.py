import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import local
from uuid import uuid4

from maintenance.domain.errors import AccessDenied, StorageError
from maintenance.domain.technician import timestamp
from storage.catalog import employees, rows
from storage.sqlite import artifacts, billing, equipment, scheduling, v2_migration
from storage.sqlite.return_migration import migrate_returns
from storage.sqlite.reviews import Reviews
from storage.sqlite.ticket_intake import TicketIntake
from storage.sqlite.ticket_operations import TicketOperations
from storage.sqlite.ticket_returns import TicketReturns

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


TRANSITIONS = ("accept", "start", "resolve", "reject")


def one(conn, sql, params):
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


class Database(TicketIntake, TicketOperations, TicketReturns, Reviews):
    def __init__(self, path, *, clock=None, audit_root=None):
        self.path = path
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.audit_root = audit_root or path.parent / (
            "tickets" if path.name == "maintenance.sqlite3" else f"{path.stem}.tickets"
        )
        self._transaction = local()
        self._ready = False
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.executescript(SCHEMA + equipment.SCHEMA + v2_migration.SCHEMA)
        with self.connection(write=True) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(tickets)")}
            definitions = {
                "device_id": "TEXT REFERENCES unit_devices(device_id)",
                "urgent": "INTEGER NOT NULL DEFAULT 0",
                **dict.fromkeys(
                    (
                        "photo_review_id",
                        "photo_review_until",
                        "held_from",
                        "hold_reason",
                        "blocked_by",
                        "started_at",
                        "completed_at",
                        "closed_at",
                        "repair_content",
                    ),
                    "TEXT",
                ),
            }
            for key, definition in definitions.items():
                if key not in columns:
                    conn.execute(f"ALTER TABLE tickets ADD COLUMN {key} {definition}")
            conn.execute("CREATE INDEX IF NOT EXISTS tickets_device_id ON tickets(device_id)")
            v2_migration.prepare(conn)
            conn.executemany(
                "INSERT INTO units VALUES (?,?) ON CONFLICT(id) DO UPDATE SET region=excluded.region",
                rows("housing/units", ["unit_id", "region"]),
            )
            conn.executemany(
                """INSERT INTO technicians VALUES
                (:employee_id,:name,:skill,:region,:qualified,:available,:eta_minutes,:base_load,:capacity)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,skill=excluded.skill,region=excluded.region""",
                (person for person in employees() if person["role"] == "technician"),
            )
            equipment.load_catalog(conn)
            migrate_returns(conn)
            for event in conn.execute(
                """SELECT e.* FROM events e LEFT JOIN reviews r ON r.request_id=e.request_id
                        WHERE e.kind='ESCALATED' AND r.id IS NULL"""
            ).fetchall():
                detail = json.loads(event["detail"])
                conn.execute(
                    """INSERT INTO reviews(id,request_id,unit_id,detail,reason,urgent,created_at,ticket_id)
                    VALUES(?,?,?,?,?,1,?,?)""",
                    (
                        event["id"],
                        event["request_id"],
                        detail.get("unit_id"),
                        "历史升级记录",
                        detail.get("rule") or "历史紧急升级",
                        event["created_at"],
                        event["ticket_id"],
                    ),
                )
            v2_migration.seed(conn, self.now())
        self._ready = True
        self.archive_self_service()

    def now(self):
        return self.clock().astimezone(timezone.utc)

    @contextmanager
    def connection(self, write=False):
        active = getattr(self._transaction, "conn", None)
        if active is not None:
            yield active
            return
        conn = sqlite3.connect(self.path, timeout=35)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if write:
                self._transaction.conn = conn
            with conn:
                yield conn
            if write and self._ready:
                # The committed outbox survives projection failures and application restarts.
                conn.execute("BEGIN IMMEDIATE")
                with conn:
                    artifacts.sync(conn, self.audit_root)
        except sqlite3.Error as exc:
            raise StorageError("本地数据存储操作失败") from exc
        finally:
            if write:
                self._transaction.conn = None
            conn.close()

    def atomic(self):
        return self.connection(write=True)

    lookup = staticmethod(one)

    def ticket(self, conn, ticket_id):
        return self.lookup(conn, "SELECT * FROM tickets WHERE id=?", (ticket_id,))

    def record_event(self, conn, request_id, kind, detail, ticket_id=None, event_id=None):
        event_id = event_id or uuid4().hex
        conn.execute(
            "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?)",
            (
                event_id,
                request_id,
                ticket_id,
                kind,
                json.dumps(detail, ensure_ascii=False),
                self.now().isoformat(),
            ),
        )
        artifacts.dirty(conn, ticket_id)
        return event_id

    def get_unit(self, unit_id):
        with self.connection() as conn:
            return self.lookup(conn, "SELECT * FROM units WHERE id=?", (unit_id,))

    def asset(self, conn, device_id):
        return self.lookup(conn, equipment.ASSET_QUERY + " WHERE d.device_id=?", (device_id,))

    def room_devices(self, unit_id):
        with self.connection() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    equipment.ASSET_QUERY
                    + " WHERE d.unit_id=? AND d.removed_on IS NULL ORDER BY d.device_id",
                    (unit_id,),
                )
            ]

    def get_ticket(self, ticket_id):
        self.archive_self_service()
        with self.connection() as conn:
            return self.ticket(conn, ticket_id)

    def get_technician(self, technician_id):
        with self.connection() as conn:
            return next(iter(scheduling.summaries(conn, self.now(), technician_id)), None)

    def log_message(self, ticket_id, conversation_id, role, actor, content, attachments=(), message_id=None):
        with self.connection(write=True) as conn:
            return artifacts.message(
                conn, ticket_id, conversation_id, role, actor, content, self.now(), attachments, message_id
            )

    @staticmethod
    def evidence_records(conn, ticket_id):
        evidence = artifacts.evidence(conn, ticket_id)
        for item in evidence:
            item["analysis"] = json.loads(item["analysis"])
        return evidence

    @staticmethod
    def assert_ticket_scope(ticket, user):
        if (
            not ticket
            or (
                user.role == "resident"
                and (
                    ticket["unit_id"] != user.unit_id
                    or (ticket["owner_id"] and ticket["owner_id"] != user.id)
                )
            )
            or (
                user.role == "technician"
                and (not user.technician_id or ticket["assignee"] != user.technician_id)
            )
        ):
            raise AccessDenied("无权访问此工单")

    def audit(self, ticket_id, user):
        with self.connection() as conn:
            self.assert_ticket_scope(self.ticket(conn, ticket_id), user)
            records = artifacts.collect(conn, ticket_id)
            records["archive_pending"] = bool(
                conn.execute("SELECT 1 FROM audit_pending WHERE ticket_id=?", (ticket_id,)).fetchone()
            )
            if user.role != "admin":
                records["events"] = [
                    e for e in records["events"] if e["kind"] not in {"review_decision", "assign_ticket"}
                ]
            return records

    def save_image(self, ticket_id, user, content, mime, analysis, *, conversation_id=None, note=""):
        with self.connection(write=True) as conn:
            ticket = self.ticket(conn, ticket_id)
            self.assert_ticket_scope(ticket, user)
            now = self.now()
            aid = f"IMG-{uuid4().hex}"
            path = f"evidence/{aid}." + ("png" if mime == "image/png" else "jpg")
            conn.execute(
                "INSERT INTO ticket_images VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    ticket_id,
                    path,
                    mime,
                    hashlib.sha256(content).hexdigest(),
                    now.isoformat(),
                    user.id,
                    content,
                    json.dumps(analysis, ensure_ascii=False),
                ),
            )
            artifacts.message(
                conn, ticket_id, conversation_id, user.role, user.id, note or "上传故障图片", now, (aid,)
            )
            self.record_event(
                conn,
                ticket["request_id"],
                "evidence_uploaded",
                {"attachment_id": aid, "actor_id": user.id, "analysis_status": analysis["status"]},
                ticket_id,
            )
            return next(
                item for item in self.evidence_records(conn, ticket_id) if item["attachment_id"] == aid
            )

    def read_image(self, ticket_id, attachment_id, user):
        with self.connection() as conn:
            self.assert_ticket_scope(self.ticket(conn, ticket_id), user)
            row = self.lookup(
                conn,
                "SELECT content,mime_type FROM ticket_images WHERE ticket_id=? AND attachment_id=?",
                (ticket_id, attachment_id),
            )
            if not row:
                raise AccessDenied("无权访问此图片")
            return row

    def snapshot(self, *, unit_id=None, technician_id=None, owner_id=None):
        self.archive_self_service()
        with self.connection() as conn:
            now = self.now()
            where, params = ("", ())
            if unit_id:
                where, params = "WHERE k.unit_id=? AND (k.owner_id IS NULL OR k.owner_id=?)", (
                    unit_id,
                    owner_id,
                )
                if owner_id is None:
                    where, params = "WHERE k.unit_id=?", (unit_id,)
            elif technician_id:
                where, params = "WHERE k.assignee=?", (technician_id,)
            tickets = [
                dict(row)
                for row in conn.execute(
                    f"""
                SELECT k.*,t.name AS technician_name,u.region,d.location AS asset_location,m.model_name AS asset_model
                FROM tickets k LEFT JOIN technicians t ON t.id=k.assignee JOIN units u ON u.id=k.unit_id
                LEFT JOIN unit_devices d ON d.device_id=k.device_id LEFT JOIN device_models m ON m.model_id=d.model_id
                {where} ORDER BY k.urgent DESC,k.created_at DESC,k.rowid DESC""",
                    params,
                )
            ]
            people = scheduling.summaries(conn, now, technician_id)
            queue_by_ticket = {j["ticket_id"]: j for p in people for j in p["queue"]}
            ids = {ticket["id"] for ticket in tickets}
            for ticket in tickets:
                tid = ticket["id"]
                ticket["queue"] = queue_by_ticket.get(tid)
                ticket["wait_minutes"] = (ticket["queue"] or {}).get("wait_minutes")
                ticket["quotes"] = [
                    billing.present_quote(conn, quote)
                    for phase in ("ESTIMATED", "ACTUAL")
                    if (quote := billing.latest(conn, tid, phase))
                ]
                ticket["assessment"] = self.lookup(
                    conn, "SELECT * FROM assessments WHERE assessment_id=?", (ticket["assessment_id"],)
                )
                ticket["asset"] = self.asset(conn, ticket["device_id"])
                ticket["evidence"] = self.evidence_records(conn, tid)
                ticket["price"] = billing.price_for(conn, ticket, billing.business_date(now))
                ticket["diagnosis"] = json.loads(ticket["diagnosis_json"] or "null")
                ticket["conversation"] = artifacts.collect(conn, tid)["conversation"]
            events = []
            for row in conn.execute("SELECT * FROM events ORDER BY rowid"):
                entry = {**dict(row), "detail": json.loads(row["detail"])}
                if (
                    not where
                    or row["ticket_id"] in ids
                    or (unit_id and row["ticket_id"] is None and entry["detail"].get("unit_id") == unit_id)
                ):
                    if where and entry["kind"] == "assign_ticket":
                        entry["detail"].pop("candidates", None)
                    events.append(entry)
            reviews = (
                []
                if technician_id
                else [
                    dict(row)
                    for row in conn.execute(
                        "SELECT * FROM reviews ORDER BY urgent DESC,updated_at DESC,created_at DESC"
                    )
                    if not unit_id
                    or row["ticket_id"] in ids
                    or row["ticket_id"] is None
                    and row["unit_id"] == unit_id
                ]
            )
            units = [
                dict(row)
                for row in conn.execute("SELECT * FROM units ORDER BY id")
                if (not unit_id or row["id"] == unit_id)
                and (not technician_id or row["id"] in {t["unit_id"] for t in tickets})
            ]
            incidents = []
            for row in conn.execute("SELECT * FROM group_incidents ORDER BY created_at DESC"):
                links = [
                    dict(link)
                    for link in conn.execute(
                        """SELECT t.id,t.unit_id FROM incident_reports r JOIN tickets t ON t.id=r.ticket_id
                    WHERE r.incident_id=?""",
                        (row["incident_id"],),
                    )
                ]
                if not where or any(link["id"] in ids for link in links):
                    incidents.append(
                        {
                            **dict(row),
                            "reports": links if not where else [link for link in links if link["id"] in ids],
                        }
                    )
            if unit_id:
                for review in reviews:
                    review.pop("evidence_json", None)
                for ticket in tickets:
                    ticket.pop("inquiry_json", None)
                    ticket.pop("owner_id", None)
            if unit_id:
                people = [
                    {"id": p["id"], "name": p["name"]}
                    for p in people
                    if p["id"] in {t["assignee"] for t in tickets}
                ]
            return {
                "tickets": tickets,
                "technicians": people,
                "reviews": reviews,
                "events": events,
                "units": units,
                "incidents": incidents,
                **(
                    {"repair_price_catalog": billing.active_price_catalog(conn, billing.business_date(now))}
                    if not where
                    else {}
                ),
            }

    def reassess_open_ticket(self, ticket_id, words, evidence, report):
        with self.connection(write=True) as conn:
            ticket = self.ticket(conn, ticket_id)
            if not ticket or ticket["human_control"] or ticket["status"] in {"RESOLVED", "CANCELLED"}:
                return ticket
            latest = self.lookup(
                conn,
                "SELECT phase,rule_ids FROM assessments WHERE assessment_id=?",
                (ticket["assessment_id"],),
            )
            if latest and latest["phase"] == "ONSITE" and not evidence and words == ticket["original_text"]:
                return ticket
            conn.execute("UPDATE tickets SET original_text=? WHERE id=?", (words, ticket_id))
            payer, _ = billing.assessment(
                conn,
                ticket,
                self.asset(conn, ticket["device_id"]),
                self.now(),
                reason="派单后补充证据",
                words=words,
                observed_damage=any(e["analysis"].get("visible_damage") for e in evidence),
                conflict=bool(report.analysis.get("conflicting_evidence")),
                evidence=[e["attachment_id"] for e in evidence],
            )
            self.record_event(
                conn,
                ticket["request_id"],
                "assessment_updated",
                {"old": ticket["responsibility"], "new": payer},
                ticket_id,
            )
            updated = self.ticket(conn, ticket_id)
            if payer != ticket["responsibility"] or (
                report.device
                and report.symptom
                and (report.device, report.symptom) != (ticket["device"], ticket["symptom"])
            ):
                return self.escalate(
                    conn, updated, "新增证据影响责任或故障范围，需核实维修授权", "RESPONSIBILITY", False
                )
            return updated

    def record_responsibility_conflict(self, ticket_id, words, evidence):
        with self.connection(write=True) as conn:
            ticket = self.ticket(conn, ticket_id)
            billing.assessment(
                conn,
                ticket,
                self.asset(conn, ticket["device_id"]),
                self.now(),
                reason="新增证据冲突",
                words=words,
                conflict=True,
                evidence=[item["attachment_id"] for item in evidence],
            )
            self.record_event(
                conn,
                ticket["request_id"],
                "assessment_updated",
                {"old": ticket["responsibility"], "new": "UNDETERMINED"},
                ticket_id,
            )
