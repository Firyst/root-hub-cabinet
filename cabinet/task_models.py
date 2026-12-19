import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

BASE_IMAGE = "ubuntu:26.04"
MAX_MINUTES = 14400  # the longest a task may run, ten days


class TaskEnvironment(models.Model):
    class Source(models.TextChoices):
        REQUIREMENTS = "requirements", "requirements.txt"
        DOCKERFILE = "dockerfile", "Dockerfile"
        SNAPSHOT = "snapshot", "Из песочницы"

    class State(models.TextChoices):
        PENDING = "pending", "Ожидает сборки"
        BUILDING = "building", "Собирается"
        DELETING = "deleting", "Удаляется"
        ARCHIVED = "archived", "Удалено"
        READY = "ready", "Готово"
        FAILED = "failed", "Ошибка сборки"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    name = models.CharField(max_length=100)
    base_image = models.CharField(max_length=120, default=BASE_IMAGE)
    source_type = models.CharField(max_length=16, choices=Source.choices)
    source = models.TextField(blank=True)
    snapshot_attempt = models.ForeignKey("TaskAttempt", null=True, editable=False,
                                         on_delete=models.PROTECT, related_name="snapshots")
    state = models.CharField(max_length=8, choices=State.choices, default=State.PENDING)
    image_id = models.CharField(max_length=100, blank=True)
    build_log = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return self.name


class TaskQuota(models.Model):
    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    monthly_gpu_hours = models.PositiveIntegerField("GPU-часов в месяц", default=0)

    def __str__(self):
        return str(self.owner)


class TaskNode(models.Model):
    """Scheduling lock and last telemetry for the single worker VM."""

    reserved_domains = models.JSONField(default=list, editable=False)
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    worker_id = models.UUIDField(null=True, editable=False)
    lease_until = models.DateTimeField(null=True, editable=False)
    updated_at = models.DateTimeField(null=True, editable=False)
    metrics = models.JSONField(default=dict, editable=False)


class TaskAsset(models.Model):
    class Kind(models.TextChoices):
        MODEL = "model", "Модель"
        DATASET = "dataset", "Датасет"
        INPUT = "input", "Входные данные"

    name = models.CharField("название", max_length=100)
    kind = models.CharField("тип", max_length=8, choices=Kind.choices)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)
    relative_path = models.CharField("путь на диске", max_length=240)
    enabled = models.BooleanField("доступен", default=True)

    def __str__(self):
        return f"{self.get_kind_display()} · {self.name}"


class TaskVolume(models.Model):
    class Storage(models.TextChoices):
        RELIABLE = "reliable", "Надёжное"
        BULK = "bulk", "Обычное для весов и датасетов"

    class Access(models.TextChoices):
        PRIVATE = "private", "Только мне"
        SHARED = "shared", "Всем"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="task_volumes")
    name = models.CharField("Название", max_length=100)
    on_compute = models.BooleanField(default=False, editable=False)
    storage = models.CharField("Хранилище", max_length=8, choices=Storage.choices)
    access = models.CharField("Доступ", max_length=8, choices=Access.choices, default=Access.PRIVATE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name", "pk")

    @property
    def mount_path(self):
        return f"/volumes/{self.pk}"

    def __str__(self):
        return f"{self.name} · {self.owner.get_username()}"


class TaskJob(models.Model):
    class Priority(models.IntegerChoices):
        URGENT = 0, "Срочные"
        NORMAL = 1, "Обычные"
        BACKGROUND = 2, "Фоновые"

    class Billing(models.TextChoices):
        WALL = "wall", "По времени удержания карт"
        USAGE = "usage", "По работе с запросами"

    class State(models.TextChoices):
        QUEUED = "queued", "В очереди"
        RUNNING = "running", "Выполняется"
        STOPPING = "stopping", "Останавливается"
        DONE = "done", "Завершена"
        FAILED = "failed", "Ошибка"
        CANCELLED = "cancelled", "Отменена"
        INTERRUPTED = "interrupted", "Прервана"

    class Protocol(models.TextChoices):
        TCP = "tcp", "TCP"
        UDP = "udp", "UDP"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="task_jobs")
    environment = models.ForeignKey(TaskEnvironment, on_delete=models.PROTECT)
    image_id = models.CharField(max_length=100, blank=True)
    name = models.CharField(max_length=100)
    ssh_login = models.CharField(max_length=32, blank=True, editable=False)
    ssh_key = models.CharField(max_length=4096, blank=True, editable=False)
    argv = models.JSONField(default=list, blank=True)
    assets = models.JSONField(default=list, blank=True)
    gpu_count = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(2)])
    vcpus = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1)])
    ram_mib = models.PositiveIntegerField(default=1024, validators=[MinValueValidator(128)])
    # Up to ten days: a long training or a build must not be cut at a day. The standing task of a
    # model keeps a day of its own, see cabinet.model_service.RANGES.
    max_minutes = models.PositiveSmallIntegerField(
        default=60, validators=[MinValueValidator(1), MaxValueValidator(MAX_MINUTES)],
    )
    container_port = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(65535)])
    protocol = models.CharField(max_length=3, choices=Protocol.choices, default=Protocol.TCP)
    priority = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.NORMAL)
    billing = models.CharField(max_length=8, choices=Billing.choices, default=Billing.WALL)
    # A standing model task remembers who woke the model: the load bills to this user, not the owner.
    woke_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, editable=False,
                                on_delete=models.SET_NULL, related_name="+")
    resumable = models.BooleanField(default=False)
    checkpoint = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=12, choices=State.choices, default=State.QUEUED)
    wait_reason = models.CharField(max_length=160, blank=True)
    outcome = models.CharField(max_length=160, blank=True)
    result = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=("state", "priority", "created_at"))]
        constraints = [
            models.CheckConstraint(condition=Q(gpu_count__lte=2), name="cabinet_task_gpu_count"),
            models.CheckConstraint(
                condition=Q(vcpus__gte=1, ram_mib__gte=128, max_minutes__range=(1, MAX_MINUTES)),
                name="cabinet_task_resources",
            ),
            models.CheckConstraint(
                condition=Q(container_port__isnull=True) | Q(container_port__range=(1, 65535)),
                name="cabinet_task_port",
            ),
        ]


class TaskJobVolume(models.Model):
    job = models.ForeignKey(TaskJob, on_delete=models.CASCADE, related_name="volume_links")
    volume = models.ForeignKey(TaskVolume, on_delete=models.PROTECT, related_name="job_links")
    read_only = models.BooleanField()
    is_home = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("job", "volume"), name="cabinet_task_job_volume"),
            models.UniqueConstraint(fields=("job",), condition=Q(is_home=True), name="task_one_home"),
            models.CheckConstraint(condition=Q(is_home=False) | Q(read_only=False), name="task_writable_home"),
        ]


class TaskAttempt(models.Model):
    class Runtime(models.TextChoices):
        MOCK = "mock", "Mock"
        DOCKER = "docker", "Docker"
        PODMAN = "podman", "Podman"
        COMPUTE = "compute", "Compute (Podman)"

    class Stop(models.TextChoices):
        CANCEL = "cancel", "Отмена"
        PREEMPT = "preempt", "Вытеснение"
        TIMEOUT = "timeout", "Лимит времени"
        QUOTA = "quota", "Лимит GPU-часов"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(TaskJob, on_delete=models.PROTECT, related_name="attempts")
    worker_id = models.UUIDField()
    container_id = models.CharField(max_length=100)
    runtime = models.CharField(max_length=8, choices=Runtime.choices, default=Runtime.MOCK)
    compute_boot_id = models.CharField(max_length=36, blank=True)
    last_seen_at = models.DateTimeField(null=True)
    runtime_stop_sent_at = models.DateTimeField(null=True)
    runtime_removed_at = models.DateTimeField(null=True)
    gpu_ids = models.JSONField(default=list)
    host_port = models.PositiveIntegerField(null=True)
    started_at = models.DateTimeField()
    deadline = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    stop_requested_at = models.DateTimeField(null=True)
    stop_reason = models.CharField(max_length=8, choices=Stop.choices, blank=True)
    exit_code = models.IntegerField(null=True)
    outcome = models.CharField(max_length=160, blank=True)
    progress_done = models.PositiveIntegerField(null=True)
    progress_total = models.PositiveIntegerField(null=True)
    log = models.TextField(blank=True)
    mock_step = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ("-started_at",)
        constraints = [
            models.UniqueConstraint(fields=("job",), condition=Q(finished_at__isnull=True), name="cabinet_task_active_attempt"),
            models.UniqueConstraint(
                fields=("host_port",),
                condition=Q(finished_at__isnull=True, host_port__isnull=False),
                name="cabinet_task_active_port",
            ),
        ]


class TaskCharge(models.Model):
    """GPU seconds an attempt spent or reserved in a month, for one user.

    A task's time belongs to its owner. A standing model task is shared: each user's requests bill
    to that user, and the idle time, the load of a session nobody personal woke and the requests
    made with the server's own key bill to the task's owner.
    """

    attempt = models.ForeignKey(TaskAttempt, on_delete=models.PROTECT, related_name="charges")
    period = models.DateField()
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="task_charges")
    reserved_seconds = models.PositiveBigIntegerField(default=0)
    used_seconds = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("attempt", "period", "owner"), name="cabinet_task_charge_period"),
        ]
        indexes = [models.Index(fields=("owner", "period"))]


class ModelUsage(models.Model):
    """One usage report of the model gateway about one attempt of a standing model task.

    busy_seconds is the merged time the server answered requests, load_seconds is the model
    loading into the cards, requests counts the calls the gateway forwarded. users splits the busy
    time by the user whose key sent the requests: [{user, requests, busy_seconds}], user being an
    id or None for the server's own key. The gateway numbers its reports per attempt, so a resent
    report never bills twice.
    """

    attempt = models.ForeignKey(TaskAttempt, on_delete=models.PROTECT, related_name="usage_reports")
    seq = models.PositiveIntegerField()
    requests = models.PositiveIntegerField(default=0)
    busy_seconds = models.PositiveBigIntegerField(default=0)
    load_seconds = models.PositiveBigIntegerField(default=0)
    users = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("attempt", "seq"), name="cabinet_model_usage_seq"),
        ]


class ModelKey(models.Model):
    """A user's personal key for the model API: one per user, kept as its SHA-256.

    The key is shown once, when it is issued; the gateway of the model learns the digests from
    the cabinet and swaps a personal key for the model server's own one.
    """

    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="model_key")
    digest = models.CharField(max_length=64, unique=True)
    hint = models.CharField(max_length=16)  # the key's beginning, to recognise it in the cabinet
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.owner.get_username()} · {self.hint}"


class ComputeNode(models.Model):
    """Telemetry only. A heartbeat never acquires a scheduling lease."""

    name = models.SlugField(primary_key=True, max_length=48)
    updated_at = models.DateTimeField()
    metrics = models.JSONField()
    history = models.JSONField(default=list)


class VolumeImport(models.Model):
    volume = models.ForeignKey(TaskVolume, related_name="imports", on_delete=models.CASCADE)
    action = models.CharField(max_length=8)
    path = models.TextField(blank=True)
    name = models.CharField(max_length=255)
    source = models.TextField()
    created = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=16, default="queued", db_index=True)
    downloaded = models.PositiveBigIntegerField(default=0)
    current = models.PositiveIntegerField(default=0)
    count = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=300, blank=True)


class TaskScript(models.Model):
    job = models.OneToOneField(TaskJob, primary_key=True, related_name="script", on_delete=models.CASCADE)
    content = models.BinaryField()


class TaskConnection(models.Model):
    job = models.ForeignKey(TaskJob, related_name="connections", on_delete=models.CASCADE)
    domain = models.CharField(max_length=63, blank=True)
    host_port = models.PositiveIntegerField()
    target = models.PositiveIntegerField()
    revision = models.UUIDField(default=uuid.uuid4, unique=True)
    status = models.CharField(max_length=12, default="queued")
    released = models.BooleanField(default=False)

    @property
    def internal(self):
        """A port of the Compute host only: inside the NGINX range and without a domain."""
        return not self.domain and 21000 <= self.host_port < 21100

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["host_port"], condition=Q(released=False), name="task_port_lease"),
            models.UniqueConstraint(fields=["domain"], condition=Q(released=False) & ~Q(domain=""), name="task_dns_lease"),
        ]
