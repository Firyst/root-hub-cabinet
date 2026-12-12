from time import sleep

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from cabinet.models import VirtualMachineRequest
from cabinet.provisioning import ACTIVE_STAGES, advance_provisioning


class Command(BaseCommand):
    help = "Обрабатывает очередь создания виртуальных машин."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Выполнить один проход очереди.")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            jobs = VirtualMachineRequest.objects.filter(stage__in=ACTIVE_STAGES).order_by("pk")
            for pk in list(jobs.values_list("pk", flat=True)):
                advance_provisioning(pk)
            if options["once"]:
                return
            sleep(2)
