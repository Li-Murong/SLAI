import json
import re
from dataclasses import asdict, replace
from uuid import uuid4

from maintenance.domain.errors import AssetSelectionRequired, ModelError, StorageError
from maintenance.domain.photo_evidence import photo_context
from maintenance.domain.responsibility import admitted_damage, CORRECTION
from maintenance.domain.rules import DEFAULT_CHECK, DEVICE_PATTERNS, NEGATION, detect_hazard, troubleshooting
from maintenance.domain.models import DEVICES, FAULT_TYPES, SYMPTOMS, Report, Session
from maintenance.domain.constants import STATUSES
from maintenance_agent.tools import Tools

DISPATCH = {"/dispatch", "确认派单", "帮我安排维修", "帮我派单"}
QUOTE = {"查看预估报价", "看预估报价"}
CHECK_FAILED = {"自处理失败", "排查后仍未恢复"}
CHECK_ATTEMPT = re.compile(
    r"试过|检查过|查过|确认过|排查过|(?:已|已经).{0,12}(?:确认|检查|试过|调到|设为|切到|停止使用)|仍未恢复"
)
QUOTE_QUESTION = re.compile(r"多少钱|多少费用|费用多少|怎么收费|要收费吗|预估价|大概.{0,4}价格")
QUOTE_OBJECTION = re.compile(
    r"(?:不同意|不接受|不认可|反对).{0,8}(?:报价|费用|责任|收费)|"
    r"(?:报价|费用|责任|收费).{0,8}(?:有异议|不认可|不合理)|(?:凭什么|为什么)(?:要)?(?:我|住户)(?:出钱|承担|付费)"
)
RESOLVE = {"/resolved", "已恢复", "确认已恢复"}
COMMANDS = DISPATCH | QUOTE | CHECK_FAILED | RESOLVE
PROGRESS = re.compile(
    r"^(?:/status|查进度|工单进度|维修进度|现在进度如何|[什啥]么时候(?:上门|来维修))[？?。]?$"
)
REQUEST_HUMAN = re.compile(r"转人工|人工客服|要求人工|请管理员")
REPORT_SIGNAL = re.compile(
    r"维修|报修|坏|故障|漏|堵|不亮|打不开|停[水电]|没[水电]|不制冷|空调|热水器|插座|门锁|水龙头|异常|不(?:太)?正常|不(?:太)?对劲|出问题|有点问题|不能用|不好使|不工作|失灵"
)
VAGUE_REPORT = re.compile(
    r"要报修|想报修|需要(?:维修|报修)|帮.{0,4}看(?:看|一下)|坏了|出故障|出问题|有(?:点|些)?问题|不太对劲|不太正常|不对劲|不正常|不好使|不能用|用不了|不工作|失灵|不知道.{0,4}怎么回事"
)
OBSERVABLE_DETAIL = re.compile(
    r"不制冷|不凉|不热|不加热|漏水|滴水|水滴|水迹|水渍|渗水|积水|滴答|堵|不下水|没电|无电|停电|停水|没水|不亮|跳闸|"
    r"无法启动|开不了|打不开|卡住|没反应|没有反应|异响|巨响|显示|提示|报错|指示灯|裂|撞|摔|电量|插头|焦味|冒烟"
)
DEVICE_MENTIONS = re.compile("|".join(DEVICE_PATTERNS.values()))
WHOLE_SCOPE = re.compile(r"整屋|整户|全屋|整栋|全楼|邻居也|所有|全部|到处")
LOCAL_SCOPE = re.compile(r"只有|仅这|就这|单个|单台")
UNCLEAR_ANSWER = re.compile(
    r"不知道|不晓得|不清楚|不确定|没看清|看不清|看不懂|看不出来|说不清|没看出来|不记得|没注意|没法确认|无法确认"
)
GENERIC_ITEM = re.compile(r"设备|机器|家电|设施|东西|物品|家里|这个|这台")
OUTSIDE_CATALOG = re.compile(r"窗帘|电视|洗衣机|冰箱")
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
    "damage_history": (
        "照片中有可见破损。你知道这个部位是怎么损坏的吗？",
        "第一次注意到破损是什么时候？当时发生了什么？",
        "发现破损前，你是否见过这个部位完好？",
        "有交房照片或以前的报修记录可以核对破损出现的时间吗？",
        "还有谁见过损坏经过，或留下过相关记录吗？",
    ),
    "photo_detail": ("照片暂时无法辨认。你想补充的是哪个部位、什么现象？",),
    "unit_id": ("请补充房号。", "请告诉我报修发生在哪一户。"),
    "device": (
        "是哪台设备或哪处设施出了问题？例如空调、热水器、水龙头、插座或门锁。",
        "如果不确定设备名称，可以说一下故障发生在哪个房间、靠近什么位置吗？",
        "出问题时你正在做什么？例如开空调、用水、开灯或开门。",
        "你看到或听到了什么？可以描述故障位置、灯光或声音。",
        "哪项家里的功能受到了影响，例如用水、用电、冷暖或门锁？",
    ),
    "scope": (
        "异常只影响这一台设备或这一处设施，还是同一房间或整户都受影响？",
        "不必操作设备。根据你已经观察到的情况，其他位置是否也有同样的问题？",
        "能指出目前确认受影响的具体房间或设备吗？",
        "目前知道有几台设备或几处设施出现了同样的异常？",
        "哪一处最先出现问题？其他位置有没有同样的现象？",
    ),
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
    def __init__(
        self, agent, db, session=None, *, actor=None, conversation_id=None, evidence=(), current_photo=None
    ):
        self.agent = agent
        self.session = session or Session()
        self.tools = Tools(db)
        self.db = db
        self.actor = actor
        self.conversation_id = conversation_id
        self.evidence = evidence
        self.photo_evidence = [context for item in evidence if (context := photo_context(item))]
        self.current_photo = photo_context(current_photo) if current_photo else None

    def handle(self, text, *, device_id=None, attachment_only=False, message_id=None, auditable=True):
        self.tools.trace.clear()
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            return "请输入 1–2000 字的报修描述。"
        try:
            with self.db.atomic():
                reply = self._handle(text, device_id, attachment_only, message_id, auditable)
                self.session.messages.append({"role": "assistant", "content": reply})
                return reply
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
        if PROGRESS.fullmatch(text) and not self.current_photo and not rule:
            if ticket and auditable:
                self._message(ticket, original, message_id)
            return f"工单 {ticket['id']} · {STATUSES[ticket['status']]}。" if ticket else "当前会话尚无工单。"
        command, _, asset = text.partition(" ")
        if asset and command in COMMANDS:
            text, device_id = command, ("" if asset.strip() == "未登记" else asset.strip())
        respond_to_question = bool(session.last_question and not attachment_only and text not in COMMANDS)
        if (
            not attachment_only
            and not ticket
            and (rule or REPORT_SIGNAL.search(text) or REQUEST_HUMAN.search(text))
        ):
            ticket = self._receive()
        resident_message = None
        if ticket and auditable and not attachment_only:
            resident_message = self._message(ticket, original, message_id)
        if not attachment_only and text not in COMMANDS:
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
        if self.current_photo and text in COMMANDS:
            text = "上传故障图片"
        if ticket and text in COMMANDS and self._estimate_under_review(ticket):
            return session.last_question or "请先补充或重新发送现场证据，完成复核后再确认报价。"
        objection = bool(QUOTE_OBJECTION.search(text))
        if ticket and objection and self._estimate_under_review(ticket):
            return self._escalate("住户对复核中的责任或报价有异议", "QUOTE_DISPUTE")
        if ticket and ticket["status"] in {"SELF_SERVICE", "AWAITING_ESTIMATE_CONFIRMATION"} and (
            objection or text in DISPATCH and device_id in {None, ticket["device_id"]}
        ):
            quote = self.db.get_estimate(ticket["id"])
            if quote and quote["status"] == "PENDING_CONFIRMATION":
                if objection or (
                    quote["payer"] != "RESIDENT" and quote["quote_id"] == session.shown_estimate_id
                ):
                    updated = self.db.update_ticket(
                        ticket["id"],
                        "quote_dispute" if objection else "quote_confirm",
                        actor_id=self.actor or "cli",
                        note=original if objection else "",
                        options={key: quote[key] for key in ("quote_id", "version", "resident_payable_cents")},
                        resident_message=resident_message,
                    )
                    session.state = "ESCALATED" if updated["human_control"] else "FINISHED"
                    session.escalation_reason = updated["reason"] if updated["human_control"] else None
                    if updated["human_control"]:
                        return f"工单 {ticket['id']} 已提交管理员复核。{updated['reason']}。"
                    self.tools.record("assign_ticket", {"status": updated["status"], "reason": updated["reason"]})
                    return f"已确认费用归属和报价，工单 {ticket['id']} 已派单。当前状态：{STATUSES[updated['status']]}。"
                session.shown_estimate_id = quote["quote_id"]
                session.state = "PROPOSING"
                return self._estimate_text(quote) + "请核对当前版本后确认报价与责任，或提出异议。"
        if (
            ticket
            and ticket["return_count"]
            and ticket["status"] in {"AWAITING_ESTIMATE_CONFIRMATION", "AWAITING_ACTUAL_CONFIRMATION"}
        ):
            return "请在「我的报修」核对并确认当前报价，或提出异议。"
        if device_id == "":
            return self._escalate("设备未登记", "UNKNOWN")
        previous_report = session.report
        if attachment_only and not self.current_photo:
            if ticket and not session.last_question and self._estimate_under_review(ticket):
                return self._ask(["photo_detail"], session.report, False)
            return session.last_question or "你可以继续用文字描述设备和具体故障现象。"
        if (
            session.last_question
            and not self.current_photo
            and QUOTE_QUESTION.search(text)
            and not self._observable(text)
            and not ("device" in session.missing_information and DEVICE_MENTIONS.search(text))
        ):
            return "补齐故障信息后才能估算费用。" + session.last_question
        if text not in COMMANDS:
            try:
                report = self.agent.extract(self._context())
            except ModelError as exc:
                self.tools.record("record_report", error_code="MODEL_ERROR", message=str(exc))
                if ticket or REPORT_SIGNAL.search(text):
                    return self._escalate("助手无法解析故障描述", "MODEL")
                return "请描述需要报修的设备或设施。"
            if not report.device and self.current_photo and self.current_photo["device_type"]:
                report = replace(report, device=self.current_photo["device_type"])
            session.report = report
        report = session.report
        if detect_hazard(text, report) or report.requested_tool == "request_urgent_review":
            return self._escalate(detect_hazard(text, report) or "紧急诉求", "SAFETY", urgent=True)
        photo_damage = self._reported_photo_damage(report, previous_report)
        words = self.resident_words()
        admitted = admitted_damage(words, photo_damage[0]) if photo_damage else False
        if report.analysis.get("conflicting_evidence") or (photo_damage and admitted and CORRECTION.search(words)):
            if ticket and ticket["status"] not in {"RESOLVED", "CANCELLED"}:
                self.db.record_responsibility_conflict(ticket["id"], self.resident_words(), self.evidence)
            return self._escalate("现有证据存在冲突", "RESPONSIBILITY")
        category_locked = bool(ticket and ticket["status"] in RESULT_STATES)
        clarification = None
        if not category_locked:
            report, clarification = self._ground_report(report, text)
            if photo_damage and not report.analysis.get("unsupported_item"):
                device, symptom = photo_damage
                if report.requested_tool == "request_human_review" and (
                    report.analysis.get("clarification_field") in {"symptom", "damage_history"}
                    or not admitted and report.analysis.get("proposed_responsibility") == "UNDETERMINED"
                ):
                    report = replace(report, requested_tool="record_report")
                report = replace(report, device=device, symptom=symptom)
                if clarification in {"symptom", "damage_history"}:
                    clarification = None
            session.report = report
        same_fault = (previous_report.device, previous_report.symptom) == (report.device, report.symptom)
        outcome = report.analysis.get("self_check_outcome")
        previous_outcome = session.confirmed_facts.get("self_check_outcome") if same_fault else None
        if outcome in {None, "UNTRIED"} and previous_outcome == "STILL_BROKEN":
            outcome = previous_outcome
        if text in CHECK_FAILED or (not outcome or outcome == "UNTRIED") and CHECK_ATTEMPT.search(text):
            outcome = "STILL_BROKEN"
        if not session.ticket_id and (
            report.device or report.symptom or report.requested_tool != "record_report"
        ):
            ticket = self._receive()
            if ticket and auditable and not attachment_only:
                self._message(ticket, original, message_id)
        if report.requested_tool == "request_human_review":
            return self._escalate("报告超出自动处理范围", "UNKNOWN")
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
        candidate_ids = {asset["device_id"] for asset in candidates}
        if device_id and device_id not in candidate_ids:
            raise AssetSelectionRequired("该设备与本次报修不匹配，请重新选择。")
        if scope != "DEVICE":
            session.device_id = None
        elif device_id or session.device_id not in candidate_ids:
            session.device_id = device_id
        if not device_id and len(candidates) > 1 and scope == "DEVICE":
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
        if not missing and photo_damage and not admitted:
            missing.append("damage_history")
        if not missing and clarification == "scope":
            missing.append("scope")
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
                ("incident_scope", scope if "scope" not in missing else None),
                ("self_check_outcome", outcome),
            )
            if value
        }
        if missing:
            photo_answers_question = bool(
                self.current_photo
                and self.current_photo["image_quality"] != "UNUSABLE"
                and session.last_question
                and (self.current_photo["device_type"] or self.current_photo["observations"])
                and (
                    session.inquiry_count >= min(5, session.max_inquiry_rounds)
                    or session.missing_information
                    and session.missing_information[0] not in missing
                )
            )
            return self._ask(missing, report, respond_to_question or photo_answers_question)
        session.missing_information = []
        if not ticket:
            ticket = self._receive()
            if ticket and auditable and not attachment_only:
                self._message(ticket, original, message_id)
        session.last_question = None
        rule, instruction = self.tools.get_rules(report)
        self_service = (
            (rule, instruction)
            if scope == "DEVICE"
            and rule != DEFAULT_CHECK["rule_id"]
            and text not in DISPATCH
            and text not in QUOTE
            and not QUOTE_QUESTION.search(text)
            and outcome != "STILL_BROKEN"
            and not (
                same_fault
                and ticket["status"] in {"COLLECTING", "AWAITING_ESTIMATE_CONFIRMATION"}
                and self.db.get_estimate(ticket["id"])
            )
            else None
        )
        updated, ranked, duplicate = self.db.process_report(
            ticket["id"],
            report,
            self.resident_words(),
            device_id=session.device_id,
            scope=scope,
            resolved=text in RESOLVE,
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
        session.state = "PROPOSING"
        fault = f"{DEVICES[report.device]} · {SYMPTOMS[report.symptom]}"
        if photo_damage and admitted and report.device == "air_conditioner" and re.search(r"不制冷|不凉", words):
            fault += "。本次预估针对可见破损，不制冷的原因待现场诊断"
        acknowledged = ""
        if ticket["device"] != "other" and text not in COMMANDS and not attachment_only:
            detail = (
                report.detail if not self.current_photo and report.detail and report.detail != previous_report.detail else text[:120]
            )
            acknowledged = f"已记录补充情况：{detail.rstrip('。！？.!?')}。\n"
        estimate = self.db.get_estimate(updated["id"])
        session.shown_estimate_id = estimate["quote_id"] if estimate else None
        price = self._estimate_text(estimate) if estimate else ""
        if outcome == "RESTORED" and updated["self_service_rule"]:
            return f"{acknowledged}目前已恢复的话，可以选择「已恢复」结束本次报修。"
        if status == "SELF_SERVICE":
            return (
                f"{acknowledged}{fault}。{instruction}\n{price}"
                "恢复后请选择「已恢复」。如仍需维修，请确认费用归属和报价后派单，也可以提出异议。"
            )
        if status == "AWAITING_ESTIMATE_CONFIRMATION":
            next_step = "已记录自查后仍有故障，建议安排上门诊断。" if outcome == "STILL_BROKEN" else ""
            return (
                f"{acknowledged}{fault}。{next_step}\n{price}"
                "请核对费用归属和报价。确认派单前需同意当前版本，如有异议可提交管理员。"
            )
        next_step = (
            "已记录自查后仍有故障，建议安排上门诊断。"
            if outcome == "STILL_BROKEN" and rule != DEFAULT_CHECK["rule_id"]
            else instruction
        )
        return f"{acknowledged}{fault}。{next_step}\n{price}" "如需上门诊断，请在核对报价后选择「确认派单」。"

    def _estimate_under_review(self, ticket):
        estimate = self.db.get_estimate(ticket["id"])
        return estimate and estimate["status"] == "EVIDENCE_REVIEW"

    def _reported_photo_damage(self, report, previous):
        if not (
            self.current_photo or "damage_history" in self.session.missing_information
            or previous.symptom in {"damage", "tap_damage"}
        ):
            return None
        photo = next((item for item in reversed(self.photo_evidence) if item["visible_damage"]), None)
        if not photo or not photo["visible_damage"]:
            return None
        device = photo["device_type"]
        symptom = photo["visible_symptom"] or ("tap_damage" if device == "plumbing" else "damage")
        if (device, symptom) not in FAULT_TYPES.values() or report.device not in {None, device}:
            return None
        if previous.device not in {None, device}:
            return None
        return device, symptom

    def _ground_report(self, report, latest):
        words = self.resident_words()
        unsupported = report.analysis.get("unsupported_item")
        named_outside = bool(
            unsupported
            and unsupported in words
            and not GENERIC_ITEM.search(unsupported)
            and not DEVICE_MENTIONS.search(unsupported)
        )
        if report.device == "other" and (named_outside or OUTSIDE_CATALOG.search(words)):
            return report, None

        clarification = report.analysis.get("clarification_field")
        known = self.session.confirmed_facts
        analysis = report.analysis.copy()
        descriptions = [
            words,
            *(observation for item in self.photo_evidence for observation in item["observations"]),
        ]
        symptom_evidence = (report.analysis.get("symptom_evidence") or "").strip()
        grounded_excerpt = (
            len(symptom_evidence) >= 3
            and any(symptom_evidence in description for description in descriptions)
            and not VAGUE_REPORT.search(symptom_evidence)
            and not UNCLEAR_ANSWER.search(symptom_evidence)
            and not DEVICE_MENTIONS.fullmatch(symptom_evidence)
        )
        observed = grounded_excerpt or any(self._observable(description) for description in descriptions)
        mentioned = {device for device, pattern in DEVICE_PATTERNS.items() if re.search(pattern, words)}
        if report.device in {None, "other"} and len(mentioned) == 1:
            report = replace(
                report,
                device=next(iter(mentioned)),
                symptom=None if report.symptom == "other" else report.symptom,
            )
            if clarification == "device":
                clarification = None
        photo_devices = {photo["device_type"] for photo in self.photo_evidence} - {None}
        if (
            clarification == "device"
            and len(photo_devices) == 1
            and report.device in photo_devices
            and (not mentioned or report.device in mentioned)
        ):
            clarification = None
        photo = self.current_photo
        if (
            photo
            and photo["image_quality"] == "CLEAR"
            and photo["observations"]
            and report.device == photo["device_type"]
            and (not mentioned or report.device in mentioned)
            and (report.device, photo["visible_symptom"]) in FAULT_TYPES.values()
            and known.get("symptom") in {None, photo["visible_symptom"]}
            and report.symptom in {None, "other", photo["visible_symptom"]}
        ):
            report = replace(report, symptom=photo["visible_symptom"])
            observed = True
            if clarification == "symptom":
                clarification = None
                analysis.pop("clarification_field", None)
        vague = VAGUE_REPORT.search(words) or DEVICE_MENTIONS.fullmatch(words.strip("。！？，!? "))
        if (vague or self.current_photo) and not observed:
            if not mentioned and not known.get("device") and report.device not in photo_devices:
                clarification = "device"
            elif report.device and report.device != "other":
                clarification = "symptom"
        if (
            report.device == "electrical"
            and report.symptom == "no_power"
            and "停电" in words
            and not re.search(r"插座|电灯|灯具", words)
        ):
            report = replace(report, symptom="outage")
        if report.symptom in {"outage", "no_water"}:
            whole = bool(WHOLE_SCOPE.search(words))
            if whole and clarification == "scope":
                clarification = None
            if not whole and LOCAL_SCOPE.search(words):
                if report.symptom == "outage":
                    report = replace(report, symptom="no_power")
                    analysis["incident_scope"] = "DEVICE"
                    if clarification == "scope":
                        clarification = None
                else:
                    clarification = "symptom"
            elif not whole and not clarification:
                clarification = "scope"

        prior_missing = self.session.missing_information
        if self.session.last_question and prior_missing and UNCLEAR_ANSWER.search(latest):
            answers_question = {
                "device": bool(DEVICE_MENTIONS.search(latest)),
                "symptom": self._observable(latest)
                or (grounded_excerpt and symptom_evidence in latest),
                "scope": bool(WHOLE_SCOPE.search(latest) or LOCAL_SCOPE.search(latest)),
            }
            needed = prior_missing[0]
            if needed in answers_question and not answers_question[needed]:
                clarification = needed
                if needed == "symptom" and not report.device and known.get("device"):
                    report = replace(report, device=known["device"])

        if clarification == "device":
            report = replace(report, device=None, symptom=report.symptom if observed else None)
        elif clarification == "symptom" and report.device and report.device != "other":
            report = replace(report, symptom=None)
        elif report.device and report.device != "other" and report.symptom in {None, "other"}:
            clarification = "symptom"
            report = replace(report, symptom=None)
        elif not report.device and (report.requested_tool == "request_human_review" or words):
            clarification = "device"

        if clarification in {"device", "symptom", "scope", "device_id"}:
            analysis["clarification_field"] = clarification
            report = replace(report, requested_tool="record_report", analysis=analysis)
        elif analysis != report.analysis:
            report = replace(report, analysis=analysis)
        return report, clarification

    @staticmethod
    def _observable(description):
        return any(
            not NEGATION.search(description[max(0, match.start() - 15) : match.start()])
            for match in OBSERVABLE_DETAIL.finditer(description)
        )

    @staticmethod
    def _estimate_text(estimate):
        items = estimate["line_items"]
        total = estimate["total_amount_cents"] / 100
        line = (
            f"预估总价 ¥{total:.2f}（模拟，含上门 ¥{items['visit_fee_cents'] / 100:.2f}、"
            f"人工 ¥{items['labor_fee_cents'] / 100:.2f}、配件 ¥{items['parts_fee_cents'] / 100:.2f}）。"
        )
        payer = {"PROPERTY": "物业承担", "WARRANTY": "保修", "RESIDENT": "住户承担"}[estimate["payer"]]
        summary = (estimate.get("responsibility_basis") or "").rstrip("。！？.!?")
        basis = f"判定依据：{summary}。" if summary else ""
        return line + f"费用归属：{payer}，住户预估应付 ¥{estimate['resident_payable_cents'] / 100:.2f}。{basis}\n"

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
            "photo_evidence": self.photo_evidence,
            "current_photo": self.current_photo,
            "previous_fault": session.report.symptom,
            "missing_information": session.missing_information,
        }
        if session.report.device and session.report.symptom:
            context["troubleshooting"] = self.tools.get_rules(session.report)
        context["device_questions"] = troubleshooting.get("symptom_questions", {}).get(
            session.report.device, []
        )
        messages = session.messages[-24:].copy()
        if self.current_photo:
            messages.append(
                {
                    "role": "user",
                    "content": "本轮收到报修图片。以下为系统视觉观察，并非住户陈述。请结合它继续判断："
                    + self.current_photo["description"],
                }
            )
        return [
            {
                "role": "system",
                "content": "下列 JSON 是工具查询结果和案件证据。" + json.dumps(context, ensure_ascii=False),
            },
            *(messages or [{"role": "user", "content": "请分析报修描述。"}]),
        ]

    def _ask(self, missing, report, responded):
        session = self.session
        session.missing_information = missing
        session.state = "CLARIFYING"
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
        return self.db.log_message(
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
