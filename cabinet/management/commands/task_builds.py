import fcntl
import json
import re
import subprocess
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from cabinet.task_models import TaskEnvironment
from cabinet.task_scheduler import is_local_image
from cabinet.volume_rpc import SECRET


def remote_build(env, deleting):
    host = settings.VOLUME_COMPUTE_HOST
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
        raise ValueError("Compute не настроен.")
    cmd = ["/usr/bin/ssh", "-T", "-F", "/dev/null", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
           "-oConnectTimeout=8", "-oStrictHostKeyChecking=yes", "-oServerAliveInterval=15",
           "-oServerAliveCountMax=3", f"-oUserKnownHostsFile={SECRET}/volumes.known_hosts",
           "-i", str(SECRET / "build.key"), "rh-worker@" + host, "build"]
    request = dict(id=str(env.pk), base=env.base_image, kind=env.source_type, source=env.source, delete=deleting)
    if not deleting and env.source_type == "snapshot":
        attempt = env.snapshot_attempt
        if not (attempt and attempt.job.owner_id == env.owner_id and attempt.job.ssh_login
                and attempt.runtime == "compute" and not attempt.finished_at and attempt.job.state == "running"):
            raise ValueError("Песочница уже не выполняется. Создай новый снимок из работающей песочницы.")
        request["source"] = str(attempt.pk)
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        proc.stdin.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
        proc.stdin.close()
        for line in proc.stdout:
            yield json.loads(line)


def build_one():
    env = TaskEnvironment.objects.filter(owner__isnull=False, state__in=["pending", "deleting"]).order_by("created_at").first()
    if not env:
        return False
    record = TaskEnvironment.objects.filter(pk=env.pk)
    deleting = env.state == "deleting"
    if not record.filter(state=env.state).update(state="deleting" if deleting else "building"):
        return True
    log = ""
    success = False
    try:
        for event in remote_build(env, deleting):
            if "error" in event:
                raise ValueError(event["error"])
            if "log" in event:
                log = (log + event["log"] + "\n")[-16000:]
                record.update(build_log=log)
            if deleting and event.get("deleted"):
                record.update(state="archived", image_id="", source="", build_log="")
                success = True
            if not deleting and is_local_image(event.get("image", "")):
                record.update(state="ready", image_id=event["image"], build_log=log + "Готово.")
                success = True
        if not success:
            raise ValueError("Потеряна связь со сборщиком. Проверь ключ и журнал службы.")
    except (ValueError, OSError) as error:
        record.update(state="failed", build_log=(log + str(error).replace("\0", ""))[-16000:])
    return True


class Command(BaseCommand):
    help = "Обрабатывает очередь пользовательских окружений на Compute."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        SECRET.mkdir(exist_ok=True, mode=0o700)
        with (SECRET / "builds.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CommandError("Сборщик уже запущен.")
            TaskEnvironment.objects.filter(state="building").update(
                state="failed", build_log="Сборка прервана. Запусти пересборку.")
            while True:
                close_old_connections()
                worked = build_one()
                if options["once"]:
                    return
                if not worked:
                    time.sleep(2)
