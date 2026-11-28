from maintenance.domain.technician import DISPATCH


def rank_candidates(technicians, device, now, excluded, *, priority=0, warranty=False):
    candidates = []
    for person in technicians:
        if person.technician_id in excluded or not person.can_handle(device, warranty):
            continue
        if DISPATCH["enforce_backlog_capacity"] and len(person.pending_queue) >= person.capacity:
            continue
        wait = person.remaining_workload(now, priority)
        candidates.append({"id": person.technician_id, "name": person.name, "wait_seconds": wait})
    return sorted(candidates, key=lambda person: (person["wait_seconds"], person["id"]))
