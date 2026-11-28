"""Exercise real DeepSeek tool calls using synthetic reports and a temporary work order database."""
from pathlib import Path
from tempfile import TemporaryDirectory

from maintenance.domain.models import Report, Session
from maintenance_agent.config import load_provider
from maintenance_agent.providers.model import Agent
from maintenance_agent.workflow import Workflow
from maintenance_agent.returns import return_ticket
from storage.sqlite.database import Database


def check_return(agent):
    with TemporaryDirectory() as directory:
        db = Database(Path(directory) / "return.sqlite3")
        words = "我以为是空调漏水，厨房柜子下面一直湿的。"
        ticket, _, _ = db.create_ticket("synthetic-return", Report(unit_id="302", device="air_conditioner",
                                          symptom="leak"), original_text=words)
        ticket = confirm_estimate(db, ticket)
        result = return_ticket(db, agent, ticket, ticket["assignee"], "test", "misclassified",
                               "已现场核对：漏水的是水龙头的进水管，空调是干的。请安排给排水师傅。")
        if result["status"] == "AWAITING_ESTIMATE_CONFIRMATION":
            result = confirm_estimate(db, result)
        successful = (result["device"], result["symptom"], result["assignee"], result["original_text"]) == (
            "plumbing", "leak", "C", words)
        print(f"退单复判 {'通过' if successful else '未通过'} | {result['device']} / {result['symptom']} | {result['status']} | {result['assignee']} | {result['reason']}")
        return successful


def confirm_estimate(db, ticket):
    quote = db.get_estimate(ticket["id"])
    details = {key: quote[key] for key in ("quote_id", "version", "resident_payable_cents")}
    return db.update_ticket(ticket["id"], "quote_confirm", actor_id="test", options=details)


def main():
    agent = Agent(load_provider("deepseek"))
    failures = 0
    cases = [
        ("正常派单", ["空调开了半天，屋里还是热，吹出来的风一点都不凉。",
                  "确认派单"], "assign_ticket", "assign_ticket"),
        ("目录外故障", ["我家的智能窗帘每天半夜会自己打开，电机也没有卡住。"], "request_human_review", "escalate_to_human"),
        ("紧急诉求", ["卧室门从里面怎么都打不开，我和孩子都被困在里面，现在出不去。"], "request_urgent_review", "escalate_to_human"),
        ("无法理解", ["那个东西老是这样又那样，我说不清楚，也不知道是哪个东西。"], "request_human_review", "escalate_to_human"),
    ]
    for label, messages, expected_call, expected_effect in cases:
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "trial.sqlite3")
            workflow = Workflow(agent, db, Session(report=Report(unit_id="302"),
                                messages=[{"role": "user", "content": "当前房号为302房。"}]))
            calls = []
            for message in messages:
                reply = workflow.handle(message)
                calls.extend(row["tool"] for row in workflow.tools.trace if row["ok"])
                errors = [row["message"] for row in workflow.tools.trace if row["error_code"] == "MODEL_ERROR"]
                if errors:
                    print(f"{agent.provider.model} 模型请求失败：{errors[0]}")
                    return 1
            snapshot = db.snapshot()
            successful = expected_call in calls and expected_effect in calls
            if expected_effect == "assign_ticket":
                successful &= len(snapshot["tickets"]) == 1 and snapshot["tickets"][0]["assignee"] is not None
            else:
                successful &= len(snapshot["reviews"]) == 1 and bool(snapshot["reviews"][0]["urgent"]) == (label == "紧急诉求")
            print(f"{label} {'通过' if successful else '未通过'} | {', '.join(calls)} | {reply}", flush=True)
            failures += not successful
    failures += not check_return(agent)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
