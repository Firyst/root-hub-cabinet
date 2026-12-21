"""Standing model tasks. The model gateway on Compute and the chat page ask for one here."""
import hashlib
import json
import re
from collections import defaultdict
from datetime import timedelta
from functools import reduce
from operator import or_
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import task_connections
from .task_models import ModelUsage, TaskAttempt, TaskCharge, TaskEnvironment, TaskJob
from .task_scheduler import Priority, State, is_local_image, lock_node, month_start, quota_status, request_stop
from .task_volumes import save_job_with_volumes, visible_volumes

ACTIVE = (State.QUEUED, State.RUNNING, State.STOPPING)
JOB_PREFIX = "Сервер модели "
RETRY_SECONDS = 60  # a task that failed to start is not queued again at once
IDLE_DIVISOR = 10  # GPU time the model holds the cards without a request bills at one tenth
MAX_REPORT_USERS = 64  # users in one usage report; the rest wait for the next one
RANGES = {
    "port": (1, 65535), "gpu_count": (0, 2), "vcpus": (1, 32767), "ram_mib": (128, 2**31 - 1),
    "max_minutes": (1, 1440), "idle_seconds": (60, 86400),
}
OPTIONAL_RANGES = {"context_tokens": (1, 2**31 - 1), "output_tokens": (1, 2**31 - 1)}  # for clients' configs
PHASES = {
    "queued": ("В очереди", "Ждёт свободных видеокарт и памяти."),
    "loading": ("Загружается", "Модель грузится в память видеокарт, обычно 2–3 минуты."),
    "ready": ("Готова к запросам", ""),
    "running": ("Запущена", "Готовность модели не подтверждена: первые запросы могут ждать."),
    "stopping": ("Останавливается", "Задача останавливается, видеокарты скоро освободятся."),
}


class ServiceError(Exception):
    """The standing task cannot be queued: the configuration or what it refers to is unusable."""

    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


def canonical(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def problem(name, service):
    """Why a MODEL_SERVICES entry cannot be used, or None."""
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name):
        return "имя должно быть из строчных латинских букв, цифр, точки, дефиса и подчёркивания."
    if not isinstance(service, dict):
        return "ожидается объект с параметрами задачи."
    for key in ("title", "owner"):
        if not (isinstance(service.get(key), str) and service[key].strip()):
            return f"нужно текстовое поле {key}."
    if not canonical(service.get("environment")):
        return "environment должен быть UUID окружения."
    for key in ("volumes", "argv"):
        value = service.get(key)
        if not isinstance(value, list) or (key == "argv" and not value) or not all(
                isinstance(item, str) and item.strip() for item in value):
            return f"{key} должен быть списком непустых строк."
    if not all(canonical(item) for item in service["volumes"]):
        return "volumes должен содержать UUID томов."
    for key, (low, high) in RANGES.items():
        if type(service.get(key)) is not int or not low <= service[key] <= high:
            return f"{key} должен быть целым числом от {low} до {high}."
    for key, (low, high) in OPTIONAL_RANGES.items():
        if key in service and (type(service[key]) is not int or not low <= service[key] <= high):
            return f"{key} должен быть целым числом от {low} до {high}."
    return None


def entry(name):
    """One checked MODEL_SERVICES entry."""
    raw = settings.MODEL_SERVICES
    if name not in raw:
        raise ServiceError(f"Модель {name} не описана в MODEL_SERVICES.")
    issue = problem(name, raw[name])
    if issue:
        raise ServiceError(f"MODEL_SERVICES, модель {name}: {issue}")
    return raw[name]


def job_name(name):
    return JOB_PREFIX + name


def owned(name):
    """The standing tasks of one model, or of every configured model with a named owner."""
    conditions = []
    for key in [name] if name else list(settings.MODEL_SERVICES):
        item = settings.MODEL_SERVICES.get(key)
        if isinstance(item, dict) and isinstance(item.get("owner"), str) and item["owner"]:
            conditions.append(Q(owner__username=item["owner"], name=job_name(key)))
    return TaskJob.objects.filter(reduce(or_, conditions)) if conditions else TaskJob.objects.none()


def standing(name=None):
    """The unfinished standing task of one model, or of any configured model."""
    return owned(name).filter(state__in=ACTIVE).select_related("owner").order_by("created_at").first()


def wake(name, user=None, now=None, allow_autostart=True):
    """The state of a model's standing task. Without an active one, a new task is queued.

    user is who asks for the model: its load bills to them, and without GPU hours left they are refused.
    allow_autostart is false for a gateway request when the user opted out; manual starts stay allowed.
    """
    now = now or timezone.now()
    item = entry(name)
    if user is not None:
        quota = quota_status(user.pk, now)
        if not quota["available"]:
            raise ServiceError(f"Исчерпаны GPU-часы месяца, новая квота — {quota['renews']:%d.%m.%Y}.", status=402)
    job = standing(name)
    if job is None and not allow_autostart:
        raise ServiceError("Автозапуск модели по запросу отключён. Начни сессию на странице «Чат-бот».")
    job = job or queue(name, item, now, user)
    attempt = job.attempts.filter(finished_at__isnull=True).first()
    return {
        "model": name, "job": str(job.pk), "state": job.state,
        "port": next((link.host_port for link in job.connections.all() if not link.released), None),
        "attempt": str(attempt.pk) if attempt else None, "reason": job.wait_reason or job.outcome,
        "retry_after": RETRY_SECONDS if job.state == State.FAILED else None,
    }


def queue(name, item, now, user=None):
    """Queue the standing task. Under the scheduler lock, so that two wakes never queue two tasks."""
    owner = get_user_model().objects.filter(username=item["owner"]).first()
    if owner is None:
        raise ServiceError(f"Модель {name}: пользователь «{item['owner']}» не найден.")
    try:
        # A round trip to Compute, so it is made before the transaction takes the lock.
        free = task_connections.free_ports()
    except ValidationError as error:
        raise ServiceError(f"Модель {name}: {error.messages[0]}") from error
    with transaction.atomic():
        lock_node()
        history = TaskJob.objects.filter(owner=owner, name=job_name(name))
        job = history.filter(state__in=ACTIVE).first() or history.filter(
            state=State.FAILED, finished_at__gt=now - timedelta(seconds=RETRY_SECONDS),
        ).first()
        if job is not None:
            return job
        environment = TaskEnvironment.objects.select_for_update().filter(
            pk=item["environment"], state=TaskEnvironment.State.READY,
        ).filter(Q(owner=owner) | Q(owner=None)).first()
        if environment is None or not is_local_image(environment.image_id):
            raise ServiceError(f"Модель {name}: окружение не готово к запуску на Compute.")
        wanted = [UUID(volume) for volume in item["volumes"]]
        volumes = list(visible_volumes(owner).filter(pk__in=wanted))
        if len(volumes) != len(wanted) or not all(volume.on_compute for volume in volumes):
            raise ServiceError(f"Модель {name}: тома недоступны на Compute.")
        job = TaskJob(
            owner=owner, environment=environment, image_id=environment.image_id, name=job_name(name),
            argv=[*item["argv"], "--idle", str(item["idle_seconds"])], gpu_count=item["gpu_count"],
            vcpus=item["vcpus"], ram_mib=item["ram_mib"], max_minutes=item["max_minutes"],
            priority=Priority.URGENT, billing=TaskJob.Billing.USAGE, woke_by=user,
        )
        try:
            # The ranges are checked by problem(); the database constraints stand behind them.
            save_job_with_volumes(job, {volume.pk for volume in volumes})
            task_connections.reserve(job, [(task_connections.INTERNAL, item["port"])], free)
        except ValidationError as error:
            raise ServiceError(f"Модель {name}: {error.messages[0]}") from error
    return job


def loaded(attempt):
    """True or False once the serving wrapper reported it in the task's log; None before that.

    The wrapper prints STRATA_READY when the model is in memory and a STRATA_STATUS line every
    minute, with quiet=None until then. READY scrolls out of the log tail, the status lines do not.
    """
    if attempt is None:
        return False
    lines = attempt.log.split("\n")
    if not attempt.log.endswith("\n"):
        lines = lines[:-1]  # the last line may be caught half-written
    marks = [line for line in lines if line.startswith(("STRATA_READY ", "STRATA_STATUS "))]
    if not marks:
        return None
    return marks[-1].startswith("STRATA_READY ") or "quiet=None" not in marks[-1]


def usage_totals(attempt):
    """What the gateway has reported about one attempt: requests, busy and load seconds."""
    return attempt.usage_reports.aggregate(
        requests=Sum("requests", default=0), busy_seconds=Sum("busy_seconds", default=0),
        load_seconds=Sum("load_seconds", default=0),
    )


def bill_window(attempt, now, busy_seconds=0, load_seconds=0, users=()):
    """Bill the time since the previous report: busy and load in full, the rest at one tenth.

    The gateway reports while it forwards, so a window is short; the last window of an attempt is
    closed by finish_attempt and covers the whole idle tail. Cards count every kind of time, so
    two cards spend the quota twice as fast.

    users is the report's split of the busy time, and each user pays for their own requests: the
    server answers one request at a time, so a request that waited for another still holds the
    cards. The rest is the owner's: the idle time, the requests made with the server's own key,
    and the load of a session nobody personal woke.
    """
    last = attempt.usage_reports.order_by("-created_at").first()
    window_start = last.created_at if last else attempt.started_at
    window = max(0, int((now - window_start).total_seconds()))
    idle = max(0, window - busy_seconds - load_seconds)
    cards = len(attempt.gpu_ids) or attempt.job.gpu_count
    shares = defaultdict(int)  # user id, None for the owner
    for item in users:
        shares[item["user"]] += item["busy_seconds"]
    # Whole seconds the split does not account for, a report without a split included.
    shares[None] += max(0, busy_seconds - sum(item["busy_seconds"] for item in users))
    shares[attempt.job.woke_by_id] += load_seconds
    shares[None] += idle // IDLE_DIVISOR
    period = month_start(now)
    for user, seconds in shares.items():
        if seconds:
            owner_id = attempt.job.owner_id if user is None else user
            charge, _ = TaskCharge.objects.get_or_create(attempt=attempt, period=period, owner_id=owner_id)
            TaskCharge.objects.filter(pk=charge.pk).update(used_seconds=F("used_seconds") + cards * seconds)


def apply_usage(attempt, now, seq, requests, busy_seconds, load_seconds, users=()):
    """One usage report of the gateway. False when a report of the same or an older seq was resent."""
    last = attempt.usage_reports.order_by("-seq").first()
    if last is not None and seq <= last.seq:
        return False
    bill_window(attempt, now, busy_seconds, load_seconds, users)
    ModelUsage.objects.create(attempt=attempt, seq=seq, requests=requests, busy_seconds=busy_seconds,
                              load_seconds=load_seconds, users=list(users))
    return True


def close_usage_window(attempt, now):
    """What finish_attempt calls for a usage-billed attempt: the idle tail bills at one tenth."""
    bill_window(attempt, now)


def enforce_quota(attempt, now):
    """Stop the standing task once its owner has spent the monthly GPU hours."""
    totals = quota_status(attempt.job.owner_id, now)
    if totals["used"] + totals["reserved"] >= totals["limit"]:
        request_stop(attempt, TaskAttempt.Stop.QUOTA, now)
        return True
    return False


def session(user=None):
    """The session of the chat page: the active task of any model, how far the model is and what it worked on.

    With a user, also what this user's requests cost them in the session.
    """
    job = standing()
    if job is None:
        return None
    name = job.name.removeprefix(JOB_PREFIX)
    item = settings.MODEL_SERVICES.get(name) if isinstance(settings.MODEL_SERVICES.get(name), dict) else {}
    attempt = job.attempts.filter(finished_at__isnull=True).first()
    if job.state == State.QUEUED:
        phase = "queued"
    elif job.state == State.STOPPING:
        phase = "stopping"
    else:
        phase = {True: "ready", False: "loading", None: "running"}[loaded(attempt)]
    label, detail = PHASES[phase]
    idle = item.get("idle_seconds", 0)
    if phase == "queued" and job.wait_reason:
        detail = job.wait_reason
    elif phase == "ready" and idle:
        detail = f"Без запросов модель засыпает через {idle // 60} минут."
    usage = usage_totals(attempt) if attempt else None
    billed = attempt.charges.aggregate(used=Sum("used_seconds", default=0))["used"] if attempt else 0
    mine = None
    if attempt and user is not None:
        requests = sum(share["requests"] for report in attempt.usage_reports.values_list("users", flat=True)
                       for share in report if share["user"] == user.pk)
        seconds = attempt.charges.filter(owner=user).aggregate(used=Sum("used_seconds", default=0))["used"]
        mine = {"requests": requests, "hours": seconds / 3600} if requests or seconds else None
    return {
        "job": job, "title": item.get("title") or name, "phase": phase, "label": label, "detail": detail,
        "usage": usage, "hours": billed / 3600, "mine": mine,
    }


def token_ok(request):
    """Whether the caller is the model gateway: it knows the token whose SHA-256 the cabinet keeps."""
    digest = settings.MODEL_WAKE_DIGEST
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return bool(digest) and scheme == "Bearer" and len(token) >= 32 and constant_time_compare(
        hashlib.sha256(token.encode()).hexdigest(), digest)


@csrf_exempt
@never_cache
@require_POST
def wake_api(request):
    """host/v1/model/wake/: the model gateway on Compute asks for the standing task of a model."""
    if not settings.MODEL_WAKE_DIGEST:
        return HttpResponse(status=404)
    if not token_ok(request):
        return HttpResponse(status=401)
    try:
        if request.content_type != "application/json" or len(request.body) > 4096:
            raise ValueError
        data = json.loads(request.body or b"{}")
        if not isinstance(data, dict) or data.keys() - {"model", "user"}:
            raise ValueError
        if data.get("user") is not None and (type(data["user"]) is not int or data["user"] < 1):
            raise ValueError
        names = list(settings.MODEL_SERVICES)
        name = data.get("model") or (names[0] if len(names) == 1 else None)
        if name not in names:
            raise ValueError
    except (ValueError, TypeError, AttributeError, RecursionError):
        return JsonResponse({"error": "invalid_payload"}, status=400)
    # The user of a key that is gone or blocked bills nobody: the load falls to the task's owner.
    asked = data.get("user")
    user = get_user_model().objects.filter(pk=asked, is_active=True).first() if asked else None
    try:
        # A personal key carries the user's preference. A request with the server's own key
        # has no user, so it cannot opt in to an automatic start.
        allow_autostart = user is not None and user.model_auto_start
        return JsonResponse(wake(name, user, allow_autostart=allow_autostart))
    except ServiceError as error:
        return JsonResponse({"error": str(error)}, status=error.status)


@csrf_exempt
@never_cache
@require_POST
def usage_api(request):
    """host/v1/model/usage/: the model gateway reports what a standing task's server worked on."""
    if not settings.MODEL_WAKE_DIGEST:
        return HttpResponse(status=404)
    if not token_ok(request):
        return HttpResponse(status=401)
    try:
        if request.content_type != "application/json" or len(request.body) > 4096:
            raise ValueError
        data = json.loads(request.body or b"{}")
        keys = {"attempt", "seq", "requests", "busy_seconds", "load_seconds"}
        if not isinstance(data, dict) or data.keys() - keys - {"users"} or keys - data.keys():
            raise ValueError
        if type(data["seq"]) is not int or not 1 <= data["seq"] <= 1_000_000:
            raise ValueError
        for key in ("requests", "busy_seconds", "load_seconds"):
            if type(data[key]) is not int or not 0 <= data[key] <= 86_400:
                raise ValueError
        users = data.get("users", [])
        if not isinstance(users, list) or len(users) > MAX_REPORT_USERS:
            raise ValueError
        for item in users:  # a user of the split, None being the model server's own key
            if (not isinstance(item, dict) or item.keys() != {"user", "requests", "busy_seconds"}
                    or not (item["user"] is None or type(item["user"]) is int and item["user"] > 0)
                    or any(type(item[key]) is not int or not 0 <= item[key] <= 86_400
                           for key in ("requests", "busy_seconds"))):
                raise ValueError
        attempt_id = UUID(str(data["attempt"]))
    except (ValueError, TypeError, AttributeError, RecursionError):
        return JsonResponse({"error": "invalid_payload"}, status=400)
    attempt = TaskAttempt.objects.select_related("job").filter(
        pk=attempt_id, finished_at__isnull=True, job__billing=TaskJob.Billing.USAGE,
    ).first()
    if attempt is None:
        return JsonResponse({"error": "attempt_finished"}, status=410)
    known = set(get_user_model().objects.filter(
        pk__in=[item["user"] for item in users if item["user"]]).values_list("pk", flat=True))
    users = [item for item in users if item["user"] is None or item["user"] in known]
    now = timezone.now()
    try:
        with transaction.atomic():
            applied = apply_usage(attempt, now, data["seq"], data["requests"],
                                  data["busy_seconds"], data["load_seconds"], users)
            stopped = applied and enforce_quota(attempt, now)
    except IntegrityError:
        return JsonResponse({"ok": True, "duplicate": True})
    return JsonResponse({"ok": True, "duplicate": not applied, "stopped": bool(stopped)})
