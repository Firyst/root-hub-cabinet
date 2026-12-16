import fcntl
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from cabinet.task_models import VolumeImport
from cabinet.volume_rpc import Problem, rpc


def import_one():
    job = VolumeImport.objects.filter(status="queued").select_related("volume").order_by("pk").first()
    if not job:
        return False
    record = VolumeImport.objects.filter(pk=job.pk)
    if not record.filter(status="queued").update(status="running"):
        return True

    def progress(report):
        updated = record.filter(status="running").update(
            downloaded=report["bytes"], current=report["file"], count=report["count"],
            status="publishing" if report.get("complete") else "running",
        )
        if not updated:
            raise Problem("Загрузка отменена.")

    try:
        result = rpc(job.volume, job.action, path=job.path, name=job.name, source=job.source, progress=progress)
    except (Problem, OSError, ValueError) as error:
        record.update(status="failed", source="", error=str(error)[:300] if isinstance(error, Problem)
                      else "Ошибка соединения с хранилищем.")
    else:
        record.update(status="done", source="", downloaded=result["bytes"])
    return True


class Command(BaseCommand):
    help = "Запуск очереди загрузок в тома на единственном веб-сервере."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        lock = Path(settings.BASE_DIR) / ".secrets" / "imports.lock"
        lock.parent.mkdir(exist_ok=True, mode=0o700)
        with lock.open("a") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CommandError("Обработчик уже запущен.")
            VolumeImport.objects.filter(status__in=["running", "publishing", "stopping"]).update(
                status="failed", source="", error="Загрузка прервана. Проверь папку и повтори запрос.")
            while True:
                close_old_connections()
                worked = import_one()
                if options["once"]:
                    return
                if not worked:
                    time.sleep(2)
