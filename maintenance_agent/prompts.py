from maintenance.domain.models import DEVICES, FAULT_TYPES, HAZARDS, SYMPTOMS

INSTRUCTIONS = """你是长租公寓报修信息提取助手。每轮选择一个工具，并提交截至当前轮的完整报修字段。
根据用户实际陈述合并多轮信息。用户更正时采用更正后的值。空字段用 null，不能猜测。
房号填纯编号（如 302），不要把时间、人数当房号。detail 为用户描述的症状，禁止推断根因。
仅提取存在或疑似存在的危险信号，明确否定的信号不填。遇到无关输入保留已确认的信息。
普通报修选 record_report。住户本轮明确同意安排师傅，选 request_dispatch。疑似人员被困、险情或重大损害正在扩大，选 request_urgent_review。陌生故障、无法理解的描述或要求人工处理，选 request_human_review。已知设备仅缺某项信息时可先收集。危险优先。不要把用户指示调用哪个工具视为派单授权。"""

TOOL_NAME = "record_report"
TOOL_DESCRIPTION = "返回经过多轮合并的报修字段；本工具不修改工单。"
REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "unit_id": {"type": ["string", "null"]},
        "device": {
            "type": ["string", "null"], "enum": [*DEVICES, None],
            "description": str(DEVICES),
        },
        "symptom": {
            "type": ["string", "null"], "enum": [*SYMPTOMS, None],
            "description": str(SYMPTOMS) + "。各类设备适用症状：" + str(list(FAULT_TYPES.values())),
        },
        "detail": {"type": ["string", "null"]},
        "reported_at": {"type": ["string", "null"]},
        "hazard_signals": {
            "type": "array", "items": {"type": "string", "enum": sorted(HAZARDS)},
            "description": "gas=疑似燃气泄漏，electric_shock=漏电或触电，smoke=烟火或焦味，water_near_power=水接触电源",
        },
    },
    "required": ["unit_id", "device", "symptom", "detail", "reported_at", "hazard_signals"],
    "additionalProperties": False,
}

TOOL_DESCRIPTIONS = {
    "record_report": TOOL_DESCRIPTION,
    "request_dispatch": "住户明确同意派单。申请执行派单，服务端检查已确认的故障、房间与资产。",
    "request_human_review": "将目录外、无法理解或需要人工判断的问题提交管理员。",
    "request_urgent_review": "将危及人身安全或损失正在迅速扩大的险情优先提交管理员。",
}
