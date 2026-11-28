import base64
import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from PIL import Image

from maintenance.domain.errors import AccessDenied, ModelError
from maintenance.domain.identity import Principal
from maintenance.domain.models import Report
from maintenance.services.maintenance import MaintenanceService
from maintenance_agent.providers.demo import DemoAgent
from storage.sqlite.conversations import SQLiteConversations
from storage.sqlite.database import Database, SCHEMA


class V2Case(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "demo.sqlite3"
        self.clock = datetime(2026, 11, 28, 8, tzinfo=timezone.utc)
        self.restart()
        self.admin = Principal("admin", "admin", "管理员", "admin")

    def restart(self, vision=None):
        self.db = Database(self.path, clock=lambda: self.clock)
        self.app = MaintenanceService(self.db, SQLiteConversations(self.db), DemoAgent(), vision=vision)

    def resident(self, unit="102"):
        return Principal("r" + unit, "r" + unit, "住户", "resident", unit_id=unit)

    def worker(self, ticket):
        person = ticket["assignee"]
        return Principal("tech" + person, "tech" + person, "维修工", "technician", technician_id=person)

    def chat(self, text, unit="102", conversation=None, **fields):
        return self.app.chat(
            {
                "message": text,
                "conversation_id": conversation and conversation["conversation_id"],
                "message_id": uuid4().hex,
                **fields,
            },
            self.resident(unit),
        )

    def case(self, text, unit="102", dispatch=True):
        conversation = self.chat(text, unit)
        if dispatch:
            conversation = self.chat("确认派单", unit, conversation)
        return self.db.get_ticket(conversation["session"]["ticket_id"]), conversation

    def act(self, ticket, action, actor=None, **fields):
        return self.app.action(
            {"ticket_id": ticket["id"], "action": action, **fields}, actor or self.worker(ticket)
        )

    def diagnose(self, ticket, **fields):
        return self.act(
            ticket,
            "diagnose",
            **{
                "fault_type": f"{ticket['device']}_{ticket['symptom']}",
                "cause": "现场检查确认故障",
                "plan": "更换或修复故障部件",
                "note": "使用检测工具完成检查",
                "minutes": 15,
                "line_items": {"visit_fee_cents": 3000, "labor_fee_cents": 8000, "parts_fee_cents": 12000},
                **fields,
            },
        )

    def queue(self, tech):
        return self.db.get_technician(tech)["queue"]

    def get_job(self, ticket):
        return next(j for j in self.queue(ticket["assignee"]) if j["ticket_id"] == ticket["id"])

    def review(self, ticket, action, **fields):
        row = next(r for r in self.app.snapshot(self.admin)["reviews"] if r["ticket_id"] == ticket["id"])
        return self.app.action(
            {
                "review_id": row["id"],
                "action": action,
                "note": "已核查",
                "device": ticket["device"],
                **fields,
            },
            self.admin,
        )

    def quote(self, ticket, kind):
        return next(
            q for q in reversed(self.db.audit(ticket["id"], self.admin)["quotes"]) if q["quote_type"] == kind
        )

    def accept_quote(self, ticket, kind, action="quote_confirm", **overrides):
        quote = self.quote(ticket, kind)
        return self.act(
            ticket,
            action,
            self.resident(ticket["unit_id"]),
            **{**{k: quote[k] for k in ("quote_id", "version", "resident_payable_cents")}, **overrides},
        )

    def single_ac_worker(self):
        with self.db.connection(write=True) as conn:
            conn.execute("UPDATE technicians SET qualified=0 WHERE id='B'")

    def ac(self, unit="102"):
        return self.case("空调不制冷", unit)[0]


class SchedulingTests(V2Case):
    def test_skill_and_workload_override_ticket_count(self):
        x = self.ac()
        self.assertEqual(x["assignee"], "A")
        self.act(x, "duration", minutes=60)
        y = self.ac("105")
        self.assertEqual(y["assignee"], "B")
        self.act(y, "duration", minutes=1)
        z = self.ac("202")
        self.assertEqual(z["assignee"], "B")
        result = self.ac("204")
        self.assertEqual(result["assignee"], "B")
        self.assertEqual(self.db.get_technician("A")["pending_count"], 1)
        self.assertEqual(self.db.get_technician("B")["pending_count"], 3)
        self.assertEqual(self.queue("C"), [])

    def test_early_completion_adjustment_and_overdue(self):
        self.single_ac_worker()
        first = self.ac()
        self.act(first, "accept")
        self.act(first, "start")
        self.diagnose(first)
        self.act(first, "start")
        second = self.ac("105")
        self.assertEqual(self.get_job(second)["wait_minutes"], 15)
        self.clock += timedelta(minutes=16)
        self.assertTrue(self.get_job(first)["overdue"])
        self.assertEqual(self.get_job(second)["wait_minutes"], 10)
        self.act(first, "duration", minutes=27)
        self.assertEqual(self.get_job(second)["wait_minutes"], 27)
        self.clock += timedelta(minutes=6)
        self.act(first, "resolve", note="修好了")
        self.assertEqual(self.get_job(second)["wait_minutes"], 0)

    def test_single_running_and_persisted_pause(self):
        self.single_ac_worker()
        first, second = self.ac(), self.ac("105")
        for ticket in (first, second):
            self.act(ticket, "accept")
        self.act(first, "start")
        with self.assertRaises(ValueError):
            self.act(second, "start")
        self.clock += timedelta(minutes=2)
        self.act(first, "duration", minutes=17)
        self.clock += timedelta(minutes=1)
        self.act(first, "hold", note="确认可安全停下")
        self.restart()
        suspended = self.get_job(first)
        self.assertEqual(
            (suspended["accumulated_work_seconds"], suspended["remaining_minutes"], suspended["status"]),
            (180, 16, "SUSPENDED"),
        )
        self.act(first, "resume")
        self.act(first, "start")
        self.restart()
        self.assertEqual(self.get_job(first)["status"], "RUNNING")
        self.assertEqual(self.get_job(first)["remaining_minutes"], 16)

    def test_cancel_and_return_release_task(self):
        t = self.ac()
        self.act(t, "accept")
        self.act(t, "start")
        t2 = self.act(t, "return", note="缺少配件", return_reason="outside_skill")
        self.assertEqual(t2["assignee"], "B")
        self.assertEqual(self.queue("A"), [])
        self.act(t2, "cancel", self.resident())
        self.assertEqual(self.queue("B"), [])
        with self.db.connection() as conn:
            self.assertEqual(
                [r[0] for r in conn.execute("SELECT status FROM technician_queue ORDER BY queue_item_id")],
                ["RETURNED", "CANCELLED"],
            )

    def test_priority_and_no_unsafe_preemption(self):
        self.single_ac_worker()
        first, pending = self.ac(), self.ac("105")
        self.act(first, "accept")
        self.act(first, "start")
        urgent = self.case("空调冒烟", "202", dispatch=False)[0]
        self.review(urgent, "review_dispatch", device="air_conditioner", urgent=True)
        self.assertEqual(
            [j["ticket_id"] for j in self.queue("A")], [first["id"], urgent["id"], pending["id"]]
        )
        self.assertEqual(self.get_job(first)["status"], "RUNNING")
        with self.assertRaises(ValueError):
            self.act(first, "reassign", self.admin, note="调整")
        self.act(first, "hold", self.admin, note="已确认可安全暂停")
        self.assertEqual(self.queue("A")[0]["ticket_id"], urgent["id"])

    def test_concurrent_dispatch_and_unique_constraints(self):
        report = Report(unit_id="203", device="air_conditioner", symptom="not_cooling")
        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(
                pool.map(
                    lambda _: Database(self.path, clock=lambda: self.clock).create_ticket("same", report)[0][
                        "id"
                    ],
                    range(6),
                )
            )
        self.assertEqual(len(set(ids)), 1)
        with self.db.connection(write=True) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """INSERT INTO technician_queue(technician_id,ticket_id,task_type,sequence_number,priority,
                    estimated_minutes,status,updated_at) VALUES('A',?,'REPAIR',9,0,10,'QUEUED','now')""",
                    (ids[0],),
                )

    def test_migrate_parallel_legacy_jobs_without_losing_history(self):
        legacy_path = self.path.with_name("v1.sqlite3")
        with sqlite3.connect(legacy_path) as conn:
            conn.executescript(SCHEMA)
            conn.executemany("INSERT INTO units VALUES (?,'A区')", [("302",), ("401",)])
            conn.execute("INSERT INTO technicians VALUES ('A','旧测试名','air_conditioner','A区',1,1,10,0,3)")
            for sequence, unit in enumerate(("302", "401")):
                ticket_id = f"T-legacy{sequence}"
                conn.execute(
                    """INSERT INTO tickets(id,request_id,unit_id,device,symptom,status,assignee,reason,created_at)
                    VALUES(?,?,?,'air_conditioner','not_cooling','IN_PROGRESS','A','历史',?)""",
                    (
                        ticket_id,
                        f"legacy{sequence}",
                        unit,
                        (self.clock - timedelta(minutes=5 - sequence)).isoformat(),
                    ),
                )
                conn.execute(
                    "INSERT INTO assignments(ticket_id,technician_id,outcome) VALUES(?,'A','IN_PROGRESS')",
                    (ticket_id,),
                )
        for _ in range(2):
            legacy = Database(legacy_path, clock=lambda: self.clock)
        first, second = legacy.get_technician("A")["queue"]
        self.assertEqual((first["status"], second["status"]), ("RUNNING", "SUSPENDED"))
        self.assertEqual(second["accumulated_work_seconds"], 240)
        with legacy.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0], 2)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_missing_qualification_and_warranty_eligibility(self):
        warranted = self.ac("103")
        self.assertEqual((warranted["responsibility"], warranted["assignee"]), ("WARRANTY", "B"))
        self.single_ac_worker()
        other = self.ac("203")
        self.assertEqual(other["status"], "AWAITING_REVIEW")
        self.assertTrue(other["human_control"])


class InquiryAndSelfServiceTests(V2Case):
    def test_initial_sufficient_and_two_rounds(self):
        immediate = self.chat("空调不制冷", "101")
        self.assertEqual(immediate["session"]["inquiry_count"], 0)
        self.assertEqual(self.db.get_ticket(immediate["session"]["ticket_id"])["status"], "SELF_SERVICE")
        vague = self.chat("我这里有设备需要报修")
        vague = self.chat("是水管", conversation=vague)
        vague = self.chat("水管漏水", conversation=vague)
        self.assertEqual((vague["session"]["inquiry_count"], vague["state"]), (2, "PROPOSING"))

    def test_vague_report_rejects_guess_and_collects_device_then_symptom(self):
        reports = [
            Report(device="air_conditioner", symptom="not_cooling"),
            Report(device="air_conditioner", symptom="not_cooling"),
            Report(device="air_conditioner", symptom="leak"),
        ]
        with patch.object(self.app.agent, "extract", side_effect=reports):
            first = self.chat("家里的设备有点不对劲")
            second = self.chat("是空调", conversation=first)
            result = self.chat("室内机开了一会儿就开始滴水", conversation=second)
        self.assertEqual(first["session"]["missing_information"], ["device", "symptom"])
        self.assertEqual(second["session"]["missing_information"], ["symptom"])
        self.assertNotIn("预估总价", second["messages"][-1]["content"])
        self.assertEqual(result["session"]["inquiry_count"], 2)
        self.assertEqual(result["session"]["report"]["symptom"], "leak")
        self.assertIn("预估总价 ¥100.00", result["messages"][-1]["content"])

    def test_unspecified_known_problem_does_not_trigger_early_human_review(self):
        guessed = Report(
            device="other",
            symptom="other",
            requested_tool="request_human_review",
            analysis={"unsupported_item": "空调"},
        )
        with patch.object(self.app.agent, "extract", return_value=guessed):
            first = self.chat("空调坏了，没有异响")
        self.assertEqual(
            (first["state"], first["session"]["missing_information"]), ("CLARIFYING", ["symptom"])
        )
        self.assertEqual(first["session"]["report"]["device"], "air_conditioner")
        self.assertEqual(self.app.snapshot(self.admin)["reviews"], [])

        generic = Report(
            device="other",
            symptom="other",
            requested_tool="request_human_review",
            analysis={"unsupported_item": "家里的设备"},
        )
        with patch.object(self.app.agent, "extract", return_value=generic):
            first = self.chat("家里的设备有点问题", "105")
        self.assertEqual(
            (first["state"], first["session"]["missing_information"][0]), ("CLARIFYING", "device")
        )

    def test_outage_scope_is_clarified_before_creating_reports(self):
        first = self.chat("我这里停电了")
        self.assertEqual(first["session"]["missing_information"], ["scope"])
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM fault_reports").fetchone()[0], 0)
        response = self.chat("整屋都停电了", conversation=first)
        self.assertIn("预估总价", response["messages"][-1]["content"])
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM fault_reports").fetchone()[0], 1)

    def five(self, unit, final):
        conversation = self.chat("空调坏了", unit)
        for i in range(2, 6):
            conversation = self.chat(f"第{i}条：还不清楚", unit, conversation)
        self.assertEqual(conversation["session"]["inquiry_count"], 5)
        self.restart()
        return self.chat(final, unit, conversation)

    def test_fifth_reply_sufficient(self):
        result = self.five("102", "空调不制冷")
        self.assertEqual((result["session"]["inquiry_count"], result["state"]), (5, "PROPOSING"))

    def test_fifth_reply_insufficient_transfers_and_stops(self):
        result = self.five("104", "我还是不知道")
        self.assertEqual((result["session"]["inquiry_count"], result["state"]), (5, "ESCALATED"))
        ticket = self.db.get_ticket(result["session"]["ticket_id"])
        with patch.object(self.app.agent, "extract", side_effect=AssertionError("不应继续自动排查")):
            result = self.chat("空调不制冷", "104", result)
            result = self.chat("确认派单", "104", result)
        self.assertEqual(result["session"]["inquiry_count"], 5)
        self.assertEqual(self.db.get_ticket(ticket["id"])["status"], "AWAITING_REVIEW")
        row = self.review(ticket, "review_message")
        self.assertEqual(json.loads(row["evidence_json"])["inquiry_count"], 5)
        self.assertIn(
            "已核查", [m["content"] for m in self.db.audit(ticket["id"], self.admin)["conversation"]]
        )

    def test_repeated_uncertain_replies_transfer_at_five_even_if_model_guesses(self):
        result = self.chat("空调坏了")
        ticket_id = result["session"]["ticket_id"]
        guessed = Report(device="air_conditioner", symptom="no_power")
        for count in range(1, 6):
            self.assertEqual((result["state"], result["session"]["inquiry_count"]), ("CLARIFYING", count))
            if count == 3:
                self.restart()
            with patch.object(self.app.agent, "extract", return_value=guessed):
                result = self.app.chat(
                    {"message": "我也不知道", "conversation_id": result["conversation_id"]}, self.resident()
                )
        session = result["session"]
        self.assertEqual((result["state"], session["inquiry_count"]), ("ESCALATED", 5))
        self.assertEqual(session["ticket_id"], ticket_id)
        self.assertEqual(session["missing_information"], ["symptom"])
        self.assertEqual(len(set(session["asked_questions"])), 5)
        (review,) = self.app.snapshot(self.admin)["reviews"]
        self.assertEqual((review["ticket_id"], review["category"]), (ticket_id, "INQUIRY_LIMIT"))
        self.assertEqual(self.db.audit(ticket_id, self.admin)["quotes"], [])

    def upload_picture(self, conversation, *, consent=True):
        png = BytesIO()
        Image.new("RGB", (20, 20)).save(png, "PNG")
        return self.app.upload(
            {
                "image": base64.b64encode(png.getvalue()).decode(),
                "consent": consent,
                "conversation_id": conversation["conversation_id"],
            },
            self.resident(),
        )

    def test_photo_description_becomes_a_new_agent_turn_and_remains_available(self):
        description = "壁挂式空调室内机底缘附着多颗水滴。"
        vision = Mock()
        vision.analyze.return_value = {
            "status": "ANALYZED",
            "device_type": "air_conditioner",
            "image_quality": "CLEAR",
            "description": description,
            "observations": ["空调室内机底缘可见水滴"],
            "visible_symptom": "leak",
            "limitations": "无法确定水滴来源",
        }
        self.restart(vision)
        first = self.chat("空调坏了")
        extracted_reports = [
            Report(device="air_conditioner", analysis={"clarification_field": "symptom"}),
            Report(device="air_conditioner", symptom="leak"),
        ]
        with patch.object(self.app.agent, "extract", side_effect=extracted_reports) as extract:
            result = self.upload_picture(first)
            turn = extract.call_args.args[0]
            self.assertEqual(turn[-1]["role"], "user")
            self.assertIn(description, turn[-1]["content"])
            self.assertIn("并非住户陈述", turn[-1]["content"])
            context = json.loads(turn[0]["content"].split("。", 1)[1])
            self.assertEqual(context["current_photo"]["description"], description)
            self.assertEqual(context["current_photo"]["visible_symptom"], "leak")
            self.assertNotIn("relative_path", context["current_photo"])
            self.chat("地面也是湿的", conversation=result)
            context = json.loads(extract.call_args.args[0][0]["content"].split("。", 1)[1])
            self.assertIsNone(context["current_photo"])
            self.assertEqual(context["photo_evidence"][0]["description"], description)
        self.assertEqual((result["state"], result["session"]["inquiry_count"]), ("PROPOSING", 1))
        self.assertIn(f"图片描述：{description}", result["messages"][-1]["content"])
        self.assertIn("预估总价", result["messages"][-1]["content"])
        ticket_id = first["session"]["ticket_id"]
        self.assertIsNone(self.db.get_ticket(ticket_id)["assignee"])
        audit = self.db.audit(ticket_id, self.admin)
        self.assertEqual(audit["evidence"][0]["analysis"]["description"], description)

    def test_fifth_question_waits_through_quote_and_unrecognized_photo_then_reviews_partial_photo(self):
        vision = Mock()
        vision.analyze.return_value = {
            "status": "ANALYZED",
            "device_type": "air_conditioner",
            "image_quality": "LIMITED",
            "description": "画面拍到了壁挂空调，无法看清底部或显示屏。",
            "observations": ["画面中有一台壁挂式空调"],
        }
        self.restart(vision)
        result = self.chat("空调坏了")
        for _ in range(4):
            result = self.chat("我也不知道", conversation=result)
        result = self.chat("大概多少钱", conversation=result)
        result = self.upload_picture(result, consent=False)
        vision.analyze.assert_not_called()
        self.assertEqual((result["state"], result["session"]["inquiry_count"]), ("CLARIFYING", 5))
        result = self.upload_picture(result)
        self.assertEqual((result["state"], result["session"]["inquiry_count"]), ("ESCALATED", 5))
        self.assertIn("图片描述", result["messages"][-1]["content"])
        self.assertEqual(self.app.snapshot(self.admin)["reviews"][0]["category"], "INQUIRY_LIMIT")

    def test_idempotent_message_progress_and_image(self):
        mid = uuid4().hex
        first = self.chat("空调坏了", message_id=mid)
        self.restart()
        self.assertEqual(self.chat("空调坏了", message_id=mid), first)
        progress = self.chat("查进度", conversation=first)
        self.assertEqual(progress["session"]["inquiry_count"], 1)
        img = BytesIO()
        Image.new("RGB", (10, 10)).save(img, "PNG")
        result = self.app.upload(
            {"image": base64.b64encode(img.getvalue()).decode(), "conversation_id": first["conversation_id"]},
            self.resident(),
        )
        self.assertEqual(result["session"]["inquiry_count"], 1)

    def test_admin_handback_preserves_question_history(self):
        original = self.chat("空调坏了")
        result = self.chat("请转人工", conversation=original)
        ticket = self.db.get_ticket(result["session"]["ticket_id"])
        self.review(ticket, "review_release")
        self.restart()
        resumed = self.chat("空调不制冷", conversation=result)
        self.assertEqual(resumed["session"]["inquiry_count"], 1)
        resumed = self.chat("确认派单", conversation=resumed)
        self.assertEqual(self.db.get_ticket(ticket["id"])["status"], "PENDING_ACCEPTANCE")

    def test_self_service_confirm_failure_and_timeout(self):
        self_booking, conversation = self.case("空调不制冷", "101", False)
        result = self.chat("已恢复", "101", conversation)
        ticket = self.db.get_ticket(result["session"]["ticket_id"])
        self.assertEqual((ticket["status"], ticket["closure_code"]), ("RESOLVED", "RESIDENT_CONFIRMED"))
        second, c2 = self.case("空调不制冷", "105", False)
        result = self.chat("自处理失败", "105", c2)
        self.assertEqual(result["session"]["ticket_id"], second["id"])
        self.assertEqual(self.db.get_ticket(second["id"])["status"], "COLLECTING")
        self.assertIn("预估总价", result["messages"][-1]["content"])
        self.chat("确认派单", "105", result)
        self.assertEqual(self.db.get_ticket(second["id"])["status"], "PENDING_ACCEPTANCE")
        third, old = self.case("空调不制冷", "204", False)
        self.clock += timedelta(hours=72)
        self.restart()
        ticket = self.db.get_ticket(third["id"])
        self.assertEqual((ticket["closure_code"], ticket["completed_at"]), ("SELF_SERVICE_TIMEOUT", None))
        result = self.chat("空调又不制冷了", "204", old)
        newer = self.db.get_ticket(result["session"]["ticket_id"])
        self.assertNotEqual(newer["id"], third["id"])
        self.assertEqual(newer["related_ticket_id"], third["id"])


class BillingEvidenceIncidentsTests(V2Case):
    def test_repair_price_catalog_is_current_and_only_in_admin_snapshot(self):
        with self.db.connection(write=True) as conn:
            conn.execute(
                """INSERT INTO repair_prices
                SELECT 'P-expired',model_id,device_type_id,fault_type_id,visit_fee_cents,labor_fee_cents,
                       parts_fee_cents,estimated_diagnosis_minutes,estimated_repair_minutes,
                       suggested_parts,'2020-01-01','2020-12-31'
                FROM repair_prices WHERE price_id='P-air_conditioner-leak'"""
            )
        rows = {row["price_id"]: row for row in self.app.snapshot(self.admin)["repair_price_catalog"]}
        self.assertIn("P-air_conditioner-leak", rows)
        self.assertEqual(rows["P-air_conditioner-leak"]["labor_fee_cents"], 7000)
        self.assertNotIn("P-expired", rows)
        self.assertNotIn("repair_price_catalog", self.app.snapshot(self.resident()))

    def test_admin_reviewed_repair_estimate_survives_release_and_dispatch(self):
        initial, conversation = self.case("空调漏水", dispatch=False)
        escalated = self.chat("请转人工", conversation=conversation)
        prices = {"visit_fee_cents": 3000, "labor_fee_cents": 9250, "parts_fee_cents": 1800}
        with self.assertRaises(ValueError):
            self.review(
                initial,
                "review_responsibility",
                responsibility="PROPERTY",
                repair_line_items={**prices, "labor_fee_cents": -1},
            )
        self.review(initial, "review_responsibility", responsibility="PROPERTY", repair_line_items=prices)
        estimate = self.quote(initial, "ESTIMATED")
        self.assertEqual(estimate["total_amount_cents"], sum(prices.values()))
        self.assertIn("MANUAL_REVIEW", estimate["price_rule_ids"])
        self.review(initial, "review_release")
        self.chat("确认派单", conversation=escalated)
        ticket = self.db.get_ticket(initial["id"])
        self.assertEqual(ticket["status"], "PENDING_ACCEPTANCE")
        self.assertEqual(self.quote(ticket, "ESTIMATED")["quote_id"], estimate["quote_id"])

    def test_same_amount_requires_both_confirmations_and_frees_queue(self):
        t, conversation = self.case("我不小心撞坏空调外壳了", "104")
        self.assertEqual((t["responsibility"], t["status"]), ("RESIDENT", "AWAITING_ESTIMATE_CONFIRMATION"))
        estimate = self.quote(t, "ESTIMATED")
        self.assertEqual(estimate["resident_payable_cents"], 23000)
        with self.assertRaises(ValueError):
            self.accept_quote(t, "ESTIMATED", resident_payable_cents=0)
        t = self.accept_quote(t, "ESTIMATED")
        self.act(t, "accept")
        self.act(t, "start")
        t = self.diagnose(t)
        self.assertEqual(
            self.app.conversation(conversation["conversation_id"], self.resident("104"))["session"][
                "inquiry_count"
            ],
            0,
        )
        self.assertEqual(self.get_job(t)["status"], "WAITING_CONFIRMATION")
        self.assertEqual(self.db.get_technician(t["assignee"])["remaining_work_minutes"], 0)
        with self.assertRaises(ValueError):
            self.act(t, "start")
        with self.assertRaises(ValueError):
            self.accept_quote(t, "ACTUAL", quote_id=estimate["quote_id"])
        t = self.accept_quote(t, "ACTUAL")
        self.assertEqual(t["status"], "ACCEPTED")
        self.act(t, "start")
        self.assertEqual(self.act(t, "resolve", note="已更换外壳")["status"], "RESOLVED")
        self.assertEqual(
            [q["status"] for q in self.db.audit(t["id"], self.admin)["quotes"]], ["CONFIRMED", "CONFIRMED"]
        )

    def test_onsite_requote_invalidates_approval_and_amount_changes(self):
        t, _ = self.case("我撞坏了空调外壳", "104")
        t = self.accept_quote(t, "ESTIMATED")
        self.act(t, "accept")
        self.act(t, "start")
        t = self.diagnose(t)
        t = self.accept_quote(t, "ACTUAL")
        old = self.quote(t, "ACTUAL")
        self.act(t, "start")
        t = self.diagnose(
            t, line_items={"visit_fee_cents": 3000, "labor_fee_cents": 8000, "parts_fee_cents": 16000}
        )
        self.assertEqual(t["status"], "AWAITING_ACTUAL_CONFIRMATION")
        with self.assertRaises(ValueError):
            self.accept_quote(t, "ACTUAL", quote_id=old["quote_id"], version=old["version"])
        self.assertEqual(self.quote(t, "ACTUAL")["resident_payable_cents"], 27000)

    def test_responsibility_evidence_reverses_quote(self):
        t, c = self.case("空调不制冷", "104")
        self.assertEqual(t["responsibility"], "WARRANTY")
        reply = self.chat("其实是我撞坏了空调外壳", "104", c)
        t = self.db.get_ticket(t["id"])
        self.assertEqual((t["responsibility"], reply["state"]), ("RESIDENT", "ESCALATED"))
        data = self.db.audit(t["id"], self.admin)
        self.assertEqual([a["current_responsibility"] for a in data["assessments"]], ["WARRANTY", "RESIDENT"])
        self.assertEqual(data["quotes"][0]["status"], "SUPERSEDED")

    def test_quote_dispute_goes_to_human_and_unknown_goes_to_diagnosis(self):
        t, _ = self.case("我撞坏了空调外壳", "104")
        t = self.accept_quote(t, "ESTIMATED", "quote_dispute")
        self.assertEqual(t["status"], "AWAITING_REVIEW")
        self.assertEqual(self.quote(t, "ESTIMATED")["status"], "DISPUTED")
        unknown, _ = self.case("窗帘坏了", "201", False)
        self.review(unknown, "review_dispatch", device="lock")
        unknown = self.db.get_ticket(unknown["id"])
        self.assertEqual(
            (self.get_job(unknown)["task_type"], self.get_job(unknown)["estimated_minutes"]),
            ("DIAGNOSIS", 20),
        )
        self.act(unknown, "accept")
        self.act(unknown, "start")
        result = self.diagnose(unknown, fault_type="lock_jammed")
        self.assertEqual((result["status"], result["responsibility"]), ("ACCEPTED", "PROPERTY"))

    def test_manual_diagnosis_fee_requires_its_own_authorization(self):
        ticket, _ = self.case("窗帘坏了", "201", False)
        self.review(ticket, "review_dispatch", device="lock", diagnosis_fee_cents=3000)
        pending = self.db.get_ticket(ticket["id"])
        self.assertEqual(
            (pending["status"], pending["assignee"], pending["responsibility"]),
            ("AWAITING_ESTIMATE_CONFIRMATION", None, "UNDETERMINED"),
        )
        self.assertEqual(self.quote(ticket, "ESTIMATED")["purpose"], "DIAGNOSIS")
        booked = self.accept_quote(ticket, "ESTIMATED")
        self.assertEqual(booked["status"], "PENDING_ACCEPTANCE")
        self.act(booked, "accept")
        self.act(booked, "start")
        diagnosed = self.diagnose(booked, fault_type="lock_jammed")
        self.assertEqual((diagnosed["status"], diagnosed["responsibility"]), ("ACCEPTED", "PROPERTY"))
        self.assertEqual(self.quote(ticket, "ACTUAL")["purpose"], "REPAIR")

    def test_admin_resolves_estimate_dispute_with_explicit_handback(self):
        ticket, _ = self.case("我撞坏了空调外壳", "104")
        ticket = self.accept_quote(ticket, "ESTIMATED", "quote_dispute")
        self.review(ticket, "review_responsibility", responsibility="RESIDENT")
        self.assertEqual(self.db.get_ticket(ticket["id"])["status"], "AWAITING_REVIEW")
        with self.assertRaises(ValueError):
            self.accept_quote(ticket, "ESTIMATED")
        self.review(ticket, "review_release")
        new_quote = self.quote(ticket, "ESTIMATED")
        self.assertEqual(new_quote["version"], 2)
        self.assertEqual(self.accept_quote(ticket, "ESTIMATED")["status"], "PENDING_ACCEPTANCE")

    def test_audit_repairs_projection_failure_and_protects_images(self):
        vision = Mock()
        vision.analyze.side_effect = ModelError("模拟网络失败")
        self.restart(vision)
        t, c = self.case("空调坏了", dispatch=False)
        png = BytesIO()
        Image.new("RGB", (20, 20)).save(png, "PNG")
        upload = {
            "image": base64.b64encode(png.getvalue()).decode(),
            "consent": True,
            "conversation_id": c["conversation_id"],
        }
        with self.assertRaises(ValueError):
            self.app.upload({**upload, "image": "bm90LWltYWdl"}, self.resident())
        with patch("storage.sqlite.artifacts._replace", side_effect=OSError("disk")):
            self.app.upload(upload, self.resident())
            pending = self.db.audit(t["id"], self.admin)
            self.assertTrue(pending["archive_pending"])
        self.restart()
        audit = self.db.audit(t["id"], self.admin)
        self.assertFalse(audit["archive_pending"])
        (photo,) = audit["evidence"]
        self.assertEqual(photo["analysis"]["status"], "FAILED")
        self.assertEqual((self.db.audit_root / t["id"] / photo["relative_path"]).read_bytes(), png.getvalue())
        self.assertEqual(
            self.db.read_image(t["id"], photo["attachment_id"], self.resident())["content"], png.getvalue()
        )
        with self.assertRaises(AccessDenied):
            self.db.read_image(t["id"], photo["attachment_id"], self.resident("105"))
        with self.assertRaises(AccessDenied):
            self.db.audit(t["id"], self.resident("105"))
        saved = json.loads((self.db.audit_root / t["id"] / "conversation.json").read_text())
        self.assertEqual(sum(bool(m["attachments"]) for m in saved), 1)
        self.assertEqual([m["sequence_number"] for m in saved], list(range(1, len(saved) + 1)))
        self.assertTrue(all(datetime.fromisoformat(m["created_at"]).tzinfo for m in saved))

    def test_photo_damage_does_not_authorize_charges(self):
        vision = Mock()
        vision.analyze.return_value = {
            "status": "ANALYZED",
            "visible_damage": True,
            "device_type": "air_conditioner",
            "potential_hazards": [],
        }
        self.restart(vision)
        t, c = self.case("空调出现裂纹", dispatch=False)
        png = BytesIO()
        Image.new("RGB", (20, 20)).save(png, "PNG")
        result = self.app.upload(
            {
                "image": base64.b64encode(png.getvalue()).decode(),
                "consent": True,
                "conversation_id": c["conversation_id"],
                "note": "空调外壳破了",
            },
            self.resident(),
        )
        self.assertEqual(result["state"], "ESCALATED")
        self.assertEqual(self.db.get_ticket(t["id"])["responsibility"], "UNDETERMINED")
        self.assertEqual(self.db.audit(t["id"], self.admin)["quotes"], [])

    def test_group_window_dedup_scope_and_dismissal(self):
        self.case("整屋停电", "301", False)
        self.case("整屋停电", "301", False)
        self.case("插座无电", "304", False)
        self.case("全屋停水", "305", False)
        self.clock += timedelta(minutes=11)
        self.case("整屋停电", "302", False)
        self.case("整屋停电", "303", False)
        self.assertEqual(self.app.snapshot(self.admin)["incidents"], [])
        self.case("整屋停电", "301", False)
        (incident,) = self.app.snapshot(self.admin)["incidents"]
        self.assertEqual({r["unit_id"] for r in incident["reports"]}, {"301", "302", "303"})
        self.case("整屋停电", "304", False)
        (incident,) = self.app.snapshot(self.admin)["incidents"]
        self.assertEqual(len(incident["reports"]), 4)
        self.app.action(
            {"action": "incident_dismiss", "incident_id": incident["incident_id"], "note": "排除公共故障"},
            self.admin,
        )
        self.assertTrue(
            all(
                t["status"] == "COLLECTING"
                for t in self.app.snapshot(self.admin)["tickets"]
                if t["id"] in {r["id"] for r in incident["reports"]}
            )
        )

    def test_nonincident_running_job_survives_group_and_unified_dispatch(self):
        running = self.ac()
        self.act(running, "accept")
        self.act(running, "start")
        for unit in ("301", "302", "303"):
            self.case("整屋停电", unit, False)
        (group,) = self.app.snapshot(self.admin)["incidents"]
        for action in ("incident_confirm", "incident_dispatch", "incident_resolve"):
            result = self.app.action(
                {"action": action, "incident_id": group["incident_id"], "note": "已核查公共设施"}, self.admin
            )
        self.assertEqual(result["status"], "RESOLVED")
        self.assertEqual(self.db.get_ticket(running["id"])["status"], "DIAGNOSING")
        self.assertEqual(self.get_job(running)["status"], "RUNNING")
