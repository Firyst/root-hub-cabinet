from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import VirtualMachine, VirtualMachineChange
from .proxmox import (
    DISK_SLOT, ProxmoxClient, ProxmoxError, _allocated_disk_mib, _machine_path, parse_snapshot,
    read_power_task, require_task,
)

FIELDS = ("vcpus", "ram_mib", "disk_mib")


class ChangeError(Exception):
    pass


def resize_disk(config):
    disks = [slot for slot in config if DISK_SLOT.fullmatch(slot) and _allocated_disk_mib({slot: config[slot]})]
    if len(disks) != 1:
        raise ChangeError("Через кабинет можно расширить ВМ с одним системным диском.")
    return disks[0]


def current_snapshot(client, machine):
    path = _machine_path(client, machine.vmid)
    status = client.get(f"{path}/status/current")
    config = client.get(f"{path}/config?current=1")
    snapshot = parse_snapshot(status, config)
    if not machine.proxmox_uuid or snapshot["proxmox_uuid"] != machine.proxmox_uuid:
        raise ChangeError("Кабинет не смог подтвердить привязку ВМ к Proxmox.")
    return path, config, snapshot


def apply_change(client, change, machine):
    path, config, snapshot = current_snapshot(client, machine)
    if snapshot["status"] != VirtualMachine.Status.STOPPED:
        raise ChangeError("Сначала останови ВМ в кабинете.")
    if any(snapshot[field] != getattr(machine, field) for field in FIELDS):
        raise ChangeError("Конфигурация изменилась в Proxmox. Проверь текущие значения и повтори запрос.")
    disk = resize_disk(config) if change.disk_mib > machine.disk_mib else None
    options = {}
    if change.vcpus != machine.vcpus:
        options.update(sockets=1, cores=change.vcpus, vcpus=change.vcpus)
    if change.ram_mib != machine.ram_mib:
        options.update(memory=change.ram_mib, balloon=0)
    # Apply CPU/RAM first. If disk resize later fails, the actual config is synced.
    if options:
        if config.get("digest"):
            options["digest"] = config["digest"]
        client.put(f"{path}/config", options)
    if disk:
        task = client.put(f"{path}/resize", {"disk": disk, "size": f"{change.disk_mib}M"})
        if task:
            return require_task(task)
    return ""


@transaction.atomic
def advance_change(pk):
    owner_id = VirtualMachine.objects.filter(pk=pk).values_list("owner_id", flat=True).first()
    owner = get_user_model().objects.select_for_update().filter(pk=owner_id).first()
    if owner is None:
        return
    machine = VirtualMachine.objects.select_for_update().filter(pk=pk, owner=owner).first()
    if machine is None:
        return
    change = VirtualMachineChange.objects.filter(machine=machine, pending=True).first()
    if change is None:
        return
    if change.owner_id != machine.owner_id:
        change.pending = False
        change.error = "Изменился владелец ВМ."
        change.save(update_fields=["pending", "error"])
        return

    try:
        client = ProxmoxClient(settings.PROXMOX_API_ENV)
    except ProxmoxError:
        return

    if not change.reconcile:
        if change.task_upid:
            try:
                result = read_power_task(change.task_upid, client)
            except ProxmoxError:
                return
            if result == "pending":
                return
            if result == "failed":
                change.error = "Proxmox не подтвердил расширение диска."
        elif timezone.now() - change.requested_at > timedelta(minutes=30):
            change.error = "Истекло время ожидания изменения конфигурации."
        else:
            try:
                change.task_upid = apply_change(client, change, machine)
            except ChangeError as error:
                change.error = str(error)
            except ProxmoxError:
                change.error = "Proxmox отклонил изменение или не подтвердил его."
            if change.task_upid:
                change.save(update_fields=["task_upid"])
                return
        change.reconcile = True
        change.save(update_fields=["reconcile", "error"])

    try:
        _, _, snapshot = current_snapshot(client, machine)
    except ProxmoxError:
        try:
            free = str(client.get(f"/cluster/nextid?vmid={machine.vmid}")) == str(machine.vmid)
        except ProxmoxError:
            free = False
        if not free:
            return  # Keep the quota reserved while the actual resources are unknown.
        change.error = "ВМ уже удалена из Proxmox."
    except ChangeError as error:
        change.error = str(error)
    else:
        VirtualMachine.objects.filter(pk=machine.pk).update(proxmox_synced_at=timezone.now(), **snapshot)
        if not change.error and any(snapshot[field] != getattr(change, field) for field in FIELDS):
            change.error = "Proxmox вернул другие параметры. Проверь текущую конфигурацию ВМ."
    change.pending = False
    change.save(update_fields=["pending", "error"])
