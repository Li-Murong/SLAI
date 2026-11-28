import json
from datetime import datetime

from maintenance.domain.models import FAULT_TYPES
from maintenance.domain.rules import detect_hazard
from maintenance.domain.responsibility import RESPONSIBILITIES
from maintenance.domain.technician import timestamp
from storage.sqlite import artifacts, billing, scheduling

ACTIVE = {
    "PENDING_ACCEPTANCE",
    "ACCEPTED",
    "DIAGNOSING",
    "IN_PROGRESS",
    "ON_HOLD",
    "AWAITING_ACTUAL_CONFIRMATION",
}
TERMINAL = {"RESOLVED", "CANCELLED"}


class TicketOperations:
    def transition(self, conn, ticket, status, action, actor, note="", **detail):
        conn.execute(
            "UPDATE tickets SET status=?,reason=? WHERE id=?", (status, note or action, ticket["id"])
        )
        conn.execute(
            """UPDATE assignments SET outcome=? WHERE id=(SELECT MAX(id) FROM assignments
            WHERE ticket_id=? AND technician_id=?) AND outcome!='REJECTED'""",
            (status, ticket["id"], ticket["assignee"]),
        )
        self.record_event(
            conn,
            ticket["request_id"],
            "update_ticket",
            {
                "old": ticket["status"],
                "new": status,
                "action": action,
                "actor_id": actor,
                "note": note,
                **detail,
            },
            ticket["id"],
        )

    @staticmethod
    def job_person(conn, ticket_id):
        job = scheduling.live_job(conn, ticket_id)
        person = scheduling.technicians(conn, job.technician_id)[job.technician_id] if job else None
        return job, person

    def update_ticket(
        self,
        ticket_id,
        action,
        *,
        note="",
        completed_at=None,
        technician_id=None,
        unit_id=None,
        actor_id=None,
        minutes=None,
        options=None,
        resident_message=None,
    ):
        with self.connection(write=True) as conn:
            ticket = self.ticket(conn, ticket_id)
            if (
                not ticket
                or technician_id
                and ticket["assignee"] != technician_id
                or unit_id
                and ticket["unit_id"] != unit_id
            ):
                raise ValueError("工单不存在、已改派或无权操作")
            now = self.now()
            job, person = self.job_person(conn, ticket_id)
            previous = status = ticket["status"]
            options = options or {}
            if options.get("queue_item_id") is not None and (
                not job or job.queue_item_id != options["queue_item_id"]
            ):
                raise ValueError("任务已更新，请刷新后核对")
            manual = ticket["manual_dispatch"] and ticket["human_control"]
            if action == "cancel" and previous == "AWAITING_ADMIN_CONFIRMATION" and options.get("role") == "resident":
                raise ValueError("维修反馈待管理员复核，可向管理员补充说明")
            if action == "cancel" and previous not in TERMINAL:
                if job:
                    person.finish_job(job, now, "CANCELLED")
                conn.execute(
                    "UPDATE tickets SET closed_at=?,human_control=0 WHERE id=?", (now.isoformat(), ticket_id)
                )
                conn.execute("UPDATE fault_reports SET active=0 WHERE ticket_id=?", (ticket_id,))
                billing.supersede(conn, ticket_id)
                conn.execute(
                    "UPDATE reviews SET status='CLOSED',decided_by=?,decided_at=? WHERE ticket_id=? AND status='PENDING'",
                    (actor_id, now.isoformat(), ticket_id),
                )
                status = "CANCELLED"
            elif action == "accept" and previous == "PENDING_ACCEPTANCE" and job and job.status == "QUEUED":
                status = "ACCEPTED"
            elif action == "start" and previous == "ACCEPTED" and job and job.status == "QUEUED":
                if job.task_type == "REPAIR" and not ticket["legacy"]:
                    actual = billing.latest(conn, ticket_id, "ACTUAL")
                    if (
                        not actual
                        or actual["status"] not in {"CONFIRMED", "NOT_REQUIRED"}
                        or actual["payer"] != ticket["responsibility"]
                    ):
                        raise ValueError("实际报价流程尚未完成")
                if ticket["human_control"] and not ticket["manual_dispatch"]:
                    raise ValueError("人工处理中，请等待管理员安排")
                # The queue item loaded by the entity has the same persisted identity.
                person.start_job(job, now)
                status = "DIAGNOSING" if job.task_type == "DIAGNOSIS" else "IN_PROGRESS"
                conn.execute(
                    "UPDATE tickets SET started_at=COALESCE(started_at,?) WHERE id=?",
                    (now.isoformat(), ticket_id),
                )
            elif action == "field_feedback" and manual and job and job.task_type == "DIAGNOSIS" and (
                previous in {"ACCEPTED", "DIAGNOSING"} and job.status in {"QUEUED", "RUNNING"}
            ):
                if not note.strip():
                    raise ValueError("请填写现场情况及处理结果")
                person.finish_job(job, now)
                scheduling.save_job(conn, job, now)
                return self.review_worker_feedback(conn, ticket, job, actor_id, note, now, "FIELD_REPORT")
            elif (
                action == "resolve"
                and previous == "IN_PROGRESS"
                and job
                and job.status == "RUNNING"
                and job.task_type == "REPAIR"
            ):
                end = timestamp(completed_at) if completed_at else now
                if (
                    completed_at
                    and datetime.fromisoformat(completed_at.replace("Z", "+00:00")).tzinfo is None
                ):
                    raise ValueError("完成时间必须包含时区")
                if end < timestamp(job.running_since) or end > now:
                    raise ValueError("完成时间不能早于开工时间或晚于当前时间")
                person.finish_job(job, end)
                completed_at = end.isoformat()
                if not ticket["legacy"]:
                    actual = billing.latest(conn, ticket_id, "ACTUAL")
                    if (
                        not actual or actual["status"] not in {"CONFIRMED", "NOT_REQUIRED"}
                        or actual["payer"] != ticket["responsibility"]
                    ):
                        raise ValueError("维修授权发生变化，请先核实实际报价")
                conn.execute(
                    "UPDATE tickets SET completed_at=?,repair_content=? WHERE id=?",
                    (completed_at, note or ticket["repair_content"], ticket_id),
                )
                if manual:
                    if not note.strip():
                        raise ValueError("请填写完工结果")
                    scheduling.save_job(conn, job, now)
                    return self.review_worker_feedback(conn, ticket, job, actor_id, note, now, "REPAIR_RESULT")
                conn.execute("UPDATE tickets SET closed_at=? WHERE id=?", (completed_at, ticket_id))
                if not self.lookup(
                    conn, "SELECT id FROM reviews WHERE ticket_id=? AND status='PENDING'", (ticket_id,)
                ):
                    conn.execute("UPDATE tickets SET human_control=0 WHERE id=?", (ticket_id,))
                status = "RESOLVED"
            elif action == "note" and previous in ACTIVE:
                conn.execute("UPDATE tickets SET repair_content=? WHERE id=?", (note, ticket_id))
            elif action == "hold" and job and job.status in {"RUNNING", "QUEUED"} and note:
                person.hold_job(job, now)
                conn.execute(
                    "UPDATE tickets SET held_from=?,hold_reason=? WHERE id=?", (previous, note, ticket_id)
                )
                status = "ON_HOLD"
            elif (
                action == "resume"
                and previous == "ON_HOLD"
                and job
                and job.status == "SUSPENDED"
                and (not ticket["human_control"] or ticket["manual_dispatch"])
            ):
                person.resume_job(job)
                status = "PENDING_ACCEPTANCE" if ticket["held_from"] == "PENDING_ACCEPTANCE" else "ACCEPTED"
                conn.execute(
                    "UPDATE tickets SET held_from=NULL,hold_reason=NULL,blocked_by=NULL WHERE id=?",
                    (ticket_id,),
                )
            elif action == "duration" and job and job.status in {"RUNNING", "QUEUED", "SUSPENDED"}:
                self.validate_minutes(minutes)
                person.update_remaining_duration(job, minutes, now)
            elif (
                action == "diagnose"
                and previous in {"DIAGNOSING", "IN_PROGRESS", "AWAITING_ACTUAL_CONFIRMATION"}
                and job
            ):
                return self.submit_diagnosis(conn, ticket, job, person, now, actor_id, minutes, note, options)
            elif action in {"quote_confirm", "quote_dispute"}:
                return self.decide_quote(conn, ticket, action, options, actor_id, note, now, resident_message)
            elif action == "message":
                if not note:
                    raise ValueError("请输入消息")
                artifacts.message(conn, ticket_id, None, options["role"], actor_id, note, now)
            else:
                raise ValueError("工单当前状态不允许此操作")
            if job:
                scheduling.save_job(conn, job, now)
            self.transition(
                conn, ticket, status, action, actor_id, note, completed_at=completed_at, minutes=minutes
            )
            return self.ticket(conn, ticket_id)

    def review_worker_feedback(self, conn, ticket, job, actor, note, now, kind, *, hazard=False):
        tid = ticket["id"]
        attachments = [item["attachment_id"] for item in self.evidence_records(conn, tid)
                       if item["uploaded_by"] == actor]
        message_id = artifacts.message(conn, tid, None, "technician", actor, note, now, attachments)
        feedback = {"kind": kind, "message_id": message_id, "technician_id": job.technician_id,
                    "queue_item_id": job.queue_item_id, "actor_id": actor, "note": note,
                    "attachment_ids": attachments}
        self.record_event(conn, ticket["request_id"], "technician_feedback", feedback, tid)
        prior = self.lookup(conn, "SELECT category FROM reviews WHERE ticket_id=?", (tid,))
        category = prior["category"] if prior and prior["category"] in {"SAFETY", "GROUP_INCIDENT"} else "TECHNICIAN_FEEDBACK"
        if hazard or detect_hazard(note):
            category = "SAFETY"
        reason = "维修工已提交完工结果，待管理员验收" if kind == "REPAIR_RESULT" else "维修工已提交现场反馈，待管理员复核"
        conn.execute("UPDATE tickets SET repair_content=? WHERE id=?", (note, tid))
        self.escalate(conn, ticket, reason, category, category == "SAFETY", {"technician_feedback": feedback})
        self.transition(conn, ticket, "AWAITING_ADMIN_CONFIRMATION", "submit_feedback", actor, reason)
        return self.ticket(conn, tid)

    @staticmethod
    def validate_minutes(minutes):
        if type(minutes) is not int or not 1 <= minutes <= 1440:
            raise ValueError("预计工时须为 1–1440 分钟的整数")

    def submit_diagnosis(self, conn, ticket, job, person, now, actor, minutes, note, data):
        self.validate_minutes(minutes)
        fault = data.get("fault_type")
        category = FAULT_TYPES.get(fault) if isinstance(fault, str) else None
        cause, plan = data.get("cause"), data.get("plan")
        line_items = data.get("line_items")
        required = (cause, plan, note)
        parts = data.get("parts", [])
        if (
            not category
            or category[0] != ticket["device"]
            or not all(isinstance(s, str) and s.strip() and len(s) <= 2000 for s in required)
            or not billing.valid_line_items(line_items)
            or not isinstance(parts, list)
            or len(parts) > 30
            or any(
                not isinstance(p, dict)
                or not isinstance(p.get("name"), str)
                or not 1 <= len(p["name"]) <= 100
                or type(p.get("quantity")) is not int
                or not 1 <= p["quantity"] <= 100
                for p in parts
            )
        ):
            raise ValueError("请提交本专业故障、诊断、维修方案、配件数量和整数分费用明细")
        suggested = data.get("suggested_responsibility")
        if suggested is not None and (not isinstance(suggested, str) or suggested not in RESPONSIBILITIES):
            raise ValueError("建议责任无效")
        tid = ticket["id"]
        attachments = self.evidence_records(conn, tid)
        technician_images = [item["attachment_id"] for item in attachments if item["uploaded_by"] == actor]
        diagnosis = {
            "fault_type": fault,
            "cause": cause,
            "plan": plan,
            "note": note,
            "minutes": minutes,
            "line_items": line_items,
            "parts": parts,
            "evidence_ids": technician_images,
            "suggested_responsibility": suggested,
        }
        damage_scope_changed = (
            ticket["symptom"] in {"damage", "tap_damage"} and category[1] != ticket["symptom"]
            and ticket["responsibility"] == "RESIDENT"
            and any(item["analysis"].get("visible_damage") for item in attachments)
        )
        conn.execute(
            "UPDATE tickets SET symptom=?,diagnosis_json=? WHERE id=?",
            (category[1], json.dumps(diagnosis, ensure_ascii=False), tid),
        )
        person.finish_job(
            job, now, "COMPLETED" if job.task_type == "DIAGNOSIS" or job.status == "RUNNING" else "CANCELLED"
        )
        scheduling.save_job(conn, job, now)
        ticket = self.ticket(conn, tid)
        override = None
        snapshot = self.lookup(
            conn, "SELECT rule_ids FROM assessments WHERE assessment_id=?", (ticket["assessment_id"],)
        )
        if (
            snapshot
            and json.loads(snapshot["rule_ids"]) == ["R-ADMIN"]
            and ticket["responsibility"] != "UNDETERMINED"
        ):
            override = ticket["responsibility"]
        words, resident_evidence = (
            billing.resident_evidence(conn, ticket) if ticket["return_count"] else (None, [])
        )
        payer, _ = billing.assessment(
            conn,
            ticket,
            self.asset(conn, ticket["device_id"]),
            now,
            actor=actor,
            reason="现场诊断更新",
            phase="ONSITE",
            override=override,
            evidence=technician_images + resident_evidence,
            words=words,
            conflict=suggested == "UNDETERMINED" or damage_scope_changed,
            onsite_cause=cause,
            observed_damage=any(x["analysis"].get("visible_damage") for x in attachments),
        )
        self.record_event(conn, ticket["request_id"], "diagnosis", diagnosis, tid)
        ticket = self.ticket(conn, tid)
        hazard = detect_hazard("。".join((cause, note, plan))) or any(
            x["analysis"].get("potential_hazards") for x in attachments
        )
        if ticket["manual_dispatch"] and ticket["human_control"]:
            billing.supersede(conn, tid, "ACTUAL")
            return self.review_worker_feedback(conn, ticket, job, actor, note, now, "DIAGNOSIS", hazard=hazard)
        if hazard:
            return self.escalate(conn, ticket, "现场诊断涉及安全风险", "SAFETY", True)
        if payer == "UNDETERMINED":
            return self.escalate(conn, ticket, "现场诊断后责任证据不足", "RESPONSIBILITY", False)
        return self.offer_repair(conn, ticket, diagnosis, actor, now)

    def offer_repair(self, conn, ticket, diagnosis, actor, now, *, price_rules=None):
        tid = ticket["id"]
        actual = billing.quote(
            conn, ticket, "ACTUAL", diagnosis["line_items"], price_rules or ["ONSITE"], now, actor
        )
        wait = actual["status"] == "PENDING_CONFIRMATION"
        if not ticket["assignee"] and ticket["return_count"]:
            if not scheduling.candidates(conn, ticket, now):
                return self.escalate(conn, ticket, "实际维修需要协调合格维修人员", "NO_TECHNICIAN", False)
            if wait:
                self.transition(
                    conn,
                    ticket,
                    "AWAITING_ACTUAL_CONFIRMATION",
                    "actual_quote",
                    actor,
                    quote_id=actual["quote_id"],
                )
            else:
                self.assign(
                    conn, ticket, now, manual=True, repair_minutes=self.returned_repair_minutes(conn, ticket)
                )
            return self.ticket(conn, tid)
        person = (
            scheduling.technicians(conn, ticket["assignee"]).get(ticket["assignee"])
            if ticket["assignee"]
            else None
        )
        if not person or not person.can_handle(ticket["device"], ticket["responsibility"] == "WARRANTY"):
            return self.escalate(conn, ticket, "实际维修需要重新核对维修资质", "NO_TECHNICIAN", False)
        scheduling.enqueue(
            conn,
            tid,
            ticket["assignee"],
            "REPAIR",
            diagnosis["minutes"],
            ticket["urgent"],
            now,
            "WAITING_CONFIRMATION" if wait else "QUEUED",
        )
        self.transition(
            conn,
            ticket,
            "AWAITING_ACTUAL_CONFIRMATION" if wait else "ACCEPTED",
            "actual_quote",
            actor,
            quote_id=actual["quote_id"],
        )
        return self.ticket(conn, tid)

    def decide_quote(self, conn, ticket, action, options, actor, note, now, resident_message):
        if ticket["status"] in {"SELF_SERVICE", "AWAITING_ESTIMATE_CONFIRMATION"}:
            phase = "ESTIMATED"
        elif ticket["status"] == "AWAITING_ACTUAL_CONFIRMATION":
            phase = "ACTUAL"
        else:
            phase = None
        quote = billing.latest(conn, ticket["id"], phase) if phase else None
        diagnosis_fee = bool(quote and quote["purpose"] == "DIAGNOSIS" and ticket["manual_dispatch"])
        if (
            not quote
            or quote["status"] != "PENDING_CONFIRMATION"
            or (not diagnosis_fee and quote["payer"] != ticket["responsibility"])
            or ticket["human_control"]
            and not ticket["manual_dispatch"]
            or any(
                options.get(k) != quote[k] or type(options.get(k)) is not type(quote[k])
                for k in ("quote_id", "version", "resident_payable_cents")
            )
        ):
            raise ValueError("报价已变化或工单当前不可确认，请刷新核对")
        mid = resident_message or artifacts.message(
            conn,
            ticket["id"],
            None,
            "resident",
            actor,
            note or ("确认费用归属和报价" if action == "quote_confirm" else "对费用归属或报价有异议"),
            now,
        )
        if action == "quote_dispute":
            conn.execute("UPDATE quotes SET status='DISPUTED' WHERE quote_id=?", (quote["quote_id"],))
            self.record_event(
                conn,
                ticket["request_id"],
                "quote_dispute",
                {"quote_id": quote["quote_id"], "actor_id": actor, "note": note},
                ticket["id"],
            )
            return self.escalate(conn, ticket, "住户对费用归属或报价有异议", "QUOTE_DISPUTE", False)
        conn.execute(
            "UPDATE quotes SET status='CONFIRMED',confirmed_by=?,confirmed_at=?,confirmation_message_id=? WHERE quote_id=?",
            (actor, now.isoformat(), mid, quote["quote_id"]),
        )
        self.record_event(
            conn,
            ticket["request_id"],
            "quote_confirm",
            {
                "quote_id": quote["quote_id"],
                "version": quote["version"],
                "assessment_id": quote["assessment_id"],
                "payer": quote["payer"],
                "resident_payable_cents": quote["resident_payable_cents"],
                "actor_id": actor,
                "message_id": mid,
            },
            ticket["id"],
        )
        if phase == "ESTIMATED":
            conn.execute("UPDATE tickets SET authorized=1 WHERE id=?", (ticket["id"],))
            updated = self.ticket(conn, ticket["id"])
            if diagnosis_fee:
                preferred = updated["manual_target"]
                if scheduling.candidates(conn, updated, now, preferred):
                    self.assign(conn, updated, now, preferred=preferred, manual=True)
                else:
                    return self.escalate(
                        conn, updated, "诊断费已确认，等待管理员协调合格维修人员", "NO_TECHNICIAN", False
                    )
            else:
                self.assign(conn, updated, now)
        elif not ticket["assignee"] and ticket["return_count"]:
            if not scheduling.candidates(conn, ticket, now):
                return self.escalate(
                    conn, ticket, "实际报价已确认，等待协调合格维修人员", "NO_TECHNICIAN", False
                )
            self.assign(
                conn,
                ticket,
                now,
                manual=bool(ticket["human_control"] and ticket["manual_dispatch"]),
                repair_minutes=self.returned_repair_minutes(conn, ticket),
            )
        else:
            conn.execute(
                """UPDATE technician_queue SET status='QUEUED',updated_at=?,
                sequence_number=(SELECT MAX(sequence_number)+1 FROM technician_queue) WHERE ticket_id=? AND status='WAITING_CONFIRMATION'""",
                (now.isoformat(), ticket["id"]),
            )
            self.transition(conn, ticket, "ACCEPTED", action, actor, note, quote_id=quote["quote_id"])
        return self.ticket(conn, ticket["id"])
