import argparse
import json
import os
import signal
from threading import Event
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from cabinet.task_mock import MockConfig, release, tick
from cabinet.task_worker_api import CONFIG_LIMITS


def bounded(number, minimum, maximum):
    def validate(value):
        result = number(value)
        if not minimum <= result <= maximum:
            raise argparse.ArgumentTypeError(f"Допустимые значения от {minimum} до {maximum}.")
        return result
    return validate


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def remote_poll(url, token, payload):
    request = Request(url, data=json.dumps(payload).encode(), headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}",
    }, method="POST")
    with build_opener(NoRedirects()).open(request, timeout=5) as response:
        return json.load(response)


class Command(BaseCommand):
    help = "Тестовый исполнитель задач. Имитирует GPU, сборки, контейнеры и порты."

    def add_arguments(self, parser):
        parser.add_argument("--api-url", help="Полный внутренний URL tasks/worker/poll/.")
        parser.add_argument("--gpus", type=bounded(int, 0, 2), default=2)
        parser.add_argument("--cpus", type=bounded(int, 1, 512), default=8)
        parser.add_argument("--ram-mib", type=bounded(int, 128, 1_048_576), default=16_384)
        parser.add_argument("--load", type=bounded(float, 0, 512), default=0.2)
        parser.add_argument("--cpu-threshold", type=bounded(float, 0.01, 4), default=0.7)
        parser.add_argument("--interval", type=bounded(float, 1, 5), default=2)
        parser.add_argument("--checkpoint-delay", type=bounded(int, 0, 60), default=0)
        parser.add_argument("--fail-jobs", action="store_true")
        parser.add_argument("--fail-builds", action="store_true")
        parser.add_argument("--once", action="store_true", help="Один проход очереди и выход.")

    def handle(self, *args, **options):
        config = MockConfig(
            gpu_count=options["gpus"], cpus=options["cpus"], ram_mib=options["ram_mib"], load=options["load"],
            cpu_threshold=options["cpu_threshold"], checkpoint_delay=options["checkpoint_delay"],
            fail_jobs=options["fail_jobs"], fail_builds=options["fail_builds"],
        )
        worker = uuid4()
        api_url = options["api_url"]
        token = os.environ.get("TASKS_WORKER_TOKEN", "")
        if api_url and not token:
            raise CommandError("Для --api-url задайте TASKS_WORKER_TOKEN.")
        payload = {"worker": str(worker), "configuration": {key: getattr(config, key) for key in CONFIG_LIMITS}}
        stop = Event()
        signals = (signal.SIGINT, signal.SIGTERM)
        previous = {signum: signal.signal(signum, lambda *_: stop.set()) for signum in signals}

        try:
            while not stop.is_set():
                if api_url:
                    try:
                        remote_poll(api_url, token, {**payload, "action": "tick"})
                    except (OSError, ValueError) as error:
                        if options["once"]:
                            raise CommandError("Ошибка обращения к API воркера.") from error
                        self.stderr.write(f"API воркера недоступен ({type(error).__name__}).")
                else:
                    close_old_connections()
                    tick(worker, config)
                if options["once"]:
                    break
                stop.wait(options["interval"])
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            if api_url:
                try:
                    remote_poll(api_url, token, {"worker": str(worker), "action": "release"})
                except (OSError, ValueError):
                    pass  # The lease expires if the server cannot be reached.
            else:
                release(worker)
