from django.core.management.base import BaseCommand, CommandError

from cabinet.management.commands.tasks_cpu_worker import ENGINES
from cabinet.task_models import TaskEnvironment
from cabinet.task_runtime import ContainerEngine, RuntimeUnavailable
from cabinet.task_scheduler import is_local_image


class Command(BaseCommand):
    help = "Регистрирует локальный CPU-образ, подготовленный администратором, для пользователей кабинета."

    def add_arguments(self, parser):
        parser.add_argument("image")
        parser.add_argument("--name", required=True)
        parser.add_argument("--engine", choices=ENGINES, default="docker")

    def handle(self, image, **options):
        if (not image or image.startswith("-") or not options["name"].strip() or len(options["name"]) > 100):
            raise CommandError("Укажите имя образа и название окружения длиной до 100 символов.")
        try:
            image_id = ContainerEngine(options["engine"]).image_id(image)
        except RuntimeUnavailable as error:
            raise CommandError(str(error)) from error
        if not is_local_image(image_id):
            raise CommandError("Движок не вернул полный идентификатор образа.")
        environment, _ = TaskEnvironment.objects.get_or_create(
            owner=None, name=options["name"], image_id=image_id, state=TaskEnvironment.State.READY,
            defaults={"source_type": TaskEnvironment.Source.DOCKERFILE, "build_log": f"Локальный образ {image}."},
        )
        self.stdout.write(f"{environment.name} · {environment.image_id}")
