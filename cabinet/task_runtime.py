"""Local CPU container runtime. The database reserves resources before a container is created."""

import json
import os
import shutil
import subprocess
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .task_models import TaskAttempt
from .task_scheduler import State, Stop, finish_attempt, lock_node, record_log, request_stop, schedule
from .task_volumes import volume_path

ATTEMPT_LABEL = "org.roothub.task.attempt"
STOP_GRACE = timedelta(minutes=3)
CPU_LEASE = timedelta(seconds=45)


class RuntimeUnavailable(Exception):
    pass


class InvalidContainer(Exception):
    pass


class ContainerEngine:
    def __init__(self, name):
        self.name = name

    def run(self, *args):
        try:
            return subprocess.run([self.name, *args], capture_output=True, text=True, errors="replace", timeout=8)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeUnavailable(str(error)) from error

    def require(self, *args):
        result = self.run(*args)
        if result.returncode:
            raise RuntimeUnavailable(result.stderr.strip()[-1500:])
        return result.stdout

    def image_id(self, image):
        result = self.require("image", "inspect", "--format", "{{.Id}}", image).strip()
        return result if result.startswith("sha256:") else f"sha256:{result}"

    def inspect(self, attempt):
        name = container_name(attempt)
        result = self.run("container", "inspect", name)
        if result.returncode:
            error = result.stderr.strip()
            if any(message in error.lower() for message in ("no such", "no container with", "does not exist")):
                return None
            raise RuntimeUnavailable(error[-1500:])
        try:
            container, = json.loads(result.stdout)
        except (ValueError, TypeError) as error:
            raise RuntimeUnavailable("Движок вернул некорректное состояние контейнера.") from error
        if (container.get("Config", {}).get("Labels") or {}).get(ATTEMPT_LABEL) != str(attempt.pk):
            raise RuntimeUnavailable("Имя контейнера занято другим процессом.")
        return container

    def create(self, attempt):
        job = attempt.job
        if job.assets:
            raise InvalidContainer("Загруженные скрипты запускаются на Compute.")
        args = [
            "create", "--name", container_name(attempt), "--label", f"{ATTEMPT_LABEL}={attempt.pk}",
            "--pull=never", "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m", "--pids-limit=128",
            "--cpus", str(job.vcpus), "--memory", f"{job.ram_mib}m",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--log-driver", "k8s-file" if self.name == TaskAttempt.Runtime.PODMAN else "json-file",
            "--log-opt", "max-size=256k",
        ]
        if self.name == TaskAttempt.Runtime.PODMAN:
            args.append("--userns=keep-id")
        for link in job.volume_links.select_related("volume"):
            if link.volume.on_compute:
                raise InvalidContainer("Для этого тома требуется удалённый исполнитель.")
            path = volume_path(link.volume)
            if path.is_symlink() or not path.is_dir():
                raise InvalidContainer(f"Том «{link.volume.name}» недоступен.")
            if any(character in str(path) for character in (",", '"', "\n", "\r")):
                raise InvalidContainer("Некорректный путь к хранилищу томов.")
            mount = f"type=bind,source={path},target={link.volume.mount_path}"
            args.extend(("--mount", f"{mount},readonly" if link.read_only else mount))
        result = self.run(*args, job.image_id, *job.argv)
        if result.returncode:
            container = self.inspect(attempt)
            if container is None:
                raise InvalidContainer(result.stderr.strip()[-1500:] or "Контейнер не создан.")
            return container["Id"]
        return result.stdout.strip()

    def capture(self, attempt):
        result = self.run("container", "logs", "--tail=200", container_name(attempt))
        if result.returncode:
            raise RuntimeUnavailable(result.stderr.strip()[-1500:])
        # The CLI keeps stderr separate from stdout. Both streams are included.
        attempt.log = ""
        for line in (*result.stdout.splitlines(), *result.stderr.splitlines()):
            record_log(attempt, line.replace("\x00", "�"))


def container_name(attempt):
    return f"root-hub-task-{attempt.pk}"


def cpu_metrics():
    memory = {}
    with open("/proc/meminfo", encoding="ascii") as source:
        for line in source:
            label, _, value = line.partition(":")
            if label in ("MemTotal", "MemAvailable"):
                memory[label] = int(value.split()[0]) // 1024
    disks = []
    for name, root in (
        ("Надёжное хранилище", settings.TASK_VOLUME_RELIABLE_ROOT),
        ("Веса и датасеты", settings.TASK_VOLUME_BULK_ROOT),
    ):
        try:
            capacity = shutil.disk_usage(root)
        except OSError:
            continue
        disks.append({"name": name, "used_gib": capacity.used / 1024**3, "total_gib": capacity.total / 1024**3})
    return {
        "mock": False, "cpus": len(os.sched_getaffinity(0)), "cpu_percent": None, "load": os.getloadavg(),
        "ram_total_mib": memory["MemTotal"], "ram_free_mib": memory["MemAvailable"], "disks": disks, "gpus": [],
    }


@transaction.atomic
def claim_cpu(worker_id, runtime, metrics, threshold):
    now = timezone.now()
    node = lock_node()
    if node.worker_id != worker_id and node.lease_until and node.lease_until > now:
        return False
    active = TaskAttempt.objects.filter(finished_at__isnull=True)
    if active.exclude(runtime=runtime).exists():
        return False
    active.update(worker_id=worker_id)
    devices = metrics.get("gpu_devices", []) if runtime == TaskAttempt.Runtime.COMPUTE else []
    boot_id = metrics.get("boot_id") if runtime == TaskAttempt.Runtime.COMPUTE else None
    # Reconcile the previous boot before admitting new work or selecting victims.
    if not boot_id or not active.exclude(compute_boot_id__in=("", boot_id)).exists():
        schedule(worker_id, now, metrics, devices, threshold, (), runtime=runtime)
    node.worker_id = worker_id
    node.lease_until = now + CPU_LEASE
    node.updated_at = now
    node.metrics = metrics
    node.save(update_fields=("worker_id", "lease_until", "updated_at", "metrics"))
    return True


def container_failure(container):
    state = container["State"]
    code = state["ExitCode"]
    if state.get("OOMKilled") is True:
        return "Недостаточно оперативной памяти (OOM). Увеличьте лимит RAM или уменьшите число параллельных процессов."
    if container.get("RootHubFailure"):
        return container["RootHubFailure"][:160]
    error = state.get("Error") or ""
    if "no space left on device" in error.lower():
        return "Закончилось свободное место на диске. Проверьте доступный объём хранилища."
    if error:
        return f"Ошибка контейнера: {error}"[:160]
    if state.get("Status") == "dead" and not code:
        return "Контейнер аварийно остановлен. Подробности доступны в системном журнале Compute."
    reasons = {
        125: "Ошибка запуска контейнера (код 125). Проверьте образ, команду и параметры запуска.",
        126: "Команда найдена, но не может быть выполнена (код 126). Проверьте права и формат файла.",
        127: "Команда или интерпретатор не найдены (код 127). Проверьте путь и установленные зависимости.",
        132: "Процесс завершился из-за недопустимой инструкции (SIGILL). Проверьте совместимость программы с CPU.",
        134: "Процесс аварийно завершился (SIGABRT). Подробности могут быть в журнале задачи.",
        137: "Процесс принудительно завершён (SIGKILL). Проверьте системные лимиты и журнал задачи.",
        139: "Аварийный доступ к памяти (SIGSEGV). Проверьте программу и её зависимости.",
        143: "Процесс завершён сигналом SIGTERM.",
    }
    if code in reasons:
        return reasons[code]
    if container.get("RootHubPidsLimit"):
        return f"Код {code}: во время работы достигнут лимит процессов/потоков. Уменьшите число параллельных воркеров."
    return f"Программа или контейнер завершились с кодом {code}. Проверьте последние строки журнала задачи."


def observe_attempt(engine, attempt, now, rebooted=False):
    container = engine.inspect(attempt)
    status = container["State"]["Status"] if container else None
    if rebooted and status in (None, "created", "configured", "stopped", "exited", "dead"):
        if attempt.stop_reason in (Stop.CANCEL, Stop.TIMEOUT, Stop.QUOTA):
            return stopped_result(attempt)
        if attempt.job.resumable and not attempt.job.ssh_login:
            return State.QUEUED, "Compute перезагружен. Задача возвращена в очередь.", None
        return State.INTERRUPTED, "Compute перезагружен.", None
    if container is None:
        if attempt.container_id:
            return State.INTERRUPTED, "Контейнер больше не найден.", None
        if attempt.stop_reason:
            return stopped_result(attempt)
        attempt.container_id = engine.create(attempt)
        # The deterministic name also allows recovery if the process dies during create.
        attempt.save(update_fields=("container_id",))
        container = engine.inspect(attempt)
        if container is None:
            return State.INTERRUPTED, "Контейнер исчез после создания.", None
    status = container["State"]["Status"]
    if not attempt.container_id:
        attempt.container_id = container["Id"]
        attempt.save(update_fields=("container_id",))
    if status in ("created", "configured"):
        if attempt.stop_reason:
            return stopped_result(attempt)
        try:
            engine.require("container", "start", container_name(attempt))
        except RuntimeUnavailable as error:
            observed = engine.inspect(attempt)
            if observed and observed["State"]["Status"] in ("created", "configured"):
                return State.FAILED, f"Запуск контейнера не удался. {str(error)[:115]}", None
            raise
        return None
    terminal = status in ("exited", "stopped", "dead")
    captured = False
    try:
        engine.capture(attempt)
        captured = True
    except RuntimeUnavailable:
        if not terminal and not attempt.stop_reason:
            raise
        record_log(attempt, "Получить последние строки лога контейнера не удалось.")
    attempt.save(update_fields=("log", "progress_done", "progress_total"))
    if terminal:
        code = container["State"]["ExitCode"]
        if attempt.runtime == TaskAttempt.Runtime.COMPUTE and container.get("RootHubProtection"):
            return State.FAILED, container["RootHubProtection"][:160], code
        if attempt.stop_reason:
            return stopped_result(attempt, code, captured)
        if (code or status == "dead" or container["State"].get("Error")
                or container["State"].get("OOMKilled") is True or container.get("RootHubFailure")):
            return State.FAILED, container_failure(container), code
        attempt.job.result = {"exit_code": 0, "message": "Файлы сохранены в выбранных томах."}
        return State.DONE, "Контейнер завершился успешно.", code
    if attempt.stop_reason:
        if not attempt.runtime_stop_sent_at:
            engine.require("container", "kill", "--signal=TERM", container_name(attempt))
            attempt.runtime_stop_sent_at = timezone.now()
            attempt.save(update_fields=("runtime_stop_sent_at",))
        elif now - attempt.runtime_stop_sent_at >= STOP_GRACE:
            engine.require("container", "kill", "--signal=KILL", container_name(attempt))
    return None


def stopped_result(attempt, code=None, captured=False):
    if attempt.stop_reason == Stop.PREEMPT:
        if code is None and not attempt.runtime_stop_sent_at:
            return State.QUEUED, "Вытеснена до запуска.", code
        if code == 0 and not attempt.runtime_stop_sent_at:
            return State.DONE, "Завершена до вытеснения.", code
        if (code == 0 and captured and attempt.job.resumable
                and "RH_CHECKPOINT_SAVED" in attempt.log.splitlines()):
            return State.QUEUED, "Чекпоинт сохранён. Задача возвращена в очередь.", code
        return State.INTERRUPTED, "Вытеснение без подтверждённого чекпоинта.", code
    if attempt.stop_reason == Stop.CANCEL:
        return State.CANCELLED, "Отменена пользователем.", code
    if attempt.stop_reason == Stop.QUOTA:
        return State.INTERRUPTED, "Исчерпаны GPU-часы месяца.", code
    return State.INTERRUPTED, "Истекло максимальное время работы.", code


@transaction.atomic
def advance_cpu(engine, worker_id, attempt_id):
    node = lock_node()
    if node.worker_id != worker_id:
        return
    attempt = TaskAttempt.objects.select_related("job").get(pk=attempt_id)
    if attempt.finished_at is not None:
        return
    now = timezone.now()
    boot = node.metrics.get("boot_id") if engine.name == TaskAttempt.Runtime.COMPUTE else None
    rebooted = bool(boot and attempt.compute_boot_id and boot != attempt.compute_boot_id)
    if not rebooted and now >= attempt.deadline and not attempt.stop_reason:
        request_stop(attempt, Stop.TIMEOUT, now)
    try:
        result = observe_attempt(engine, attempt, now, rebooted)
        if boot and result is None:
            attempt.compute_boot_id = boot
            attempt.last_seen_at = now
            attempt.save(update_fields=("compute_boot_id", "last_seen_at"))
    except InvalidContainer as error:
        result = State.FAILED, f"Ошибка подготовки контейнера. {str(error)[:125]}", None
        record_log(attempt, str(error))
    if result is None and attempt.container_id and not attempt.stop_reason:
        connections = attempt.job.connections.filter(status="queued")
        connections.filter(domain="").update(status="active")
        connections.exclude(domain="").update(status="pending")
    if result is not None:
        # Do not charge for downtime between the last observation and recovery.
        end = (attempt.last_seen_at or attempt.started_at) if rebooted else now
        finish_attempt(attempt, end, *result)


def remove_finished(engine):
    finished = TaskAttempt.objects.filter(
        runtime=engine.name, finished_at__isnull=False, runtime_removed_at__isnull=True,
    )
    for attempt in finished.order_by("finished_at")[:20]:
        if engine.inspect(attempt) is not None:
            engine.require("container", "rm", container_name(attempt))
        elif engine.name == "compute" and attempt.job.assets:
            engine.request("discard_script", id=str(attempt.pk))
        finished.filter(pk=attempt.pk).update(runtime_removed_at=timezone.now())
