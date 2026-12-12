import argparse
import logging
import signal
from threading import Event
from uuid import uuid4

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from cabinet.inference import claim_row, finish_row, release_worker, simulate_inference

logger = logging.getLogger(__name__)


def delay_seconds(value):
    delay = float(value)
    if not 0 <= delay <= 5:
        raise argparse.ArgumentTypeError("Задержка должна быть от 0 до 5 секунд.")
    return delay


class Command(BaseCommand):
    help = "Обрабатывает очередь инференса тестовым исполнителем."

    def add_arguments(self, parser):
        parser.add_argument("--delay", type=delay_seconds, default=1.0, help="Задержка на строку в секундах.")
        parser.add_argument("--once", action="store_true", help="Обработать не более одной строки и выйти.")

    def handle(self, *args, **options):
        stopped = Event()
        worker = uuid4()
        previous = {}

        def stop(_signum, _frame):
            stopped.set()

        try:
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous[signum] = signal.signal(signum, stop)
            while not stopped.is_set():
                close_old_connections()
                row = claim_row(worker)
                if row is not None and not stopped.wait(options["delay"]):
                    try:
                        result = simulate_inference(row.prompt)
                    except Exception as error:
                        logger.warning("Inference job %s failed (%s)", row.job_id, type(error).__name__)
                        result = None
                    finish_row(worker, row, result)
                if options["once"]:
                    break
                if row is None:
                    stopped.wait(0.5)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            release_worker(worker)
