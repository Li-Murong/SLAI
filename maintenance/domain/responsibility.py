import re

from maintenance.domain.rule_config import read_rule

RULES = read_rule("responsibility")
RESPONSIBILITIES = {"PROPERTY", "RESIDENT", "WARRANTY", "UNDETERMINED"}
ADMISSION = re.compile(RULES["resident_admission_pattern"])
CORRECTION = re.compile(RULES["contradiction_pattern"])
ONSITE_EXTERNAL = re.compile(RULES["onsite_external_pattern"])
ONSITE_WEAR = re.compile(RULES["onsite_wear_pattern"])


def assess(asset, symptom, words, today, *, conflict=False, observed_damage=False, onsite_cause=""):
    admitted = bool(ADMISSION.search(words))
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
