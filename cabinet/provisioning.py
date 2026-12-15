import logging
import re
import secrets
import string
import subprocess
from datetime import timedelta
from urllib.parse import quote, urlencode

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import VirtualMachine, VirtualMachineRequest
from .proxmox import ProxmoxClient, ProxmoxError, _allocated_disk_mib, machine_uuid, read_power_task, require_task

TEMPLATE_VMID = 888
STORAGE = "local-zfs"
BOOT_DISK = "scsi0"
READY_TAG = "root-hub-ready"
VM_IDS = range(101, 200)
GUEST_LOGIN = re.compile(r"[a-z_][a-z0-9_-]{0,31}\Z")
PASSWORD_ALPHABET = string.ascii_letters + string.digits + "!@#%+=_-"
Stage = VirtualMachineRequest.Stage
ACTIVE_STAGES = (Stage.QUEUED, Stage.CLONING, Stage.CONFIGURE, Stage.RESIZING, Stage.START, Stage.STARTING)
logger = logging.getLogger(__name__)


class ProvisionError(Exception):
    pass


def new_password():
    password = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(10))
    try:
        result = subprocess.run(
            ["openssl", "passwd", "-6", "-stdin"], input=password + "\n", text=True,
            capture_output=True, check=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        raise ProvisionError("Не удалось подготовить временный пароль.") from None
    return password, result.stdout.strip()


def provision_target(disk_mib):
    client = ProxmoxClient(settings.PROXMOX_API_ENV)
    items = client.get("/cluster/resources?type=vm")
    if not isinstance(items, list):
        raise ProxmoxError("Некорректный список ВМ.")
    used = {item["vmid"] for item in items if isinstance(item, dict) and type(item.get("vmid")) is int}
    source = next((item for item in items if isinstance(item, dict)
                   and item.get("vmid") == TEMPLATE_VMID and item.get("type") == "qemu"), None)
    if not source or not source.get("node"):
        raise ProvisionError("Исходная ВМ 888 недоступна в Proxmox.")
    if source.get("status") != "stopped":
        raise ProvisionError("Для клонирования ВМ 888 должна быть выключена.")
    node = source["node"]
    base = f"/nodes/{quote(node, safe='')}"
    config = client.get(f"{base}/qemu/{TEMPLATE_VMID}/config")
    tags = (config.get("tags") or "").split(";")
    if READY_TAG not in tags:
        raise ProvisionError("ВМ 888 ещё не помечена как готовая для выдачи временных паролей.")
    if not any(isinstance(value, str) and "cloudinit" in value.split(",")[0] for value in config.values()):
        raise ProvisionError("На ВМ 888 отсутствует CloudInit Drive.")
    if config.get("cicustom"):
        raise ProvisionError("У ВМ 888 задан cicustom. Проверь, что используется штатный Cloud-Init.")
    source_disk = _allocated_disk_mib({BOOT_DISK: config.get(BOOT_DISK)})
    if not source_disk or _allocated_disk_mib(config) != source_disk:
        raise ProvisionError("Для ВМ 888 ожидается один системный диск scsi0.")
    if disk_mib < source_disk:
        raise ProvisionError("Запрошенный диск меньше системного диска ВМ 888.")
    storage = client.get(f"{base}/storage/{STORAGE}/status")
    if not storage.get("active") or not storage.get("enabled"):
        raise ProvisionError("Хранилище local-zfs недоступно.")
    verify_local_bridges(client, config)
    return node, used


def verify_local_bridges(client, config):
    for key, value in config.items():
        if not re.fullmatch(r"net[0-9]+", key) or not isinstance(value, str):
            continue
        options = dict(part.split("=", 1) for part in value.split(",") if "=" in part)
        bridge = options.get("bridge", "")
        if not re.fullmatch(r"vmbr[0-9]+", bridge):
            continue
        path = f"/sdn/zones/localnetwork/{bridge}"
        if options.get("tag", "").isdigit():
            path += f"/{options['tag']}"
        permissions = client.get(f"/access/permissions?{urlencode({'path': path})}")
        if "SDN.Use" not in permissions.get(path, {}):
            raise ProvisionError(f"У токена Proxmox нет права SDN.Use на {path}.")


def guest_path(job):
    return f"/nodes/{quote(job.node, safe='')}/qemu/{job.machine.vmid}"


def provision_step(client, job):
    machine = job.machine
    path = guest_path(job)
    if job.stage == Stage.QUEUED:
        source = f"/nodes/{quote(job.node, safe='')}/qemu/{TEMPLATE_VMID}"
        return Stage.CLONING, require_task(client.post(f"{source}/clone", {
            "newid": machine.vmid, "name": f"vm-{machine.name}", "full": 1, "storage": STORAGE,
        }))

    if job.stage == Stage.CONFIGURE:
        config = client.get(f"{path}/config")
        disk = _allocated_disk_mib({BOOT_DISK: config.get(BOOT_DISK)})
        if not disk or disk > machine.disk_mib or not config[BOOT_DISK].startswith(f"{STORAGE}:"):
            raise ProvisionError("Некорректный размер или хранилище диска клона.")
        identity = machine_uuid(config)
        if identity is not None and identity != machine.proxmox_uuid:
            machine.proxmox_uuid = identity
            machine.save(update_fields=["proxmox_uuid"])
        options = {
            "sockets": 1, "cores": machine.vcpus, "vcpus": machine.vcpus,
            "memory": machine.ram_mib, "balloon": 0, "onboot": 1,
            "ciuser": machine.guest_username, "cipassword": job.password_hash,
            "ipconfig0": f"ip=192.168.100.{machine.vmid}/24,gw=192.168.100.1",
            "boot": f"order={BOOT_DISK}",
        }
        if job.ssh_public_key:
            options["sshkeys"] = quote(job.ssh_public_key, safe="")
        elif config.get("sshkeys"):
            options["delete"] = "sshkeys"
        client.put(f"{path}/config", options)
        if disk == machine.disk_mib:
            return Stage.START, ""
        task = client.put(f"{path}/resize", {"disk": BOOT_DISK, "size": f"{machine.disk_mib}M"})
        # Proxmox versions with synchronous resize return no UPID.
        return (Stage.RESIZING, require_task(task)) if task else (Stage.START, "")

    if job.stage == Stage.START:
        return Stage.STARTING, require_task(client.post(f"{path}/status/start"))

    result = read_power_task(job.task_upid, client)
    if result == "pending":
        return job.stage, job.task_upid
    if result == "failed":
        raise ProvisionError("Задача Proxmox завершилась ошибкой.")
    return {
        Stage.CLONING: Stage.CONFIGURE, Stage.RESIZING: Stage.START, Stage.STARTING: Stage.COMPLETE,
    }[job.stage], ""


@transaction.atomic
def advance_provisioning(pk):
    job = VirtualMachineRequest.objects.select_for_update().filter(pk=pk, stage__in=ACTIVE_STAGES).first()
    if job is None:
        return
    # Lock the linked VM so it can't be reassigned or removed during an API action.
    job.machine = VirtualMachine.objects.select_for_update().get(pk=job.machine_id)
    try:
        if job.machine.owner_id != job.owner_id or job.machine.status != VirtualMachine.Status.CREATING:
            raise ProvisionError("Изменилась запись ВМ.")
        if timezone.now() - job.created_at > timedelta(minutes=30):
            raise ProvisionError("Истекло время ожидания создания.")
        client = ProxmoxClient(settings.PROXMOX_API_ENV)
        stage, task = provision_step(client, job)
    except (ProvisionError, ProxmoxError) as error:
        code = getattr(error.__cause__, "code", None)
        if (isinstance(error, ProxmoxError) and job.stage in (Stage.CLONING, Stage.RESIZING, Stage.STARTING)
                and (code is None or code >= 500)):
            return  # Retry read-only checks until the deadline.
        logger.warning("VM %s provisioning failed at %s (HTTP %s): %s", job.machine.vmid, job.stage, code, error)
        stage, task = Stage.FAILED, ""

    if (stage, task) == (job.stage, job.task_upid):
        return
    job.stage, job.task_upid = stage, task
    if stage not in (Stage.QUEUED, Stage.CLONING, Stage.CONFIGURE):
        job.password_hash = ""
    job.save(update_fields=["stage", "task_upid", "password_hash"])
    if stage in (Stage.COMPLETE, Stage.FAILED):
        job.machine.status = VirtualMachine.Status.RUNNING if stage == Stage.COMPLETE else VirtualMachine.Status.CREATE_FAILED
        job.machine.proxmox_synced_at = None
        if stage == Stage.COMPLETE:
            job.machine.initialization = VirtualMachine.Initialization.PENDING
            job.machine.initialization_started_at = timezone.now()
        job.machine.save(update_fields=["status", "proxmox_synced_at", "initialization", "initialization_started_at"])
