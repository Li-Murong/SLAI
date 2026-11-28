import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from maintenance_agent.providers.model import Agent, ModelError
from maintenance_agent.providers.vision import Vision
from maintenance.services.evidence import decode_image
from maintenance.config import DEFAULT_DB
from maintenance_agent.config import DEFAULT_TEXT_PROVIDER, PROVIDERS, load_provider
from storage.sqlite.database import TRANSITIONS, Database
from maintenance.domain.models import Session
from maintenance_agent.workflow import Workflow
from maintenance_agent.returns import return_ticket
from maintenance.domain.constants import RETURN_REASONS
from maintenance.domain.errors import StorageError

CHECK_TEXT = "演示数据：302房的空调从昨晚开始不制冷，没有异响和焦味。"


def make_agent(name: str) -> Agent:
    return Agent(load_provider(name))


def check_apis(names: list[str]) -> int:
    failed = False
    for name in names:
        try:
            agent = make_agent(name)
            report = agent.extract([{"role": "user", "content": CHECK_TEXT}])
            if (report.unit_id, report.device, report.symptom, report.hazard_signals) != (
                "302", "air_conditioner", "not_cooling", (),
            ):
                raise ModelError("工具调用已返回，提取结果与预期不符")
            print(f"{name} ({agent.provider.model})：通过，房号、设备、故障及危险信号提取均符合预期。")
        except (ValueError, ModelError) as exc:
            print(f"{name}：{exc}", file=sys.stderr)
            failed = True
    return int(failed)


def chat(workflow: Workflow, trace: bool):
    print("长租公寓报修演示。输入 /provider 切换模型，/new 新会话，/exit 退出。")
    print(f"当前模型：{workflow.agent.provider.name} / {workflow.agent.provider.model}")
    while True:
        try:
            message = input("租户 > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if message == "/exit":
            break
        if message == "/new":
            workflow.session = Session()
            print("已开始新会话。")
            continue
        command, _, name = message.partition(" ")
        if command == "/provider":
            name = name.strip().lower()
            if name in PROVIDERS:
                try:
                    workflow.agent = make_agent(name)
                except ValueError as exc:
                    print(exc)
                    continue
                print(f"当前模型：{name} / {workflow.agent.provider.model}")
            else:
                print("用法：/provider openai 或 /provider deepseek")
            continue
        try:
            print(workflow.handle(message))
        except StorageError as exc:
            print(f"暂时无法保存，请重试。{exc}")
        if trace and workflow.tools.trace:
            print(json.dumps(workflow.tools.trace, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="长租公寓智能报修与派单原型")
    parser.add_argument("--provider", choices=PROVIDERS, default=os.getenv("SLAI_PROVIDER", DEFAULT_TEXT_PROVIDER).lower())
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite 数据库文件")
    parser.add_argument("--trace", action="store_true", help="显示本轮工具及结果")
    parser.add_argument("--check-api", choices=[*PROVIDERS, "all"], help="检查模型的结构化工具调用，不写入数据库")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--ticket", metavar="ID", help="查询工单")
    for action in TRANSITIONS:
        actions.add_argument(f"--{action}", metavar="ID", help=f"模拟维修员操作 {action}")
    actions.add_argument("--diagnose", metavar="ID", help="按 JSON 诊断表提交实际报价")
    actions.add_argument("--check-vision", type=Path, metavar="IMAGE", help="向已配置的视觉接口发送指定的测试图片")
    parser.add_argument("--diagnosis-json", type=Path, help="诊断表 JSON 文件")
    parser.add_argument("--note", default="", help="完工备注")
    parser.add_argument("--return-reason", choices=RETURN_REASONS, help="退单原因代码")
    parser.add_argument("--return-note", default="", help="维修工现场补充")
    args = parser.parse_args()
    if args.reject and (not args.return_reason or not args.return_note.strip()):
        parser.error("--reject 必须提供 --return-reason 及 --return-note")

    if args.check_vision:
        import base64

        try:
            vision = Vision.configured()
            if not vision:
                raise ValueError("请设置 SLAI_VISION_API_KEY 或 OPENAI_API_KEY，或检查 APIs/OPENAI API key.txt")
            with args.check_vision.open("rb") as stream:
                image,mime = decode_image(base64.b64encode(stream.read(3*1024*1024+1)).decode())
            observation = vision.analyze(image,mime)
            print(f"视觉模型 {vision.model}：{observation['status']}，观察数 {len(observation['observations'])}")
            print(f"图片描述：{observation['description']}")
            return 0
        except (ModelError,ValueError,OSError) as exc:
            parser.exit(1,f"视觉接口检查失败：{exc}\n")
    if args.diagnose and not args.diagnosis_json:
        parser.error("--diagnose 需要 --diagnosis-json")
    if args.resolve and not args.note.strip():
        parser.error("--resolve 需要 --note")
    if args.check_api:
        return check_apis(list(PROVIDERS) if args.check_api == "all" else [args.check_api])
    try:
        db = Database(args.db)
        if args.ticket:
            ticket = db.get_ticket(args.ticket)
            if ticket is None:
                raise ValueError("工单不存在")
            print(json.dumps(ticket, ensure_ascii=False, indent=2))
            return 0
        if args.diagnose:
            data = json.loads(args.diagnosis_json.read_text(encoding="utf-8"))
            if not isinstance(data,dict):
                raise ValueError("诊断表须为 JSON 对象")
            print(json.dumps(db.update_ticket(args.diagnose,"diagnose",actor_id="cli",note=data.get("note",""),
                                              minutes=data.get("minutes"),options=data),ensure_ascii=False,indent=2))
            return 0
        for action in TRANSITIONS:
            ticket_id = getattr(args, action)
            if ticket_id:
                if action == "reject":
                    ticket = db.get_ticket(ticket_id)
                    if ticket is None:
                        raise ValueError("工单不存在")
                    result = return_ticket(db, make_agent(args.provider), ticket, ticket["assignee"],
                                           "cli", args.return_reason, args.return_note)
                else:
                    result = db.update_ticket(ticket_id, action, note=args.note, actor_id="cli")
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
        if args.provider not in PROVIDERS:
            raise ValueError("SLAI_PROVIDER 应为 openai 或 deepseek")
        chat(Workflow(make_agent(args.provider), db), args.trace)
        return 0
    except (ValueError, OSError, sqlite3.Error, StorageError) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
