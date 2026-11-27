import re
from dataclasses import dataclass, field
from uuid import uuid4

from maintenance.domain.rule_config import HAZARDS
from storage.catalog import DEVICE_TYPES as DEVICES, FAULT_TYPES, SYMPTOMS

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

    @classmethod
    def parse(cls, value: dict) -> "Report":
        if not isinstance(value, dict) or set(value) - {"requested_tool"} != set(FIELDS):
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
        return cls(**{**value, "hazard_signals": tuple(hazards)})


@dataclass
class Session:
    request_id: str = field(default_factory=lambda: uuid4().hex)
    report: Report = field(default_factory=Report)
    messages: list[dict[str, str]] = field(default_factory=list)
    state: str = "COLLECTING"
