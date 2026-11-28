from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import ceil

from maintenance.domain.rule_config import read_rule

DISPATCH = read_rule("dispatch")
LIVE = ("QUEUED", "RUNNING", "SUSPENDED", "WAITING_CONFIRMATION")


def timestamp(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass
class Job:
    queue_item_id: int
    technician_id: str
    ticket_id: str
    task_type: str
    sequence_number: int
    priority: int
    estimated_minutes: int
    started_at: str | None
    finished_at: str | None
    accumulated_work_seconds: int
    remaining_override_minutes: int | None
    status: str
    updated_at: str
    running_since: str | None
    override_work_seconds: int

    def work_seconds(self, now):
        since = timestamp(self.running_since)
        return self.accumulated_work_seconds + (max(0, int((now - since).total_seconds())) if since else 0)

    def estimate_seconds(self, now):
        elapsed = self.work_seconds(now)
        if self.remaining_override_minutes is not None:
            return self.remaining_override_minutes * 60 - (elapsed - self.override_work_seconds)
        return self.estimated_minutes * 60 - elapsed

    def remaining_seconds(self, now):
        estimate = self.estimate_seconds(now)
        return estimate if estimate > 0 else DISPATCH["overdue_remaining_minutes"] * 60


@dataclass
class Technician:
    technician_id: str
    name: str
    skills: dict
    qualified: bool
    capacity: int
    current_job: Job | None = None
    pending_queue: list[Job] = field(default_factory=list)
    suspended_jobs: list[Job] = field(default_factory=list)

    def can_handle(self, skill, warranty=False):
        credential = self.skills.get(skill)
        if not self.qualified or not credential:
            return False
        required = DISPATCH["required_qualifications"].get(skill, "GENERAL")
        return credential["qualification"] == required and (not warranty or credential["warranty_eligible"])

    def remaining_workload(self, now, priority=0):
        current = self.current_job.remaining_seconds(now) if self.current_job else 0
        return current + sum(
            job.remaining_seconds(now) for job in self.pending_queue if job.priority >= priority
        )

    def predict_start_time(self, now, priority=0):
        return now + timedelta(seconds=self.remaining_workload(now, priority))

    def estimated_available_at(self, now):
        return self.predict_start_time(now)

    def enqueue(self, job):
        self.pending_queue.append(job)
        self.pending_queue.sort(key=lambda task: (-task.priority, task.sequence_number))

    def start_job(self, job, now):
        if (
            self.current_job
            or not self.pending_queue
            or self.pending_queue[0].queue_item_id != job.queue_item_id
        ):
            raise ValueError("请先完成当前任务及排在前面的任务")
        self.pending_queue.pop(0)
        job.status = "RUNNING"
        job.started_at = job.started_at or now.isoformat()
        job.running_since = now.isoformat()
        self.current_job = job

    def finish_job(self, job, now, status="COMPLETED"):
        job.accumulated_work_seconds = job.work_seconds(now)
        job.running_since = None
        job.status = status
        if self.current_job and self.current_job.queue_item_id == job.queue_item_id:
            self.current_job = None
        if status not in LIVE:
            job.finished_at = now.isoformat()
        self.pending_queue = [
            queued for queued in self.pending_queue if queued.queue_item_id != job.queue_item_id
        ]

    def hold_job(self, job, now):
        self.finish_job(job, now, "SUSPENDED")
        self.suspended_jobs.append(job)

    def resume_job(self, job):
        job.status = "QUEUED"
        self.suspended_jobs = [
            suspended for suspended in self.suspended_jobs if suspended.queue_item_id != job.queue_item_id
        ]
        self.enqueue(job)

    def update_remaining_duration(self, job, minutes, now):
        job.override_work_seconds = job.work_seconds(now)
        job.remaining_override_minutes = minutes

    def recalculate_queue(self, now):
        cursor = now
        result = []
        for job in (
            ([self.current_job] if self.current_job else []) + self.pending_queue + self.suspended_jobs
        ):
            entry = vars(job).copy()
            remaining = job.remaining_seconds(now)
            entry.update(
                remaining_minutes=ceil(remaining / 60),
                overdue=job.status == "RUNNING"
                and (job.estimate_seconds(now) <= 0 or job.work_seconds(now) >= job.estimated_minutes * 60),
            )
            if job.status in {"RUNNING", "QUEUED"}:
                entry.update(
                    estimated_start_at=(
                        timestamp(job.started_at) if job.status == "RUNNING" else cursor
                    ).isoformat(),
                    wait_minutes=ceil((cursor - now).total_seconds() / 60),
                )
                cursor += timedelta(seconds=remaining)
                entry["estimated_finish_at"] = cursor.isoformat()
            result.append(entry)
        return result
