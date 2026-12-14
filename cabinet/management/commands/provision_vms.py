import signal
from threading import Event

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from cabinet.deletion import confirm_remote_deletion
from cabinet.models import VirtualMachine, VirtualMachineChange, VirtualMachineRequest
from cabinet.provisioning import ACTIVE_STAGES, advance_provisioning
from cabinet.reconfiguration import advance_change


class Command(BaseCommand):
    help = "Обрабатывает создание, изменение и удаление виртуальных машин."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Выполнить один проход очереди.")

    def handle(self, *args, **options):
        stopped = Event()
        if options["once"]:
            self.advance_queue(stopped)
            return

        def stop(_signum, _frame):
            # Let the current API call and its DB update complete.
            stopped.set()

        handlers = {signum: signal.signal(signum, stop) for signum in (signal.SIGTERM, signal.SIGINT)}
        try:
            while not stopped.is_set():
                self.advance_queue(stopped)
                stopped.wait(2)
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)

    @staticmethod
    def advance_queue(stopped):
        close_old_connections()
        jobs = VirtualMachineRequest.objects.filter(stage__in=ACTIVE_STAGES).order_by("pk")
        deletions = VirtualMachine.objects.filter(deletion_requested_at__isnull=False)
        changes = VirtualMachineChange.objects.filter(pending=True)
        for pending, handle in (
            (jobs.values_list("pk", flat=True), advance_provisioning),
            (deletions.values_list("pk", flat=True), confirm_remote_deletion),
            (changes.values_list("machine_id", flat=True), advance_change),
        ):
            for pk in pending:
                if stopped.is_set():
                    return
                handle(pk)
