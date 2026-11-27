"""用模拟提取器验证工作流，真实工具调用另见 app --check-api。"""
import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from maintenance.config import ROOT
from storage.sqlite.database import Database
from maintenance.domain.models import Report
from maintenance_agent.workflow import Workflow
from maintenance_agent.returns import return_ticket


class SimulatedAgent:
    def __init__(self):
        self.calls = 0

    def extract(self, messages):
        self.calls += 1
        text = " ".join(message["content"] for message in messages)
        unit = re.search(r"(\d+)房", text)
        return Report(
            unit_id=unit[1] if unit else None,
            device="air_conditioner" if "空调" in text else None,
            symptom="not_cooling" if "不制冷" in text else None,
        )


def evaluate(case, db):
    workflow = Workflow(SimulatedAgent(), db)
    if case.get("concurrent"):
        return check_capacity(db)
    for index, message in enumerate(case["texts"]):
        if index == 1 and case.get("unavailable"):
            with db.connection(write=True) as conn:
                conn.execute("UPDATE technicians SET available = 0 WHERE id = ?", (case["unavailable"],))
        if index == 1 and case.get("write_failure"):
            with patch.object(db, "assign_ticket", side_effect=sqlite3.OperationalError("simulated")):
                assert "重试" in workflow.handle(message)
            with db.connection() as conn:
                assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0
        reply = workflow.handle(message)
        if index == 0 and case.get("first_reply"):
            assert case["first_reply"] in reply, reply
    with db.connection() as conn:
        tickets = conn.execute("SELECT * FROM tickets").fetchall()
        event = conn.execute("SELECT kind FROM events WHERE kind = 'ESCALATED'").fetchone()
    if case.get("event"):
        assert event and event["kind"] == case["event"]
        assert workflow.agent.calls == case["model_calls"]
    if case.get("status") is None:
        assert not tickets, "不应创建工单"
        return
    assert len(tickets) == 1, f"工单数量 {len(tickets)}"
    ticket = tickets[0]
    assert ticket["status"] == case["status"], dict(ticket)
    assert ticket["unit_id"] == case["unit"]
    assert ticket["assignee"] == case.get("assignee")
    if case.get("excluded"):
        ranked = next(entry["data"] for entry in workflow.tools.trace if entry["tool"] == "rank_candidates")
        assert all(person["id"] != case["excluded"] for person in ranked)
    if case.get("repeat"):
        duplicate = Workflow(SimulatedAgent(), db)
        for message in case["texts"]:
            reply = duplicate.handle(message)
        assert ticket["id"] in reply and "重复" in reply, reply
        with db.connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0] == 1
    if case.get("reject_to"):
        updated = return_ticket(db, workflow.agent, ticket, ticket["assignee"], "test", "outside_skill", "需要其他维修人员")
        assert updated["assignee"] == case["reject_to"], updated
        for action, state in [("accept", "ACCEPTED"), ("start", "IN_PROGRESS"), ("resolve", "RESOLVED")]:
            assert db.update_ticket(ticket["id"], action)["status"] == state


def check_capacity(db):
    with db.connection(write=True) as conn:
        conn.execute("UPDATE technicians SET capacity = 3 WHERE id = 'A'")
        conn.execute("INSERT INTO units VALUES ('303', 'A区')")
    reports = [Report(unit_id=unit, device="air_conditioner", symptom="not_cooling") for unit in ("302", "303")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        tickets = list(pool.map(lambda report: db.create_ticket(report.unit_id, report)[0], reports))
    assert {ticket["assignee"] for ticket in tickets} == {"A", "B"}, tickets


def main():
    cases = json.loads((ROOT / "tests" / "test_cases.json").read_text(encoding="utf-8"))
    passed = 0
    for case in cases:
        started = time.monotonic()
        with TemporaryDirectory() as tmp:
            try:
                evaluate(case, Database(Path(tmp) / "test.sqlite3"))
                passed += 1
                print(f"通过 | {case['name']} | {time.monotonic() - started:.3f}s")
            except AssertionError as exc:
                print(f"失败 | {case['name']} | {exc}")
    print(f"离线流程验证：{passed}/{len(cases)} 通过")
    return int(passed != len(cases))


if __name__ == "__main__":
    raise SystemExit(main())
