"""Deterministic worker for local development without Docker or GPU hardware."""

import hashlib
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .task_models import TaskAttempt, TaskEnvironment
from .task_scheduler import State, Stop, finish_attempt, lock_node, record_log, request_stop, schedule

LEASE = timedelta(seconds=10)
STOP_GRACE = timedelta(seconds=10)
MOCK_STEPS = 10
CHECKPOINT_EVERY = 3


@dataclass(frozen=True)
class MockConfig:
    gpu_count: int = 2
    cpus: int = 8
    ram_mib: int = 16_384
    ram_free_mib: int | None = None
    load: float = 0.2
    cpu_threshold: float = 0.7
    checkpoint_delay: int = 0
    fail_jobs: bool = False
    fail_builds: bool = False
    ports: range = range(45_000, 46_000)
    unavailable_devices: tuple = ()

    @property
    def devices(self):
        return [f"mock-{index}" for index in range(self.gpu_count)]

    def metrics(self, attempts=()):
        occupied = {device: attempt for attempt in attempts for device in attempt.gpu_ids}
        free_mib = self.ram_free_mib
        if free_mib is None:
            free_mib = max(0, self.ram_mib - sum(attempt.job.ram_mib for attempt in attempts))
        return {
            "mock": True,
            "cpus": self.cpus,
            "cpu_percent": min(100, self.load / self.cpus * 100),
            "load": [self.load] * 3,
            "ram_total_mib": self.ram_mib,
            "ram_free_mib": free_mib,
            "disks": [
                {"name": "Работа и чекпоинты", "used_gib": 24, "total_gib": 120},
                {"name": "Веса и датасеты", "used_gib": 200, "total_gib": 1000},
            ],
            "gpus": [
                {"id": device, "name": f"Тестовая GPU {index + 1}", "usage": 74 if device in occupied else 0,
                 "used_mib": 8192 if device in occupied else 0, "total_mib": 16_384,
                 "healthy": device not in self.unavailable_devices}
                for index, device in enumerate(self.devices)
            ],
        }


def build_environment(config):
    if settings.VOLUME_COMPUTE_HOST:
        return
    environment = TaskEnvironment.objects.filter(state=TaskEnvironment.State.PENDING).order_by("created_at").first()
    if environment is None:
        return
    if config.fail_builds:
        environment.state = TaskEnvironment.State.FAILED
        environment.build_log = "Тестовая ошибка сборки."
    else:
        recipe = "\n".join((environment.base_image, environment.source_type, environment.source))
        environment.image_id = "mock-" + hashlib.sha256(recipe.encode()).hexdigest()
        environment.state = TaskEnvironment.State.READY
        environment.build_log = "Тестовая сборка завершена. Docker не запускался."
    environment.save(update_fields=("image_id", "state", "build_log"))


def stop_mock(attempt, now, config):
    job = attempt.job
    elapsed = now - attempt.stop_requested_at
    if attempt.stop_reason == Stop.PREEMPT:
        if elapsed < STOP_GRACE and elapsed < timedelta(seconds=config.checkpoint_delay):
            return
        if elapsed < STOP_GRACE:
            job.checkpoint = attempt.mock_step
        if job.checkpoint:
            finish_attempt(attempt, now, State.QUEUED, "Вытеснена. Продолжится с чекпоинта.",
                           143 if elapsed < STOP_GRACE else 137)
        else:
            finish_attempt(attempt, now, State.INTERRUPTED, "Остановлена без готового чекпоинта.", 137)
    elif attempt.stop_reason == Stop.CANCEL:
        finish_attempt(attempt, now, State.CANCELLED, "Отменена пользователем.", 143)
    elif attempt.stop_reason == Stop.QUOTA:
        finish_attempt(attempt, now, State.INTERRUPTED, "Исчерпаны GPU-часы месяца.", 124)
    else:
        finish_attempt(attempt, now, State.INTERRUPTED, "Истекло максимальное время работы.", 124)


def advance_mock(attempt, now, config):
    job = attempt.job
    if attempt.stop_reason:
        stop_mock(attempt, now, config)
        return
    if now >= attempt.deadline:
        request_stop(attempt, Stop.TIMEOUT, now)
        stop_mock(attempt, now, config)
        return
    if any(device not in config.devices or device in config.unavailable_devices for device in attempt.gpu_ids):
        finish_attempt(attempt, now, State.INTERRUPTED, "Выделенная GPU недоступна.", 1)
        return
    if config.fail_jobs:
        finish_attempt(attempt, now, State.FAILED, "Тестовый контейнер завершился с ошибкой.", 1)
        return

    attempt.mock_step += 1
    record_log(attempt, f"Шаг {attempt.mock_step} обработан.")
    record_log(attempt, f'PROGRESS {{"done": {attempt.mock_step}, "total": {MOCK_STEPS}}}')
    attempt.save(update_fields=("mock_step", "log", "progress_done", "progress_total"))
    if job.resumable and attempt.mock_step % CHECKPOINT_EVERY == 0:
        job.checkpoint = attempt.mock_step
        job.save(update_fields=("checkpoint",))
    if attempt.mock_step == MOCK_STEPS:
        job.result = {"mock": True, "steps": MOCK_STEPS}
        finish_attempt(attempt, now, State.DONE, "Тестовая задача завершена.", 0)


@transaction.atomic
def tick(worker_id: UUID, config: MockConfig, *, now=None):
    now = (now or timezone.now()).replace(microsecond=0)
    node = lock_node()
    if node.worker_id != worker_id and node.lease_until and node.lease_until > now:
        return False

    # A mock has no external process. The new lease holder continues the persisted attempt.
    active = list(TaskAttempt.objects.filter(finished_at__isnull=True).select_related("job"))
    if any(attempt.runtime != TaskAttempt.Runtime.MOCK for attempt in active):
        return False
    if node.worker_id != worker_id:
        TaskAttempt.objects.filter(finished_at__isnull=True).update(worker_id=worker_id)
    build_environment(config)
    for attempt in active:
        advance_mock(attempt, now, config)

    active = list(TaskAttempt.objects.filter(finished_at__isnull=True).select_related("job"))
    metrics = config.metrics(active)
    devices = [device for device in config.devices if device not in config.unavailable_devices]
    schedule(worker_id, now, metrics, devices, config.cpu_threshold, config.ports)
    active = list(TaskAttempt.objects.filter(finished_at__isnull=True).select_related("job"))
    node.worker_id = worker_id
    node.lease_until = now + LEASE
    node.updated_at = now
    node.metrics = config.metrics(active)
    node.save(update_fields=("worker_id", "lease_until", "updated_at", "metrics"))
    return True


@transaction.atomic
def release(worker_id: UUID):
    node = lock_node()
    if node.worker_id == worker_id:
        node.lease_until = None
        node.save(update_fields=("lease_until",))
