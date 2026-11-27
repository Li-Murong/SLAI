from maintenance.domain.errors import AssetSelectionRequired, ModelError, StorageError
from maintenance.domain.rules import DEFAULT_CHECK, detect_hazard
from maintenance.domain.models import DEVICES, FAULT_TYPES, SYMPTOMS, Report, Session
from maintenance_agent.tools import Tools
from maintenance.ports import MaintenanceRepository, ReportExtractor

DISPATCH = {"/dispatch", "确认派单", "帮我安排维修", "帮我派单"}
RESOLVE = {"/resolved", "已恢复", "确认已恢复"}
TERMINAL_STATES = {"FINISHED", "ESCALATED"}


class Workflow:
    def __init__(self, agent: ReportExtractor, db: MaintenanceRepository, session: Session | None = None):
        self.agent = agent
        self.session = session or Session()
        self.tools = Tools(db)

    def handle(self, text: str, *, device_id: str | None = None) -> str:
        self.tools.trace.clear()
        if not text.strip() or len(text) > 2000:
            return "请输入 1–2000 字的报修描述。"
        try:
            return self._handle(text, device_id)
        except AssetSelectionRequired as exc:
            return str(exc)
        except (StorageError, ValueError):
            self.tools.record("database", error_code="DATABASE_ERROR")
            return "暂时无法验证本地记录。请保留当前会话后重试同一步骤。"

    def _handle(self, original: str, device_id: str | None) -> str:
        text = original.strip()
        session = self.session
        rule = detect_hazard(text)
        if rule and session.state == "FINISHED":
            self.session = Session(report=Report(unit_id=session.report.unit_id))
            return self._escalate(rule, original, urgent=True)
        if session.state in TERMINAL_STATES:
            return "当前会话已结束。输入 /new 开始下一次报修。"
        if rule:
            return self._escalate(rule, original, urgent=True)

        command, _, asset = text.partition(" ")
        if asset and command in DISPATCH | RESOLVE:
            text, device_id = command, ("" if asset.strip() == "未登记" else asset.strip())
        confirm = text in DISPATCH or text in RESOLVE
        if not confirm:
            if len(session.messages) >= 24:
                return self._escalate("多轮沟通仍待判断", original)
            messages = [*session.messages, {"role": "user", "content": original}]
            try:
                report = self.agent.extract(messages)
            except ModelError as exc:
                self.tools.record("record_report", error_code="MODEL_ERROR", message=str(exc))
                return self._escalate("助手暂时无法解析", original)
            previous_report = session.report
            session.messages = messages
            session.report = report
            self.tools.record(report.requested_tool, {"device": report.device, "symptom": report.symptom})
            confirm = (report.requested_tool == "request_dispatch" and session.state == "PROPOSING"
                       and (report.device, report.symptom) == (previous_report.device, previous_report.symptom))
        report = session.report
        rule = detect_hazard(text, report)
        if rule:
            return self._escalate(rule, original, urgent=True)

        if report.requested_tool == "request_urgent_review":
            return self._escalate("紧急诉求", original, urgent=True)
        if report.requested_tool == "request_human_review":
            return self._escalate("需人工判断", original)
        if not report.device and not report.symptom:
            return self._escalate("无法识别报修诉求", original)
        if "other" in (report.device, report.symptom) or (
            report.device and report.symptom and (report.device, report.symptom) not in FAULT_TYPES.values()
        ):
            return self._escalate("未登记的故障类型", original)
        if not report.unit_id:
            return "请补充房号。"
        if not self.tools.get_unit(report.unit_id):
            return f"演示数据中查不到 {report.unit_id} 房，请核对房号。"
        if not report.device or not report.symptom:
            if session.state == "CLARIFYING":
                return self._escalate("补充后仍无法识别故障", original)
            session.state = "CLARIFYING"
            return "请补充故障设备和具体表现。"

        if not any(d["device_type_id"] == report.device for d in self.tools.room_devices(report.unit_id)):
            return self._escalate("未登记的设备", original)
        was_proposed = session.state == "PROPOSING"
        session.state = "PROPOSING"
        rule, instruction = self.tools.get_rules(report)
        can_self_resolve = rule != DEFAULT_CHECK["rule_id"]
        if confirm and was_proposed:
            resolved = text in RESOLVE
            if resolved and not can_self_resolve:
                return "此类故障需要专业检查，请输入「确认派单」或联系物业。"
            if device_id == "":
                return self._escalate("未登记的设备", original)
            ticket, existing = self.tools.submit(session.request_id, report, resolved=resolved, device_id=device_id,
                                                 original_text=self.resident_words())
            session.state = "FINISHED"
            prefix = "查到可能重复的工单" if existing else "已记录工单"
            return f"{prefix} {ticket['id']}，状态 {ticket['status']}。{ticket['reason']}。"

        fault = f"{DEVICES[report.device]} · {SYMPTOMS[report.symptom]}"
        resolve_option = "完成安全排查后也可输入「已恢复」。" if can_self_resolve else ""
        return f"{report.unit_id} 房，{fault}。{instruction} 如需维修请输入「确认派单」。{resolve_option}"

    def resident_words(self, latest=None):
        words = [m["content"] for m in self.session.messages if m["role"] == "user"]
        if words and words[0] == f"当前房号为 {self.session.report.unit_id}房。":
            words.pop(0)
        if latest and (not words or words[-1] != latest):
            words.append(latest)
        return "\n".join(words)

    def _escalate(self, rule: str, text: str, *, urgent=False) -> str:
        report = self.session.report
        guidance = "疑似紧急情况，请远离危险区域，在安全地点联系物业或当地应急服务。" if urgent else ""
        try:
            review_id = self.tools.escalate(self.session.request_id, rule, report, self.resident_words(text), urgent)
        except StorageError:
            self.tools.record("escalate_to_human", error_code="DATABASE_ERROR")
            return f"{guidance}人工复核记录写入失败，请重试或联系物业。"
        self.session.state = "ESCALATED"
        return f"{guidance}已提交管理员复核（{review_id}），等待派单或关单。"
