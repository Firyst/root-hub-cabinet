import re
import subprocess

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache

from . import task_connections
from .provisioning import GUEST_LOGIN
from .task_forms import TaskJobForm
from .task_models import TaskAttempt, TaskEnvironment, TaskJob
from .task_scheduler import worker_capacity
from .task_volumes import save_job_with_volumes, visible_volumes
from .views import CabinetView


class KeyForm(forms.Form):
    ssh_public_key = forms.CharField(
        label="Публичный SSH-ключ", max_length=4096, required=False,
        widget=forms.TextInput(attrs={"placeholder": "ssh-ed25519 AAAA…", "spellcheck": "false"}),
        help_text="Вставь одну строку из файла .pub. Чтобы удалить ключ, очисти поле и сохрани.",
    )

    def clean_ssh_public_key(self):
        value = self.cleaned_data["ssh_public_key"]
        if not value:
            return ""
        parts = value.split(maxsplit=2)
        if len(value.splitlines()) == 1 and len(parts) >= 2 and re.fullmatch(
            r"ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)", parts[0]
        ) and re.fullmatch(r"[A-Za-z0-9+/]+=*", parts[1]):
            key = " ".join(parts[:2])
            try:
                result = subprocess.run(["ssh-keygen", "-l", "-f", "-"], input=key + "\n", text=True,
                                        capture_output=True, timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                raise forms.ValidationError("Не удалось запустить проверку ключа на сервере.")
            if not result.returncode and (parts[0] != "ssh-rsa" or int(result.stdout.split()[0]) >= 2048):
                return key
        raise forms.ValidationError("Нужен публичный ключ Ed25519, ECDSA или RSA от 2048 бит.")


@method_decorator(never_cache, name="dispatch")
class AccountSettings(CabinetView):
    template_name = "cabinet/account_settings.html"

    def get_context_data(self, **kwargs):
        if "form" not in kwargs:
            kwargs["form"] = KeyForm(initial={"ssh_public_key": self.request.user.ssh_public_key})
        return super().get_context_data(section="settings", **kwargs)

    def post(self, request):
        form = KeyForm(request.POST)
        if form.is_valid():
            key = form.cleaned_data["ssh_public_key"]
            get_user_model().objects.filter(pk=request.user.pk).update(ssh_public_key=key)
            messages.success(request, "Ключ сохранён." if key else "Ключ удалён.")
            return redirect("cabinet:settings")
        return self.render_to_response(self.get_context_data(form=form))


class SandboxForm(forms.ModelForm):
    gpu_count = TaskJobForm.base_fields["gpu_count"]
    volumes = TaskJobForm.base_fields["volumes"]
    home = forms.ModelChoiceField(
        label="Домашний каталог", required=False, queryset=None, empty_label="Временный · 64 МиБ вместе с /tmp",
        help_text="Свой закрытый том подключится автоматически. В нём сохранятся файлы, библиотеки и история команд. "
                  "Выбирай только доверенный том, его .bashrc может запускать команды.",
    )

    class Meta:
        model = TaskJob
        fields = ("name", "environment", "gpu_count", "vcpus", "ram_mib", "max_minutes", "home", "volumes")
        labels = TaskJobForm.Meta.labels | {"max_minutes": "Время работы, мин"}

    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner
        self.fields["environment"].queryset = TaskEnvironment.objects.filter(
            Q(owner=None) | Q(owner=owner, source_type="snapshot"), state="ready", image_id__regex=r"^sha256:[0-9a-f]{64}$")
        self.fields["volumes"].queryset = visible_volumes(owner).filter(on_compute=True).select_related("owner")
        self.fields["home"].queryset = self.fields["volumes"].queryset.filter(owner=owner, access="private")
        self.fields["volumes"].label = "Дополнительные тома"
        # What the worker offers: every logical CPU it may run on, and its memory budget for tasks.
        self.capacity = worker_capacity()
        if self.capacity:
            self.fields["vcpus"].widget.attrs["max"], self.fields["ram_mib"].widget.attrs["max"] = self.capacity

    def clean(self):
        data = super().clean()
        if not self.owner.ssh_public_key:
            raise forms.ValidationError("Добавь публичный ключ в настройках аккаунта.")
        if not GUEST_LOGIN.fullmatch(self.owner.username):
            raise forms.ValidationError("Логин аккаунта не подходит для SSH. Обратись к администратору.")
        if self.capacity and (data.get("vcpus", 0) > self.capacity[0] or data.get("ram_mib", 0) > self.capacity[1]):
            raise forms.ValidationError(f"На Compute доступно до {self.capacity[0]} vCPU и {self.capacity[1]} МиБ RAM.")
        return data

    def save(self):
        job = super().save(commit=False)
        free = task_connections.free_ports(sandbox_image=job.environment.image_id,
                                           snapshot=str(job.environment_id) if job.environment.source_type == TaskEnvironment.Source.SNAPSHOT else None)
        with transaction.atomic():
            owner = get_user_model().objects.select_for_update().get(pk=self.owner.pk)
            if not owner.ssh_public_key or owner.ssh_public_key != self.owner.ssh_public_key or owner.username != self.owner.username:
                raise forms.ValidationError("Настройки SSH изменились. Обнови страницу.")
            if not self.fields["environment"].queryset.select_for_update().filter(
                pk=job.environment_id, image_id=job.environment.image_id
            ).first():
                raise forms.ValidationError("Окружение изменилось. Обнови страницу.")
            job.owner = owner
            job.ssh_login = owner.username
            job.ssh_key = owner.ssh_public_key
            job.image_id = job.environment.image_id
            # A sandbox is always urgent: with GPUs it preempts resumable ordinary and background
            # tasks. The form has no priority field, so nothing posted can lower it.
            job.priority = TaskJob.Priority.URGENT
            home = self.cleaned_data["home"]
            volumes = {volume.pk for volume in self.cleaned_data["volumes"]}
            if home:
                volumes.add(home.pk)
            save_job_with_volumes(job, volumes, home_id=home.pk if home else None)
            task_connections.reserve(job, [(None, 2222)], free)
        return job


@method_decorator(never_cache, name="dispatch")
class SandboxCreate(CabinetView):
    template_name = "cabinet/sandbox_create.html"

    def get_context_data(self, **kwargs):
        if "form" not in kwargs:
            kwargs["form"] = SandboxForm(owner=self.request.user, initial={"name": "Песочница"})
        return super().get_context_data(section="tasks", **kwargs)

    def post(self, request):
        form = SandboxForm(request.POST, owner=request.user)
        if form.is_valid():
            try:
                job = form.save()
            except forms.ValidationError as error:
                form.add_error(None, error)
            else:
                return redirect("cabinet:task-detail", pk=job.pk)
        return self.render_to_response(self.get_context_data(form=form))


class SaveSandbox(CabinetView):
    http_method_names = ["post"]

    @transaction.atomic
    def post(self, request, pk):
        job = get_object_or_404(TaskJob.objects.select_for_update().exclude(ssh_login=""),
                                pk=pk, owner=request.user, state="running")
        attempt = get_object_or_404(job.attempts.exclude(container_id=""), runtime=TaskAttempt.Runtime.COMPUTE,
                                    finished_at=None, stop_reason="")
        name = request.POST.get("name", "").strip()
        if not name or len(name) > 100 or "\x00" in name:
            messages.error(request, "Укажи название окружения от 1 до 100 символов.")
        elif attempt.snapshots.filter(state__in=("pending", "building")).exists():
            messages.error(request, "Окружение уже сохраняется.")
        else:
            TaskEnvironment.objects.create(owner=request.user, name=name, source_type="snapshot",
                                           snapshot_attempt=attempt, base_image=job.environment.name)
            messages.success(request, "Сохранение в очереди. Оставь песочницу запущенной до завершения.")
        return redirect("cabinet:task-detail", pk=pk)
