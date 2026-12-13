import argparse
import signal
from threading import Event
from uuid import uuid4

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from cabinet.task_mock import MockConfig, release, tick


def bounded(number, minimum, maximum):
    def validate(value):
        result = number(value)
        if not minimum <= result <= maximum:
            raise argparse.ArgumentTypeError(f"Допустимые значения от {minimum} до {maximum}.")
        return result
    return validate


class Command(BaseCommand):
    help = "Тестовый исполнитель задач. Имитирует GPU, сборки, контейнеры и порты."

    def add_arguments(self, parser):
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
        stop = Event()
        signals = (signal.SIGINT, signal.SIGTERM)
        previous = {signum: signal.signal(signum, lambda *_: stop.set()) for signum in signals}

        try:
            while not stop.is_set():
                close_old_connections()
                tick(worker, config)
                if options["once"]:
                    break
                stop.wait(options["interval"])
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            release(worker)
