import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone

MIN_VMID = 100
MAX_VMID = 999_999_999
MIN_VM_RESOURCES = {
    "machine_count": 1,
    "vcpus": 1,
    "ram_mib": 1024,
    "disk_mib": 16 * 1024,
}


class VirtualMachine(models.Model):
    class Status(models.TextChoices):
        UNKNOWN = "", "Неизвестен"
        RUNNING = "running", "Запущена"
        STOPPED = "stopped", "Остановлена"
        PAUSED = "paused", "Приостановлена"
        CREATING = "creating", "Создание"
        CREATE_FAILED = "failed", "Ошибка создания"

    class Initialization(models.TextChoices):
        PENDING = "pending", "Настраивается"
        READY = "ready", "Готова"
        FAILED = "failed", "Ошибка настройки ОС"
        UNKNOWN = "unknown", "Готовность не подтверждена"

    initialization = models.CharField(max_length=8, choices=Initialization.choices, blank=True, editable=False)
    initialization_started_at = models.DateTimeField(blank=True, null=True, editable=False)

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="virtual_machines",
        verbose_name="владелец",
    )
    name = models.CharField("название", max_length=150)
    guest_username = models.CharField(max_length=32, blank=True, editable=False)
    subdomain = models.CharField(
        "субдомен root-hub.ru", max_length=63, blank=True,
        validators=[RegexValidator(r"\A[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\Z")],
    )
    vmid = models.PositiveIntegerField(
        "VMID",
        unique=True,
        validators=[MinValueValidator(MIN_VMID), MaxValueValidator(MAX_VMID)],
    )

    vcpus = models.PositiveIntegerField(
        "vCPU", blank=True, null=True, validators=[MinValueValidator(1)]
    )
    ram_mib = models.PositiveIntegerField(
        "ОЗУ, МиБ", blank=True, null=True, validators=[MinValueValidator(1)]
    )
    disk_mib = models.PositiveIntegerField(
        "Суммарный размер дисков, МиБ", blank=True, null=True
    )

    status = models.CharField(
        "статус", max_length=10, choices=Status.choices, blank=True, default=Status.UNKNOWN
    )
    load_average_1m = models.DecimalField(
        "Load average (1 мин)",
        max_digits=8,
        decimal_places=2,
        blank=True,
        null=True,
        validators=[MinValueValidator(0)],
    )
    load_average_5m = models.DecimalField(
        "Load average (5 мин)",
        max_digits=8,
        decimal_places=2,
        blank=True,
        null=True,
        validators=[MinValueValidator(0)],
    )
    load_average_15m = models.DecimalField(
        "Load average (15 мин)",
        max_digits=8,
        decimal_places=2,
        blank=True,
        null=True,
        validators=[MinValueValidator(0)],
    )
    active_until = models.DateTimeField("активна до", blank=True, null=True)
    cpu_usage_percent = models.FloatField("загрузка CPU, %", blank=True, null=True, editable=False)
    ram_usage_percent = models.FloatField("использование ОЗУ, %", blank=True, null=True, editable=False)
    ram_used_mib = models.PositiveIntegerField("занято ОЗУ, МиБ", blank=True, null=True, editable=False)
    power_requested_at = models.DateTimeField("команда питания отправлена", blank=True, null=True, editable=False)
    power_task_upid = models.CharField(max_length=512, blank=True, editable=False)
    power_task_action = models.CharField(max_length=8, blank=True, editable=False)
    power_task_result = models.CharField(max_length=8, blank=True, editable=False)
    uptime_seconds = models.PositiveBigIntegerField("время работы, сек", blank=True, null=True, editable=False)
    proxmox_synced_at = models.DateTimeField("обновлено из Proxmox", blank=True, null=True, editable=False)

    proxmox_uuid = models.UUIDField(blank=True, null=True, editable=False)
    deletion_requested_at = models.DateTimeField(blank=True, null=True, editable=False)
    deletion_upid = models.CharField(max_length=512, blank=True, editable=False)
    deletion_failed = models.BooleanField(default=False, editable=False)

    @property
    def changing_configuration(self):
        change = getattr(self, "configuration_change", None)
        return change is not None and change.pending

    @property
    def management_blocked(self):
        return self.provisioning or self.deletion_requested_at is not None or self.changing_configuration

    @property
    def provisioning(self):
        return self.status in {self.Status.CREATING, self.Status.CREATE_FAILED}

    class Meta:
        ordering = ("vmid",)
        verbose_name = "виртуальная машина"
        verbose_name_plural = "виртуальные машины"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(vmid__range=(MIN_VMID, MAX_VMID)),
                name="cabinet_virtualmachine_valid_vmid",
            ),
        ]

    def __str__(self):
        return f"{self.name} (VMID {self.vmid})"


class VirtualMachineQuota(models.Model):
    owner = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="virtual_machine_quota",
        verbose_name="владелец",
    )
    machine_count = models.PositiveIntegerField("Количество ВМ", blank=True, null=True)
    vcpus = models.PositiveIntegerField("vCPU", blank=True, null=True)
    ram_mib = models.PositiveIntegerField("ОЗУ, МиБ", blank=True, null=True)
    disk_mib = models.PositiveIntegerField("Диск, МиБ", blank=True, null=True)
    active_until = models.DateTimeField("активна до", blank=True, null=True)

    class Meta:
        verbose_name = "квота ВМ"
        verbose_name_plural = "квоты ВМ"


class VirtualMachineRequest(models.Model):
    class OperatingSystem(models.TextChoices):
        DEBIAN = "debian", "Debian"
        UBUNTU = "ubuntu", "Ubuntu"
        UBUNTU_2604 = "ubuntu-26.04", "Ubuntu 26.04"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="virtual_machine_requests",
        verbose_name="владелец",
    )
    class Stage(models.TextChoices):
        QUEUED = "queued"
        CLONING = "cloning"
        CONFIGURE = "configure"
        RESIZING = "resizing"
        START = "start"
        STARTING = "starting"
        COMPLETE = "complete"
        FAILED = "failed"

    submission_id = models.UUIDField(default=uuid.uuid4, editable=False)
    machine = models.OneToOneField(
        VirtualMachine, blank=True, null=True, on_delete=models.CASCADE, editable=False,
        related_name="provision_request",
    )
    stage = models.CharField(max_length=10, choices=Stage.choices, blank=True, editable=False)
    node = models.CharField(max_length=64, blank=True, editable=False)
    task_upid = models.CharField(max_length=512, blank=True, editable=False)
    password_hash = models.CharField(max_length=128, blank=True, editable=False)
    ssh_public_key = models.CharField(max_length=4096, blank=True, editable=False)
    vcpus = models.PositiveIntegerField(
        "vCPU", validators=[MinValueValidator(MIN_VM_RESOURCES["vcpus"])]
    )
    ram_mib = models.PositiveIntegerField(
        "ОЗУ, МиБ", validators=[MinValueValidator(MIN_VM_RESOURCES["ram_mib"])]
    )
    disk_mib = models.PositiveIntegerField(
        "Диск, МиБ", validators=[MinValueValidator(MIN_VM_RESOURCES["disk_mib"])]
    )
    operating_system = models.CharField("ОС", max_length=12, choices=OperatingSystem.choices)
    subdomain = models.CharField("субдомен", max_length=63, blank=True, null=True, unique=True)
    created_at = models.DateTimeField("создана", auto_now_add=True)

    class Meta:
        ordering = ("-pk",)
        verbose_name = "заявка на ВМ"
        verbose_name_plural = "заявки на ВМ"
        constraints = [
            models.UniqueConstraint(
                fields=("owner", "submission_id"), name="cabinet_unique_vm_submission"
            ),
        ]

    def __str__(self):
        return f"Заявка №{self.pk} · {self.get_operating_system_display()}"


class VirtualMachineChange(models.Model):
    machine = models.OneToOneField(VirtualMachine, on_delete=models.CASCADE, related_name="configuration_change")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    vcpus = models.PositiveIntegerField()
    ram_mib = models.PositiveIntegerField()
    disk_mib = models.PositiveIntegerField()
    pending = models.BooleanField(default=True)
    task_upid = models.CharField(max_length=512, blank=True)
    reconcile = models.BooleanField(default=False)
    error = models.CharField(max_length=200, blank=True)
    requested_at = models.DateTimeField(default=timezone.now)


class InferenceJob(models.Model):
    class State(models.TextChoices):
        QUEUED = "queued", "В очереди"
        RUNNING = "running", "Выполняется"
        DONE = "done", "Готово"
        FAILED = "failed", "Ошибка"
        CANCELLED = "cancelled", "Отменено"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="inference_jobs")
    filename = models.CharField(max_length=255)
    state = models.CharField(max_length=10, choices=State.choices, default=State.QUEUED, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    total_rows = models.PositiveIntegerField()
    processed_rows = models.PositiveIntegerField(default=0)
    lease_owner = models.UUIDField(null=True, editable=False)
    lease_until = models.DateTimeField(null=True, editable=False)

    @property
    def active(self):
        return self.state in (self.State.QUEUED, self.State.RUNNING)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(processed_rows__lte=models.F("total_rows")),
                name="cabinet_inference_progress_within_total",
            ),
        ]


class InferenceRow(models.Model):
    job = models.ForeignKey(InferenceJob, on_delete=models.CASCADE, related_name="rows")
    number = models.PositiveIntegerField()
    prompt = models.TextField()
    input_id = models.JSONField(null=True)
    result = models.JSONField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("job", "number"), name="cabinet_inference_unique_row"),
        ]


# Django discovers the task models through this module.
from .task_models import (
    ComputeNode, TaskConnection, VolumeImport, ModelKey, ModelUsage, TaskAsset, TaskAttempt, TaskCharge, TaskEnvironment, TaskJob, TaskJobVolume, TaskNode, TaskQuota, TaskScript, TaskVolume,
)


class VMRoute(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "Применяется"
        ACTIVE = "active", "Подключён"
        BLOCKED = "blocked", "Проверка на хосте не пройдена"
        ERROR = "error", "Ошибка применения"

    machine = models.ForeignKey(VirtualMachine, on_delete=models.PROTECT, related_name="routes")
    name = models.CharField(max_length=63, unique=True)
    port = models.PositiveIntegerField()
    vmid = models.PositiveIntegerField()
    identity = models.UUIDField()
    revision = models.UUIDField(default=uuid.uuid4, unique=True)
    remove = models.BooleanField(default=False)
    state = models.CharField(max_length=10, choices=State.choices, default=State.PENDING)
    requested_at = models.DateTimeField(default=timezone.now)
    reported_at = models.DateTimeField(null=True)

    @property
    def status_label(self):
        if (timezone.now() - (self.reported_at or self.requested_at)).total_seconds() > 90:
            return "Нет связи с агентом"
        if self.remove and self.state != self.State.ERROR:
            return "Отключается"
        return self.get_state_display()


class StorageReport(models.Model):
    received = models.DateTimeField(auto_now_add=True, db_index=True)
    payload = models.JSONField()
