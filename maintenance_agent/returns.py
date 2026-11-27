"""Reassess an automatic assignment against the resident's words and the technician's feedback."""
from maintenance.domain.constants import RETURN_REASONS
from maintenance.domain.errors import ModelError
from maintenance.domain.models import FAULT_TYPES
from maintenance.domain.rules import detect_hazard


def return_ticket(db, agent, ticket, technician_id, actor_id, reason, note):
    if not isinstance(reason, str) or reason not in RETURN_REASONS:
        raise ValueError("请选择有效的退回原因")
    if ticket["manual_dispatch"]:
        raise ValueError("人工派单不能退回")
    if not technician_id or ticket["assignee"] != technician_id or ticket["status"] not in {
        "PENDING_ACCEPTANCE", "ACCEPTED", "IN_PROGRESS", "ON_HOLD"
    }:
        raise ValueError("该工单当前不可退回")
    source = ticket["original_text"] or ticket["detail"] or ""
    feedback = f"维修工退回原因：{RETURN_REASONS[reason]}。现场补充：{note or '无'}"
    urgent = bool(detect_hazard(source) or detect_hazard(note))
    report = None
    if ticket["return_count"] >= 1:
        review = "累计退回两次，需管理员派单"
    elif urgent:
        review = "退单反馈涉及安全风险"
    else:
        messages = [
            {"role": "system", "content": "本轮处理维修工退回的已确认工单。结合住户原话和现场观察，"
             "以具体事实纠正原分类。现场已定位到目录内故障时调用 record_report 返回修正分类；"
             "专业不匹配本身不需要请管理员判断。仅当证据不足或出现危险时选相应复核工具。"
             "必须返回完整工具参数，未提及的时间填 null。"},
            {"role": "user", "content": f"房号：{ticket['unit_id']}。原分类：{ticket['device']} / {ticket['symptom']}。"},
            {"role": "user", "content": ("住户原话：" if ticket["original_text"] else "历史报修摘要：") + source},
            {"role": "user", "content": feedback},
        ]
        try:
            report = agent.extract(messages)
            urgent = bool(report.requested_tool == "request_urgent_review" or detect_hazard(note, report))
            category = (report.device, report.symptom)
            if urgent or report.requested_tool == "request_human_review":
                review = "智能体建议人工复核"
            elif "other" in category or category not in FAULT_TYPES.values():
                review = "退单后仍无法确定故障类型"
            elif not any(asset["device_type_id"] == report.device for asset in db.room_devices(ticket["unit_id"])):
                review = "复判涉及未登记的设备"
            elif reason == "misclassified" and category == (ticket["device"], ticket["symptom"]):
                review = "智能体与维修工对故障分类的判断不一致"
            else:
                review = None
        except ModelError:
            review = "智能体未能完成退单复判"
    return db.apply_return(ticket, technician_id, actor_id, reason, note, report, review, urgent)
