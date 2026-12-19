import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from cabinet.model_service import ServiceError, problem, session, wake
from cabinet.task_models import TaskEnvironment, TaskVolume


class Command(BaseCommand):
    help = "Состояние моделей кабинета; wake ставит задачу-сервер в очередь без шлюза."

    def add_arguments(self, parser):
        parser.add_argument("action", nargs="?", default="status", choices=["status", "wake"])
        parser.add_argument("--model", help="Имя модели. По умолчанию единственная настроенная.")

    def handle(self, *args, **options):
        services = settings.MODEL_SERVICES
        if options["action"] == "wake":
            name = options["model"] or (next(iter(services)) if len(services) == 1 else None)
            if name is None:
                raise CommandError("Настроено несколько моделей, укажи --model.")
            try:
                result = wake(name)
            except ServiceError as error:
                raise CommandError(str(error)) from error
            self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
            return
        if not services:
            # What MODEL_SERVICES refers to: environment and volume UUIDs (docs/model.md).
            self.stdout.write("MODEL_SERVICES не настроен.")
            for environment in TaskEnvironment.objects.filter(state=TaskEnvironment.State.READY).order_by("name"):
                self.stdout.write(f"Окружение {environment.name}: {environment.pk} ({environment.image_id or 'без образа'})")
            for volume in TaskVolume.objects.filter(on_compute=True).select_related("owner").order_by("name"):
                access = "общий" if volume.access == TaskVolume.Access.SHARED else "закрытый"
                self.stdout.write(f"Том {volume.name} ({volume.owner.username}, {access}): {volume.pk}")
            return
        for name, item in services.items():
            issue = problem(name, item)
            if issue:
                self.stdout.write(f"{name}: ошибка конфигурации — {issue}")
            else:
                self.stdout.write(f"{name}: {item['title']}, засыпает через {item['idle_seconds'] // 60} мин")
        current = session()
        if current:
            usage = current["usage"] or {}
            spent = f" Запросов {usage.get('requests', 0)}, списано {current['hours']:.2f} GPU-часа." if usage else ""
            self.stdout.write(f"Сессия: {current['title']} — {current['label']}. {current['detail']}{spent}")
        else:
            self.stdout.write("Сессия: модели спят.")
