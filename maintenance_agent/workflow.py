import json
import re
from dataclasses import asdict, replace
from uuid import uuid4

from maintenance.domain.errors import AssetSelectionRequired, ModelError, StorageError
from maintenance.domain.rules import DEFAULT_CHECK, detect_hazard, troubleshooting
from maintenance.domain.models import DEVICES, FAULT_TYPES, SYMPTOMS, Report, Session
from maintenance.domain.constants import STATUSES
from maintenance_agent.tools import Tools

DISPATCH = {"/dispatch", "确认派单", "帮我安排维修", "帮我派单", "自处理失败", "排查后仍未恢复"}
RESOLVE = {"/resolved", "已恢复", "确认已恢复"}
PROGRESS = re.compile(
    r"^(?:/status|查进度|工单进度|维修进度|现在进度如何|[什啥]么时候(?:上门|来维修))[？?。]?$"
)
REQUEST_HUMAN = re.compile(r"转人工|人工客服|要求人工|请管理员")
REPORT_SIGNAL = re.compile(
    r"维修|报修|坏|故障|漏|堵|不亮|打不开|停[水电]|没[水电]|不制冷|空调|热水器|插座|门锁|水龙头"
)
RESULT_STATES = {
    "CANCELLED",
    "RESOLVED",
    "PENDING_ACCEPTANCE",
    "ACCEPTED",
    "DIAGNOSING",
    "IN_PROGRESS",
    "ON_HOLD",
    "AWAITING_ACTUAL_CONFIRMATION",
}
QUESTIONS = {
    "unit_id": ("请补充房号。", "请告诉我报修发生在哪一户。"),
    "device": ("故障发生在空调、热水器、给排水、电气还是门锁？", "请描述故障最先出现的位置或设备名称。"),
    "symptom": (
        "这个设备具体有什么异常？",
        "异常是一直存在，还是只在某个操作后出现？",
        "能补充故障开始时的一个可观察现象吗？",
        "设备当前还能正常启动或提供服务吗？",
        "请描述最近一次异常前后设备发生了什么变化。",
    ),
    "device_id": ("请从本户设备中选择具体的报修资产。", "请告诉我设备所在房间，或选择对应资产编号。"),
}


class Workflow:
    def __init__(self, agent, db, session=None, *, actor=None, conversation_id=None, evidence=()):
        self.agent = agent
        self.session = session or Session()
        self.tools = Tools(db)
        self.db = db
        self.actor = actor
        self.conversation_id = conversation_id
        self.evidence = evidence

    def handle(self, text, *, device_id=None, attachment_only=False, message_id=None, auditable=True):
        self.tools.trace.clear()
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            return "请输入 1–2000 字的报修描述。"
        try:
            with self.db.atomic():
                return self._handle(text, device_id, attachment_only, message_id, auditable)
        except AssetSelectionRequired as exc:
            return str(exc)
        except (StorageError, ValueError):
            self.tools.record("database", error_code="DATABASE_ERROR")
            raise

    def _handle(self, original, device_id, attachment_only, message_id, auditable):
        text = original.strip()
        session = self.session
        ticket = self.db.get_ticket(session.ticket_id) if session.ticket_id else None
        rule = detect_hazard(text)
        if (
            ticket
            and auditable
            and not attachment_only
            and ticket["closure_code"] == "SELF_SERVICE_TIMEOUT"
            and (text in DISPATCH or REPORT_SIGNAL.search(text))
            and not PROGRESS.fullmatch(text)
        ):
            previous = session.report
            session = Session(
                request_id=uuid4().hex,
                report=previous,
                device_id=ticket["device_id"],
                messages=[{"role": "user", "content": f"当前房号为 {previous.unit_id}房。"}],
            )
            if text in DISPATCH and previous.detail:
                session.messages.append({"role": "user", "content": previous.detail})
            self.session = session
            ticket = self._receive()
        if PROGRESS.fullmatch(text) and not rule:
            if ticket and auditable:
                self._message(ticket, original, message_id)
            return f"工单 {ticket['id']} · {STATUSES[ticket['status']]}。" if ticket else "当前会话尚无工单。"
        command, _, asset = text.partition(" ")
        if asset and command in DISPATCH | RESOLVE:
            text, device_id = command, ("" if asset.strip() == "未登记" else asset.strip())
        respond_to_question = bool(
            session.last_question and not attachment_only and text not in DISPATCH | RESOLVE
        )
        if (
            not attachment_only
            and not ticket
            and (rule or REPORT_SIGNAL.search(text) or REQUEST_HUMAN.search(text))
        ):
            ticket = self._receive()
        if ticket and auditable and not attachment_only:
            self._message(ticket, original, message_id)
        if not attachment_only and text not in DISPATCH | RESOLVE:
            session.messages.append({"role": "user", "content": original})
        if rule:
            return self._escalate(rule, "SAFETY", urgent=True)
        if ticket and ticket["status"] == "RETURN_REVIEWING":
            return "维修工已退回，正在重新评估。你可以在此补充现场信息。"
        if ticket and ticket["human_control"]:
            session.state = "ESCALATED"
            return "信息已交给管理员。你可以在此继续补充，管理员将在同一工单回复。"
        if REQUEST_HUMAN.search(text):
            return self._escalate("住户要求人工介入", "REQUESTED")
        if ticket and ticket["return_count"] and ticket["status"] in {
            "AWAITING_ESTIMATE_CONFIRMATION", "AWAITING_ACTUAL_CONFIRMATION"
        }:
            return "请在「我的报修」核对并确认当前报价，或提出异议。"
        if device_id == "":
            return self._escalate("设备未登记", "UNKNOWN")
        if device_id:
            session.device_id = device_id
        if attachment_only and not session.messages:
            session.messages.append({"role": "user", "content": "请分析已上传的故障图片及其结构化观察。"})
        if text not in DISPATCH | RESOLVE:
            try:
                report = self.agent.extract(self._context())
            except ModelError as exc:
                self.tools.record("record_report", error_code="MODEL_ERROR", message=str(exc))
                if ticket or REPORT_SIGNAL.search(text):
                    return self._escalate("助手无法解析故障描述", "MODEL")
                return "请描述需要报修的设备或设施。"
            if not report.device and attachment_only:
                observed = {item["analysis"].get("device_type") for item in self.evidence} - {None}
                if len(observed) == 1:
                    report = replace(report, device=next(iter(observed)))
            session.report = report
        report = session.report
        if not session.ticket_id and (
            report.device or report.symptom or report.requested_tool != "record_report"
        ):
            ticket = self._receive()
            if ticket and auditable and not attachment_only:
                self._message(ticket, original, message_id)
        if detect_hazard(text, report) or report.requested_tool == "request_urgent_review":
            return self._escalate(detect_hazard(text, report) or "紧急诉求", "SAFETY", urgent=True)
        if report.requested_tool == "request_human_review":
            return self._escalate("报告超出自动处理范围", "UNKNOWN")
        if report.analysis.get("conflicting_evidence"):
            if ticket and ticket["status"] not in {"RESOLVED", "CANCELLED"}:
                self.db.record_responsibility_conflict(ticket["id"], self.resident_words(), self.evidence)
            return self._escalate("现有证据存在冲突", "RESPONSIBILITY")
        if ticket and ticket["status"] in RESULT_STATES:
            session.state = "FINISHED"
            if ticket["status"] not in {"RESOLVED", "CANCELLED"} and text not in DISPATCH | RESOLVE:
                result = self.db.reassess_open_ticket(
                    ticket["id"], self.resident_words(), self.evidence, report
                )
                if result["human_control"]:
                    session.state = "ESCALATED"
                    return "收到新增证据，已转交管理员核实责任及维修安排。"
            return f"工单 {ticket['id']} 已登记，可在「我的报修」查看进度。"
        if not report.device and not report.symptom and not ticket and not report.unit_id:
            return "请描述需要报修的设备或设施。"
        if not report.device and not report.symptom and not REPORT_SIGNAL.search(text) and not ticket:
            return "请描述需要报修的设备或设施。"
        if (
            report.device == "other"
            or report.symptom == "other"
            or (
                report.device
                and report.symptom
                and (report.device, report.symptom) not in FAULT_TYPES.values()
            )
        ):
            return self._escalate("未登记的设备或故障类型", "UNKNOWN")
        if report.unit_id and not self.tools.get_unit(report.unit_id):
            return self._ask(["unit_id"], report, respond_to_question)
        candidates = (
            [
                asset
                for asset in self.tools.room_devices(report.unit_id)
                if asset["device_type_id"] == report.device
            ]
            if report.unit_id and report.device
            else []
        )
        scope = self._scope(report)
        if report.unit_id and report.device and not candidates and scope == "DEVICE":
            return self._escalate("未登记的设备", "UNKNOWN")
        if not session.device_id and len(candidates) > 1 and scope == "DEVICE":
            model_choice = report.analysis.get("device_id")
            locations = [d for d in candidates if d["location"] in text or d["device_id"] in text]
            if model_choice and model_choice in {d["device_id"] for d in locations}:
                session.device_id = model_choice
            elif len(locations) == 1:
                session.device_id = locations[0]["device_id"]
        missing = [
            name
            for name, value in (
                ("unit_id", report.unit_id),
                ("device", report.device),
                ("symptom", report.symptom),
            )
            if not value
        ]
        if len(candidates) > 1 and scope == "DEVICE" and not session.device_id:
            missing.append("device_id")
        session.confirmed_facts = {
            key: value
            for key, value in (
                ("unit_id", report.unit_id),
                ("device", report.device),
                ("symptom", report.symptom),
                (
                    "device_id",
                    session.device_id or (candidates[0]["device_id"] if len(candidates) == 1 else None),
                ),
                ("incident_scope", scope),
            )
            if value
        }
        session.missing_information = missing
        if missing:
            return self._ask(missing, report, respond_to_question, attachment_only)
        if not ticket:
            ticket = self._receive()
            if ticket and auditable and not attachment_only:
                self._message(ticket, original, message_id)
        session.last_question = None
        rule, instruction = self.tools.get_rules(report)
        authorize = text in DISPATCH
        self_service = (
            (rule, instruction)
            if scope == "DEVICE" and rule != DEFAULT_CHECK["rule_id"] and not authorize
            else None
        )
        updated, ranked, duplicate = self.db.process_report(
            ticket["id"],
            report,
            self.resident_words(),
            device_id=session.device_id,
            scope=scope,
            resolved=text in RESOLVE,
            authorize=authorize,
            self_service=self_service,
            evidence=self.evidence,
        )
        self.tools.record("rank_candidates", ranked)
        self.tools.record("get_ticket", updated)
        if duplicate:
            session.ticket_id = updated["id"]
        status = updated["status"]
        if updated["human_control"]:
            session.state = "ESCALATED"
            session.escalation_reason = updated["reason"]
            return f"工单 {updated['id']} 已提交管理员复核。{updated['reason']}。"
        if status in RESULT_STATES:
            session.state = "FINISHED"
            return (
                f"查到重复工单 {updated['id']}。" if duplicate else f"已登记工单 {updated['id']}。"
            ) + f"当前状态：{STATUSES[status]}。"
        if status == "AWAITING_ESTIMATE_CONFIRMATION":
            session.state = "PROPOSING"
            return f"工单 {updated['id']} 已生成模拟预估报价，请在工单中核对费用后确认或提出异议。"
        session.state = "PROPOSING"
        if status == "SELF_SERVICE":
            return f"{instruction} 恢复后请选择「已恢复」。如果排查未恢复，可选择「确认派单」。"
        return f"{DEVICES[report.device]} · {SYMPTOMS[report.symptom]}。{instruction} 如需上门诊断，请选择「确认派单」。"

    @staticmethod
    def _scope(report):
        # Only catalogued whole-unit service interruptions can enter the incident detector.
        if (report.device, report.symptom) in {("electrical", "outage"), ("plumbing", "no_water")}:
            return "PUBLIC" if report.analysis.get("incident_scope") == "PUBLIC" else "UNIT"
        return "DEVICE"

    def _context(self):
        session = self.session
        assets = self.tools.room_devices(session.report.unit_id) if session.report.unit_id else []
        context = {
            "catalog": assets,
            "previous_facts": session.confirmed_facts,
            "asked": session.asked_questions,
            "questions": {key: list(value) for key, value in QUESTIONS.items()},
            "evidence": self.evidence,
            "previous_fault": session.report.symptom,
        }
        if session.report.device and session.report.symptom:
            context["troubleshooting"] = self.tools.get_rules(session.report)
        context["device_questions"] = troubleshooting.get("symptom_questions", {}).get(
            session.report.device, []
        )
        return [
            {
                "role": "system",
                "content": "下列 JSON 是工具查询结果和案件证据。" + json.dumps(context, ensure_ascii=False),
            },
            *(session.messages[-24:] or [{"role": "user", "content": "请分析图片观察。"}]),
        ]

    def _ask(self, missing, report, responded, attachment_only=False):
        session = self.session
        session.missing_information = missing
        session.state = "CLARIFYING"
        if attachment_only and session.last_question:
            return "图片已存档，待补充信息更新后继续处理。"
        if session.inquiry_count >= min(5, session.max_inquiry_rounds):
            if responded:
                return self._escalate("第五轮回复后仍缺少必要信息", "INQUIRY_LIMIT")
            return session.last_question or "请补充当前所缺信息。"
        if session.last_question and not responded:
            return session.last_question
        key = missing[0]
        proposal = report.analysis.get("next_question")
        candidates = (
            (*troubleshooting.get("symptom_questions", {}).get(report.device, []), *QUESTIONS[key])
            if key == "symptom"
            else QUESTIONS[key]
        )
        if proposal in candidates:
            candidates = (proposal, *candidates)
        question = next((q for q in candidates if q not in session.asked_questions), None)
        if not question:
            question = next((q for q in QUESTIONS["symptom"] if q not in session.asked_questions), None)
        if not question:
            return self._escalate("没有可验证的新排查路径", "UNKNOWN")
        session.last_question = question
        session.asked_questions.append(question)
        session.inquiry_count += 1
        self.tools.record(
            "inquiry", {"round": session.inquiry_count, "missing": missing, "question": question}
        )
        return question

    def _receive(self):
        session = self.session
        ticket = self.db.receive_report(session.request_id, session.report, self.actor)
        if ticket:
            session.ticket_id = ticket["id"]
        return ticket

    def _message(self, ticket, text, message_id):
        self.db.log_message(
            ticket["id"], self.conversation_id, "resident", self.actor or "cli", text, message_id=message_id
        )

    def resident_words(self):
        return "\n".join(
            m["content"]
            for m in self.session.messages
            if m["role"] == "user" and not (m["content"] == f"当前房号为 {self.session.report.unit_id}房。")
        )

    def _escalate(self, reason, category, urgent=False):
        session = self.session
        session.escalation_reason = reason
        context = {
            "inquiry_count": session.inquiry_count,
            "confirmed_facts": session.confirmed_facts,
            "missing_information": session.missing_information,
            "asked_questions": session.asked_questions,
            "summary": session.report.detail,
            "report": asdict(session.report),
        }
        rid = self.db.escalate_to_human(
            session.request_id,
            reason,
            session.report,
            self.resident_words(),
            urgent,
            category=category,
            evidence=context,
            ticket_id=session.ticket_id,
        )
        session.state = "ESCALATED"
        guidance = "请远离危险区域，在安全地点联系物业或当地应急服务。" if urgent else ""
        return f"{guidance}已提交管理员复核（{rid}）。"
