STATUSES = {
    "COLLECTING": "收集报修信息", "SELF_SERVICE": "客户自处理", "AWAITING_ESTIMATE_CONFIRMATION": "待预估费用确认",
    "INCIDENT_PENDING": "等待群体事件处理", "DIAGNOSING": "现场诊断中", "AWAITING_ACTUAL_CONFIRMATION": "待实际费用确认",
    "AWAITING_ADMIN_CONFIRMATION": "待管理员复核结果",
    "RETURN_REVIEWING": "退单复判中",
    "AWAITING_REVIEW": "待人工派单", "UNASSIGNED": "待派单", "PENDING_ACCEPTANCE": "待接单", "ACCEPTED": "待上门",
    "ON_HOLD": "已挂起", "IN_PROGRESS": "维修中", "RESOLVED": "已完成", "CANCELLED": "已完成",
}

RETURN_REASONS = {"misclassified": "故障识别错误", "outside_skill": "超出维修能力", "other": "其他原因"}

RETURNABLE_STATUSES = frozenset({
    "PENDING_ACCEPTANCE", "ACCEPTED", "DIAGNOSING", "IN_PROGRESS", "ON_HOLD",
    "AWAITING_ACTUAL_CONFIRMATION", "AWAITING_REVIEW",
})
