import json
import re
import shlex
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from ipaddress import ip_interface
from math import ceil, isfinite
from urllib.error import URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import VirtualMachine

REFRESH_INTERVAL = timedelta(seconds=25)
POWER_ACTIONS = {"start": "start", "stop": "shutdown", "reboot": "reboot"}
DISK_SLOT = re.compile(r"(?:ide|sata|scsi|virtio)[0-9]+")
DISK_SIZE = re.compile(r"([0-9]+(?:\.[0-9]+)?)([KMGTPE]?)")


class ProxmoxError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ProxmoxClient:
    def __init__(self, path):
        try:
            config = {}
            for line in path.read_text().splitlines():
                key, sep, raw = line.strip().partition("=")
                if sep and key.strip() in {
                    "PROXMOX_URL", "PROXMOX_TOKEN_ID", "PROXMOX_TOKEN_SECRET", "PROXMOX_CA_FILE",
                }:
                    values = shlex.split(raw, comments=True)
                    if len(values) == 1:
                        config[key.strip()] = values[0]

            url = config["PROXMOX_URL"].rstrip("/")
            address = urlsplit(url)
            if (
                address.scheme != "https" or not address.hostname
                or address.username or address.password or address.query or address.fragment
                or address.path not in {"", "/api2/json"}
            ):
                raise ValueError("Invalid API URL")
            token = config["PROXMOX_TOKEN_ID"]
            secret = config["PROXMOX_TOKEN_SECRET"]
            if not re.fullmatch(r"[^@!\s=]+@[^@!\s=]+![^@!\s=]+", token) or any(
                char.isspace() for char in secret
            ):
                raise ValueError("Invalid API credentials")
            ca = config.get("PROXMOX_CA_FILE")
            context = ssl.create_default_context(cafile=path.parent / ca if ca else None)
        except (KeyError, OSError, ValueError) as error:
            raise ProxmoxError("Настройки подключения Proxmox недоступны.") from error

        self.url = url if address.path else f"{url}/api2/json"
        self.headers = {"Authorization": f"PVEAPIToken={token}={secret}"}
        self.ssl_context = context
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())

    def get(self, path):
        return self._request(path, method="GET")

    def post(self, path, params=None):
        return self._request(path, method="POST", params=params)

    def put(self, path, params):
        return self._request(path, method="PUT", params=params)

    def delete(self, path):
        return self._request(path, method="DELETE")

    def _request(self, path, *, method, params=None):
        try:
            request = Request(
                self.url + path, headers=self.headers, method=method,
                data=urlencode(params or {}).encode() if method in {"POST", "PUT"} else None,
            )
            with self.opener.open(request, timeout=3) as response:
                return json.load(response)["data"]
        except (URLError, OSError, ValueError, KeyError, TypeError, UnicodeError) as error:
            raise ProxmoxError("Не удалось получить ответ Proxmox.") from error


def _allocated_disk_mib(config):
    total = Decimal(0)
    for name, options in config.items():
        if not DISK_SLOT.fullmatch(name):
            continue
        if not isinstance(options, str):
            return None
        volume, *settings = options.split(",")
        volume = volume.removeprefix("file=")
        if volume in ("none", "cdrom") or "media=cdrom" in settings or volume.endswith("cloudinit"):
            continue
        size = next((item[5:] for item in settings if item.startswith("size=")), "")
        match = DISK_SIZE.fullmatch(size)
        if not match:
            return None
        amount, unit = match.groups()
        total += Decimal(amount) * (Decimal(1024) ** (" KMGTPE".index(unit or " ") - 2))
    return ceil(total)


def _integer(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    if isinstance(value, str) and not re.fullmatch(r"[0-9]{1,10}", value):
        return None
    number = int(value)
    return number if 0 < number <= 2_147_483_647 else None


def _mib(size):
    if type(size) is not int or size < 0:
        return None
    return (size + 1024 ** 2 - 1) // (1024 ** 2)


def _usage_percent(used, capacity):
    if type(used) not in (int, float) or type(capacity) not in (int, float):
        return None
    if capacity <= 0 or used < 0:
        return None
    percent = 100 * (used / capacity)
    return min(percent, 100.0) if isfinite(percent) else None


def machine_uuid(config):
    for option in (config.get("smbios1") or "").split(","):
        if option.startswith("uuid="):
            try:
                return UUID(option.removeprefix("uuid="))
            except ValueError:
                return None
    return None


def _snapshot(client, path):
    status = client.get(f"{path}/status/current")
    config = client.get(f"{path}/config?current=1")
    return parse_snapshot(status, config)


def parse_snapshot(status, config):
    if not isinstance(status, dict) or not isinstance(config, dict) or not config:
        raise ProxmoxError("Неполный ответ Proxmox.")

    state = status.get("status")
    if state == "running" and status.get("qmpstatus") in ("paused", "suspended"):
        state = VirtualMachine.Status.PAUSED
    if not isinstance(state, str) or state not in VirtualMachine.Status.values or not state:
        raise ProxmoxError("Неизвестный статус ВМ.")

    cores = _integer(config.get("cores", 1))
    sockets = _integer(config.get("sockets", 1))
    vcpus = _integer(cores * sockets) if cores and sockets else None
    if "cores" not in config and "sockets" not in config:
        vcpus = _integer(status.get("cpus")) or vcpus

    memory = config.get("memory")
    if isinstance(memory, str) and "=" in memory:
        memory = next((part[8:] for part in memory.split(",") if part.startswith("current=")), None)
    ram_mib = _integer(memory)
    if ram_mib is None and isinstance(status.get("maxmem"), int):
        ram_mib = _integer(status["maxmem"] // (1024 ** 2))

    disk_mib = _allocated_disk_mib(config)
    if vcpus is None or ram_mib is None or disk_mib is None or disk_mib > 2_147_483_647:
        raise ProxmoxError("Неполные данные о ресурсах ВМ.")
    uptime = status.get("uptime")
    if state == VirtualMachine.Status.STOPPED or type(uptime) is not int or not 0 <= uptime < 2 ** 63:
        uptime = None
    memory_used = status.get("mem")
    return {
        "status": state,
        "proxmox_uuid": machine_uuid(config),
        "ram_used_mib": _mib(memory_used) if state != VirtualMachine.Status.STOPPED else None, "vcpus": vcpus, "ram_mib": ram_mib,
        "disk_mib": disk_mib, "uptime_seconds": uptime,
        "cpu_usage_percent": (
            None if state == VirtualMachine.Status.STOPPED else _usage_percent(status.get("cpu"), 1)
        ),
        "ram_usage_percent": (
            None if state == VirtualMachine.Status.STOPPED
            else _usage_percent(status.get("mem"), status.get("maxmem"))
        ),
    }


def initialization_state(client, path, machine, status, now):
    initialization = VirtualMachine.Initialization
    if status != VirtualMachine.Status.RUNNING or machine.initialization not in (initialization.PENDING, initialization.UNKNOWN):
        return machine.initialization
    try:
        params = urlencode({"file": "/run/cloud-init/result.json"})
        response = client.get(f"{path}/agent/file-read?{params}")
        content = response["content"]
        if not response.get("truncated") and len(content) <= 65536:
            result = json.loads(content)["v1"]
            errors = result.get("errors")
            source = result.get("datasource")
            if isinstance(errors, list):
                if errors or not isinstance(source, str) or not source.startswith("DataSourceNoCloud"):
                    return initialization.FAILED
                return initialization.READY
    except (ProxmoxError, ValueError, TypeError, KeyError, AttributeError):
        pass
    if machine.initialization_started_at and now - machine.initialization_started_at > timedelta(minutes=15):
        return initialization.UNKNOWN
    return machine.initialization


def _qemu_nodes(inventory):
    return {
        item["vmid"]: item["node"]
        for item in inventory
        if isinstance(item, dict) and item.get("type") == "qemu"
        and isinstance(item.get("vmid"), int) and isinstance(item.get("node"), str)
    }


def refresh_virtual_machines(machines):
    """Update cached data and report whether every requested VM could be refreshed."""
    started = timezone.now()
    stale = [
        machine for machine in machines
        if not machine.management_blocked
        and (not machine.proxmox_synced_at or started - machine.proxmox_synced_at >= REFRESH_INTERVAL)
    ]
    if not stale:
        return True

    try:
        client = ProxmoxClient(settings.PROXMOX_API_ENV)
        inventory = client.get("/cluster/resources?type=vm")
        if not isinstance(inventory, list):
            raise ProxmoxError("Некорректный список ВМ.")
    except ProxmoxError:
        return False

    nodes = _qemu_nodes(inventory)

    def read(machine):
        node = nodes.get(machine.vmid)
        if not node:
            return None
        try:
            path = f"/nodes/{quote(node, safe='')}/qemu/{machine.vmid}"
            snapshot = _snapshot(client, path)
            if machine.proxmox_uuid is None or machine.proxmox_uuid == snapshot["proxmox_uuid"]:
                snapshot["initialization"] = initialization_state(client, path, machine, snapshot["status"], started)
            return snapshot
        except ProxmoxError:
            return None

    with ThreadPoolExecutor(max_workers=4) as executor:
        snapshots = list(executor.map(read, stale))

    updates = [
        (machine, snapshot)
        for machine, snapshot in zip(stale, snapshots, strict=True) if snapshot is not None
    ]
    refreshed = 0
    if updates:
        with transaction.atomic():
            # Serialize resource changes with reservation checks for the same owners.
            owner_ids = {machine.owner_id for machine, _ in updates}
            list(get_user_model().objects.filter(pk__in=owner_ids).order_by("pk").select_for_update())
            for machine, snapshot in updates:
                identity = snapshot.pop("proxmox_uuid")
                active = VirtualMachine.objects.filter(
                    pk=machine.pk, owner_id=machine.owner_id, vmid=machine.vmid,
                    deletion_requested_at__isnull=True,
                ).exclude(configuration_change__pending=True).filter(
                    Q(proxmox_synced_at__isnull=True) | Q(proxmox_synced_at__lt=started)
                )
                if identity is not None:
                    active.filter(proxmox_uuid__isnull=True).update(proxmox_uuid=identity)
                refreshed += active.filter(Q(proxmox_uuid__isnull=True) | Q(proxmox_uuid=identity)).update(
                    proxmox_synced_at=started, **snapshot,
                )
    return refreshed == len(stale)


def _machine_path(client, vmid):
    inventory = client.get("/cluster/resources?type=vm")
    node = _qemu_nodes(inventory).get(vmid) if isinstance(inventory, list) else None
    if not node:
        raise ProxmoxError("ВМ не найдена в Proxmox.")
    return f"/nodes/{quote(node, safe='')}/qemu/{vmid}"


def send_power_command(vmid, action):
    endpoint = POWER_ACTIONS[action]
    client = ProxmoxClient(settings.PROXMOX_API_ENV)
    path = _machine_path(client, vmid)
    return require_task(client.post(f"{path}/status/{endpoint}"))


def require_task(task):
    if not isinstance(task, str) or len(task) > 512 or not _power_task_node(task):
        raise ProxmoxError("Proxmox не вернул идентификатор задачи.")
    return task


def _power_task_node(upid):
    prefix, _, parts = upid.partition(":")
    node, separator, _ = parts.partition(":")
    return node if prefix == "UPID" and separator and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", node) else None


def read_power_task(upid, client=None):
    node = _power_task_node(upid)
    if not node:
        raise ProxmoxError("Некорректный идентификатор задачи питания.")
    client = client or ProxmoxClient(settings.PROXMOX_API_ENV)
    task = client.get(f"/nodes/{node}/tasks/{quote(upid, safe='')}/status")
    if isinstance(task, dict):
        if task.get("status") == "running":
            return "pending"
        if task.get("status") == "stopped" and task.get("exitstatus"):
            return "success" if task["exitstatus"] == "OK" else "failed"
    raise ProxmoxError("Proxmox не вернул результат задачи питания.")


def guest_state(machine):
    if machine.status != VirtualMachine.Status.RUNNING:
        return {}
    try:
        client = ProxmoxClient(settings.PROXMOX_API_ENV)
        path = _machine_path(client, machine.vmid)
    except ProxmoxError:
        return {}

    def read(command):
        try:
            reply = client.get(f"{path}/agent/{command}")
        except ProxmoxError:
            return []
        result = reply.get("result") if isinstance(reply, dict) else None
        return result if isinstance(result, list) else []

    interfaces = read("network-get-interfaces")
    filesystems = read("get-fsinfo")
    return {"ipv4": _ethernet_ipv4(interfaces), "disk": _root_usage(filesystems)}


def _ethernet_ipv4(interfaces):
    for prefixes in (("enp", "eth"), ("ens", "eno")):
        for entry in interfaces:
            if not isinstance(entry, dict):
                continue
            name, addresses = entry.get("name"), entry.get("ip-addresses")
            if not isinstance(name, str) or not name.startswith(prefixes) or not isinstance(addresses, list):
                continue
            for item in addresses:
                if not isinstance(item, dict):
                    continue
                address, prefix = item.get("ip-address"), item.get("prefix")
                if not isinstance(address, str) or type(prefix) is not int:
                    continue
                try:
                    interface = ip_interface(f"{address}/{prefix}")
                except ValueError:
                    continue
                if interface.version == 4 and not (
                    interface.ip.is_loopback or interface.ip.is_unspecified or interface.ip.is_link_local
                ):
                    return {"name": name, "address": str(interface)}
    return None


def _root_usage(filesystems):
    for item in filesystems:
        if not isinstance(item, dict) or item.get("mountpoint") != "/":
            continue
        used, total = item.get("used-bytes"), item.get("total-bytes")
        if type(used) is int and type(total) is int and 0 <= used <= total and total:
            return {"used": _mib(used), "total": _mib(total), "percent": _usage_percent(used, total)}
    return None


HISTORY_PERIODS = ("hour", "day", "week")


def vm_history(vmid, period):
    if period not in HISTORY_PERIODS:
        raise ValueError("Unsupported history period")

    client = ProxmoxClient(settings.PROXMOX_API_ENV)
    path = _machine_path(client, vmid)
    history = client.get(f"{path}/rrddata?timeframe={period}&cf=AVERAGE")
    if not isinstance(history, list):
        raise ProxmoxError("Некорректный ответ истории Proxmox.")

    points = []
    for item in history:
        if not isinstance(item, dict) or type(item.get("time")) is not int:
            continue
        point = {
            "time": item["time"],
            "cpu": _usage_percent(item.get("cpu"), 1),
            "ram": _usage_percent(item.get("mem"), item.get("maxmem")),
        }
        for key in ("diskread", "diskwrite", "netin", "netout"):
            value = item.get(key)
            point[key] = (
                value / 1024 if type(value) in (int, float) and value >= 0 and isfinite(value) else None
            )
        points.append(point)
    return sorted(points, key=lambda point: point["time"])
