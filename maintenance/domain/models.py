import re
from dataclasses import dataclass, field
from uuid import uuid4

from maintenance.domain.rule_config import HAZARDS
from storage.catalog import DEVICE_TYPES as DEVICES, FAULT_TYPES, SYMPTOMS

ANALYSIS_LISTS = ("confirmed_facts", "missing_information", "evidence_ids", "responsibility_evidence", "conflicting_evidence")
ANALYSIS_FIELDS = (*ANALYSIS_LISTS, "device_id", "fault_type", "incident_scope", "suspected_cause",
                   "proposed_responsibility", "next_question", "recommended_action", "uncertainty_reason", "self_check_outcome",
                   "clarification_field", "unsupported_item", "symptom_evidence")
RETURN_ANALYSIS_FIELDS = ("repair_scope", "repair_plan")

FIELDS = ("unit_id", "device", "symptom", "detail", "reported_at", "hazard_signals")


@dataclass(frozen=True)
class Report:
    unit_id: str | None = None
    device: str | None = None
    symptom: str | None = None
    detail: str | None = None
    reported_at: str | None = None
    hazard_signals: tuple[str, ...] = ()

    requested_tool: str = "record_report"
    analysis: dict = field(default_factory=dict)

    @staticmethod
    def parse_analysis(value):
        if not isinstance(value, dict) or set(value) - {*ANALYSIS_FIELDS, *RETURN_ANALYSIS_FIELDS}:
            raise ValueError("排查字段无效")
        for name, item in value.items():
            if name in ANALYSIS_LISTS:
                if not isinstance(item, list) or len(item) > 12 or any(not isinstance(x, str) or len(x) > 240 for x in item):
                    raise ValueError("排查证据无效")
            elif item is not None and (not isinstance(item, str) or len(item) > 240):
                raise ValueError("排查建议无效")
        if value.get("incident_scope") not in {None, "DEVICE", "UNIT", "PUBLIC"}:
            raise ValueError("影响范围无效")
        if value.get("proposed_responsibility") not in {None, "PROPERTY", "RESIDENT", "WARRANTY", "UNDETERMINED"}:
            raise ValueError("责任建议无效")
        if value.get("recommended_action") not in {None, "QUESTION", "SELF_SERVICE", "DISPATCH", "HUMAN", "SAFETY"}:
            raise ValueError("流程建议无效")
        if value.get("clarification_field") not in {None, "device", "symptom", "scope", "device_id", "damage_history"}:
            raise ValueError("追问信息类型无效")
        if value.get("self_check_outcome") not in {None, "UNTRIED", "STILL_BROKEN", "RESTORED"}:
            raise ValueError("自处理结果无效")
        if value.get("repair_scope") not in {None, "UNCHANGED", "CHANGED", "UNVERIFIED"}:
            raise ValueError("维修改动类型无效")
        if value.get("fault_type") and FAULT_TYPES.get(value["fault_type"]) is None:
            raise ValueError("故障编号无效")
        return value

    @classmethod
    def parse(cls, value: dict) -> "Report":
        if not isinstance(value, dict) or set(value) - {"requested_tool", "analysis"} != set(FIELDS):
            raise ValueError("报修字段不完整")
        for name in FIELDS[:-1]:
            item = value[name]
            if item is not None and (not isinstance(item, str) or not item.strip() or len(item) > 200):
                raise ValueError(f"报修字段无效：{name}")
        if value["unit_id"] is not None and not re.fullmatch(r"[A-Za-z0-9-]{1,20}", value["unit_id"]):
            raise ValueError("房号格式无效")
        for name, choices in (("device", DEVICES), ("symptom", SYMPTOMS)):
            if value[name] is not None and value[name] not in choices:
                raise ValueError(f"报修类别无效：{name}")
        hazards = value["hazard_signals"]
        if not isinstance(hazards, list) or any(not isinstance(x, str) or x not in HAZARDS for x in hazards):
            raise ValueError("危险信号无效")
        return cls(**{**value, "hazard_signals": tuple(hazards), "analysis": cls.parse_analysis(value.get("analysis", {}))})


@dataclass
class Session:
    request_id: str = field(default_factory=lambda: uuid4().hex)
    report: Report = field(default_factory=Report)
    messages: list[dict[str, str]] = field(default_factory=list)
    state: str = "COLLECTING"
    ticket_id: str | None = None
    device_id: str | None = None
    inquiry_count: int = 0
    max_inquiry_rounds: int = 5
    confirmed_facts: dict = field(default_factory=dict)
    missing_information: list[str] = field(default_factory=list)
    asked_questions: list[str] = field(default_factory=list)
    escalation_reason: str | None = None
    last_question: str | None = None
    shown_estimate_id: str | None = None
