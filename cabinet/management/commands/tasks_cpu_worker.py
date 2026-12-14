import signal
from threading import Event
from uuid import uuid4

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from cabinet.task_mock import release
from cabinet.task_models import TaskAttempt
from cabinet.task_runtime import ContainerEngine, RuntimeUnavailable, advance_cpu, claim_cpu, cpu_metrics, remove_finished

ENGINES = (TaskAttempt.Runtime.DOCKER, TaskAttempt.Runtime.PODMAN)


class Command(BaseCommand):
    help = "Запускает локальные CPU-задачи из предварительно зарегистрированных образов."

    def add_arguments(self, parser):
        parser.add_argument("--engine", choices=ENGINES, default=TaskAttempt.Runtime.DOCKER)
        parser.add_argument("--cpu-threshold", type=float, default=0.7)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        engine = ContainerEngine(options["engine"])
        threshold = options["cpu_threshold"]
        if not 0 < threshold <= 4:
            raise CommandError("Порог CPU должен быть больше нуля и не больше 4.")
        try:
            engine.require("info", "--format", "{{.ServerVersion}}" if engine.name == "docker" else "{{.Version.Version}}")
        except RuntimeUnavailable as error:
            raise CommandError(str(error)) from error
        worker_id = uuid4()
        stop = Event()
        previous = {signum: signal.signal(signum, lambda *_: stop.set()) for signum in (signal.SIGINT, signal.SIGTERM)}
        last_error = None
        try:
            while not stop.is_set():
                close_old_connections()
                try:
                    if claim_cpu(worker_id, engine.name, cpu_metrics(), threshold):
                        active = list(TaskAttempt.objects.filter(
                            worker_id=worker_id, runtime=engine.name, finished_at__isnull=True,
                        ).values_list("pk", flat=True))
                        for attempt in active:
                            try:
                                advance_cpu(engine, worker_id, attempt)
                            except RuntimeUnavailable as error:
                                if options["once"]:
                                    raise
                                if str(error) != last_error:
                                    self.stderr.write(str(error))
                                last_error = str(error)
                        remove_finished(engine)
                    elif options["once"]:
                        raise CommandError("Очередь занята другим воркером или содержит его активные попытки.")
                except RuntimeUnavailable as error:
                    if options["once"]:
                        raise CommandError(str(error)) from error
                    if str(error) != last_error:
                        self.stderr.write(str(error))
                    last_error = str(error)
                if options["once"]:
                    break
                stop.wait(1)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            release(worker_id)
