import re

from maintenance.domain.rule_config import read_rule
from maintenance.domain.rules import DEVICE_PATTERNS

RULES = read_rule("responsibility")
RESPONSIBILITIES = {"PROPERTY", "RESIDENT", "WARRANTY", "UNDETERMINED"}
ADMISSION = re.compile(RULES["resident_admission_pattern"])
CORRECTION = re.compile(RULES["contradiction_pattern"])
ONSITE_EXTERNAL = re.compile(RULES["onsite_external_pattern"])
ONSITE_WEAR = re.compile(RULES["onsite_wear_pattern"])


def admitted_damage(words, device=None):
    for match in ADMISSION.finditer(words):
        clause = re.split(r"[，。！？；\n]", words[:match.start()])[-1]
        if re.search(r"如果|假如|假设|要是|可能|怀疑|不确定|不知道|是不是|不是|并非", clause):
            continue
        # A statement about breaking another object cannot establish who damaged the reported asset.
        target = words[match.end():].lstrip("了的过")
        if device and any(
            name != device and re.match(r"(?:这台|这个|家里的)?" + "(?:" + pattern + ")", target)
            for name, pattern in DEVICE_PATTERNS.items()
        ):
            continue
        if not target or re.match(
            r"[，。！？、；：,.!?;:\s]|(?:这台|那个|这个|同一台|家里的)?"
            r"(?:空调|外壳|热水器|水龙头|门锁|插座|排水管|水管|电路|机壳|面板|设备|它)", target
        ):
            return True
    return False


def assess(asset, symptom, words, today, *, conflict=False, observed_damage=False, onsite_cause=""):
    admitted = admitted_damage(words, asset["device_type_id"] if asset and "device_type_id" in asset.keys() else None)
    observed_external = bool(ONSITE_EXTERNAL.search(onsite_cause)) and not CORRECTION.search(onsite_cause)
    external = admitted or observed_damage or observed_external or symptom in RULES["external_symptoms"]
    contradicted = admitted and (CORRECTION.search(words) or ONSITE_WEAR.search(onsite_cause))
    if conflict or contradicted or (external and not admitted) or symptom == "other":
        return "UNDETERMINED", RULES["uncertain_rule"], "责任证据不足或冲突，需核实"
    if admitted:
        return "RESIDENT", RULES["resident_damage_rule"], "住户陈述本人造成损坏，适用人为损坏排除"
    if (
        asset
        and asset["warranty_coverage"] == "mechanical"
        and asset["warranty_start"] <= today <= asset["warranty_end"]
        and symptom in RULES["covered_symptoms"]
    ):
        return "WARRANTY", RULES["warranty_rule"], "保修有效，故障符合模拟覆盖范围"
    return "PROPERTY", RULES["normal_use_rule"], "按已知故障及现有证据，判断为正常使用损坏"
