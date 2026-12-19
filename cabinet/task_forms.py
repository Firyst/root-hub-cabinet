import shlex

from django import forms
from django.db import transaction
from django.db.models import Q

from compute.build import PYTHON, recipe

from . import task_connections
from .task_models import BASE_IMAGE, TaskEnvironment, TaskJob, TaskQuota, TaskScript, TaskVolume
from .task_volumes import save_job_with_volumes, visible_volumes


class TaskEnvironmentForm(forms.Form):
    name = forms.CharField(label="Название окружения", max_length=100)
    base_image = forms.ChoiceField(label="Базовый образ", required=False, initial=PYTHON, choices=[
        (PYTHON, "Python 3.12 · slim"), ("ubuntu:26.04", "Ubuntu 26.04"),
        ("localhost/rh-torch:rocm62", "PyTorch 2.5.1 · ROCm 6.2"),
    ])
    source_type = forms.ChoiceField(label="Формат", choices=[item for item in TaskEnvironment.Source.choices if item[0] != "snapshot"])
    recipe = forms.FileField(label="Файл сборки", help_text="Текстовый файл UTF-8 до 64 КиБ.")

    def clean_recipe(self):
        upload = self.cleaned_data["recipe"]
        if upload.size > 65_536:
            raise forms.ValidationError("Файл должен занимать не более 64 КиБ.")
        try:
            source = upload.read().decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise forms.ValidationError("Сохраните файл в UTF-8.") from error
        if "\x00" in source or not source.strip():
            raise forms.ValidationError("Загрузите непустой текстовый файл.")
        return source

    def clean(self):
        cleaned = super().clean()
        if "source_type" in cleaned and "recipe" in cleaned:
            base = cleaned.get("base_image") or (PYTHON if cleaned["source_type"] == "requirements" else BASE_IMAGE)
            cleaned["base_image"] = base
            try:
                recipe(base, cleaned["source_type"], cleaned["recipe"])
            except ValueError as error:
                self.add_error("recipe", str(error))
        return cleaned

    def save(self, owner):
        return TaskEnvironment.objects.create(
            owner=owner, name=self.cleaned_data["name"], source_type=self.cleaned_data["source_type"],
            source=self.cleaned_data["recipe"], base_image=self.cleaned_data["base_image"],
        )


class VolumeChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, volume):
        return f"{volume} · {volume.mount_path}"


class TaskJobForm(forms.ModelForm):
    gpu_count = forms.TypedChoiceField(label="Число GPU", choices=[(count, count) for count in range(3)], coerce=int, initial=0)
    script = forms.FileField(label="Скрипт или проект", required=False,
        help_text="Необязательно. Файл .py, .sh или Python ZIP с __main__.py в корне, до 4 МиБ.")
    command = forms.CharField(
        label="Команда и аргументы", required=False, max_length=4096,
        help_text="Со скриптом укажи только аргументы. Без скрипта оставь пустым для команды из образа.",
    )
    volumes = VolumeChoices(
        label="Тома", queryset=TaskVolume.objects.none(), required=False, widget=forms.CheckboxSelectMultiple,
        help_text="Можно выбрать несколько. Общие тома других пользователей доступны для чтения.",
    )

    class Meta:
        model = TaskJob
        fields = ("name", "environment", "gpu_count", "vcpus", "ram_mib", "max_minutes", "priority", "resumable",
                  "script", "command", "volumes", "container_port", "protocol")
        labels = {
            "name": "Название", "environment": "Окружение", "vcpus": "Лимит vCPU", "ram_mib": "Лимит RAM, МиБ",
            "max_minutes": "Максимальное время попытки, мин", "priority": "Приоритет",
            "resumable": "Разрешить вытеснение задачи",
            "container_port": "Порт внутри контейнера", "protocol": "Протокол",
        }
        help_texts = {
            "container_port": "Необязательно. В тестовом режиме проброс имитируется.",
            "resumable": (
                "Срочная задача может вытеснить обычную или фоновую GPU-задачу. По SIGTERM сохрани чекпоинт на свой том, "
                "выведи RH_CHECKPOINT_SAVED и заверши скрипт с кодом 0 за 3 минуты. После перезагрузки "
                "Compute повторный запуск возможен и без чекпоинта. При RH_RESUMED=1 загрузи последнее сохранение."
            ),
        }

    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner
        self.connections = []
        if not self.data.get("container_port"):
            self.fields.pop("container_port")
            self.fields.pop("protocol")
        if hasattr(self.data, "getlist"):
            self.connections = list(zip(*(self.data.getlist(k)[:5] for k in ("kind", "address", "target"))))
        access = Q(owner=owner) | Q(owner__isnull=True)
        self.fields["environment"].queryset = TaskEnvironment.objects.filter(access, state=TaskEnvironment.State.READY)
        self.fields["volumes"].queryset = visible_volumes(owner).select_related("owner")
        if not owner.is_superuser:
            self.fields["priority"].choices = [
                choice for choice in TaskJob.Priority.choices if choice[0] != TaskJob.Priority.URGENT
            ]

    def clean_script(self):
        upload = self.cleaned_data["script"]
        if not upload:
            return None
        ext = upload.name.lower().split(".")[-1]
        if ext not in ("py", "sh", "zip") or "." not in upload.name or upload.size > 4 * 1024**2:
            raise forms.ValidationError("Выбери .py, .sh или .zip до 4 МиБ.")
        raw = upload.read()
        if ext == "zip":
            if not raw.startswith(b"PK\x03\x04"):
                raise forms.ValidationError("Нужен ZIP с __main__.py.")
        else:
            try:
                raw.decode("utf-8")
            except UnicodeError:
                raise forms.ValidationError("Сохрани скрипт в UTF-8.")
            if b"\0" in raw:
                raise forms.ValidationError("Нужен текстовый скрипт.")
        return {"name": upload.name, "ext": ext, "data": raw}

    def clean(self):
        cleaned = super().clean()
        self.routes = task_connections.parse(self.data) if hasattr(self.data, "getlist") else []
        if self.routes and cleaned.get("container_port"):
            raise forms.ValidationError("Не смешивай старый и новый формат подключения.")
        script = cleaned.get("script")
        env = cleaned.get("environment")
        if (cleaned.get("resumable") and env and env.image_id.startswith("sha256:")
                and not any(v.owner_id == self.owner.pk for v in cleaned.get("volumes", ()))):
            self.add_error("volumes", "Для чекпоинтов выбери хотя бы один свой том с доступом на запись.")
        if script and env and script["ext"] != "sh":
            if env.owner_id and env.base_image == BASE_IMAGE and env.source:
                self.add_error("script", "Для Python выбери окружение с Python или PyTorch.")
        return cleaned

    def clean_command(self):
        try:
            return shlex.split(self.cleaned_data["command"])
        except ValueError as error:
            raise forms.ValidationError("Проверьте кавычки в команде.") from error

    def save(self):
        free = task_connections.free_ports() if self.routes else set()
        return self.save_reserved(free)

    @transaction.atomic
    def save_reserved(self, free):
        job = super().save(commit=False)
        current = TaskEnvironment.objects.select_for_update().filter(pk=job.environment_id, state="ready").first()
        if not current or current.image_id != job.environment.image_id:
            raise forms.ValidationError("Окружение изменилось. Обнови страницу.")
        job.owner = self.owner
        job.image_id = job.environment.image_id
        job.argv = self.cleaned_data["command"]
        script = self.cleaned_data.get("script")
        if script:
            content = script["data"]
            job.assets = [{"name": script["name"], "ext": script["ext"]}]
            runner = ["/bin/sh"] if script["ext"] == "sh" else ["python", "-u"]
            job.argv = runner + ["/rh-script." + script["ext"], *job.argv]
        volume_ids = {volume.pk for volume in self.cleaned_data["volumes"]}
        save_job_with_volumes(job, volume_ids)
        task_connections.reserve(job, self.routes, free)
        if script:
            TaskScript.objects.create(job=job, content=content)
        return job


class TaskQuotaForm(forms.ModelForm):
    class Meta:
        model = TaskQuota
        fields = ("monthly_gpu_hours",)


class TaskVolumeForm(forms.ModelForm):
    class Meta:
        model = TaskVolume
        fields = ("name", "storage", "access")


class TaskVolumeAccessForm(forms.Form):
    access = forms.ChoiceField(label="Доступ", choices=TaskVolume.Access.choices)
