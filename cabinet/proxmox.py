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
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import VirtualMachine

REFRESH_INTERVAL = timedelta(seconds=25)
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
        try:
            request = Request(self.url + path, headers=self.headers, method="GET")
            with self.opener.open(request, timeout=3) as response:
                return json.load(response)["data"]
        except (URLError, OSError, ValueError, KeyError, TypeError, UnicodeError) as error:
            raise ProxmoxError("Не удалось прочитать данные Proxmox.") from error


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


def _usage_percent(used, capacity):
    if type(used) not in (int, float) or type(capacity) not in (int, float):
        return None
    if capacity <= 0 or used < 0:
        return None
    percent = 100 * (used / capacity)
    return min(percent, 100.0) if isfinite(percent) else None


def _snapshot(client, path):
    status = client.get(f"{path}/status/current")
    config = client.get(f"{path}/config?current=1")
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
    return {
        "status": state, "vcpus": vcpus, "ram_mib": ram_mib,
        "disk_mib": disk_mib, "uptime_seconds": uptime,
        "cpu_usage_percent": (
            None if state == VirtualMachine.Status.STOPPED else _usage_percent(status.get("cpu"), 1)
        ),
        "ram_usage_percent": (
            None if state == VirtualMachine.Status.STOPPED
            else _usage_percent(status.get("mem"), status.get("maxmem"))
        ),
    }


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
        if not machine.proxmox_synced_at or started - machine.proxmox_synced_at >= REFRESH_INTERVAL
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
            return _snapshot(client, f"/nodes/{quote(node, safe='')}/qemu/{machine.vmid}")
        except ProxmoxError:
            return None

    with ThreadPoolExecutor(max_workers=4) as executor:
        snapshots = list(executor.map(read, stale))

    updates = [
        (machine, snapshot)
        for machine, snapshot in zip(stale, snapshots, strict=True) if snapshot is not None
    ]
    if updates:
        with transaction.atomic():
            # Serialize resource changes with reservation checks for the same owners.
            owner_ids = {machine.owner_id for machine, _ in updates}
            list(get_user_model().objects.filter(pk__in=owner_ids).order_by("pk").select_for_update())
            for machine, snapshot in updates:
                VirtualMachine.objects.filter(
                    pk=machine.pk, owner_id=machine.owner_id, vmid=machine.vmid
                ).filter(
                    Q(proxmox_synced_at__isnull=True) | Q(proxmox_synced_at__lt=started)
                ).update(proxmox_synced_at=started, **snapshot)
    return len(updates) == len(stale)


def guest_networks(machine):
    if machine.status != VirtualMachine.Status.RUNNING:
        return None

    try:
        client = ProxmoxClient(settings.PROXMOX_API_ENV)
        inventory = client.get("/cluster/resources?type=vm")
        if not isinstance(inventory, list):
            return None
        node = _qemu_nodes(inventory).get(machine.vmid)
        if not node:
            return None
        data = client.get(
            f"/nodes/{quote(node, safe='')}/qemu/{machine.vmid}/agent/network-get-interfaces"
        )
    except ProxmoxError:
        return None

    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        return None

    interfaces = []
    for entry in data["result"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        name = entry["name"]
        if name == "lo":
            continue
        addresses = []
        entries = entry.get("ip-addresses")
        if isinstance(entries, list):
            for item in entries:
                if not isinstance(item, dict):
                    continue
                address, prefix = item.get("ip-address"), item.get("prefix")
                if not isinstance(address, str) or type(prefix) is not int:
                    continue
                try:
                    interface = ip_interface(f"{address}/{prefix}")
                except ValueError:
                    continue
                if not interface.ip.is_loopback and not interface.ip.is_unspecified:
                    addresses.append(str(interface))
        interfaces.append({"name": name, "addresses": addresses})
    return interfaces


HISTORY_PERIODS = ("hour", "day", "week")


def vm_history(vmid, period):
    if period not in HISTORY_PERIODS:
        raise ValueError("Unsupported history period")

    client = ProxmoxClient(settings.PROXMOX_API_ENV)
    inventory = client.get("/cluster/resources?type=vm")
    node = _qemu_nodes(inventory).get(vmid) if isinstance(inventory, list) else None
    if not node:
        raise ProxmoxError("ВМ не найдена в Proxmox.")
    history = client.get(
        f"/nodes/{quote(node, safe='')}/qemu/{vmid}/rrddata?timeframe={period}&cf=AVERAGE"
    )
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
