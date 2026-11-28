import json
from datetime import timedelta
from uuid import uuid4

from maintenance.domain.models import Report
from maintenance.domain.errors import AssetSelectionRequired
from maintenance.domain.technician import DISPATCH
from storage.sqlite import artifacts, billing, equipment, incidents, scheduling


class TicketIntake:
    def receive_report(self, request_id, report, owner=None):
        with self.connection(write=True) as conn:
            ticket = self.lookup(conn, "SELECT * FROM tickets WHERE request_id=?", (request_id,))
            if ticket:
                return ticket
            if not self.lookup(conn, "SELECT id FROM units WHERE id=?", (report.unit_id,)):
                return None
            ticket_id = f"T-{uuid4().hex[:12]}"
            conn.execute(
                """INSERT INTO tickets(id,request_id,unit_id,device,symptom,detail,status,reason,owner_id,created_at)
                VALUES(?,?,?,?,?,?,'COLLECTING','正在收集报修信息',?,?)""",
                (
                    ticket_id,
                    request_id,
                    report.unit_id,
                    report.device or "other",
                    report.symptom or "other",
                    report.detail,
                    owner,
                    self.now().isoformat(),
                ),
            )
            self.record_event(conn, request_id, "create_ticket", {"status": "COLLECTING"}, ticket_id)
            return self.ticket(conn, ticket_id)

    def begin_photo_review(self, ticket_id):
        """Reserve the pending estimate while the vision provider runs outside SQLite."""
        with self.connection(write=True) as conn:
            ticket = self.ticket(conn, ticket_id)
            quote = billing.latest(conn, ticket_id, "ESTIMATED")
            if not quote or ticket["human_control"] or ticket["status"] not in {
                "COLLECTING", "SELF_SERVICE", "AWAITING_ESTIMATE_CONFIRMATION"
            } or quote["status"] not in {"PENDING_CONFIRMATION", "EVIDENCE_REVIEW"}:
                return None
            now = self.now()
            if ticket["photo_review_id"] and ticket["photo_review_until"] > now.isoformat():
                raise ValueError("这张工单的图片正在识别，请稍后再提交")
            token = uuid4().hex
            conn.execute("UPDATE quotes SET status='EVIDENCE_REVIEW' WHERE quote_id=?", (quote["quote_id"],))
            conn.execute(
                "UPDATE tickets SET photo_review_id=?,photo_review_until=? WHERE id=?",
                (token, (now + timedelta(minutes=2)).isoformat(), ticket_id),
            )
            self.record_event(conn, ticket["request_id"], "photo_review_started", {"quote_id": quote["quote_id"]}, ticket_id)
            return token

    def finish_photo_upload(self, ticket_id, token, *, required=True):
        with self.connection(write=True) as conn:
            changed = conn.execute(
                "UPDATE tickets SET photo_review_id=NULL,photo_review_until=NULL WHERE id=? AND photo_review_id=?",
                (ticket_id, token),
            )
            if required and not changed.rowcount:
                raise ValueError("该图片请求已被重试，请刷新查看最新进度")

    def capture_inquiry(self, ticket_id, fields):
        with self.connection(write=True) as conn:
            conn.execute(
                "UPDATE tickets SET inquiry_json=? WHERE id=?",
                (json.dumps(fields, ensure_ascii=False), ticket_id),
            )

    def process_report(
        self,
        ticket_id,
        report,
        original_text,
        *,
        device_id=None,
        scope="DEVICE",
        conflict=False,
        resolved=False,
        self_service=None,
        evidence=(),
    ):
        with self.connection(write=True) as conn:
            ticket = self.ticket(conn, ticket_id)
            if ticket["human_control"] or ticket["status"] not in {
                "COLLECTING",
                "SELF_SERVICE",
                "AWAITING_ESTIMATE_CONFIRMATION",
                "UNASSIGNED",
                "INCIDENT_PENDING",
            }:
                return ticket, [], False
            now = self.now()
            assets = [
                row
                for row in conn.execute(
                    equipment.ASSET_QUERY
                    + " WHERE d.unit_id=? AND d.removed_on IS NULL AND m.device_type_id=?",
                    (ticket["unit_id"], report.device),
                )
            ]
            if device_id is not None and device_id not in {row["device_id"] for row in assets}:
                raise AssetSelectionRequired("该设备与本次报修不匹配，请重新选择。")
            selected = next((row for row in assets if row["device_id"] == device_id), None)
            if len(assets) == 1 and selected is None:
                selected = assets[0]
            if not assets and scope == "DEVICE":
                return self.escalate(conn, ticket, "未登记的设备", "UNKNOWN", False), [], False
            asset_id = selected["device_id"] if selected else None
            old_fault = (ticket["device"], ticket["symptom"], ticket["device_id"])
            fault_changed = old_fault != (report.device, report.symptom, asset_id)
            preserve_review = (
                not fault_changed
                and not conflict
                and ticket["original_text"] == original_text
                and self.reviewed_estimate(conn, ticket_id)
            )
            if fault_changed:
                billing.supersede(conn, ticket_id)
                if ticket["self_service_rule"]:
                    conn.execute(
                        """UPDATE tickets SET status='COLLECTING',self_service_at=NULL,archive_at=NULL,
                           self_service_rule=NULL,self_service_advice=NULL WHERE id=?""",
                        (ticket_id,),
                    )
            conn.execute(
                """UPDATE tickets SET device=?,symptom=?,detail=?,device_id=?,original_text=?,reported_at=?
                WHERE id=?""",
                (
                    report.device,
                    report.symptom,
                    report.detail,
                    asset_id,
                    original_text,
                    report.reported_at,
                    ticket_id,
                ),
            )
            ticket = self.ticket(conn, ticket_id)
            incident, linked = incidents.register(conn, ticket, scope, now)
            for linked_id in linked:
                linked_ticket = self.ticket(conn, linked_id)
                conn.execute("UPDATE tickets SET incident_id=? WHERE id=?", (incident, linked_id))
                if linked_ticket["status"] in {
                    "COLLECTING",
                    "SELF_SERVICE",
                    "UNASSIGNED",
                    "AWAITING_ESTIMATE_CONFIRMATION",
                }:
                    self.escalate(
                        conn, self.ticket(conn, linked_id), "疑似公共设施服务中断", "GROUP_INCIDENT", False
                    )
                    conn.execute("UPDATE tickets SET status='INCIDENT_PENDING' WHERE id=?", (linked_id,))
                else:
                    self.record_event(
                        conn,
                        linked_ticket["request_id"],
                        "incident_linked",
                        {"incident_id": incident},
                        linked_id,
                    )
            if incident:
                return self.ticket(conn, ticket_id), [], False
            if len(assets) > 1 and not selected and scope == "DEVICE":
                return ticket, [], False
            other = self.lookup(
                conn,
                """SELECT * FROM tickets WHERE id<>? AND unit_id=? AND device=? AND symptom=?
                AND device_id IS ? AND status NOT IN ('RESOLVED','CANCELLED','COLLECTING')
                ORDER BY created_at,id LIMIT 1""",
                (ticket_id, ticket["unit_id"], report.device, report.symptom, asset_id),
            )
            if other and (not ticket["owner_id"] or other["owner_id"] in {None, ticket["owner_id"]}):
                conn.execute(
                    "UPDATE tickets SET status='CANCELLED',closure_code='DUPLICATE',related_ticket_id=? WHERE id=?",
                    (other["id"], ticket_id),
                )
                self.record_event(
                    conn,
                    ticket["request_id"],
                    "additional_report",
                    {"from_ticket_id": ticket_id, "text": original_text},
                    other["id"],
                )
                return other, [], True
            prior = self.lookup(
                conn,
                """SELECT id FROM tickets WHERE id<>? AND unit_id=? AND device_id IS ? AND symptom=?
                AND closure_code='SELF_SERVICE_TIMEOUT' ORDER BY closed_at DESC LIMIT 1""",
                (ticket_id, ticket["unit_id"], asset_id, report.symptom),
            )
            if prior:
                conn.execute("UPDATE tickets SET related_ticket_id=? WHERE id=?", (prior["id"], ticket_id))
            if resolved:
                if not ticket["self_service_rule"]:
                    raise ValueError("此故障需要专业检查")
                conn.execute("UPDATE tickets SET status='SELF_SERVICE' WHERE id=?", (ticket_id,))
                self.close_self_service(conn, ticket, "RESIDENT_CONFIRMED", now)
                return self.ticket(conn, ticket_id), [], False
            if self_service and not ticket["authorized"]:
                code, advice = self_service
                conn.execute(
                    """UPDATE tickets SET status='SELF_SERVICE',reason=?,self_service_rule=?,self_service_advice=?,
                    self_service_at=COALESCE(self_service_at,?),archive_at=? WHERE id=?""",
                    (
                        advice,
                        code,
                        advice,
                        now.isoformat(),
                        (now + timedelta(hours=72)).isoformat(),
                        ticket_id,
                    ),
                )
                self.record_event(
                    conn,
                    ticket["request_id"],
                    "self_service",
                    {"rule": code, "instruction": advice},
                    ticket_id,
                )
                self.estimate_and_route(
                    conn, self.ticket(conn, ticket_id), selected, now, evidence=evidence,
                    conflict=conflict, reassessed=bool(preserve_review), preserve_self_service=True,
                )
                return self.ticket(conn, ticket_id), [], False
            ranked = self.estimate_and_route(
                conn,
                ticket,
                selected,
                now,
                evidence=evidence,
                conflict=conflict,
                reassessed=bool(preserve_review),
            )
            return self.ticket(conn, ticket_id), ranked, False

    def get_estimate(self, ticket_id):
        with self.connection() as conn:
            estimate = billing.latest(conn, ticket_id, "ESTIMATED")
            if estimate and estimate["status"] not in {"SUPERSEDED", "DISPUTED"}:
                return billing.present_quote(conn, estimate)
            return None

    @staticmethod
    def reviewed_estimate(conn, ticket_id):
        quote = billing.latest(conn, ticket_id, "ESTIMATED")
        if (
            quote
            and quote["purpose"] == "REPAIR"
            and quote["status"] not in {"SUPERSEDED", "DISPUTED"}
            and "MANUAL_REVIEW" in json.loads(quote["price_rule_ids"])
        ):
            return quote
        return None

    def estimate_and_route(
        self,
        conn,
        ticket,
        asset,
        now,
        *,
        evidence=(),
        conflict=False,
        actor="agent",
        override=None,
        route=True,
        reassessed=False,
        reviewed_prices=None,
        preserve_self_service=False,
        assessment_reason=None,
    ):
        payer = ticket["responsibility"]
        if not reassessed:
            observed_damage = any(item["analysis"].get("visible_damage") for item in evidence)
            evidence_ids = [item["attachment_id"] for item in evidence]
            evidence_ids.extend(
                row[0]
                for row in conn.execute(
                    "SELECT message_id FROM ticket_messages WHERE ticket_id=? AND role='resident' ORDER BY sequence_number",
                    (ticket["id"],),
                )
            )
            payer, _ = billing.assessment(
                conn,
                ticket,
                asset,
                now,
                actor=actor,
                reason=assessment_reason or "新增报修证据",
                override=override,
                evidence=evidence_ids,
                conflict=conflict,
                observed_damage=observed_damage,
            )
            ticket = self.ticket(conn, ticket["id"])
        price = billing.price_for(conn, ticket, billing.business_date(now))
        if payer == "UNDETERMINED" or not price or any(price[key] is None for key in billing.CHARGES):
            self.escalate(
                conn,
                ticket,
                "费用责任待核实" if payer == "UNDETERMINED" else "缺少有效维修价格",
                "RESPONSIBILITY" if payer == "UNDETERMINED" else "UNKNOWN",
                False,
            )
            return []
        previous = billing.latest(conn, ticket["id"], "ESTIMATED")
        estimate = self.reviewed_estimate(conn, ticket["id"]) if reviewed_prices is None else None
        if not estimate:
            items = reviewed_prices if reviewed_prices is not None else {k: price[k] for k in billing.CHARGES}
            rules = [price["price_id"]]
            if override is not None:
                rules.append("MANUAL_REVIEW")
            estimate = billing.quote(conn, ticket, "ESTIMATED", items, rules, now, actor)
        if estimate["status"] == "EVIDENCE_REVIEW":
            conn.execute("UPDATE quotes SET status='PENDING_CONFIRMATION' WHERE quote_id=?", (estimate["quote_id"],))
            estimate = billing.latest(conn, ticket["id"], "ESTIMATED")
            self.record_event(conn, ticket["request_id"], "quote_review_completed", {"quote_id": estimate["quote_id"]}, ticket["id"])
        if not previous or estimate["quote_id"] != previous["quote_id"]:
            self.record_event(
                conn,
                ticket["request_id"],
                "quote_issued",
                {
                    "quote_id": estimate["quote_id"],
                    "version": estimate["version"],
                    "quote_type": "ESTIMATED",
                    "payer": payer,
                    "resident_payable_cents": estimate["resident_payable_cents"],
                    "actor_id": actor,
                },
                ticket["id"],
            )
        artifacts.dirty(conn, ticket["id"])
        if preserve_self_service:
            return []
        if estimate["status"] == "PENDING_CONFIRMATION":
            conn.execute(
                "UPDATE tickets SET status='AWAITING_ESTIMATE_CONFIRMATION' WHERE id=?", (ticket["id"],)
            )
            return []
        if not ticket["authorized"]:
            conn.execute("UPDATE tickets SET status='COLLECTING' WHERE id=?", (ticket["id"],))
            return []
        return self.assign(conn, ticket, now) if route else []

    def assign(self, conn, ticket, now, *, preferred=None, manual=False, repair_minutes=None):
        if scheduling.live_job(conn, ticket["id"]):
            return []
        if ticket["human_control"] and not manual:
            return []
        if (
            ticket["incident_id"]
            and not manual
            and self.lookup(
                conn,
                "SELECT incident_id FROM group_incidents WHERE incident_id=? AND status IN ('ALERT','CONFIRMED','IN_PROGRESS')",
                (ticket["incident_id"],),
            )
        ):
            self.escalate(conn, ticket, "关联的公共设施服务中断待核实", "GROUP_INCIDENT", False)
            conn.execute("UPDATE tickets SET status='INCIDENT_PENDING' WHERE id=?", (ticket["id"],))
            return []
        if repair_minutes is not None:
            actual = self.reusable_actual(conn, ticket)
            if not actual or actual["status"] not in {"CONFIRMED", "NOT_REQUIRED"}:
                raise ValueError("实际报价尚未确认，无法重新派发维修任务")
        estimate = billing.latest(conn, ticket["id"], "ESTIMATED")
        approved = (
            estimate
            and estimate["status"] in {"CONFIRMED", "NOT_REQUIRED"}
            and estimate["payer"] == ticket["responsibility"]
        )
        if (
            manual
            and estimate
            and estimate["purpose"] == "DIAGNOSIS"
            and estimate["status"] in {"PENDING_CONFIRMATION", "DISPUTED"}
        ):
            raise ValueError("现场诊断费用须经住户明确确认")
        if (
            repair_minutes is None
            and not manual
            and not (ticket["authorized"] and approved and estimate["purpose"] == "REPAIR")
        ):
            raise ValueError("派单前须取得维修安排授权并完成预估报价流程")
        ranked = scheduling.candidates(conn, ticket, now, preferred)
        if not ranked:
            if manual:
                raise ValueError("当前没有合格维修工，事项仍待复核")
            self.escalate(conn, ticket, "没有符合技能、资质或保修要求的维修人员", "NO_TECHNICIAN", False)
            return []
        person = ranked[0]
        price = billing.price_for(conn, ticket, billing.business_date(now))
        schedule_minutes = (
            price["estimated_diagnosis_minutes"] if price else DISPATCH["unknown_diagnosis_minutes"]
        )
        task = "REPAIR" if repair_minutes is not None else "DIAGNOSIS"
        scheduling.enqueue(
            conn,
            ticket["id"],
            person["id"],
            task,
            repair_minutes if repair_minutes is not None else schedule_minutes,
            ticket["urgent"],
            now,
        )
        conn.execute(
            "INSERT INTO assignments(ticket_id,technician_id,outcome) VALUES(?,?,'PENDING_ACCEPTANCE')",
            (ticket["id"], person["id"]),
        )
        conn.execute(
            """UPDATE tickets SET status='PENDING_ACCEPTANCE',assignee=?,reason=?,
                        manual_dispatch=? WHERE id=?""",
            (
                person["id"],
                "已重新安排正式维修" if task == "REPAIR" else "已安排现场诊断",
                int(manual),
                ticket["id"],
            ),
        )
        self.record_event(
            conn,
            ticket["request_id"],
            "assign_ticket",
            {
                "access": "manual" if manual else "automatic",
                "technician_id": person["id"],
                "wait_seconds": person["wait_seconds"],
                "task_type": task,
                "candidates": ranked,
                "new": "PENDING_ACCEPTANCE",
            },
            ticket["id"],
        )
        return ranked

    def create_ticket(self, request_id, report, resolved=False, *, device_id=None, original_text=None):
        with self.connection(write=True) as conn:
            ticket = self.receive_report(request_id, report)
            if ticket is None:
                raise ValueError("房号不存在")
            if resolved and ticket["status"] == "COLLECTING":
                conn.execute("UPDATE tickets SET status='SELF_SERVICE' WHERE id=?", (ticket["id"],))
            return self.process_report(
                ticket["id"],
                report,
                original_text or report.detail or "",
                device_id=device_id,
                resolved=resolved,
            )

    def close_self_service(self, conn, ticket, reason, now):
        conn.execute(
            """UPDATE tickets SET status='RESOLVED',closure_code=?,reason=?,closed_at=?
                      WHERE id=? AND status='SELF_SERVICE'""",
            (reason, reason, now.isoformat(), ticket["id"]),
        )
        billing.supersede(conn, ticket["id"])
        self.record_event(conn, ticket["request_id"], "self_service_closed", {"reason": reason}, ticket["id"])

    def archive_self_service(self):
        with self.connection(write=True) as conn:
            now = self.now()
            for row in conn.execute(
                """SELECT * FROM tickets WHERE status='SELF_SERVICE' AND archive_at<=? AND NOT EXISTS (
                    SELECT 1 FROM quotes q WHERE q.ticket_id=tickets.id AND q.status='EVIDENCE_REVIEW')""", (now.isoformat(),)
            ).fetchall():
                self.close_self_service(conn, dict(row), "SELF_SERVICE_TIMEOUT", now)
            self.recover_returns(conn, now)

    def escalate_to_human(
        self, request_id, rule, report, detail, urgent, *, category="UNKNOWN", evidence=None, ticket_id=None
    ):
        with self.connection(write=True) as conn:
            ticket = self.ticket(conn, ticket_id) if ticket_id else self.receive_report(request_id, report)
            if ticket:
                conn.execute("UPDATE tickets SET original_text=? WHERE id=?", (detail, ticket["id"]))
                self.escalate(conn, self.ticket(conn, ticket["id"]), rule, category, urgent, evidence)
                return f"E-{ticket['request_id']}"
            rid = f"E-{request_id}"
            conn.execute(
                """INSERT INTO reviews(id,request_id,unit_id,device,symptom,detail,reason,urgent,original_text,category,evidence_json)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(request_id) DO NOTHING""",
                (
                    rid,
                    request_id,
                    None,
                    report.device,
                    report.symptom,
                    detail,
                    rule,
                    int(urgent),
                    detail,
                    category,
                    json.dumps(evidence or {}, ensure_ascii=False),
                ),
            )
            self.record_event(conn, request_id, "ESCALATED", {"rule": rule}, event_id=rid)
            return rid

    def escalate(self, conn, ticket, reason, category, urgent, evidence=None):
        now = self.now()
        tid = ticket["id"]
        prior = self.lookup(conn, "SELECT status,prior_status FROM reviews WHERE ticket_id=?", (tid,))
        context = {
            **json.loads(ticket["inquiry_json"] or "{}"),
            **(evidence or {}),
            **artifacts.collect(conn, tid),
        }
        conn.execute(
            """INSERT INTO reviews(id,request_id,unit_id,device,symptom,detail,reason,urgent,ticket_id,original_text,
            category,prior_status,evidence_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(request_id) DO UPDATE SET status='PENDING',reason=excluded.reason,urgent=MAX(urgent,excluded.urgent),
                category=excluded.category,prior_status=excluded.prior_status,evidence_json=excluded.evidence_json,
                updated_at=excluded.updated_at,original_text=excluded.original_text, ticket_id=excluded.ticket_id,
                decided_by=NULL,decision_note=NULL,decided_at=NULL""",
            (
                f"E-{ticket['request_id']}",
                ticket["request_id"],
                ticket["unit_id"],
                ticket["device"],
                ticket["symptom"],
                ticket["detail"] or reason,
                reason,
                int(urgent),
                tid,
                ticket["original_text"],
                category,
                prior["prior_status"] if prior and prior["status"] == "PENDING" else ticket["status"],
                json.dumps(context, ensure_ascii=False),
                now.isoformat(),
                now.isoformat(),
            ),
        )
        job = scheduling.live_job(conn, tid)
        state = ticket["status"] if job and job.status == "RUNNING" else "AWAITING_REVIEW"
        if job and job.status == "QUEUED":
            person = scheduling.technicians(conn, job.technician_id)[job.technician_id]
            person.hold_job(job, now)
            scheduling.save_job(conn, job, now)
        conn.execute(
            "UPDATE tickets SET human_control=1,status=?,urgent=MAX(urgent,?),reason=? WHERE id=?",
            (state, int(urgent), reason, tid),
        )
        self.record_event(
            conn,
            ticket["request_id"],
            "ESCALATED",
            {
                "reason": reason,
                "category": category,
                "unit_id": ticket["unit_id"],
                "evidence_summary": context.get("summary"),
            },
            tid,
        )
        return self.ticket(conn, tid)
