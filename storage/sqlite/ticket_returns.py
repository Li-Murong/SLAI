"""Persist the release of a returned task before calling the report extractor."""

import json
from dataclasses import asdict
from datetime import timedelta
from math import ceil

from maintenance.domain.constants import RETURNABLE_STATUSES
from maintenance.domain.errors import AccessDenied
from maintenance.domain.rules import detect_hazard
from storage.sqlite import artifacts, billing, scheduling


class TicketReturns:
    def begin_return(
        self, ticket, technician, actor, reason, note, attachments, scope_changed, queue_item_id
    ):
        tid = ticket["id"]
        with self.connection(write=True) as conn:
            current = self.ticket(conn, tid)
            if queue_item_id:
                prior = self.lookup(
                    conn,
                    "SELECT detail FROM events WHERE id=? AND ticket_id=?",
                    (f"return-{tid}-{queue_item_id}", tid),
                )
                if prior:
                    detail = json.loads(prior["detail"])
                    if detail["actor_id"] == actor and detail["technician_id"] == technician:
                        return {
                            "ticket": {
                                "id": tid,
                                "status": current["status"],
                                "return_count": current["return_count"],
                            }
                        }
                    raise AccessDenied("无权退回该任务")
            if not technician or not current or current["assignee"] != technician:
                raise AccessDenied("仅可退回分配给本人的工单，工单可能已改派")
            job, person = self.job_person(conn, tid)
            if (
                current["status"] not in RETURNABLE_STATUSES
                or not job
                or job.technician_id != technician
                or (queue_item_id is not None and job.queue_item_id != queue_item_id)
                or current["return_count"] != ticket["return_count"]
            ):
                raise ValueError("工单当前不可退回，请刷新后重试")
            records = artifacts.collect(conn, tid)
            own_images = {
                row["attachment_id"]: row for row in records["evidence"] if row["uploaded_by"] == actor
            }
            if any(aid not in own_images for aid in attachments):
                raise ValueError("退单附件须为本人上传到该工单的图片")
            selected = [own_images[aid] for aid in attachments]
            now = self.now()
            before = vars(job).copy()
            remaining = ceil(job.remaining_seconds(now) / 60)
            person.finish_job(job, now, "RETURNED")
            scheduling.save_job(conn, job, now)
            count = current["return_count"] + 1
            event_id = f"return-{tid}-{job.queue_item_id}"
            conn.execute(
                """UPDATE assignments SET outcome='REJECTED' WHERE id=(SELECT MAX(id) FROM assignments
                    WHERE ticket_id=? AND technician_id=?)""",
                (tid, technician),
            )
            conn.execute(
                """UPDATE tickets SET assignee=NULL,status='RETURN_REVIEWING',reason='维修工已退回，正在重新评估',
                    return_count=?,held_from=NULL,hold_reason=NULL,blocked_by=NULL,manual_target=NULL,legacy=0
                    WHERE id=?""",
                (count, tid),
            )
            msg = artifacts.message(conn, tid, None, "technician", actor, note, now, attachments)
            self.record_event(
                conn,
                current["request_id"],
                "update_ticket",
                {
                    "action": "return",
                    "actor_id": actor,
                    "technician_id": technician,
                    "old": current["status"],
                    "new": "RETURN_REVIEWING",
                    "return_reason": reason,
                    "note": note,
                    "return_count": count,
                    "manual_dispatch": bool(current["manual_dispatch"]),
                    "scope_changed": scope_changed,
                    "attachments": selected,
                    "feedback_message_id": msg,
                    "queue_before": before,
                    "queue_after": vars(job),
                    "remaining_minutes": remaining,
                    "quotes_before": [
                        {k: q[k] for k in ("quote_id", "quote_type", "status")}
                        for q in records["quotes"]
                        if q["status"] != "SUPERSEDED"
                    ],
                },
                tid,
                event_id=event_id,
            )
            updated = self.ticket(conn, tid)
            urgent = bool(
                detect_hazard(current["original_text"] or "")
                or detect_hazard(note)
                or any(row["analysis"].get("potential_hazards") for row in records["evidence"])
            )
            if scope_changed:
                self.invalidate_return_plan(conn, updated)
            if urgent or current["manual_dispatch"] or current["human_control"] or count >= 2:
                explanation = (
                    "退单反馈涉及安全风险"
                    if urgent
                    else (
                        "人工派发的工单已退回，需管理员重新协调"
                        if current["manual_dispatch"] or current["human_control"]
                        else "累计退回两次，需管理员处理"
                    )
                )
                self.record_event(
                    conn,
                    updated["request_id"],
                    "return_review",
                    {"return_event_id": event_id, "outcome": "HUMAN", "reason": explanation},
                    tid,
                )
                result = self.escalate(
                    conn, self.ticket(conn, tid), explanation, "SAFETY" if urgent else "RETURN", urgent
                )
                return {"ticket": result}
            return {
                "event_id": event_id,
                "ticket": updated,
                "records": records,
                "assets": self.room_devices(current["unit_id"]),
                "scope_changed": scope_changed,
                "feedback_message_id": msg,
                "previous_task": before["task_type"],
                "remaining_minutes": remaining,
            }

    @staticmethod
    def invalidate_return_plan(conn, ticket):
        billing.supersede(conn, ticket["id"])
        conn.execute("UPDATE tickets SET diagnosis_json=NULL WHERE id=?", (ticket["id"],))

    def finish_return(self, context, report=None, asset_id=None, review=None, urgent=False):
        tid = context["ticket"]["id"]
        with self.connection(write=True) as conn:
            ticket = self.ticket(conn, tid)
            if (
                ticket["status"] != "RETURN_REVIEWING"
                or ticket["return_count"] != context["ticket"]["return_count"]
            ):
                return ticket
            now = self.now()
            event = context["event_id"]
            prior_fault = (ticket["device"], ticket["symptom"], ticket["device_id"])
            asset = self.asset(conn, asset_id) if asset_id else None
            if not review and (
                not asset
                or asset["removed_on"] is not None
                or asset["unit_id"] != ticket["unit_id"]
                or asset["device_type_id"] != report.device
            ):
                review = "复判涉及的设备需要重新核实"
            latest_evidence = self.lookup(
                conn,
                """SELECT message_id FROM ticket_messages WHERE ticket_id=?
                AND role IN ('resident','technician') ORDER BY sequence_number DESC LIMIT 1""",
                (tid,),
            )
            if (
                not review
                and latest_evidence
                and latest_evidence["message_id"] != context["feedback_message_id"]
            ):
                review = "复判期间收到新证据，需管理员核实"
            if review:
                if report and report.analysis.get("conflicting_evidence"):
                    words, statements = billing.resident_evidence(conn, ticket)
                    billing.assessment(
                        conn,
                        ticket,
                        self.asset(conn, ticket["device_id"]),
                        now,
                        reason="退单复判证据冲突",
                        words=words,
                        conflict=True,
                        evidence=statements + [context["feedback_message_id"]],
                    )
                    self.invalidate_return_plan(conn, ticket)
                self.record_event(
                    conn,
                    ticket["request_id"],
                    "return_review",
                    {
                        "return_event_id": event,
                        "outcome": "HUMAN",
                        "reason": review,
                        "report": asdict(report) if report else None,
                    },
                    tid,
                )
                return self.escalate(
                    conn, self.ticket(conn, tid), review, "SAFETY" if urgent else "RETURN", urgent
                )
            scope = report.analysis.get("repair_scope")
            changed = (
                context["scope_changed"]
                or prior_fault != (report.device, report.symptom, asset_id)
                or scope == "CHANGED"
            )
            diagnosis = json.loads(ticket["diagnosis_json"] or "null")
            if scope == "UNVERIFIED" and diagnosis:
                changed = True
            if changed:
                self.invalidate_return_plan(conn, ticket)
            conn.execute(
                "UPDATE tickets SET device=?,symptom=?,device_id=?,detail=COALESCE(?,detail) WHERE id=?",
                (report.device, report.symptom, asset_id, report.detail, tid),
            )
            if prior_fault[:2] != (report.device, report.symptom):
                conn.execute("UPDATE fault_reports SET active=0 WHERE ticket_id=?", (tid,))
                conn.execute("UPDATE tickets SET incident_id=NULL WHERE id=?", (tid,))
            updated = self.ticket(conn, tid)
            records = context["records"]
            words, statements = billing.resident_evidence(conn, ticket)
            evidence = [r["attachment_id"] for r in records["evidence"]] + statements
            evidence.append(context["feedback_message_id"])
            payer, assessment_id = billing.assessment(
                conn,
                updated,
                asset,
                now,
                reason="维修工退回后的责任复判",
                words=words,
                phase="ONSITE" if diagnosis and not changed else "PRELIMINARY",
                evidence=evidence,
                observed_damage=any(r["analysis"].get("visible_damage") for r in records["evidence"]),
                onsite_cause="。".join(filter(None, ((diagnosis or {}).get("cause"), context["note"]))),
            )
            updated = self.ticket(conn, tid)
            if payer != ticket["responsibility"]:
                self.invalidate_return_plan(conn, updated)
                changed = True
                updated = self.ticket(conn, tid)
            price = billing.price_for(conn, updated, billing.business_date(now))
            actual = self.reusable_actual(conn, updated)
            use_repair = context["previous_task"] == "REPAIR" and not changed and bool(actual)
            self.record_event(
                conn,
                ticket["request_id"],
                "reassessed",
                {
                    "return_event_id": event,
                    "report": asdict(report),
                    "device": report.device,
                    "symptom": report.symptom,
                    "asset_id": asset_id,
                    "previous_fault": prior_fault,
                    "required_skill": report.device,
                    "assessment_id": assessment_id,
                    "previous_responsibility": ticket["responsibility"],
                    "responsibility": payer,
                    "scope_changed": changed,
                    "repair_plan": report.analysis.get("repair_plan"),
                    "suggested_parts": (price or {}).get("suggested_parts"),
                    "estimated_diagnosis_minutes": (price or {}).get("estimated_diagnosis_minutes"),
                    "estimated_repair_minutes": (
                        context["remaining_minutes"]
                        if use_repair
                        else (price or {}).get("estimated_repair_minutes")
                    ),
                    "reused_actual_quote_id": actual["quote_id"] if use_repair else None,
                },
                tid,
            )
            if use_repair:
                if actual["status"] == "PENDING_CONFIRMATION":
                    conn.execute(
                        "UPDATE tickets SET status='AWAITING_ACTUAL_CONFIRMATION',reason=? WHERE id=?",
                        ("等待确认原实际报价，确认后重新派单", tid),
                    )
                else:
                    self.assign(conn, updated, now, repair_minutes=context["remaining_minutes"])
            else:
                self.estimate_and_route(conn, updated, asset, now, reassessed=True)
            result = self.ticket(conn, tid)
            if result["status"] in {
                "AWAITING_ESTIMATE_CONFIRMATION",
                "AWAITING_ACTUAL_CONFIRMATION",
            } and not scheduling.candidates(conn, result, now):
                return self.escalate(conn, result, "退单复判后暂无合适维修人员", "NO_TECHNICIAN", False)
            return result

    @staticmethod
    def reusable_actual(conn, ticket):
        actual = billing.latest(conn, ticket["id"], "ACTUAL")
        if (
            ticket["diagnosis_json"]
            and actual
            and actual["payer"] == ticket["responsibility"]
            and actual["status"] in {"PENDING_CONFIRMATION", "CONFIRMED", "NOT_REQUIRED"}
        ):
            return actual
        return None

    def returned_repair_minutes(self, conn, ticket):
        row = self.lookup(
            conn,
            """SELECT detail FROM events WHERE ticket_id=? AND kind='update_ticket'
            AND json_extract(detail,'$.action')='return' ORDER BY rowid DESC LIMIT 1""",
            (ticket["id"],),
        )
        detail = json.loads(row["detail"]) if row else {}
        if detail.get("queue_before", {}).get("task_type") == "REPAIR":
            return detail["remaining_minutes"]
        return json.loads(ticket["diagnosis_json"])["minutes"]

    def recover_returns(self, conn, now):
        # A crashed extractor must leave a released task in a reviewable state.
        cutoff = (now - timedelta(minutes=2)).isoformat()
        for row in conn.execute(
            """SELECT t.*,e.id AS return_event_id FROM tickets t JOIN events e ON e.ticket_id=t.id
                WHERE t.status='RETURN_REVIEWING' AND e.id LIKE 'return-%' AND e.created_at<=?
                AND json_extract(e.detail,'$.return_count')=t.return_count""",
            (cutoff,),
        ).fetchall():
            reason = "退单自动复判中断或超时，需管理员处理"
            self.record_event(
                conn,
                row["request_id"],
                "return_review",
                {"return_event_id": row["return_event_id"], "outcome": "TIMEOUT", "reason": reason},
                row["id"],
            )
            self.escalate(conn, dict(row), reason, "RETURN", False)
