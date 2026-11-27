import re
from dataclasses import replace

from maintenance.domain.models import Report


class DemoAgent:
    """Explicitly labelled offline parser; real models still use the original Agent."""
    def extract(self, messages):
        report = Report()
        for message in messages:
            text = message["content"]
            unit = re.search(r"([A-Za-z0-9-]+)\s*房", text)
            if unit:
                report = replace(report, unit_id=unit[1])
            for device, pattern in {
                "air_conditioner": "空调", "plumbing": "水管|水龙头|下水|马桶|排水|洗手池",
                "electrical": "电灯|灯不亮|停电|插座|跳闸|电气", "lock": "门锁|门打不开",
            }.items():
                if re.search(pattern, text):
                    report = replace(report, device=device)
                    break
            for symptom, pattern in {
                "not_cooling": "不制冷|不凉", "leak": "漏水|滴水", "blocked": "堵|不下水",
                "no_power": "无电|没电|不亮|停电|跳闸", "jammed": "卡住|打不开",
            }.items():
                if re.search(pattern, text):
                    report = replace(report, symptom=symptom)
                    break
            report = replace(report, detail=text[:200])
        if re.search("被困|救命|水淹到|水漫到", messages[-1]["content"]):
            report = replace(report, requested_tool="request_urgent_review")
        return report

