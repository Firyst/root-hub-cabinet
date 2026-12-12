from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import VirtualMachine
from .proxmox import ProxmoxClient, ProxmoxError, _machine_path, machine_uuid, read_power_task, require_task


class DeletionError(Exception):
    pass


def request_remote_deletion(machine):
    client = ProxmoxClient(settings.PROXMOX_API_ENV)
    try:
        path = _machine_path(client, machine.vmid)
    except ProxmoxError:
        # Inventory may omit guests the token cannot read. Require positive confirmation.
        if str(client.get(f"/cluster/nextid?vmid={machine.vmid}")) == str(machine.vmid):
            return ""
        raise DeletionError("Proxmox не подтвердил, что VMID свободен.") from None

    status = client.get(f"{path}/status/current")
    if status.get("status") != "stopped":
        raise DeletionError("Сначала останови ВМ и дождись остановки в Proxmox.")
    config = client.get(f"{path}/config")
    if config.get("protection") or config.get("template"):
        raise DeletionError("Эта ВМ защищена от удаления или является шаблоном.")
    if machine.proxmox_uuid is None or machine_uuid(config) != machine.proxmox_uuid:
        raise DeletionError("Кабинет не смог подтвердить, что VMID принадлежит этой ВМ. Проверь привязку в Proxmox.")
    return require_task(client.delete(path))


@transaction.atomic
def confirm_remote_deletion(pk):
    machine = VirtualMachine.objects.select_for_update().filter(
        pk=pk, deletion_requested_at__isnull=False,
    ).first()
    if machine is None:
        return
    try:
        result = read_power_task(machine.deletion_upid)
    except ProxmoxError:
        result = "pending"
    if result == "success":
        machine.delete()
    elif result == "failed" or timezone.now() - machine.deletion_requested_at > timedelta(minutes=30):
        machine.deletion_requested_at = None
        machine.deletion_upid = ""
        machine.deletion_failed = True
        machine.save(update_fields=["deletion_requested_at", "deletion_upid", "deletion_failed"])
