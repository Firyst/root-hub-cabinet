"""Admission, reservations and completion for the task queue."""

import json
import re
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .task_models import TaskAttempt, TaskCharge, TaskJob, TaskNode, TaskQuota

State = TaskJob.State
Priority = TaskJob.Priority
Stop = TaskAttempt.Stop
LOG_LIMIT = 16_384
PROGRESS_PREFIX = "PROGRESS "


def lock_node():
    node, _ = TaskNode.objects.select_for_update().get_or_create(pk=1)
    return node


def worker_capacity():
    """(logical CPUs, RAM MiB) the worker offers to tasks as it reports them; None without a report.

    The scheduler admits a task by these numbers, and the worker refuses a container above them.
    """
    node = TaskNode.objects.filter(pk=1).first()
    metrics = node.metrics if node else None
    if metrics and metrics.get("cpus") and metrics.get("ram_total_mib"):
        return metrics["cpus"], metrics["ram_total_mib"]
    return None


def month_start(moment):
    return timezone.localtime(moment, timezone.get_default_timezone()).date().replace(day=1)


def next_month(period):
    return (period.replace(day=28) + timedelta(days=4)).replace(day=1)


def monthly_seconds(start, end, cards):
    while cards and start < end:
        period = month_start(start)
        boundary = datetime.combine(next_month(period), datetime.min.time(), tzinfo=timezone.get_default_timezone())
        # Keep arithmetic on the original timeline, including in time zones with DST.
        boundary = boundary.astimezone(start.tzinfo)
        until = min(end, boundary)
        yield period, int((until - start).total_seconds()) * cards
        start = until


def monthly_limit(owner_id):
    hours = TaskQuota.objects.filter(owner_id=owner_id).values_list("monthly_gpu_hours", flat=True).first()
    return (hours or 0) * 3600


def quota_totals(owner_id, period):
    return TaskCharge.objects.filter(owner_id=owner_id, period=period).aggregate(
        used=Sum("used_seconds", default=0), reserved=Sum("reserved_seconds", default=0),
    )


def quota_status(owner_id, now):
    period = month_start(now)
    limit = monthly_limit(owner_id)
    totals = quota_totals(owner_id, period)
    return {
        "limit": limit, **totals, "available": max(0, limit - totals["used"] - totals["reserved"]),
        "renews": next_month(period),
    }


def can_reserve(job, start, deadline):
    if not job.gpu_count:
        return True
    limit = monthly_limit(job.owner_id)
    if job.billing == TaskJob.Billing.USAGE:
        # A usage-billed task reserves nothing upfront: the gateway reports its work as it goes.
        totals = quota_totals(job.owner_id, month_start(start))
        return totals["used"] + totals["reserved"] < limit
    for period, seconds in monthly_seconds(start, deadline, job.gpu_count):
        totals = quota_totals(job.owner_id, period)
        if totals["used"] + totals["reserved"] + seconds > limit:
            return False
    return True


def record_log(attempt, line):
    if len(line) <= 1024 and line.startswith(PROGRESS_PREFIX):
        try:
            event = json.loads(line[len(PROGRESS_PREFIX):])
        except (ValueError, RecursionError):
            event = None
        if isinstance(event, dict):
            done, total = event.get("done"), event.get("total")
            if type(done) is int and type(total) is int and 0 <= done <= total <= 2_147_483_647 and total:
                attempt.progress_done = done
                attempt.progress_total = total
                return
    attempt.log = (attempt.log + line[-LOG_LIMIT:].rstrip("\r\n") + "\n")[-LOG_LIMIT:]


def is_local_image(value):
    return re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def start_attempt(job, worker_id, now, deadline, devices, port, runtime, boot_id=""):
    attempt = TaskAttempt(
        job=job, worker_id=worker_id, gpu_ids=devices, host_port=port, started_at=now, deadline=deadline,
        mock_step=job.checkpoint, runtime=runtime, compute_boot_id=boot_id,
    )
    if runtime == TaskAttempt.Runtime.MOCK:
        attempt.container_id = f"mock-{attempt.pk}"
        record_log(attempt, "Тестовый контейнер запущен.")
        if port is not None:
            record_log(attempt, f"Тестовый проброс {port}/{job.protocol} → {job.container_port}.")
    attempt.save(force_insert=True)
    if job.billing == TaskJob.Billing.WALL:
        TaskCharge.objects.bulk_create([
            TaskCharge(attempt=attempt, period=period, owner_id=job.owner_id, reserved_seconds=seconds)
            for period, seconds in monthly_seconds(now, deadline, len(devices))
        ])
    job.state = State.RUNNING
    job.wait_reason = ""
    job.outcome = ""
    job.save(update_fields=("state", "wait_reason", "outcome"))
    return attempt


def finish_attempt(attempt, now, state, reason, exit_code):
    from .task_connections import release_connections
    job = attempt.job
    if state != State.QUEUED:
        release_connections(job)
    else:
        job.connections.filter(released=False, domain="").update(status="queued")
    attempt.finished_at = now
    attempt.exit_code = exit_code
    attempt.outcome = reason
    record_log(attempt, reason)
    attempt.save(update_fields=("finished_at", "exit_code", "outcome", "log", "mock_step"))
    attempt.charges.update(reserved_seconds=0)
    if job.billing == TaskJob.Billing.USAGE:
        from .model_service import close_usage_window
        close_usage_window(attempt, now)  # the time since the last gateway report bills as idle
    else:
        for period, seconds in monthly_seconds(attempt.started_at, now, len(attempt.gpu_ids)):
            TaskCharge.objects.update_or_create(
                attempt=attempt, period=period, owner_id=job.owner_id, defaults={"used_seconds": seconds})
    job.state = state
    job.outcome = reason
    job.finished_at = None if state == State.QUEUED else now
    job.save(update_fields=("state", "outcome", "finished_at", "result", "checkpoint"))


def request_stop(attempt, reason, now):
    if attempt.stop_reason == reason:
        return
    attempt.stop_reason = reason
    attempt.stop_requested_at = now
    attempt.save(update_fields=("stop_reason", "stop_requested_at"))
    attempt.job.state = State.STOPPING
    attempt.job.save(update_fields=("state",))


@transaction.atomic
def cancel_job(job_id, *, now=None):
    lock_node()
    now = now or timezone.now()
    job = TaskJob.objects.get(pk=job_id)
    if job.state == State.QUEUED:
        from .task_connections import release_connections
        release_connections(job)
        job.state = State.CANCELLED
        job.finished_at = now
        job.wait_reason = ""
        job.outcome = "Отменена пользователем."
        job.save(update_fields=("state", "finished_at", "wait_reason", "outcome"))
        return True
    if job.state in (State.RUNNING, State.STOPPING):
        attempt = job.attempts.get(finished_at__isnull=True)
        request_stop(attempt, Stop.CANCEL, now)
        return True
    return False


def wait_for(job, reason):
    if job.wait_reason != reason:
        job.wait_reason = reason
        job.save(update_fields=("wait_reason",))


def available_devices(attempts, devices):
    occupied = {device for attempt in attempts for device in attempt.gpu_ids}
    return [device for device in devices if device not in occupied]


def resources_fit(job, attempts, metrics):
    return (
        job.vcpus + sum(attempt.job.vcpus for attempt in attempts) <= metrics["cpus"]
        and job.ram_mib + sum(attempt.job.ram_mib for attempt in attempts) <= metrics["ram_total_mib"]
        and job.ram_mib <= metrics["ram_free_mib"]
    )


def preempt_for(job, attempts, metrics, devices, now):
    if job.priority != Priority.URGENT or not job.gpu_count:
        return False
    still_running = [attempt for attempt in attempts if not attempt.stop_reason]

    def fits(remaining):
        return resources_fit(job, remaining, metrics) and len(available_devices(remaining, devices)) >= job.gpu_count

    if len(still_running) != len(attempts) and fits(still_running):
        return True
    victims = []
    # Free resources from background jobs first, then from ordinary jobs.
    candidates = sorted(reversed(still_running), key=lambda attempt: attempt.job.priority, reverse=True)
    for attempt in candidates:
        if (attempt.job.priority > job.priority and attempt.job.resumable and attempt.gpu_ids
                and not attempt.job.ssh_login and attempt.deadline > now):
            victims.append(attempt)
            remaining = [item for item in still_running if item not in victims]
            if fits(remaining):
                for victim in victims:
                    request_stop(victim, Stop.PREEMPT, now)
                return True
    return False


def schedule(worker_id, now, metrics, devices, cpu_threshold, ports, *, runtime=TaskAttempt.Runtime.MOCK):
    attempts = list(TaskAttempt.objects.filter(finished_at__isnull=True).select_related("job").order_by("started_at", "pk"))
    reserved_devices = set()
    admission_metrics = metrics.copy()
    queued = list(TaskJob.objects.filter(state=State.QUEUED).order_by("priority", "created_at", "pk"))
    for job in queued:
        if runtime != TaskAttempt.Runtime.COMPUTE and job.connections.exists():
            wait_for(job, "Для подключений нужен Compute.")
            continue
        if runtime != TaskAttempt.Runtime.MOCK:
            if (job.gpu_count and runtime != TaskAttempt.Runtime.COMPUTE) or job.container_port is not None:
                wait_for(job, "Для задачи нужен воркер с GPU или поддержкой проброса портов.")
                continue
            if job.volume_links.exclude(volume__on_compute=runtime == TaskAttempt.Runtime.COMPUTE).exists():
                wait_for(job, "Выбранные тома недоступны на этом исполнителе.")
                continue
            if not is_local_image(job.image_id):
                wait_for(job, "Для воркера нужен зарегистрированный локальный образ.")
                continue
        elif is_local_image(job.image_id):
            wait_for(job, "Для задачи нужен реальный CPU-воркер.")
            continue
        deadline = now + timedelta(minutes=job.max_minutes)
        if not can_reserve(job, now, deadline):
            wait_for(job, "Недостаточно GPU-часов для указанного времени работы.")
            continue
        if len(devices) < job.gpu_count:
            wait_for(job, "Недостаточно доступных карт на воркере.")
            continue
        if not job.gpu_count and metrics["load"][0] / metrics["cpus"] >= cpu_threshold:
            wait_for(job, "Высокая нагрузка CPU.")
            continue
        port = None
        if job.container_port is not None:
            occupied = {attempt.host_port for attempt in attempts}
            port = next((candidate for candidate in ports if candidate not in occupied), None)
            if port is None:
                wait_for(job, "Ожидает свободный внешний порт.")
                continue
        free = available_devices(attempts, devices)
        available = [device for device in free if device not in reserved_devices]
        if len(available) < job.gpu_count or not resources_fit(job, attempts, admission_metrics):
            wait_for(job, "Освобождаем ресурсы." if preempt_for(job, attempts, admission_metrics, devices, now) else
                     "Ожидает свободные GPU, CPU или RAM.")
            if len(available) < job.gpu_count:
                reserved_devices.update(available)
            continue
        boot_id = metrics.get("boot_id", "") if runtime == TaskAttempt.Runtime.COMPUTE else ""
        attempts.append(start_attempt(job, worker_id, now, deadline, available[:job.gpu_count], port, runtime, boot_id))
        admission_metrics["ram_free_mib"] -= job.ram_mib
