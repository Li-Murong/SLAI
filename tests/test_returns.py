import base64
import json
from datetime import timedelta
from io import BytesIO
from unittest.mock import Mock, patch

from PIL import Image

from maintenance.domain.errors import ModelError
from maintenance.domain.models import Report
from test_v2 import V2Case


class TicketReturnTests(V2Case):
    def submit_return(self, ticket, **extra):
        return self.act(
            ticket,
            "return",
            **{"return_reason": "outside_skill", "note": "现场缺少专用工具，请其他人员继续", **extra}
        )

    def charged_diagnosis(self):
        ticket, _ = self.case("我不小心撞坏了空调外壳", "104")
        ticket = self.accept_quote(ticket, "ESTIMATED")
        self.act(ticket, "accept")
        self.act(ticket, "start")
        return self.diagnose(ticket)

    def test_reassessment_context_has_dialogue_assets_and_photo_and_releases_running_task(self):
        vision = Mock()
        vision.analyze.return_value = {
            "status": "ANALYZED",
            "observations": ["墙面固定管接头可见水滴"],
            "visible_damage": False,
        }
        self.restart(vision)
        ticket, conversation = self.case("空调漏水", "102")
        self.chat("水已经流到墙边", conversation=conversation)
        self.act(ticket, "accept")
        self.act(ticket, "start")
        queued = self.case("空调不制冷", "202")[0]
        self.assertEqual(queued["assignee"], "B")
        queued_on_a = self.case("空调漏水", "204")[0]
        self.assertEqual(queued_on_a["assignee"], "A")
        self.clock += timedelta(minutes=2)
        png = BytesIO()
        Image.new("RGB", (12, 12)).save(png, "PNG")
        image = self.app.upload(
            {
                "ticket_id": ticket["id"],
                "purpose": "return",
                "consent": True,
                "image": base64.b64encode(png.getvalue()).decode(),
            },
            self.worker(ticket),
        )
        with self.assertRaises(ValueError):
            self.submit_return(ticket, attachment_ids=["IMG-not-their-attachment"])

        def reassess(messages):
            current = self.db.get_ticket(ticket["id"])
            self.assertEqual(current["status"], "RETURN_REVIEWING")
            self.assertIsNone(current["assignee"])
            self.assertEqual(self.get_job(queued_on_a)["wait_minutes"], 0)
            model_context = "\n".join(message["content"] for message in messages)
            for value in (
                "空调漏水",
                "水已经流到墙边",
                "warranty_end",
                "墙面固定管接头可见水滴",
                image["attachment_id"],
            ):
                self.assertIn(value, model_context)
            return Report(
                device="plumbing", symptom="leak", analysis={"repair_plan": "核实接头并进行密封检修"}
            )

        with patch.object(self.app.agent, "extract", side_effect=reassess):
            result = self.submit_return(
                ticket,
                return_reason="misclassified",
                note="确认水管接头漏水",
                attachment_ids=[image["attachment_id"]],
            )
        self.assertEqual((result["id"], result["assignee"], result["return_count"]), (ticket["id"], None, 1))
        self.assertEqual(result["status"], "AWAITING_ESTIMATE_CONFIRMATION")
        self.assertEqual(self.accept_quote(result, "ESTIMATED")["assignee"], "C")
        self.restart()
        self.assertEqual(self.db.get_ticket(ticket["id"])["return_count"], 1)
        audit = self.db.audit(ticket["id"], self.admin)
        entry = next(row["detail"] for row in audit["events"] if row["detail"].get("action") == "return")
        self.assertEqual(entry["queue_after"]["accumulated_work_seconds"], 120)
        self.assertEqual(entry["queue_after"]["status"], "RETURNED")
        self.assertEqual(entry["attachments"][0]["relative_path"], image["relative_path"])
        self.assertTrue((self.db.audit_root / ticket["id"] / image["relative_path"]).is_file())
        events = json.loads((self.db.audit_root / ticket["id"] / "events.json").read_text())
        self.assertEqual(events, audit["events"])
        self.assertTrue(
            any(e["kind"] == "reassessed" and e["detail"]["estimated_repair_minutes"] for e in events)
        )

    def test_failed_model_conflict_and_missing_candidates_are_reviewed(self):
        for unit, outcome, reason in (
            ("102", ModelError("离线"), "智能体未能完成退单复判"),
            (
                "104",
                Report(
                    device="air_conditioner",
                    symptom="not_cooling",
                    analysis={"conflicting_evidence": ["现场观察相互矛盾"]},
                ),
                "智能复判发现证据冲突",
            ),
            ("105", Report(device="air_conditioner", symptom="not_cooling"), "没有符合技能、资质或保修要求"),
        ):
            with self.subTest(unit=unit):
                ticket, _ = self.case("空调不制冷", unit)
                if unit == "105":
                    with self.db.connection(write=True) as conn:
                        conn.execute("UPDATE technicians SET qualified=0 WHERE id<>?", (ticket["assignee"],))
                kwargs = (
                    {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                )
                with patch.object(self.app.agent, "extract", **kwargs):
                    result = self.submit_return(ticket)
                self.assertEqual(
                    (result["id"], result["status"], result["assignee"]),
                    (ticket["id"], "AWAITING_REVIEW", None),
                )
                self.assertIn(reason, result["reason"])
                self.assertFalse(any(j["ticket_id"] == ticket["id"] for j in self.queue(ticket["assignee"])))

    def test_scope_and_liability_change_requires_new_estimate_then_actual(self):
        ticket, conversation = self.case("空调不制冷", "104")
        old = self.quote(ticket, "ESTIMATED")
        self.act(ticket, "message", self.resident("104"), note="我不小心撞坏了空调外壳")
        report = Report(device="air_conditioner", symptom="damage", analysis={"repair_scope": "CHANGED"})
        with patch.object(self.app.agent, "extract", return_value=report):
            result = self.submit_return(ticket, return_reason="misclassified", note="现场确定外壳损坏")
        self.assertEqual(
            (result["id"], result["responsibility"], result["status"]),
            (ticket["id"], "RESIDENT", "AWAITING_ESTIMATE_CONFIRMATION"),
        )
        self.chat("确认派单", "104", conversation)
        self.assertEqual(self.db.get_ticket(ticket["id"])["status"], "AWAITING_ESTIMATE_CONFIRMATION")
        with self.assertRaises(ValueError):
            self.accept_quote(result, "ESTIMATED", quote_id=old["quote_id"], version=old["version"])
        quotes = self.db.audit(ticket["id"], self.admin)["quotes"]
        self.assertEqual([quote["status"] for quote in quotes], ["SUPERSEDED", "PENDING_CONFIRMATION"])
        assigned = self.accept_quote(result, "ESTIMATED")
        self.assertNotEqual(ticket["assignee"], assigned["assignee"])
        self.act(assigned, "accept")
        self.act(assigned, "start")
        pending = self.diagnose(assigned)
        self.assertEqual(pending["status"], "AWAITING_ACTUAL_CONFIRMATION")
        with self.assertRaises(ValueError):
            self.act(pending, "start")
        self.accept_quote(pending, "ACTUAL")
        self.assertEqual(self.act(pending, "start")["status"], "IN_PROGRESS")

    def test_confirmed_actual_is_reused_when_only_technician_changes(self):
        ticket = self.charged_diagnosis()
        self.accept_quote(ticket, "ACTUAL")
        self.act(ticket, "start")
        self.clock += timedelta(minutes=3)
        actual = self.quote(ticket, "ACTUAL")
        with patch.object(
            self.app.agent,
            "extract",
            return_value=Report(
                device="air_conditioner", symptom="damage", analysis={"repair_scope": "UNCHANGED"}
            ),
        ):
            result = self.submit_return(ticket)
        self.assertNotEqual(result["assignee"], ticket["assignee"])
        self.assertEqual(
            (self.get_job(result)["task_type"], self.get_job(result)["remaining_minutes"]), ("REPAIR", 12)
        )
        self.assertEqual(self.quote(result, "ACTUAL"), actual)
        self.act(result, "accept")
        self.assertEqual(self.act(result, "start")["status"], "IN_PROGRESS")

    def test_pending_actual_stays_pending_and_unassigned_until_confirmed(self):
        ticket = self.charged_diagnosis()
        original = self.quote(ticket, "ACTUAL")
        result = self.submit_return(ticket)
        self.assertEqual((result["status"], result["assignee"]), ("AWAITING_ACTUAL_CONFIRMATION", None))
        self.assertEqual(self.quote(ticket, "ACTUAL"), original)
        result = self.accept_quote(ticket, "ACTUAL")
        self.assertNotEqual(result["assignee"], ticket["assignee"])
        self.assertEqual(self.get_job(result)["task_type"], "REPAIR")
        self.act(result, "accept")
        self.assertEqual(self.act(result, "start")["status"], "IN_PROGRESS")

    def test_explicit_scope_change_invalidates_confirmed_actual_even_for_same_fault(self):
        ticket = self.charged_diagnosis()
        self.accept_quote(ticket, "ACTUAL")
        result = self.submit_return(ticket, scope_changed=True, note="现场发现需要更换另外一组配件")
        self.assertEqual((result["status"], result["assignee"]), ("AWAITING_ESTIMATE_CONFIRMATION", None))
        self.assertEqual(self.quote(result, "ACTUAL")["status"], "SUPERSEDED")
        self.assertEqual(self.quote(result, "ESTIMATED")["version"], 2)

    def test_admin_can_continue_approved_paid_repair_after_manual_return(self):
        ticket, _ = self.case("我不小心撞坏了空调外壳", "104")
        ticket = self.accept_quote(ticket, "ESTIMATED")
        self.act(ticket, "coordinate", self.admin, note="人工复核维修安排")
        self.review(ticket, "review_dispatch", assignee=ticket["assignee"])
        manual = self.db.get_ticket(ticket["id"])
        self.act(manual, "accept")
        self.act(manual, "start")
        self.diagnose(manual)
        self.review(manual, "review_responsibility", responsibility="RESIDENT")
        self.accept_quote(manual, "ACTUAL")
        actual = self.quote(ticket, "ACTUAL")
        with patch.object(self.app.agent, "extract", side_effect=AssertionError("人工退单不能调用模型")):
            result = self.submit_return(manual)
        self.assertEqual((result["status"], result["return_count"]), ("AWAITING_REVIEW", 1))
        with self.assertRaises(ValueError):
            self.review(result, "review_dispatch", continue_repair=True, assignee=manual["assignee"])
        self.review(result, "review_dispatch", continue_repair=True)
        result = self.db.get_ticket(ticket["id"])
        self.assertEqual(self.quote(result, "ACTUAL"), actual)
        self.act(result, "accept")
        self.assertEqual(self.act(result, "start")["status"], "IN_PROGRESS")

    def test_manual_diagnosis_fee_is_reused_when_only_assignment_changes(self):
        ticket, _ = self.case("窗帘坏了", "201", dispatch=False)
        self.review(ticket, "review_dispatch", device="lock", assignee="E", diagnosis_fee_cents=3000)
        first = self.accept_quote(ticket, "ESTIMATED")
        original = self.quote(first, "ESTIMATED")
        self.submit_return(first)
        self.review(first, "review_dispatch", device="lock", assignee="F", diagnosis_fee_cents=3000)
        result = self.db.get_ticket(first["id"])
        self.assertEqual((result["status"], result["assignee"]), ("PENDING_ACCEPTANCE", "F"))
        self.assertEqual(self.quote(result, "ESTIMATED"), original)

    def test_manual_review_can_set_new_actual_payer_then_assign_after_confirmation(self):
        ticket, _ = self.case("空调不制冷", "102")
        self.act(ticket, "coordinate", self.admin, note="人工确认诊断安排")
        self.review(ticket, "review_dispatch", assignee="A")
        manual = self.db.get_ticket(ticket["id"])
        self.act(manual, "accept")
        self.act(manual, "start")
        self.diagnose(manual)
        self.review(manual, "review_responsibility", responsibility="PROPERTY")
        previous = self.quote(manual, "ACTUAL")
        result = self.submit_return(manual)
        self.review(result, "review_responsibility", responsibility="RESIDENT")
        waiting = self.db.get_ticket(ticket["id"])
        self.assertEqual((waiting["status"], waiting["assignee"]), ("AWAITING_ACTUAL_CONFIRMATION", None))
        self.assertNotEqual(self.quote(waiting, "ACTUAL")["quote_id"], previous["quote_id"])
        assigned = self.accept_quote(waiting, "ACTUAL")
        self.assertEqual((assigned["status"], assigned["assignee"]), ("PENDING_ACCEPTANCE", "B"))
        self.assertEqual(self.get_job(assigned)["task_type"], "REPAIR")

    def test_cancelled_resolved_and_blank_notes_cannot_be_returned(self):
        ticket, _ = self.case("空调不制冷", "102")
        with self.assertRaises(ValueError):
            self.submit_return(ticket, note="  ")
        self.act(ticket, "cancel", self.resident())
        with self.assertRaises(ValueError):
            self.submit_return(ticket)
        paid = self.charged_diagnosis()
        self.accept_quote(paid, "ACTUAL")
        self.act(paid, "start")
        self.act(paid, "resolve", note="已更换并试机")
        with self.assertRaises(ValueError):
            self.submit_return(paid)

    def test_processing_timeout_is_recoverable_after_restart(self):
        ticket, _ = self.case("空调不制冷")
        person = self.worker(ticket)
        job = self.get_job(ticket)
        self.db.begin_return(
            ticket,
            person.technician_id,
            person.id,
            "other",
            "暂无法提供服务",
            [],
            False,
            job["queue_item_id"],
        )
        self.clock += timedelta(minutes=3)
        self.restart()
        result = self.db.get_ticket(ticket["id"])
        self.assertEqual((result["status"], result["return_count"]), ("AWAITING_REVIEW", 1))
        self.assertIn("中断或超时", result["reason"])
        self.assertEqual(self.queue(person.technician_id), [])
