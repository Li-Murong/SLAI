import re
from dataclasses import replace

from maintenance.domain.models import Report


DEVICES = {
    "water_heater": "热水器",
    "air_conditioner": "空调",
    "plumbing": "水管|水龙头|下水|马桶|排水|洗手池|停水|没水",
    "electrical": "电灯|灯不亮|停电|插座|跳闸|电气|漏电",
    "lock": "门锁|门打不开",
}
SYMPTOMS = {
    "outage": "整屋停电|全屋停电|全屋没电|所有插座.*没电|整栋.*停电",
    "no_water": "停水|全屋没水|整屋没水|所有水龙头.*没水",
    "electric_risk": "漏电|触电",
    "not_cooling": "不制冷|不凉",
    "not_heating": "不加热|不出热水|水不热",
    "leak": "漏水|滴水",
    "blocked": "堵|不下水",
    "tap_damage": "水龙头.*(?:坏|断|松)",
    "damage": "外壳.*(?:坏|破|裂)|(?:摔|砸|撞)坏|外力损坏",
    "low_battery": "电量不足|电池没电",
    "recognition": "识别失败|识别不了",
    "no_power": "无电|没电|不亮|停电|跳闸|无法启动|开不了机",
    "jammed": "卡住|打不开",
}


class DemoAgent:
    def extract(self, messages):
        report = Report()
        for message in messages:
            if message["role"] != "user":
                continue
            text = message["content"]
            unit = re.search(r"([A-Za-z0-9-]+)\s*房", text)
            if unit:
                report = replace(report, unit_id=unit[1])
            device = next((key for key, pattern in DEVICES.items() if re.search(pattern, text)), None)
            symptom = next((key for key, pattern in SYMPTOMS.items() if re.search(pattern, text)), None)
            if device:
                report = replace(
                    report,
                    device=device,
                    symptom=symptom or (report.symptom if device == report.device else None),
                )
            elif symptom:
                report = replace(report, symptom=symptom)
            report = replace(report, detail=text[:200])
        text = messages[-1]["content"]
        if re.search("被困|救命|水淹到|水漫到", text):
            return replace(report, requested_tool="request_urgent_review")
        if re.search("窗帘|电视|洗衣机|冰箱", text) and not report.device:
            return replace(report, device="other", symptom="other")
        scope = "UNIT" if report.symptom in {"outage", "no_water"} else "DEVICE"
        return replace(report, analysis={"incident_scope": scope})
