import re

from maintenance.domain.models import Report
from maintenance.domain.rule_config import SAFETY, read_rule
from storage.catalog import FAULT_TYPES

HAZARD_RULES = {row["signal"]: (row["rule_id"], re.compile(row["pattern"])) for row in SAFETY["signals"]}
NEGATION = re.compile(SAFETY["negation_pattern"])
troubleshooting = read_rule("troubleshooting")
DEFAULT_CHECK = troubleshooting["default"]
SAFE_CHECKS = {FAULT_TYPES[row["fault_type_id"]]: (row["rule_id"], row["instruction"])
               for row in troubleshooting["checks"]}

DEVICE_PATTERNS = {
    "water_heater": "热水器",
    "air_conditioner": "空调",
    "plumbing": "水管|水龙头|下水|马桶|排水|洗手池|停水|没水",
    "electrical": "电灯|灯具|灯不亮|停电|插座|跳闸|电气|漏电",
    "lock": "门锁|门打不开",
}


def detect_hazard(text: str, report: Report | None = None) -> str | None:
    for signal, (code, pattern) in HAZARD_RULES.items():
        if report and signal in report.hazard_signals:
            return code
        if any(not NEGATION.search(text[:match.start()]) for match in pattern.finditer(text)):
            return code
    return None


def get_troubleshooting_rules(device: str, symptom: str) -> tuple[str, str]:
    return SAFE_CHECKS.get((device, symptom), (DEFAULT_CHECK["rule_id"], DEFAULT_CHECK["instruction"]))
