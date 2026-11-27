import re
import threading
from dataclasses import asdict, replace
from uuid import uuid4

from maintenance.domain.constants import RETURN_REASONS, STATUSES
from maintenance.domain.models import DEVICES, FAULT_TYPES, SYMPTOMS, Report, Session
from maintenance.domain.identity import Principal
from maintenance.domain.errors import AccessDenied
from maintenance.ports import ConversationRepository, MaintenanceRepository, ReportExtractor
from maintenance_agent.workflow import Workflow
from maintenance_agent.returns import return_ticket


class UnitAgent:
    def __init__(self, agent: ReportExtractor, unit_id: str):
        self.agent, self.unit_id = agent, unit_id

    def extract(self, messages):
        return replace(self.agent.extract(messages), unit_id=self.unit_id)


class MaintenanceService:
    def __init__(self, db: MaintenanceRepository, conversations: ConversationRepository,
                 agent: ReportExtractor, provider: str = "demo"):
        self.db, self.conversations, self.agent = db, conversations, agent
        self.provider = provider
        self.lock = threading.Lock()

    @staticmethod
    def require(user: Principal, *roles):
        if user.role not in roles:
            raise AccessDenied("当前账号没有此操作权限")

    def snapshot(self, user: Principal):
        self.require(user, "resident", "technician", "admin")
        scope = {}
        if user.role == "resident":
            if not user.unit_id:
                raise AccessDenied("账号未绑定房号")
            scope["unit_id"] = user.unit_id
        elif user.role == "technician":
            if not user.technician_id:
                raise AccessDenied("账号未绑定维修人员")
            scope["technician_id"] = user.technician_id
        room_devices = self.db.room_devices(user.unit_id) if user.role == "resident" else []
        room_types = {asset["device_type_id"] for asset in room_devices}
        faults = {kind: [{"id": key, "symptom": symptom, "name": SYMPTOMS[symptom]}
                         for key, (device, symptom) in FAULT_TYPES.items() if device == kind]
                  for kind in sorted(room_types)}
        return {**self.db.snapshot(**scope), "faults_by_device_type": faults, "room_devices": room_devices, "user": user.public(), "provider": self.provider,
                "return_reasons": RETURN_REASONS, "statuses": STATUSES, "devices": DEVICES, "symptoms": SYMPTOMS}

    def conversation(self, conversation_id: str, user: Principal):
        self.require(user, "resident")
        saved = self.conversations.get(conversation_id, user.id)
        if not saved:
            raise AccessDenied("会话不存在或无权访问，请新建报修")
        return saved

    def chat(self, data, user: Principal):
        self.require(user, "resident")
        text = data.get("message", "")
        unit = user.unit_id
        if "unit_id" in data and data["unit_id"] != unit:
            raise AccessDenied("不能为其他房号报修")
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ValueError("请输入 1–2000 字的报修描述")
        if not isinstance(unit, str) or not self.db.get_unit(unit):
            raise ValueError("请选择有效房号")
        mentioned = re.findall(r"([A-Za-z0-9-]+)\s*房", text)
        if any(value != unit for value in mentioned):
            raise ValueError("描述中的房号与账号绑定房号不同，请核对报修信息")
        conversation_id = data.get("conversation_id")
        if conversation_id is not None and (not isinstance(conversation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", conversation_id)):
            raise ValueError("会话编号无效，请新建报修")
        with self.lock:
            conversation_id = conversation_id or uuid4().hex
            if data.get("conversation_id"):
                saved = self.conversation(conversation_id, user)
                state = saved["session"]
                state["report"] = Report.parse({**state["report"], "hazard_signals": list(state["report"]["hazard_signals"])})
                session = Session(**state)
                messages = saved["messages"]
            else:
                session = Session(report=Report(unit_id=unit),
                                  messages=[{"role": "user", "content": f"当前房号为 {unit}房。"}])
                messages = []
            workflow = Workflow(UnitAgent(self.agent, unit), self.db, session)
            reply = workflow.handle(text, device_id=data.get("device_id"))
            for entry in workflow.tools.trace:
                if entry["tool"] == "get_ticket" and entry["data"]:
                    ticket = entry["data"]
                    existing = any(e["tool"] == "find_open_tickets" for e in workflow.tools.trace)
                    prefix = "已找到同一故障的已有工单" if existing else "已为你登记工单"
                    reply = f"{prefix} {ticket['id']}。\n当前状态：{STATUSES[ticket['status']]}。"
                    if ticket["assignee"]:
                        person = self.db.get_technician(ticket["assignee"])
                        reply += f"\n维修人员：{person['name']}，派单时预计 {person['eta']} 分钟到场，实际时间以维修人员确认为准。"
                    elif ticket["status"] == "UNASSIGNED":
                        reply += "暂时没有匹配的可用维修人员，等待人工协调。"
            reply = reply.replace("输入 /new 开始下一次报修", "点击「新建报修」开始下一次报修")
            messages.extend([{"role": "user", "content": text}, {"role": "assistant", "content": reply}])
            saved = {"conversation_id": conversation_id, "session": asdict(workflow.session),
                     "messages": messages, "state": workflow.session.state}
            saved["session"]["report"]["hazard_signals"] = list(workflow.session.report.hazard_signals)
            self.conversations.save(conversation_id, unit, user.id, saved)
            return saved

    def action(self, data, user: Principal):
        self.require(user, "resident", "technician", "admin")
        ticket_id, action = data.get("ticket_id"), data.get("action")
        note = data.get("note", "")
        if action in ("review_dispatch", "review_close"):
            self.require(user, "admin")
            review_id = data.get("review_id")
            if not isinstance(review_id, str) or not isinstance(note, str) or not 1 <= len(note.strip()) <= 2000:
                raise ValueError("请选择复核事项并填写处理说明")
            device, unit = data.get("device"), data.get("unit_id")
            assignee = data.get("assignee")
            urgent = data.get("urgent", False)
            if not isinstance(urgent, bool) or any(v is not None and not isinstance(v, str) for v in (device, unit, assignee)):
                raise ValueError("复核参数无效")
            return self.db.decide_review(review_id, action, user.id, note.strip(), device=device, unit_id=unit, urgent=urgent, assignee=assignee)
        self.require(user, "resident", "technician")
        if not isinstance(ticket_id, str) or not isinstance(action, str) or not isinstance(note, str) or len(note) > 2000:
            raise ValueError("工单参数无效，记录不得超过 2000 字")
        note = note.strip()
        if action in {"resolve", "note", "hold"} and not note:
            raise ValueError("请填写维修内容或操作原因")
        ticket = self.db.get_ticket(ticket_id)
        if not ticket:
            raise ValueError("工单不存在")
        if user.role == "resident":
            if action != "cancel" or ticket["unit_id"] != user.unit_id:
                raise AccessDenied("仅可结束本人房号的报修")
            if "unit_id" in data and data["unit_id"] != user.unit_id:
                raise AccessDenied("无法操作其他房号的工单")
            return self.db.update_ticket(ticket_id, action, unit_id=user.unit_id, note=note, actor_id=user.id)
        if action not in {"accept", "start", "resolve", "return", "note", "hold", "resume"}:
            raise AccessDenied("维修工不能执行此操作")
        if ticket["assignee"] != user.technician_id or ("technician_id" in data and data["technician_id"] != user.technician_id):
            raise AccessDenied("仅可操作分配给本人的工单，工单可能已改派")
        if action == "return":
            return return_ticket(self.db, self.agent, ticket, user.technician_id, user.id, data.get("return_reason"), note)
        completed_at = data.get("completed_at")
        if completed_at is not None and (not isinstance(completed_at, str) or len(completed_at) > 40):
            raise ValueError("完成时间格式无效")
        try:
            return self.db.update_ticket(ticket_id, action, note=note, technician_id=user.technician_id,
                                         completed_at=completed_at, actor_id=user.id)
        except (TypeError, OverflowError):
            raise ValueError("完成时间格式无效") from None
