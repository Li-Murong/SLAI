from maintenance.ports import MaintenanceRepository
from maintenance.domain.rules import get_troubleshooting_rules
from maintenance.domain.models import Report


class Tools:
    def __init__(self, db: MaintenanceRepository):
        self.db = db
        self.trace: list[dict] = []

    def record(self, name, data=None, error_code=None, message=None):
        result = {"ok": error_code is None, "data": data, "error_code": error_code, "message": message}
        self.trace.append({"tool": name, **result})
        return result

    def get_unit(self, unit_id: str):
        unit = self.db.get_unit(unit_id)
        return self.record("get_unit", unit, None if unit else "UNIT_NOT_FOUND")["data"]

    def room_devices(self, unit_id):
        devices = self.db.room_devices(unit_id)
        return self.record("room_devices", devices)["data"]

    def get_rules(self, report: Report):
        rule, instruction = get_troubleshooting_rules(report.device, report.symptom)
        self.record("get_troubleshooting_rules", {"rule": rule, "instruction": instruction})
        return rule, instruction

    def escalate(self, request_id, rule, report, detail, urgent):
        event_id = self.db.escalate_to_human(request_id, rule, report, detail, urgent)
        self.record("escalate_to_human", {"event_id": event_id, "rule": rule})
        return event_id

    def submit(self, request_id, report, resolved=False, device_id=None, original_text=None):
        ticket, ranked, existing = self.db.create_ticket(request_id, report, resolved, device_id=device_id, original_text=original_text)
        if existing:
            self.record("find_open_tickets", {"ticket_id": ticket["id"]})
        else:
            self.record("create_ticket", {"ticket_id": ticket["id"]})
            if not resolved:
                self.record("rank_candidates", ranked)
                self.record("assign_ticket", {"status": ticket["status"], "reason": ticket["reason"]})
        self.record("get_ticket", ticket)
        return ticket, existing
