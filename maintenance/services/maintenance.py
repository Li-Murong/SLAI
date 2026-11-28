import re
import threading
from dataclasses import asdict, replace
from uuid import uuid4

from maintenance.domain.constants import RETURN_REASONS, STATUSES
from maintenance.domain.models import DEVICES, FAULT_TYPES, SYMPTOMS, Report, Session
from maintenance.domain.identity import Principal
from maintenance.domain.photo_evidence import photo_description
from maintenance.domain.errors import AccessDenied, ModelError
from maintenance.domain.rules import detect_hazard
from maintenance.services.evidence import decode_image
from maintenance.ports import ConversationRepository, MaintenanceRepository, ReportExtractor
from maintenance_agent.workflow import DISPATCH, PROGRESS, REQUEST_HUMAN, Workflow
from maintenance_agent.returns import return_ticket


class UnitAgent:
    def __init__(self, agent: ReportExtractor, unit_id: str):
        self.agent, self.unit_id = agent, unit_id

    def extract(self, messages):
        return replace(self.agent.extract(messages), unit_id=self.unit_id)


class MaintenanceService:
    def __init__(
        self,
        db: MaintenanceRepository,
        conversations: ConversationRepository,
        agent: ReportExtractor,
        provider: str = "demo",
        vision=None,
    ):
        self.db, self.conversations, self.agent = db, conversations, agent
        self.provider = provider
        self.vision = vision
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
            scope["owner_id"] = user.id
        elif user.role == "technician":
            if not user.technician_id:
                raise AccessDenied("账号未绑定维修人员")
            scope["technician_id"] = user.technician_id
        room_devices = self.db.room_devices(user.unit_id) if user.role == "resident" else []
        room_types = {asset["device_type_id"] for asset in room_devices}
        faults = {
            kind: [
                {"id": key, "symptom": symptom, "name": SYMPTOMS[symptom]}
                for key, (device, symptom) in FAULT_TYPES.items()
                if device == kind
            ]
            for kind in sorted(room_types)
        }
        return {
            **self.db.snapshot(**scope),
            "faults_by_device_type": faults,
            "room_devices": room_devices,
            "user": user.public(),
            "provider": self.provider,
            "vision_available": self.vision is not None,
            "fault_catalog": [
                {
                    "id": key,
                    "device": device,
                    "symptom": symptom,
                    "name": f"{DEVICES[device]} · {SYMPTOMS[symptom]}",
                }
                for key, (device, symptom) in FAULT_TYPES.items()
            ],
            "return_reasons": RETURN_REASONS,
            "statuses": STATUSES,
            "devices": DEVICES,
            "symptoms": SYMPTOMS,
        }

    def conversation(self, conversation_id, user):
        self.require(user, "resident")
        saved = (
            self.conversations.get(conversation_id, user.id)
            if conversation_id
            else self.conversations.active(user.id)
        )
        if not saved and conversation_id:
            raise AccessDenied("会话不存在或无权访问，请新建报修")
        if saved and saved["session"].get("ticket_id"):
            ticket = self.db.get_ticket(saved["session"]["ticket_id"])
            if ticket:
                if ticket["human_control"]:
                    saved["state"] = "ESCALATED"
                elif saved["state"] == "ESCALATED":
                    saved["state"] = "CLARIFYING" if ticket["status"] == "COLLECTING" else "FINISHED"
                    saved["session"]["state"] = saved["state"]
        return saved

    def chat(self, data, user, *, attachment=None, photo_review_id=None):
        self.require(user, "resident")
        text = data.get("message", "")
        unit = user.unit_id
        if "unit_id" in data and data["unit_id"] != unit:
            raise AccessDenied("不能为其他房号报修")
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ValueError("请输入 1–2000 字的报修描述")
        if not unit or not self.db.get_unit(unit):
            raise AccessDenied("账号未绑定有效房间")
        if any(value != unit for value in re.findall(r"([A-Za-z0-9-]+)\s*房", text)):
            raise ValueError("描述中的房号与账号绑定房号不同")
        cid, mid = data.get("conversation_id"), data.get("message_id")
        for value in (cid, mid):
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value)):
                raise ValueError("会话或消息编号无效")
        with self.lock, self.db.atomic():
            if mid and (prior := self.conversations.prior_request(user.id, mid)):
                return self.conversation(prior, user)
            if cid:
                saved = self.conversation(cid, user)
                values = dict(saved["session"])
                values["report"] = Report.parse(values["report"])
                session = Session(**values)
                if session.ticket_id:
                    if photo_review_id:
                        self.db.finish_photo_upload(session.ticket_id, photo_review_id)
                    elif (self.db.get_ticket(session.ticket_id)["photo_review_id"]
                          and not (detect_hazard(text) or REQUEST_HUMAN.search(text) or PROGRESS.fullmatch(text))):
                        raise ValueError("正在识别图片。如果上次上传中断，可在两分钟后重新发送")
                messages = saved["messages"]
                if (
                    not mid
                    and not attachment
                    and not session.last_question
                    and text not in DISPATCH
                    and messages
                    and messages[-2].get("content") == text
                    and messages[-2].get("device_id") == data.get("device_id")
                ):
                    return saved
            else:
                cid = uuid4().hex
                session = Session(
                    report=Report(unit_id=unit),
                    messages=[{"role": "user", "content": f"当前房号为 {unit}房。"}],
                )
                messages = []
            evidence = self.db.audit(session.ticket_id, user)["evidence"] if session.ticket_id else []
            if attachment:
                if not session.ticket_id:
                    ticket = self.db.receive_report(session.request_id, session.report, user.id)
                    session.ticket_id = ticket["id"]
                image = self.db.save_image(
                    session.ticket_id, user, *attachment, conversation_id=cid, note=text
                )
                evidence.append(image)
            workflow = Workflow(
                UnitAgent(self.agent, unit),
                self.db,
                session,
                actor=user.id,
                conversation_id=cid,
                evidence=evidence,
                current_photo=image if attachment else None,
            )
            if attachment and attachment[2].get("potential_hazards"):
                reply = workflow._escalate("图片显示疑似安全风险", "SAFETY", urgent=True)
            else:
                reply = workflow.handle(
                    text,
                    device_id=data.get("device_id"),
                    attachment_only=bool(attachment and text == "上传故障图片"),
                    message_id=f"{user.id}:{mid}" if mid and not attachment else None,
                    auditable=not attachment,
                )
            if attachment:
                analysis = attachment[2]
                description = photo_description(analysis)
                if description:
                    reply = f"图片描述：{description}\n\n{reply}"
                else:
                    status = {
                        "FAILED": "图片已保存，识别暂未成功。",
                        "NO_CONSENT": "图片已保存在本机。勾选视觉识别授权后重新发送，即可分析图片。",
                        "NOT_CONFIGURED": "图片已保存在本机，当前服务未配置视觉识别。",
                    }[analysis["status"]]
                    reply = f"{status}\n\n{reply}"
            session = workflow.session
            current = self.db.get_ticket(session.ticket_id) if session.ticket_id else None
            if current:
                self.db.log_message(current["id"], cid, "assistant", "agent", reply)
                if current["status"] in {
                    "COLLECTING",
                    "SELF_SERVICE",
                    "AWAITING_ESTIMATE_CONFIRMATION",
                    "AWAITING_REVIEW",
                }:
                    self.db.capture_inquiry(
                        current["id"],
                        {
                            key: getattr(session, key)
                            for key in (
                                "inquiry_count",
                                "max_inquiry_rounds",
                                "confirmed_facts",
                                "missing_information",
                                "asked_questions",
                                "escalation_reason",
                            )
                        },
                    )
            messages.extend(
                [
                    {
                        "role": "user",
                        "content": text,
                        "device_id": data.get("device_id"),
                        **(
                            {"attachment_id": image["attachment_id"], "ticket_id": image["ticket_id"]}
                            if attachment
                            else {}
                        ),
                    },
                    {"role": "assistant", "content": reply},
                ]
            )
            saved = {
                "conversation_id": cid,
                "session": asdict(session),
                "messages": messages,
                "state": session.state,
            }
            saved["session"]["report"]["hazard_signals"] = list(session.report.hazard_signals)
            self.conversations.save(cid, unit, user.id, saved)
            if mid:
                self.conversations.record_request(user.id, mid, cid)
            return saved

    def upload(self, data, user):
        self.require(user, "resident", "technician")
        note = data.get("note", "")
        if not isinstance(note, str) or len(note) > 2000 or type(data.get("consent", False)) is not bool:
            raise ValueError("图片说明或授权格式无效")
        tid = data.get("ticket_id")
        if user.role == "technician":
            self.db.audit(tid, user)
        else:
            saved = self.conversation(data["conversation_id"], user) if data.get("conversation_id") else None
            target = saved["session"]["ticket_id"] if saved else None
            if tid and tid != target:
                raise ValueError("图片对应的会话与工单不一致")
            mid = data.get("message_id")
            if mid is not None and (not isinstance(mid, str) or not re.fullmatch(r"[a-f0-9]{32}", mid)):
                raise ValueError("图片消息编号无效")
        raw, mime = decode_image(data.get("image"))
        analyze = self.vision is not None and data.get("consent") is True
        token = None
        if user.role == "resident":
            with self.db.atomic():
                if mid and (prior := self.conversations.prior_request(user.id, mid)):
                    return self.conversation(prior, user)
                if target and (analyze or note.strip()):
                    token = self.db.begin_photo_review(target)
        analysis = {"status": "NOT_CONFIGURED" if not self.vision else "NO_CONSENT"}
        try:
            if analyze:
                try:
                    analysis = self.vision.analyze(raw, mime)
                except ModelError:
                    analysis = {"status": "FAILED"}
            if user.role == "resident":
                return self.chat(
                    {**data, "message": note.strip() or "上传故障图片"},
                    user, attachment=(raw, mime, analysis), photo_review_id=token,
                )
        except Exception:
            if token:
                self.db.finish_photo_upload(target, token, required=False)
            raise
        with self.db.atomic():
            image = self.db.save_image(tid, user, raw, mime, analysis, note=note)
            ticket = self.db.get_ticket(tid)
            if analysis.get("potential_hazards") or detect_hazard(note):
                self.db.escalate_to_human(
                    ticket["request_id"],
                    "现场图片或补充说明显示安全风险",
                    Report(unit_id=ticket["unit_id"]),
                    ticket["original_text"] or "",
                    True,
                    category="SAFETY",
                    ticket_id=tid,
                )
            elif (
                analysis.get("visible_damage")
                and not ticket["human_control"]
                and data.get("purpose") != "return"
            ):
                self.db.reassess_open_ticket(
                    tid, ticket["original_text"] or "", self.db.audit(tid, user)["evidence"], Report()
                )
            return image

    def action(self, data, user):
        self.require(user, "resident", "technician", "admin")
        tid, action, note = data.get("ticket_id"), data.get("action"), data.get("note", "")
        if not isinstance(action, str) or not isinstance(note, str) or len(note) > 2000:
            raise ValueError("操作参数无效，说明不得超过 2000 字")
        note = note.strip()
        if action.startswith(("review_", "incident_")):
            self.require(user, "admin")
            if not note:
                raise ValueError("请填写处理说明")
            device, unit, assignee = (data.get(key) or None for key in ("device", "unit_id", "assignee"))
            urgent = data.get("urgent", False)
            if type(urgent) is not bool or any(
                v is not None and not isinstance(v, str) for v in (device, unit, assignee)
            ):
                raise ValueError("人工协调参数无效")
            if action.startswith("review_") and isinstance(data.get("review_id"), str):
                return self.db.decide_review(
                    data["review_id"],
                    action,
                    user.id,
                    note,
                    device=device,
                    unit_id=unit,
                    urgent=urgent,
                    assignee=assignee,
                    options=data,
                )
            if action in {
                "incident_confirm",
                "incident_dismiss",
                "incident_dispatch",
                "incident_resolve",
            } and isinstance(data.get("incident_id"), str):
                return self.db.update_incident(data["incident_id"], action, user.id, note, assignee)
            raise ValueError("人工操作无效")
        if not isinstance(tid, str):
            raise ValueError("工单编号无效")
        ticket = self.db.get_ticket(tid)
        if not ticket:
            raise ValueError("工单不存在")
        options = {**data, "role": user.role}
        allowed = {
            "resident": {"cancel", "quote_confirm", "quote_dispute", "message"},
            "technician": {
                "accept",
                "start",
                "resolve",
                "return",
                "note",
                "hold",
                "resume",
                "duration",
                "diagnose",
                "field_feedback",
            },
            "admin": {"hold", "resume", "duration", "message", "coordinate", "reassign"},
        }[user.role]
        if action not in allowed:
            raise AccessDenied("当前账号没有此操作权限")
        if (
            action in {"resolve", "note", "hold", "message", "diagnose", "field_feedback", "coordinate", "reassign"}
            and not note
        ):
            raise ValueError("请填写操作说明")
        if user.role == "resident":
            if (
                ticket["unit_id"] != user.unit_id
                or ticket["owner_id"] not in {None, user.id}
                or data.get("unit_id", user.unit_id) != user.unit_id
            ):
                raise AccessDenied("无权操作此工单")
            if action == "message" and detect_hazard(note):
                with self.db.atomic():
                    result = self.db.update_ticket(
                        tid, action, note=note, unit_id=user.unit_id, actor_id=user.id, options=options
                    )
                    self.db.escalate_to_human(
                        ticket["request_id"],
                        "住户补充紧急信号",
                        Report(unit_id=user.unit_id),
                        ticket["original_text"] or "",
                        True,
                        category="SAFETY",
                        ticket_id=tid,
                    )
                    return self.db.get_ticket(result["id"])
        if user.role == "technician":
            if data.get("technician_id", user.technician_id) != user.technician_id:
                raise AccessDenied("仅可操作分配给本人的工单，工单可能已改派")
            if action == "return":
                return return_ticket(
                    self.db,
                    self.agent,
                    ticket,
                    user.technician_id,
                    user.id,
                    data.get("return_reason"),
                    note,
                    attachments=data.get("attachment_ids", []),
                    scope_changed=data.get("scope_changed", False),
                    queue_item_id=data.get("queue_item_id"),
                )
            if ticket["assignee"] != user.technician_id:
                raise AccessDenied("仅可操作分配给本人的工单，工单可能已改派")
        if action in {"coordinate", "reassign"}:
            return self.db.coordinate_ticket(
                tid, action, user.id, note, data.get("assignee"), data.get("urgent", False)
            )
        completed_at = data.get("completed_at")
        if completed_at is not None and (not isinstance(completed_at, str) or len(completed_at) > 40):
            raise ValueError("完成时间格式无效")
        return self.db.update_ticket(
            tid,
            action,
            note=note,
            actor_id=user.id,
            options=options,
            minutes=data.get("minutes"),
            completed_at=completed_at,
            technician_id=user.technician_id if user.role == "technician" else None,
            unit_id=user.unit_id if user.role == "resident" else None,
        )
