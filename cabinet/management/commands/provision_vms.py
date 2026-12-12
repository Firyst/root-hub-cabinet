from time import sleep

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from cabinet.deletion import confirm_remote_deletion
from cabinet.models import VirtualMachine, VirtualMachineRequest
from cabinet.provisioning import ACTIVE_STAGES, advance_provisioning


class Command(BaseCommand):
    help = "Обрабатывает создание и удаление виртуальных машин."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Выполнить один проход очереди.")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            jobs = VirtualMachineRequest.objects.filter(stage__in=ACTIVE_STAGES).order_by("pk")
            for pk in list(jobs.values_list("pk", flat=True)):
                advance_provisioning(pk)
            deletions = VirtualMachine.objects.filter(deletion_requested_at__isnull=False)
            for pk in list(deletions.values_list("pk", flat=True)):
                confirm_remote_deletion(pk)
            if options["once"]:
                return
            sleep(2)
