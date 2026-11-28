"""Run with python3 -m unittest discover -s tests -p 'test_*.py'."""
import json
import sqlite3
import unittest
from threading import Barrier
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from storage.sqlite.database import Database, SCHEMA
from maintenance.domain.models import Report
from maintenance.services.maintenance import MaintenanceService
from storage.sqlite.conversations import SQLiteConversations
from maintenance_agent.providers.demo import DemoAgent
from maintenance.domain.identity import Principal
from maintenance.domain.errors import AccessDenied


class WebFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.sqlite3"
        self.db = Database(self.path)
        self.app = MaintenanceService(self.db, SQLiteConversations(self.db), DemoAgent())
        self.resident = Principal("r302", "resident302", "302住户", "resident", unit_id="302")
        self.other = Principal("r401", "resident401", "401住户", "resident", unit_id="401")
        self.admin = Principal("admin", "admin", "管理员", "admin")

    def create_ticket(self):
        conversation = self.app.chat({"unit_id": "302", "message": "空调不制冷，没有异响和焦味"}, self.resident)
        self.assertEqual(conversation["state"], "PROPOSING")
        conversation = self.app.chat({"unit_id": "302", "message": "确认派单",
                                      "conversation_id": conversation["conversation_id"]}, self.resident)
        self.assertEqual(conversation["state"], "FINISHED")
        self.assertIn("当前状态：待接单", conversation["messages"][-1]["content"])
        self.assertNotIn("评分", conversation["messages"][-1]["content"])
        return self.app.snapshot(self.admin)["tickets"][0]

    def act(self, ticket, action, **extra):
        worker = Principal("tech" + str(ticket["assignee"]), "tech", "维修工", "technician", technician_id=ticket["assignee"])
        return self.app.action({"ticket_id": ticket["id"], "action": action,
                                "technician_id": ticket["assignee"], **extra}, worker)

    def start_repair(self,ticket):
        self.act(ticket,"accept")
        self.act(ticket,"start")
        self.act(ticket,"diagnose",note="已检查",cause="设备自然磨损",plan="检修后测试",minutes=35,
                 fault_type=f"{ticket['device']}_{ticket['symptom']}",
                 line_items={"visit_fee_cents":3000,"labor_fee_cents":8000,"parts_fee_cents":0})
        return self.act(ticket,"start")

    def test_full_repair_with_saved_notes_and_completion(self):
        ticket = self.create_ticket()
        self.assertEqual((ticket["status"], ticket["technician_name"], ticket["wait_minutes"]),
                         ("PENDING_ACCEPTANCE", "李师傅", 0))
        started = self.start_repair(ticket)
        self.assertIsNotNone(started["started_at"])
        self.act(ticket, "note", note="已清洁滤网，正在测试")
        completed = self.act(ticket, "resolve", note="已清洁滤网，制冷恢复正常",
                             completed_at=datetime.now(timezone.utc).isoformat())
        self.assertEqual(completed["status"], "RESOLVED")
        self.assertEqual(completed["repair_content"], "已清洁滤网，制冷恢复正常")
        self.assertIsNotNone(completed["completed_at"])
        events = self.app.snapshot(self.admin)["events"]
        self.assertEqual(events[-1]["detail"]["note"], completed["repair_content"])
        self.assertEqual(events[-1]["detail"]["completed_at"], completed["completed_at"])

    def test_return_during_repair_reassigns_and_blocks_previous_worker(self):
        ticket = self.create_ticket()
        self.act(ticket, "accept")
        self.act(ticket, "start")
        returned = self.act(ticket, "return", return_reason="outside_skill", note="暂缺配件，请其他人员处理")
        self.assertEqual((returned["assignee"], returned["status"]), ("B", "PENDING_ACCEPTANCE"))
        self.assertEqual(returned["return_count"], 1)
        with self.assertRaisesRegex(AccessDenied, "改派"):
            self.act(ticket, "note", note="过期页面提交")
        with patch.object(self.app.agent, "extract", side_effect=AssertionError("第二次退单应直接转人工")):
            returned = self.act(returned, "return", return_reason="outside_skill", note="无法提供所需配件")
        self.assertEqual((returned["assignee"], returned["status"], returned["return_count"]), (None, "AWAITING_REVIEW", 2))
        review, = self.app.snapshot(self.admin)["reviews"]
        self.assertEqual((review["ticket_id"], review["original_text"]), (ticket["id"], ticket["original_text"]))
        decision = {"review_id": review["id"], "action": "review_dispatch", "device": "air_conditioner", "note": "核对后安排上门"}
        with self.assertRaises(ValueError):
            self.app.action({**decision, "assignee": "D"}, self.admin)
        with self.assertRaises(ValueError):
            self.app.action({**decision, "assignee": "B"}, self.admin)
        with self.db.connection(write=True) as conn:
            conn.execute("INSERT INTO technician_skills VALUES ('F','air_conditioner','GENERAL',1)")
        self.app.action({**decision, "assignee": "F"}, self.admin)
        manual = self.db.get_ticket(ticket["id"])
        self.assertEqual((manual["manual_dispatch"], manual["assignee"]), (1, "F"))
        with patch.object(self.app.agent, "extract", side_effect=AssertionError("人工派单直接转管理员")):
            result = self.act(manual, "return", return_reason="outside_skill", note="设备不具备当前维修条件")
        self.assertEqual((result["status"], result["return_count"]), ("AWAITING_REVIEW", 3))
        events = self.app.snapshot(self.admin)["events"]
        self.assertEqual(sum(e["detail"].get("action") == "return" for e in events), 3)

    def test_cancel_releases_capacity_and_allows_same_fault_again(self):
        ticket = self.create_ticket()
        cancelled = self.app.action({"ticket_id": ticket["id"], "action": "cancel", "unit_id": "302", "note": "自行解决"}, self.resident)
        self.assertEqual(cancelled["status"], "CANCELLED")
        self.assertIsNotNone(cancelled["closed_at"])
        labels = self.app.snapshot(self.resident)["statuses"]
        self.assertEqual(labels["CANCELLED"], labels["RESOLVED"])
        conversation = self.app.conversation(None, self.resident)
        progress = self.app.chat(
            {"message": "查进度", "conversation_id": conversation["conversation_id"]}, self.resident
        )
        self.assertEqual(progress["messages"][-1]["content"], f"工单 {ticket['id']} · 已完成。")
        with self.assertRaises(ValueError):
            self.act(ticket, "accept")
        next_ticket = self.create_ticket()
        self.assertNotEqual(ticket["id"], next_ticket["id"])
        self.assertEqual(next_ticket["assignee"], "A")

    def test_cancel_unassigned_ticket(self):
        with self.db.connection(write=True) as conn:
            conn.execute("UPDATE technicians SET qualified=0 WHERE id IN ('A','B')")
        conversation = self.app.chat({"unit_id": "401", "message": "空调不制冷"}, self.other)
        self.app.chat({"unit_id": "401", "message": "确认派单", "conversation_id": conversation["conversation_id"]}, self.other)
        ticket = self.app.snapshot(self.admin)["tickets"][0]
        self.assertEqual(ticket["status"], "AWAITING_REVIEW")
        result = self.app.action({"ticket_id": ticket["id"], "action": "cancel", "unit_id": "401"}, self.other)
        self.assertEqual(result["status"], "CANCELLED")

    def test_quick_report_shows_estimate_and_followup_uses_previous_reply(self):
        first = self.app.chat({"message": "空调不制冷，没有异响和焦味"}, self.resident)
        self.assertIn("预估总价 ¥110.00", first["messages"][-1]["content"])
        self.assertIn("制冷模式", first["messages"][-1]["content"])
        ticket_id = first["session"]["ticket_id"]
        follow_up = "我已经确认是制冷模式，开了二十分钟还是不凉"
        original_extract = self.app.agent.extract
        with patch.object(self.app.agent, "extract", wraps=original_extract) as model:
            second = self.app.chat({"message": follow_up, "conversation_id": first["conversation_id"]}, self.resident)
        self.assertIn(first["messages"][-1], model.call_args.args[0])
        reply = second["messages"][-1]["content"]
        self.assertIn("开了二十分钟", reply)
        self.assertIn("自查后仍有故障", reply)
        self.assertLess(reply.index("预估总价"), reply.index("确认派单"))
        self.assertIn("判定依据", reply)
        self.assertIn("住户预估应付 ¥0.00", reply)
        self.assertIsNone(self.db.get_ticket(ticket_id)["assignee"])
        self.app.chat({"message": "确认派单", "conversation_id": first["conversation_id"]}, self.resident)
        self.assertEqual(self.db.get_ticket(ticket_id)["status"], "PENDING_ACCEPTANCE")

    def test_viewing_an_estimate_does_not_dispatch_and_correction_requotes(self):
        first = self.app.chat({"message": "空调不制冷"}, self.resident)
        cid = first["conversation_id"]
        tid = first["session"]["ticket_id"]
        estimate = self.app.chat({"message": "查看预估报价", "conversation_id": cid,
                                  "device_id": "EQ-001"}, self.resident)
        self.assertIn("预估总价 ¥110.00", estimate["messages"][-1]["content"])
        previous_quote = self.db.get_estimate(tid)
        self.assertIsNone(self.db.get_ticket(tid)["assignee"])
        changed = self.app.chat({"message": "更正：其实是水龙头漏水", "conversation_id": cid}, self.resident)
        self.assertIn("给排水", changed["messages"][-1]["content"])
        self.assertNotEqual(self.db.get_estimate(tid)["quote_id"], previous_quote["quote_id"])
        self.assertEqual(self.db.get_ticket(tid)["device_id"], "EQ-004")
        self.assertIsNone(self.db.get_ticket(tid)["assignee"])

    def test_completion_time_and_note_validation_are_atomic(self):
        ticket = self.create_ticket()
        for reason in (None, "invalid"):
            with self.assertRaisesRegex(ValueError, "请选择"):
                self.act(ticket, "return", return_reason=reason, note="补充说明")
        for action in ("resolve", "note"):
            with self.assertRaisesRegex(ValueError, "填写"):
                self.act(ticket, action)
        with self.assertRaises(ValueError):
            self.act(ticket, "resolve", note="未开工就完工")
        started = self.start_repair(ticket)
        before = len(self.app.snapshot(self.admin)["events"])
        for value in ((datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                      (datetime.fromisoformat(started["started_at"]) - timedelta(seconds=1)).isoformat(),
                      "2026-01-01T12:00:00", "bad-date"):
            with self.subTest(completed_at=value), self.assertRaises(ValueError):
                self.act(ticket, "resolve", note="维修测试", completed_at=value)
        self.assertEqual(self.db.get_ticket(ticket["id"])["status"], "IN_PROGRESS")
        self.assertEqual(len(self.app.snapshot(self.admin)["events"]), before)

    def test_conversation_survives_restart_and_duplicate_dispatch(self):
        conversation = self.app.chat({"unit_id": "302", "message": "水龙头一直漏水"}, self.resident)
        restored = MaintenanceService(self.db, SQLiteConversations(self.db), DemoAgent())
        self.assertEqual(restored.conversation(conversation["conversation_id"], self.resident), conversation)
        restored.chat({"unit_id": "302", "message": "确认派单", "conversation_id": conversation["conversation_id"]}, self.resident)
        restored.chat({"unit_id": "302", "message": "确认派单", "conversation_id": conversation["conversation_id"]}, self.resident)
        self.assertEqual(len(restored.snapshot(self.admin)["tickets"]), 1)
        with self.assertRaises(AccessDenied):
            restored.conversation(conversation["conversation_id"], self.other)

    def test_account_scope_validation(self):
        ticket = self.create_ticket()
        with self.assertRaises(AccessDenied):
            self.app.action({"ticket_id": ticket["id"], "action": "cancel"}, self.other)
        with self.assertRaisesRegex(ValueError, "房号不同"):
            self.app.chat({"message": "401房的空调不制冷"}, self.resident)
        with self.assertRaises(AccessDenied):
            self.app.chat({"unit_id": "999", "message": "空调不制冷"}, self.resident)
        worker = Principal("workerA", "techa", "维修员 A", "technician", technician_id="A")
        with self.assertRaises(AccessDenied):
            self.app.action({"ticket_id": ticket["id"], "action": "accept", "technician_id": "B"}, worker)

    def test_hazard_escalates_before_model_and_is_visible_in_logs(self):
        with patch.object(self.app.agent, "extract", side_effect=AssertionError("不应调用提取器")):
            response = self.app.chat({"unit_id": "302", "message": "闻到燃气味"}, self.resident)
        self.assertEqual(response["state"], "ESCALATED")
        snapshot = self.app.snapshot(self.admin)
        self.assertEqual(snapshot["tickets"][0]["status"], "AWAITING_REVIEW")
        self.assertEqual(snapshot["events"][-1]["kind"], "ESCALATED")
        self.assertEqual(snapshot["events"][-1]["detail"]["unit_id"], "302")

    def test_selected_unit_overrides_model_misreading(self):
        report = Report(unit_id="401", device="air_conditioner", symptom="not_cooling")
        with patch.object(self.app.agent, "extract", return_value=report):
            ticket = self.create_ticket()
        self.assertEqual(ticket["unit_id"], "302")

    def test_hazard_after_dispatch_remains_visible_to_bound_resident(self):
        conversation = self.app.chat({"message": "空调不制冷"}, self.resident)
        conversation = self.app.chat({"message": "确认派单", "conversation_id": conversation["conversation_id"]}, self.resident)
        result = self.app.chat({"message": "闻到燃气味", "conversation_id": conversation["conversation_id"]}, self.resident)
        self.assertEqual(result["state"], "ESCALATED")
        events = self.app.snapshot(self.resident)["events"]
        self.assertEqual(events[-1]["kind"], "ESCALATED")
        self.assertEqual(events[-1]["detail"]["unit_id"], "302")

    def test_simultaneous_cancel_and_completion_only_one_succeeds(self):
        ticket = self.create_ticket()
        self.start_repair(ticket)
        def run(action):
            try:
                return self.app.action({"ticket_id": ticket["id"], "action": action,
                                        "note": "并发操作测试"}, self.resident if action == "cancel" else Principal("techA", "techa", "A", "technician", technician_id="A"))["status"]
            except ValueError:
                return "REJECTED"
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(run, ("cancel", "resolve")))
        self.assertEqual(outcomes.count("REJECTED"), 1)
        self.assertIn(self.db.get_ticket(ticket["id"])["status"], {"CANCELLED", "RESOLVED"})

    def test_same_model_assets_selected_and_tracked_independently(self):
        with self.db.connection(write=True) as conn:
            conn.execute("UPDATE unit_devices SET location='客厅' WHERE device_id='EQ-002'")
            conn.execute("INSERT INTO unit_devices VALUES ('EQ-003','302','MD-002','主卧','2025-06-10',NULL)")
        assets = self.app.snapshot(self.resident)["room_devices"]
        lights = [asset for asset in assets if asset["device_type_id"] == "electrical"]
        self.assertEqual([(d["device_id"], d["location"]) for d in lights], [("EQ-002", "客厅"), ("EQ-003", "主卧")])
        self.assertEqual(lights[0]["model_id"], lights[1]["model_id"])
        self.assertEqual({d["unit_id"] for d in assets}, {"302"})
        self.assertEqual({d["unit_id"] for d in self.app.snapshot(self.other)["room_devices"]}, {"401"})

        def begin():
            return self.app.chat({"message": "灯不亮"}, self.resident)["conversation_id"]

        request = {"message": "确认派单", "conversation_id": begin()}
        for extra in ({}, {"device_id": "EQ-005"}, {"device_id": "EQ-001"}):
            response = self.app.chat({**request, **extra}, self.resident)
            self.assertEqual(response["state"], "CLARIFYING")
            self.assertFalse(any(t["assignee"] for t in self.db.snapshot()["tickets"]))
        for asset in ("EQ-002", "EQ-003", "EQ-002"):
            response = self.app.chat({**request, "device_id": asset}, self.resident)
            if response["state"] == "PROPOSING":
                self.assertIsNone(self.db.get_ticket(response["session"]["ticket_id"])["assignee"])
                response = self.app.chat({**request, "device_id": asset}, self.resident)
            self.assertEqual(response["state"], "FINISHED")
            request["conversation_id"] = begin()
        tickets = [t for t in self.app.snapshot(self.admin)["tickets"] if t["assignee"]]
        self.assertCountEqual([t["device_id"] for t in tickets], ["EQ-002", "EQ-003"])
        with self.db.connection(write=True) as conn:
            conn.execute("UPDATE unit_devices SET removed_on='2026-01-01' WHERE device_id='EQ-002'")
        self.assertNotIn("EQ-002", [d["device_id"] for d in self.db.room_devices("302")])
        self.app.chat({**request, "device_id": "EQ-002"}, self.resident)
        self.assertEqual(self.app.chat({**request, "device_id": ""}, self.resident)["state"], "ESCALATED")
        self.assertEqual(next(t["asset_location"] for t in tickets if t["device_id"] == "EQ-002"), "客厅")

    def test_urgent_insertion_and_worker_resume(self):
        normal = self.create_ticket()
        self.act(normal, "accept")
        self.act(normal, "start")
        self.act(normal, "note", note="已检查线路")
        with self.db.connection(write=True) as conn:
            conn.execute("UPDATE technicians SET qualified=0 WHERE id='B'")
        self.app.chat({"message": "闻到燃气味"}, self.resident)
        review = self.app.snapshot(self.admin)["reviews"][0]
        self.assertTrue(review["urgent"])
        payload = {"action": "review_dispatch", "review_id": review["id"], "device": "air_conditioner", "note": "已核实专业"}
        with self.assertRaises(AccessDenied):
            self.app.action(payload, self.resident)
        self.assertEqual(self.app.snapshot(self.other)["reviews"], [])
        def decide(_):
            try:
                return self.app.action(payload, self.admin)["ticket_id"]
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            decisions = list(pool.map(decide, range(2)))
        self.assertEqual(decisions.count(None), 1)
        urgent = self.db.get_ticket(next(value for value in decisions if value))
        self.assertEqual((urgent["assignee"], urgent["urgent"]), ("A", 1))
        current = self.db.get_ticket(normal["id"])
        self.assertEqual(current["status"],"DIAGNOSING")
        self.assertEqual(current["repair_content"], "已检查线路")
        self.act(normal,"hold",note="已确认可以安全暂停")
        self.act(urgent,"accept")
        self.assertEqual(self.act(normal,"resume")["status"],"ACCEPTED")
        with self.assertRaises(ValueError):
            self.act(normal,"start")
        self.app.action({"action":"cancel","ticket_id":urgent["id"]},self.resident)
        self.assertEqual(self.act(normal,"start")["started_at"],current["started_at"])

    def test_unavailable_dispatch_stays_pending_and_can_close(self):
        with self.db.connection(write=True) as conn:
            conn.execute("UPDATE technicians SET qualified=0 WHERE id IN ('E','F')")
        self.app.chat({"message": "窗帘自己打开了"}, self.resident)
        review = self.app.snapshot(self.resident)["reviews"][0]
        payload = {"action": "review_dispatch", "device": "lock", "review_id": review["id"], "note": "需要门锁维修"}
        with self.assertRaisesRegex(ValueError, "仍待复核"):
            self.app.action(payload, self.admin)
        self.assertEqual(self.db.snapshot()["tickets"][0]["status"], "AWAITING_REVIEW")
        closed = self.app.action({**payload, "action": "review_close", "note": "已电话确认处理完成"}, self.admin)
        self.assertEqual(closed["status"], "CLOSED")
        self.assertEqual(self.app.snapshot(self.resident)["reviews"][0]["decision_note"], "已电话确认处理完成")
        with self.assertRaises(ValueError):
            self.app.action(payload, self.admin)

    def test_manually_dispatched_emergency_preserves_report_and_returns_to_review(self):
        text = "电灯冒烟"
        self.app.chat({"message": text}, self.resident)
        review, = self.app.snapshot(self.admin)["reviews"]
        self.assertEqual(review["original_text"], text)
        payload = {"action": "review_dispatch", "review_id": review["id"], "device": "electrical", "note": "安排电工"}
        result = self.app.action(payload, self.admin)
        original = self.db.get_ticket(result["ticket_id"])
        self.assertEqual(original["original_text"], text)
        with patch.object(self.app.agent, "extract", side_effect=AssertionError("人工派单直接转管理员")):
            result = self.act(original, "return", return_reason="outside_skill", note="需要重新协调")
        self.assertEqual((result["id"], result["status"], result["return_count"]),
                         (original["id"], "AWAITING_REVIEW", 1))

    def test_return_uses_resident_words_and_worker_feedback_to_correct_trade(self):
        utterances = ["昨天开始滴答滴答的，我以为是空调。", "水是从柜子边上流出来的。"]
        guess = Report(device="air_conditioner", symptom="leak", detail="提取摘要")
        cid = None
        with patch.object(self.app.agent, "extract", return_value=guess):
            for text in utterances:
                result = self.app.chat({"message": text, "conversation_id": cid}, self.resident)
                cid = result["conversation_id"]
            self.app.chat({"message":"确认派单", "conversation_id":cid, "device_id":"EQ-001"}, self.resident)
        ticket, = self.app.snapshot(self.admin)["tickets"]
        self.assertEqual(ticket["original_text"], "\n".join(utterances))
        self.assertEqual(ticket["detail"], "提取摘要")
        note = "现场确认是水龙头漏水，空调正常。"
        with patch.object(self.app.agent, "extract", return_value=Report(device="plumbing", symptom="leak")) as model:
            updated = self.act(ticket, "return", return_reason="misclassified", note=note)
        context = "\n".join(m["content"] for m in model.call_args.args[0])
        for value in [*utterances, note, "故障识别错误"]:
            self.assertIn(value, context)
        self.assertEqual((updated["id"], updated["device"], updated["assignee"], updated["device_id"]),
                         (ticket["id"], "plumbing", None, "EQ-004"))
        revised = self.db.get_estimate(updated["id"])
        confirmed = self.app.action({"ticket_id": updated["id"], "action": "quote_confirm",
            **{k: revised[k] for k in ("quote_id", "version", "resident_payable_cents")}}, self.resident)
        self.assertEqual(confirmed["assignee"], "C")
        self.assertEqual(updated["original_text"], ticket["original_text"])
        self.assertEqual(self.db.snapshot()["reviews"], [])

    def test_legacy_escalations_become_reviewable_once(self):
        with self.db.connection(write=True) as conn:
            self.db.record_event(conn, "older", "ESCALATED", {"rule":"S01", "unit_id":"302"}, event_id="E-older")
        for _ in range(2):
            reviews = Database(self.path).snapshot(unit_id="302")["reviews"]
            self.assertEqual([(r["id"], r["status"], r["urgent"]) for r in reviews], [("E-older", "PENDING", 1)])

    def test_simultaneous_returns_commit_one_decision(self):
        start = Barrier(2)
        ticket = self.create_ticket()
        def submit(_):
            start.wait(timeout=5)
            return self.act(ticket, "return", return_reason="outside_skill", note="现场设备超出维修能力",
                            queue_item_id=ticket["queue"]["queue_item_id"])["return_count"]

        with patch.object(self.app.agent, "extract", return_value=Report(device="air_conditioner", symptom="not_cooling")) as model:
            with ThreadPoolExecutor(2) as pool:
                self.assertCountEqual(pool.map(submit, range(2)), [1, 1])
            model.assert_called_once()
        self.assertEqual(self.db.get_ticket(ticket["id"])["assignee"], "B")
        self.assertEqual(self.db.snapshot()["reviews"], [])

    def test_room_fault_catalog_is_scoped_and_preserves_runtime_state_on_restart(self):
        faults = self.app.snapshot(self.other)["faults_by_device_type"]
        self.assertEqual(set(faults), {"air_conditioner","water_heater","electrical","plumbing","lock"})
        self.assertIn({"id": "air_conditioner_not_cooling", "symptom": "not_cooling", "name": "不制冷"},
                      faults["air_conditioner"])
        self.assertNotIn("blocked", [item["symptom"] for item in faults["air_conditioner"]])
        with self.db.connection(write=True) as conn:
            conn.execute("UPDATE unit_devices SET removed_on='2026-01-01' WHERE device_id='EQ-005'")
        self.assertEqual(len(Database(self.path).room_devices("401")),4)
        self.assertNotIn("EQ-005",[d["device_id"] for d in Database(self.path).room_devices("401")])

    def test_existing_database_migration_keeps_tickets(self):
        old_path = Path(self.temp.name) / "old.sqlite3"
        with sqlite3.connect(old_path) as conn:
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO units VALUES ('302', 'A区')")
            conn.execute("""INSERT INTO tickets
                (id, request_id, unit_id, device, symptom, status, reason)
                VALUES ('T-old', 'old-request', '302', 'air_conditioner', 'not_cooling', 'UNASSIGNED', '等待匹配')""")
            conn.execute("CREATE TABLE web_conversations(id TEXT PRIMARY KEY, unit_id TEXT, payload TEXT)")
            payload = {"session":{"request_id":"old-request", "messages":[
                {"role":"user","content":"当前房号为 302房。"}, {"role":"user","content":"我家的空调吹出来是热风。"}]}}
            conn.execute("INSERT INTO web_conversations VALUES ('conv','302',?)", (json.dumps(payload),))
        old_db = Database(old_path)
        migrated = MaintenanceService(old_db, SQLiteConversations(old_db), DemoAgent()).snapshot(self.admin)
        self.assertEqual(len(migrated["tickets"]), 1)
        self.assertEqual(migrated["tickets"][0]["id"], "T-old")
        self.assertIsNone(migrated["tickets"][0]["completed_at"])
        self.assertIsNone(migrated["tickets"][0]["device_id"])
        self.assertEqual(migrated["tickets"][0]["original_text"], "我家的空调吹出来是热风。")


if __name__ == "__main__":
    unittest.main()
