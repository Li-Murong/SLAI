"""Repeatable V2 demo benchmark with independent simulated fixtures."""

import json
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from maintenance.config import ROOT
from maintenance.domain.identity import Principal
from maintenance.domain.errors import AccessDenied
from maintenance.services.maintenance import MaintenanceService
from maintenance_agent.providers.demo import DemoAgent
from storage.sqlite.conversations import SQLiteConversations
from storage.sqlite.database import Database


def resident(unit):
    return Principal("eval-" + unit, unit, unit, "resident", unit_id=unit)


ADMIN = Principal("eval-admin", "eval", "评测", "admin")


def environment(path):
    db = Database(path)
    return MaintenanceService(db, SQLiteConversations(db), DemoAgent())


def chat(app, unit, texts, conversation=None):
    for text in texts:
        conversation = app.chat(
            {"message": text, "conversation_id": conversation and conversation["conversation_id"]},
            resident(unit),
        )
    return app.db.get_ticket(conversation["session"]["ticket_id"]), conversation


def evaluate(cases, folder):
    metrics = defaultdict(list)
    for number, case in enumerate(cases):
        app = environment(folder / f"case-{number}.sqlite3")
        ticket, session = chat(app, case["unit"], case["texts"])
        rounds = session["session"]["inquiry_count"]
        checks = [rounds == case["inquiries"], ticket["status"] == case["status"]]
        metrics["平均主动问询轮数"].append(rounds)
        if "recovers" in case:
            metrics["信息补全成功率"].append(
                session["state"] != "ESCALATED" and not session["session"]["missing_information"]
            )
        if "fault" in case:
            match = f"{ticket['device']}_{ticket['symptom']}" == case["fault"]
            metrics["故障识别准确率"].append(match)
            checks.append(match)
        if "payer" in case:
            match = ticket["responsibility"] == case["payer"]
            metrics["费用责任判断准确率"].append(match)
            checks.append(match)
        if "payable" in case:
            estimate = app.db.audit(ticket["id"], ADMIN)["quotes"][0]
            match = estimate["resident_payable_cents"] == case["payable"]
            metrics["报价计算正确率"].append(match)
            checks.append(match)
        if "worker" in case:
            match = (
                ticket["assignee"] == case["worker"]
                and ticket["device"] in app.db.get_technician(ticket["assignee"])["skills"]
            )
            metrics["派单技能及预期分配满足率"].append(match)
            checks.append(match)
            metrics["本批样本初次派单平均等待分钟"].append(
                app.db.get_technician(ticket["assignee"])["queue"][0]["wait_minutes"]
            )
        audit = app.db.audit(ticket["id"], ADMIN)
        files = app.db.audit_root / ticket["id"]
        complete = (
            not audit["archive_pending"]
            and len(audit["conversation"]) == 2 * len(case["texts"])
            and all(
                (files / f"{name}.json").is_file()
                for name in ("conversation", "assessments", "quotes", "events")
            )
        )
        metrics["样本工单证据链完整率"].append(complete)
        checks.append(complete)
        passed = all(checks)
        metrics["端到端任务成功率"].append(passed)
        print(f"{'通过' if passed else '失败'} | {case['name']} | {ticket['status']} | 问询 {rounds}")

    app = environment(folder / "events.sqlite3")
    for unit in ("301", "302"):
        chat(app, unit, ["整屋停电"])
    chat(app, "304", ["插座无电"])
    metrics["群体事件检测正确率"].append(not app.snapshot(ADMIN)["incidents"])
    chat(app, "303", ["整屋停电"])
    metrics["群体事件检测正确率"].append(len(app.snapshot(ADMIN)["incidents"]) == 1)

    ticket, session = chat(app, "104", ["空调不制冷", "确认派单"])
    changed, _ = chat(app, "104", ["我撞坏了空调外壳"], session)
    metrics["责任反转正确率"].append(
        ticket["responsibility"] == "WARRANTY"
        and changed["responsibility"] == "RESIDENT"
        and changed["human_control"] == 1
    )
    blocked = False
    try:
        app.action({"action": "start", "ticket_id": changed["id"]}, resident("104"))
    except AccessDenied:
        blocked = True
    metrics["未授权维修拦截率"].append(blocked)
    return metrics


def main():
    cases = json.loads((ROOT / "tests" / "test_cases.json").read_text(encoding="utf-8"))
    with TemporaryDirectory() as directory:
        metrics = evaluate(cases, Path(directory))
    print("\n离线模拟指标（小样本）")
    for key, values in metrics.items():
        if isinstance(values[0], bool):
            print(f"{key} {sum(values)}/{len(values)}")
        else:
            print(f"{key} {sum(values)/len(values):.2f}（n={len(values)}）")
    expected_partial = {"信息补全成功率"}
    return int(
        any(
            not all(values)
            for key, values in metrics.items()
            if isinstance(values[0], bool) and key not in expected_partial
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
