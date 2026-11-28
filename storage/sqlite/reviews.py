import json

from maintenance.domain.models import DEVICES, FAULT_TYPES, Report
from maintenance.domain.responsibility import RESPONSIBILITIES
from storage.sqlite import artifacts, billing, scheduling
from storage.sqlite.ticket_operations import TERMINAL


class Reviews:
    def decide_review(
        self,
        review_id,
        action,
        actor_id,
        note,
        *,
        unit_id=None,
        device=None,
        urgent=False,
        assignee=None,
        options=None
    ):
        options = options or {}
        with self.connection(write=True) as conn:
            review = self.lookup(conn, "SELECT * FROM reviews WHERE id=?", (review_id,))
            if not review:
                raise ValueError("人工事项不存在")
            if action == "review_receive_result":
                return self.receive_historical_result(conn, review, actor_id)
            if review["status"] != "PENDING":
                raise ValueError("人工事项已处理或不存在")
            now = self.now()
            ticket = self.ticket(conn, review["ticket_id"]) if review["ticket_id"] else None
            if not ticket and action == "review_dispatch":
                if device not in DEVICES or not (review["unit_id"] or unit_id):
                    raise ValueError("请选择房间及维修专业")
                ticket = self.receive_report(
                    review["request_id"], Report(unit_id=review["unit_id"] or unit_id)
                )
                if not ticket:
                    raise ValueError("请选择有效房间")
                conn.execute(
                    "UPDATE tickets SET original_text=?,human_control=1 WHERE id=?",
                    (review["original_text"], ticket["id"]),
                )
            tid = ticket["id"] if ticket else None
            status = "PENDING"
            feedback_pending = bool(ticket and ticket["status"] == "AWAITING_ADMIN_CONFIRMATION")
            if feedback_pending:
                feedback = json.loads(review["evidence_json"])["technician_feedback"]
                if options.get("feedback_id", feedback["message_id"]) != feedback["message_id"]:
                    raise ValueError("维修反馈已更新，请刷新后复核")
                if action == "review_release":
                    raise ValueError("请先复核现场结果，选择关单、安排诊断或处理报价")
                if action == "review_responsibility" and feedback["kind"] != "DIAGNOSIS":
                    raise ValueError("需要维修报价时，请先安排师傅提交诊断方案及费用明细")
                if action in {"review_close", "review_responsibility"} and review["category"] == "SAFETY" and options.get("safety_confirmed") is not True:
                    raise ValueError("请先核实现场安全并确认风险已排除")
            if action == "review_dispatch":
                if feedback_pending and options.get("continue_repair"):
                    raise ValueError("请根据本次反馈重新核实维修方案")
                if device not in DEVICES or ticket["status"] in TERMINAL:
                    raise ValueError("请选择有效维修专业")
                estimate = billing.latest(conn, tid, "ESTIMATED")
                if review["category"] in {"QUOTE_DISPUTE", "RESPONSIBILITY"} and estimate and (
                    estimate["purpose"] == "REPAIR" and estimate["status"] in {"PENDING_CONFIRMATION", "EVIDENCE_REVIEW", "DISPUTED"}
                ):
                    raise ValueError("请先核实费用归属和报价，由住户确认后派单")
                job, person = self.job_person(conn, tid)
                if job and job.status == "RUNNING":
                    raise ValueError("请先确认安全暂停，再调整正在执行的任务")
                if job:
                    person.finish_job(job, now, "CANCELLED")
                    scheduling.save_job(conn, job, now)
                    self.transition(conn, ticket, "UNASSIGNED", "reassign", actor_id, note)
                # Manual diagnosis is free in the demo. A repair quote is a separate authorization.
                conn.execute(
                    """UPDATE tickets SET device=?,symptom=CASE WHEN device=? THEN symptom ELSE 'other' END,
                    device_id=CASE WHEN device=? THEN device_id END,urgent=MAX(urgent,?),human_control=1 WHERE id=?""",
                    (device, device, device, int(urgent or review["urgent"]), tid),
                )
                if device != ticket["device"]:
                    billing.supersede(conn, tid)
                fee = options.get("diagnosis_fee_cents", 0)
                if type(fee) is not int or not 0 <= fee <= 10000000:
                    raise ValueError("诊断费须为非负整数分")
                updated = self.ticket(conn, tid)
                continue_repair = options.get("continue_repair", False)
                if type(continue_repair) is not bool:
                    raise ValueError("继续维修参数无效")
                if continue_repair:
                    actual = self.reusable_actual(conn, updated)
                    if (
                        fee
                        or not ticket["return_count"]
                        or device != ticket["device"]
                        or not actual
                        or actual["status"] not in {"CONFIRMED", "NOT_REQUIRED"}
                    ):
                        raise ValueError("继续维修须沿用已确认方案及原维修专业")
                    if review["category"] == "SAFETY" and options.get("safety_confirmed") is not True:
                        raise ValueError("请先确认安全风险已经排除")
                    self.assign(
                        conn,
                        updated,
                        now,
                        preferred=assignee,
                        manual=True,
                        repair_minutes=self.returned_repair_minutes(conn, updated),
                    )
                elif fee:
                    if not scheduling.candidates(conn, updated, now, assignee):
                        raise ValueError("当前没有合格维修工，事项仍待复核")
                    if not updated["assessment_id"]:
                        billing.assessment(
                            conn,
                            updated,
                            self.asset(conn, updated["device_id"]),
                            now,
                            actor=actor_id,
                            reason="现场诊断前保留维修责任待认定",
                            override="UNDETERMINED",
                        )
                        updated = self.ticket(conn, tid)
                    quote = billing.quote(
                        conn,
                        updated,
                        "ESTIMATED",
                        {"visit_fee_cents": fee, "labor_fee_cents": 0, "parts_fee_cents": 0},
                        ["MANUAL_DIAGNOSIS"],
                        now,
                        actor_id,
                        purpose="DIAGNOSIS",
                        payer_override="RESIDENT",
                    )
                    if quote["status"] == "CONFIRMED":
                        self.assign(conn, updated, now, preferred=assignee, manual=True)
                    else:
                        conn.execute(
                            """UPDATE tickets SET status='AWAITING_ESTIMATE_CONFIRMATION',manual_dispatch=1,
                            manual_target=?,assignee=NULL,reason='等待住户确认模拟诊断费' WHERE id=?""",
                            (assignee, tid),
                        )
                        self.record_event(
                            conn,
                            updated["request_id"],
                            "quote_issued",
                            {
                                "quote_id": quote["quote_id"],
                                "quote_type": "ESTIMATED",
                                "purpose": "DIAGNOSIS",
                                "actor_id": actor_id,
                            },
                            tid,
                        )
                else:
                    previous_quote = billing.latest(conn, tid, "ESTIMATED")
                    if previous_quote and previous_quote["purpose"] == "DIAGNOSIS":
                        billing.supersede(conn, tid, "ESTIMATED")
                    self.assign(conn, updated, now, preferred=assignee, manual=True)
                artifacts.message(conn, tid, None, "admin", actor_id, note, now)
                if feedback_pending and not continue_repair:
                    conn.execute("UPDATE tickets SET diagnosis_json=NULL,completed_at=NULL WHERE id=?", (tid,))
                status = "DISPATCHED"
            elif action == "review_close" and feedback_pending:
                if scheduling.live_job(conn, tid):
                    raise ValueError("工单仍有有效任务，请先核实现场进度")
                conn.execute(
                    """UPDATE tickets SET human_control=0,closed_at=?,closure_code='ADMIN_CONFIRMED'
                       WHERE id=?""", (now.isoformat(), tid)
                )
                conn.execute("UPDATE fault_reports SET active=0 WHERE ticket_id=?", (tid,))
                conn.execute("""UPDATE quotes SET status='SUPERSEDED' WHERE ticket_id=?
                                AND status IN ('PENDING_CONFIRMATION','EVIDENCE_REVIEW')""", (tid,))
                artifacts.message(conn, tid, None, "admin", actor_id, note, now)
                self.transition(conn, ticket, "RESOLVED", "review_close", actor_id, note)
                status = "CLOSED"
            elif action == "review_close":
                if tid and ticket["status"] not in TERMINAL:
                    self.update_ticket(tid, "cancel", note=note, actor_id=actor_id)
                status = "CLOSED"
            elif action == "review_release" and tid:
                if review["category"] in {"GROUP_INCIDENT", "QUOTE_DISPUTE"}:
                    raise ValueError("请先处理群体事件或报价异议")
                job, person = self.job_person(conn, tid)
                state = "COLLECTING"
                if review["category"] == "SAFETY" and options.get("safety_confirmed") is not True:
                    raise ValueError("交回自动流程前请确认安全风险已经排除")
                if job:
                    state = review["prior_status"] or ticket["status"]
                    if job.status == "SUSPENDED" and state != "ON_HOLD":
                        person.resume_job(job)
                        scheduling.save_job(conn, job, now)
                        if job.started_at:
                            state = "ACCEPTED"
                conn.execute(
                    "UPDATE tickets SET human_control=0,status=?,reason=? WHERE id=?", (state, note, tid)
                )
                estimate = billing.latest(conn, tid, "ESTIMATED")
                if not job and estimate and estimate["status"] == "PENDING_CONFIRMATION":
                    conn.execute(
                        "UPDATE tickets SET status='AWAITING_ESTIMATE_CONFIRMATION' WHERE id=?", (tid,)
                    )
                elif (
                    not job
                    and estimate
                    and estimate["status"] in {"NOT_REQUIRED", "CONFIRMED"}
                    and ticket["authorized"]
                ):
                    self.assign(conn, self.ticket(conn, tid), now)
                status = "PENDING" if self.ticket(conn, tid)["human_control"] else "RELEASED"
            elif action == "review_message" and tid:
                artifacts.message(conn, tid, None, "admin", actor_id, note, now)
            elif action == "review_correct" and tid:
                fault = options.get("fault_type")
                category = FAULT_TYPES.get(fault) if isinstance(fault, str) else None
                job = scheduling.live_job(conn, tid)
                if feedback_pending and feedback["kind"] == "DIAGNOSIS" and category != (ticket["device"], ticket["symptom"]):
                    raise ValueError("更换诊断范围请重新安排上门，由师傅提交对应方案")
                if not category or (job and category != (ticket["device"], ticket["symptom"])):
                    raise ValueError("请选择有效故障，已排任务的专业变更需重新协调")
                new_asset = ticket["device_id"] if category[0] == ticket["device"] else None
                conn.execute(
                    "UPDATE tickets SET device=?,symptom=?,device_id=?,detail=? WHERE id=?",
                    (*category, new_asset, note, tid),
                )
                conn.execute("UPDATE reviews SET device=?,symptom=? WHERE id=?", (*category, review_id))
                if category != (ticket["device"], ticket["symptom"]):
                    billing.supersede(conn, tid)
                    conn.execute("UPDATE fault_reports SET active=0 WHERE ticket_id=?", (tid,))
            elif action == "review_responsibility" and tid:
                payer = options.get("responsibility")
                if not isinstance(payer, str) or payer not in RESPONSIBILITIES - {"UNDETERMINED"}:
                    raise ValueError("请选择已核实的责任归属")
                job, person = self.job_person(conn, tid)
                if job and job.status == "RUNNING":
                    raise ValueError("请先安全暂停，再更改责任及报价")
                diagnosis = json.loads(ticket["diagnosis_json"] or "null")
                reviewed_prices = options.get("repair_line_items")
                if reviewed_prices is not None:
                    if not billing.valid_line_items(reviewed_prices):
                        raise ValueError("维修费需要填写上门、人工及配件三项非负整数分")
                    if not diagnosis and not billing.price_for(conn, ticket, billing.business_date(now)):
                        raise ValueError("请先核实故障类型或完成现场诊断，再录入维修费")
                if diagnosis and job:
                    person.finish_job(job, now, "CANCELLED")
                    scheduling.save_job(conn, job, now)
                if diagnosis:
                    billing.assessment(
                        conn,
                        ticket,
                        self.asset(conn, ticket["device_id"]),
                        now,
                        actor=actor_id,
                        reason=note,
                        override=payer,
                        phase="ONSITE",
                        evidence=diagnosis.get("evidence_ids", []),
                    )
                    billing.supersede(conn, tid, "ACTUAL")
                    conn.execute("UPDATE tickets SET manual_dispatch=1 WHERE id=?", (tid,))
                    if reviewed_prices is not None:
                        diagnosis["line_items"] = reviewed_prices
                        conn.execute(
                            "UPDATE tickets SET diagnosis_json=? WHERE id=?",
                            (json.dumps(diagnosis, ensure_ascii=False), tid),
                        )
                    result = self.offer_repair(
                        conn,
                        self.ticket(conn, tid),
                        diagnosis,
                        actor_id,
                        now,
                        price_rules=["ONSITE", "MANUAL_REVIEW"] if reviewed_prices is not None else None,
                    )
                    status = "DISPATCHED" if result["status"] != "AWAITING_REVIEW" else "PENDING"
                else:
                    billing.supersede(conn, tid, "ESTIMATED")
                    if job:
                        person.finish_job(job, now, "CANCELLED")
                        scheduling.save_job(conn, job, now)
                        self.transition(
                            conn, ticket, "UNASSIGNED", "release_previous_assignment", actor_id, note
                        )
                        conn.execute("UPDATE tickets SET assignee=NULL WHERE id=?", (tid,))
                    self.estimate_and_route(
                        conn,
                        self.ticket(conn, tid),
                        self.asset(conn, ticket["device_id"]),
                        now,
                        actor=actor_id,
                        override=payer,
                        route=False,
                        reviewed_prices=reviewed_prices,
                        assessment_reason=note,
                    )
                    if self.ticket(conn, tid)["status"] != "AWAITING_REVIEW":
                        conn.execute("UPDATE reviews SET category='RESPONSIBILITY' WHERE id=?", (review_id,))
                        conn.execute("UPDATE tickets SET status='AWAITING_REVIEW' WHERE id=?", (tid,))
            else:
                raise ValueError("人工操作无效")
            decided = status != "PENDING"
            conn.execute(
                """UPDATE reviews SET status=?,ticket_id=?,unit_id=COALESCE(unit_id,?),updated_at=?,
                decided_by=?,decision_note=?,decided_at=? WHERE id=?""",
                (
                    status,
                    tid,
                    unit_id,
                    now.isoformat(),
                    actor_id if decided else None,
                    note,
                    now.isoformat() if decided else None,
                    review_id,
                ),
            )
            after = self.ticket(conn, tid) if tid else None
            self.record_event(
                conn,
                review["request_id"],
                "review_decision",
                {
                    "action": action,
                    "actor_id": actor_id,
                    "note": note,
                    **(
                        {"repair_line_items": options["repair_line_items"]}
                        if action == "review_responsibility" and options.get("repair_line_items") is not None
                        else {}
                    ),
                    "review_id": review_id,
                    "from": review["status"],
                    "to": status,
                    "before": (
                        {k: ticket[k] for k in ("status", "device", "symptom", "responsibility", "assignee")}
                        if ticket
                        else None
                    ),
                    "after": (
                        {k: after[k] for k in ("status", "device", "symptom", "responsibility", "assignee")}
                        if after
                        else None
                    ),
                },
                tid,
            )
            return self.lookup(conn, "SELECT * FROM reviews WHERE id=?", (review_id,))

    def receive_historical_result(self, conn, review, actor):
        ticket = self.ticket(conn, review["ticket_id"])
        if (not ticket or review["status"] != "DISPATCHED" or not ticket["manual_dispatch"]
                or ticket["status"] != "RESOLVED" or not ticket["completed_at"] or ticket["closure_code"]):
            raise ValueError("此工单没有待复核的历史完工结果")
        tid = ticket["id"]
        event = self.lookup(conn, """SELECT * FROM events WHERE ticket_id=? AND kind='update_ticket'
            AND json_extract(detail,'$.action')='resolve' ORDER BY rowid DESC LIMIT 1""", (tid,))
        if not event or scheduling.live_job(conn, tid):
            raise ValueError("缺少可核实的完工记录或工单仍有有效任务")
        detail = json.loads(event["detail"])
        feedback = {"kind": "REPAIR_RESULT", "message_id": event["id"], "reported_at": event["created_at"],
                    "technician_id": ticket["assignee"], "actor_id": detail["actor_id"],
                    "note": detail.get("note") or ticket["repair_content"],
                    "attachment_ids": [i["attachment_id"] for i in self.evidence_records(conn, tid)
                                       if i["uploaded_by"] == detail["actor_id"] and i["uploaded_at"] <= event["created_at"]]}
        conn.execute("UPDATE tickets SET closed_at=NULL WHERE id=?", (tid,))
        reason = "管理员已接收历史完工反馈，待复核"
        self.escalate(conn, ticket, reason, review["category"], review["urgent"], {"technician_feedback": feedback})
        self.transition(conn, ticket, "AWAITING_ADMIN_CONFIRMATION", "review_receive_result", actor, reason,
                        original_closed_at=ticket["closed_at"], source_event=event["id"])
        return self.lookup(conn, "SELECT * FROM reviews WHERE id=?", (review["id"],))

    def update_incident(self, incident_id, action, actor, note, preferred=None):
        states = {
            "incident_confirm": ({"ALERT"}, "CONFIRMED"),
            "incident_dismiss": ({"ALERT", "CONFIRMED"}, "DISMISSED"),
            "incident_dispatch": ({"CONFIRMED"}, "IN_PROGRESS"),
            "incident_resolve": ({"CONFIRMED", "IN_PROGRESS"}, "RESOLVED"),
        }
        with self.connection(write=True) as conn:
            incident = self.lookup(conn, "SELECT * FROM group_incidents WHERE incident_id=?", (incident_id,))
            valid, state = states[action]
            if not incident or incident["status"] not in valid:
                raise ValueError("群体事件状态已变化")
            now = self.now()
            tickets = [
                dict(r)
                for r in conn.execute(
                    """SELECT t.* FROM tickets t JOIN incident_reports ir ON ir.ticket_id=t.id
                WHERE ir.incident_id=? ORDER BY t.created_at,t.id""",
                    (incident_id,),
                )
            ]
            lead = incident["lead_ticket_id"]
            if action == "incident_dispatch":
                candidate = next((t for t in tickets if t["status"] == "INCIDENT_PENDING"), None)
                if not candidate:
                    raise ValueError("没有可用的统一检修工单")
                lead = candidate["id"]
                self.assign(conn, candidate, now, preferred=preferred, manual=True)
                conn.execute(
                    "UPDATE reviews SET status='DISPATCHED',decided_by=?,decided_at=? WHERE ticket_id=?",
                    (actor, now.isoformat(), lead),
                )
            for ticket in tickets:
                tid = ticket["id"]
                linked_review = self.lookup(
                    conn, "SELECT status,category FROM reviews WHERE ticket_id=?", (tid,)
                )
                is_group_review = linked_review and linked_review["category"] == "GROUP_INCIDENT"
                lead_job, lead_person = (
                    self.job_person(conn, tid) if tid == lead and state == "RESOLVED" else (None, None)
                )
                if lead_job and lead_job.status in {"QUEUED", "SUSPENDED"} and is_group_review:
                    lead_person.finish_job(lead_job, now, "CANCELLED")
                    scheduling.save_job(conn, lead_job, now)
                    conn.execute("UPDATE tickets SET status='INCIDENT_PENDING' WHERE id=?", (tid,))
                    ticket = self.ticket(conn, tid)
                if (
                    ticket["status"] == "INCIDENT_PENDING"
                    and is_group_review
                    and state in {"DISMISSED", "RESOLVED"}
                ):
                    if state == "DISMISSED":
                        conn.execute("UPDATE tickets SET human_control=0,incident_id=NULL WHERE id=?", (tid,))
                        conn.execute("UPDATE fault_reports SET active=0 WHERE ticket_id=?", (tid,))
                        self.transition(conn, ticket, "COLLECTING", action, actor, note)
                        self.estimate_and_route(
                            conn,
                            self.ticket(conn, tid),
                            self.asset(conn, ticket["device_id"]),
                            now,
                            evidence=self.evidence_records(conn, tid),
                        )
                    else:
                        billing.supersede(conn, tid)
                        conn.execute(
                            "UPDATE tickets SET human_control=0,closed_at=?,closure_code='INCIDENT_RESOLVED' WHERE id=?",
                            (now.isoformat(), tid),
                        )
                        self.transition(conn, ticket, "RESOLVED", action, actor, note)
                    conn.execute(
                        "UPDATE reviews SET status=?,decided_by=?,decided_at=? WHERE ticket_id=? AND category='GROUP_INCIDENT'",
                        ("RELEASED" if state == "DISMISSED" else "CLOSED", actor, now.isoformat(), tid),
                    )
                self.record_event(
                    conn,
                    ticket["request_id"],
                    "incident",
                    {
                        "incident_id": incident_id,
                        "old": incident["status"],
                        "new": state,
                        "actor_id": actor,
                        "note": note,
                    },
                    tid,
                )
            conn.execute(
                "UPDATE group_incidents SET status=?,updated_at=?,lead_ticket_id=? WHERE incident_id=?",
                (state, now.isoformat(), lead, incident_id),
            )
            return self.lookup(conn, "SELECT * FROM group_incidents WHERE incident_id=?", (incident_id,))

    def coordinate_ticket(self, tid, action, actor, note, preferred, urgent):
        if preferred is not None and not isinstance(preferred, str) or type(urgent) is not bool:
            raise ValueError("协调参数无效")
        with self.connection(write=True) as conn:
            ticket = self.ticket(conn, tid)
            if not ticket or ticket["status"] in TERMINAL:
                raise ValueError("请对仍在处理的工单发起协调")
            now = self.now()
            if action == "coordinate":
                return self.escalate(conn, ticket, note, "COORDINATION", urgent)
            job, person = self.job_person(conn, tid)
            if job and job.status == "RUNNING":
                raise ValueError("须先确认可安全暂停当前任务")
            if not job:
                raise ValueError("请通过人工处理中心安排现场诊断")
            task_type, minutes, state = job.task_type, job.remaining_seconds(now), job.status
            person.finish_job(job, now, "CANCELLED")
            scheduling.save_job(conn, job, now)
            self.transition(conn, ticket, "UNASSIGNED", "reassign", actor, note)
            conn.execute(
                "UPDATE tickets SET urgent=MAX(urgent,?),human_control=1,manual_dispatch=1 WHERE id=?",
                (int(urgent), tid),
            )
            ranked = scheduling.candidates(conn, self.ticket(conn, tid), now, preferred)
            if not ranked:
                raise ValueError("没有符合条件的维修人员")
            assignee = ranked[0]["id"]
            status = (
                "AWAITING_ACTUAL_CONFIRMATION" if state == "WAITING_CONFIRMATION" else "PENDING_ACCEPTANCE"
            )
            if task_type == "REPAIR" and status == "PENDING_ACCEPTANCE":
                actual = billing.latest(conn, tid, "ACTUAL")
                if not ticket["legacy"] and (
                    not actual or actual["status"] not in {"CONFIRMED", "NOT_REQUIRED"}
                ):
                    raise ValueError("实际报价尚未确认，请在人工处理中心核实")
            scheduling.enqueue(
                conn,
                tid,
                assignee,
                task_type,
                (minutes + 59) // 60,
                max(ticket["urgent"], int(urgent)),
                now,
                "WAITING_CONFIRMATION" if state == "WAITING_CONFIRMATION" else "QUEUED",
            )
            conn.execute(
                "UPDATE tickets SET assignee=?,status=?,held_from=NULL,hold_reason=NULL WHERE id=?",
                (assignee, status, tid),
            )
            conn.execute(
                "INSERT INTO assignments(ticket_id,technician_id,outcome) VALUES(?,?,?)",
                (tid, assignee, status),
            )
            self.record_event(
                conn,
                ticket["request_id"],
                "reassigned",
                {
                    "actor_id": actor,
                    "note": note,
                    "previous_assignee": ticket["assignee"],
                    "assignee": assignee,
                    "result": status,
                },
                tid,
            )
            return self.ticket(conn, tid)
