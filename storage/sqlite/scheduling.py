from math import ceil

from maintenance.domain.dispatch import rank_candidates
from maintenance.domain.technician import DISPATCH, Job, Technician, timestamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS technician_skills (
    technician_id TEXT REFERENCES technicians(id), device_type_id TEXT REFERENCES device_types,
    qualification TEXT NOT NULL, warranty_eligible INTEGER NOT NULL CHECK(warranty_eligible IN (0,1)),
    PRIMARY KEY(technician_id,device_type_id)
);
CREATE TABLE IF NOT EXISTS technician_queue (
    queue_item_id INTEGER PRIMARY KEY, technician_id TEXT NOT NULL REFERENCES technicians,
    ticket_id TEXT NOT NULL REFERENCES tickets, task_type TEXT NOT NULL CHECK(task_type IN ('DIAGNOSIS','REPAIR')),
    sequence_number INTEGER NOT NULL, priority INTEGER NOT NULL,
    estimated_minutes INTEGER NOT NULL CHECK(estimated_minutes > 0),
    started_at TEXT, finished_at TEXT, accumulated_work_seconds INTEGER NOT NULL DEFAULT 0 CHECK(accumulated_work_seconds>=0),
    remaining_override_minutes INTEGER CHECK(remaining_override_minutes>0), override_work_seconds INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK(status IN ('QUEUED','RUNNING','WAITING_CONFIRMATION','SUSPENDED','COMPLETED','RETURNED','CANCELLED')),
    updated_at TEXT NOT NULL, running_since TEXT,
    CHECK((status='RUNNING')=(running_since IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS single_running_job ON technician_queue(technician_id) WHERE status='RUNNING';
CREATE UNIQUE INDEX IF NOT EXISTS single_live_ticket ON technician_queue(ticket_id)
    WHERE status IN ('QUEUED','RUNNING','WAITING_CONFIRMATION','SUSPENDED');
CREATE INDEX IF NOT EXISTS queue_person ON technician_queue(technician_id, status, priority, sequence_number);
"""

LIVE_SQL = "('QUEUED','RUNNING','WAITING_CONFIRMATION','SUSPENDED')"


def technicians(conn, technician_id=None):
    people = {}
    for row in conn.execute(
        "SELECT * FROM technicians WHERE id=COALESCE(?,id) ORDER BY id", (technician_id,)
    ):
        people[row["id"]] = Technician(row["id"], row["name"], {}, bool(row["qualified"]), row["capacity"])
    for row in conn.execute(
        "SELECT * FROM technician_skills WHERE technician_id=COALESCE(?,technician_id)", (technician_id,)
    ):
        people[row["technician_id"]].skills[row["device_type_id"]] = {
            "qualification": row["qualification"],
            "warranty_eligible": bool(row["warranty_eligible"]),
        }
    for row in conn.execute(
        f"""SELECT * FROM technician_queue WHERE status IN {LIVE_SQL}
                            AND technician_id=COALESCE(?,technician_id) ORDER BY priority DESC,sequence_number,queue_item_id""",
        (technician_id,),
    ):
        job = Job(**dict(row))
        person = people[job.technician_id]
        if job.status == "RUNNING":
            person.current_job = job
        elif job.status == "QUEUED":
            person.pending_queue.append(job)
        else:
            person.suspended_jobs.append(job)
    return people


def summaries(conn, now, technician_id=None):
    return [
        {
            "id": p.technician_id,
            "name": p.name,
            "skills": p.skills,
            "queue": p.recalculate_queue(now),
            "pending_count": len(p.pending_queue),
            "remaining_work_minutes": ceil(p.remaining_workload(now) / 60),
            "estimated_available_at": p.estimated_available_at(now).isoformat(),
        }
        for p in technicians(conn, technician_id).values()
    ]


def enqueue(conn, ticket_id, technician_id, task_type, minutes, priority, now, status="QUEUED"):
    conn.execute(
        """INSERT INTO technician_queue(technician_id,ticket_id,task_type,sequence_number,priority,
        estimated_minutes,status,updated_at) VALUES(?,?,?,(SELECT COALESCE(MAX(sequence_number),0)+1 FROM technician_queue),
        ?,?,?,?)""",
        (technician_id, ticket_id, task_type, priority, minutes, status, now.isoformat()),
    )


def live_job(conn, ticket_id):
    row = conn.execute(
        f"SELECT * FROM technician_queue WHERE ticket_id=? AND status IN {LIVE_SQL}", (ticket_id,)
    ).fetchone()
    return Job(**dict(row)) if row else None


def save_job(conn, job, now):
    conn.execute(
        """UPDATE technician_queue SET started_at=:started_at, finished_at=:finished_at,
        accumulated_work_seconds=:accumulated_work_seconds, remaining_override_minutes=:remaining_override_minutes,
        override_work_seconds=:override_work_seconds,status=:status,updated_at=:updated_at,running_since=:running_since
        WHERE queue_item_id=:queue_item_id""",
        {**vars(job), "updated_at": now.isoformat()},
    )


def candidates(conn, ticket, now, preferred=None):
    people = technicians(conn)
    excluded = {
        row[0]
        for row in conn.execute(
            "SELECT technician_id FROM assignments WHERE ticket_id=? AND outcome='REJECTED'", (ticket["id"],)
        )
    }
    return rank_candidates(
        (p for key, p in people.items() if not preferred or key == preferred),
        ticket["device"],
        now,
        excluded,
        priority=ticket["urgent"],
        warranty=ticket["responsibility"] == "WARRANTY",
    )


def migrate_queue(conn, now):
    from storage.sqlite.billing import business_date, price_for

    rows = conn.execute(
        """SELECT * FROM tickets WHERE assignee IS NOT NULL AND
        status IN ('PENDING_ACCEPTANCE','ACCEPTED','IN_PROGRESS','ON_HOLD')
        ORDER BY COALESCE(started_at, created_at),id"""
    ).fetchall()
    running = set()
    for ticket in rows:
        state = ticket["status"]
        status = {"IN_PROGRESS": "RUNNING", "ON_HOLD": "SUSPENDED"}.get(state, "QUEUED")
        if status == "RUNNING" and ticket["assignee"] in running:
            status = "SUSPENDED"
            conn.execute(
                "UPDATE tickets SET status='ON_HOLD',held_from='IN_PROGRESS',hold_reason=? WHERE id=?",
                ("历史并行任务迁移，待人工恢复", ticket["id"]),
            )
        already_started = state == "IN_PROGRESS" or (
            state == "ON_HOLD" and ticket["held_from"] == "IN_PROGRESS"
        )
        price = price_for(conn, ticket, business_date(now))
        kind = "REPAIR" if already_started else "DIAGNOSIS"
        minutes = (
            price["estimated_repair_minutes" if already_started else "estimated_diagnosis_minutes"]
            if price
            else None
        )
        enqueue(
            conn,
            ticket["id"],
            ticket["assignee"],
            kind,
            minutes or DISPATCH["unknown_diagnosis_minutes"],
            ticket["urgent"],
            now,
            "QUEUED" if status == "RUNNING" else status,
        )
        if status == "RUNNING":
            started = (timestamp(ticket["started_at"]) or timestamp(ticket["created_at"]) or now).isoformat()
            conn.execute(
                "UPDATE technician_queue SET status='RUNNING',started_at=?,running_since=? WHERE ticket_id=?",
                (started, started, ticket["id"]),
            )
            running.add(ticket["assignee"])
        elif status == "SUSPENDED" and already_started:
            started = timestamp(ticket["started_at"]) or timestamp(ticket["created_at"]) or now
            pause_event = conn.execute(
                """SELECT created_at FROM events WHERE ticket_id=? AND kind='update_ticket'
                   AND json_extract(detail,'$.action')='hold' ORDER BY rowid DESC LIMIT 1""",
                (ticket["id"],),
            ).fetchone()
            paused_at = (
                timestamp(pause_event["created_at"])
                if pause_event
                else (now if state == "IN_PROGRESS" else started)
            )
            conn.execute(
                "UPDATE technician_queue SET started_at=?,accumulated_work_seconds=? WHERE ticket_id=?",
                (started.isoformat(), max(0, int((paused_at - started).total_seconds())), ticket["id"]),
            )
