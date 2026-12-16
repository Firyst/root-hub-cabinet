import re
import shlex

from django import forms
from django.db.models import Q

from .task_models import BASE_IMAGE, TaskEnvironment, TaskJob, TaskQuota, TaskVolume
from .task_volumes import save_job_with_volumes, visible_volumes


def validate_dockerfile(source):
    # Keep the mock contract explicit. Each stage starts from Ubuntu or an
    # earlier stage, and every recipe uses a literal FROM instead of build args.
    aliases = set()
    found = False
    for line in re.sub(r"\\[ \t]*\r?\n", " ", source).splitlines():
        parts = line.split()
        if not parts or parts[0].upper() != "FROM":
            continue
        found = True
        parts = parts[1:]
        if parts and parts[0] == "--platform=linux/amd64":
            parts = parts[1:]
        if len(parts) not in (1, 3) or parts[0] not in {BASE_IMAGE, *aliases}:
            raise forms.ValidationError(f"Каждый FROM должен указывать {BASE_IMAGE} или предыдущий этап.")
        if len(parts) == 3:
            if parts[1].upper() != "AS" or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[2]):
                raise forms.ValidationError("Не удалось прочитать имя этапа Dockerfile.")
            aliases.add(parts[2])
    if not found:
        raise forms.ValidationError(f"Dockerfile должен содержать FROM {BASE_IMAGE}.")


class TaskEnvironmentForm(forms.Form):
    name = forms.CharField(label="Название окружения", max_length=100)
    source_type = forms.ChoiceField(label="Формат", choices=TaskEnvironment.Source.choices)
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
        if cleaned.get("source_type") == TaskEnvironment.Source.DOCKERFILE and "recipe" in cleaned:
            try:
                validate_dockerfile(cleaned["recipe"])
            except forms.ValidationError as error:
                self.add_error("recipe", error)
        return cleaned

    def save(self, owner):
        return TaskEnvironment.objects.create(
            owner=owner, name=self.cleaned_data["name"], source_type=self.cleaned_data["source_type"],
            source=self.cleaned_data["recipe"],
        )


class VolumeChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, volume):
        return f"{volume} · {volume.mount_path}"


class TaskJobForm(forms.ModelForm):
    gpu_count = forms.TypedChoiceField(label="Число GPU", choices=[(count, count) for count in range(3)], coerce=int, initial=0)
    command = forms.CharField(
        label="Команда и аргументы", required=False, max_length=4096,
        help_text="Пустое поле использует команду из образа.",
    )
    volumes = VolumeChoices(
        label="Тома", queryset=TaskVolume.objects.none(), required=False, widget=forms.CheckboxSelectMultiple,
        help_text="Можно выбрать несколько. Общие тома других пользователей доступны для чтения.",
    )

    class Meta:
        model = TaskJob
        fields = ("name", "environment", "gpu_count", "vcpus", "ram_mib", "max_minutes", "priority", "resumable",
                  "command", "volumes", "container_port", "protocol")
        labels = {
            "name": "Название", "environment": "Окружение", "vcpus": "Лимит vCPU", "ram_mib": "Лимит RAM, МиБ",
            "max_minutes": "Максимальное время попытки, мин", "priority": "Приоритет",
            "resumable": "Скрипт умеет сохранять чекпоинт и продолжать работу",
            "container_port": "Порт внутри контейнера", "protocol": "Протокол",
        }
        help_texts = {"container_port": "Необязательно. В тестовом режиме проброс имитируется."}

    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner
        access = Q(owner=owner) | Q(owner__isnull=True)
        self.fields["environment"].queryset = TaskEnvironment.objects.filter(access, state=TaskEnvironment.State.READY)
        self.fields["volumes"].queryset = visible_volumes(owner).select_related("owner")
        if not owner.is_superuser:
            self.fields["priority"].choices = [
                choice for choice in TaskJob.Priority.choices if choice[0] != TaskJob.Priority.URGENT
            ]

    def clean_command(self):
        try:
            return shlex.split(self.cleaned_data["command"])
        except ValueError as error:
            raise forms.ValidationError("Проверьте кавычки в команде.") from error

    def save(self):
        job = super().save(commit=False)
        job.owner = self.owner
        job.image_id = job.environment.image_id
        job.argv = self.cleaned_data["command"]
        volume_ids = {volume.pk for volume in self.cleaned_data["volumes"]}
        save_job_with_volumes(job, volume_ids)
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
