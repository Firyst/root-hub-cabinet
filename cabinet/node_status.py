from math import isfinite
from urllib.parse import quote

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .proxmox import HISTORY_PERIODS, ProxmoxClient, ProxmoxError, _integer, _usage_percent

GIB = 1024 ** 3


def snapshot():
    node = settings.PROXMOX_STATUS_NODE
    data, fresh = cached_metrics(f"node:{node}:status", read_status, 25)
    return {"node_metrics": data, "node_status_fresh": fresh}


def history(period):
    if period not in HISTORY_PERIODS:
        raise ValueError("Unsupported history period")
    key = f"node:{settings.PROXMOX_STATUS_NODE}:history:{period}"
    return cached_metrics(key, lambda: read_history(period), 60)


def cached_metrics(key, read, ttl):
    current = cache.get(key)
    if current is not None:
        return current

    try:
        data = read()
    except ProxmoxError:
        result = (cache.get(f"{key}:last"), False)
        cache.set(key, result, 15)
        return result

    result = (data, True)
    cache.set(f"{key}:last", data, 900)
    cache.set(key, result, ttl)
    return result


def resource(data):
    if not isinstance(data, dict):
        return None
    used, total = data.get("used"), data.get("total")
    percent = _usage_percent(used, total)
    if percent is None:
        return None
    return {"used_gib": used / GIB, "total_gib": total / GIB, "percent": percent}


def load_averages(values):
    if not isinstance(values, list) or len(values) != 3:
        return None
    try:
        averages = [float(value) for value in values]
    except (TypeError, ValueError, OverflowError):
        return None
    return averages if all(isfinite(value) and value >= 0 for value in averages) else None


def read_status():
    client = ProxmoxClient(settings.PROXMOX_API_ENV)
    path = f"/nodes/{quote(settings.PROXMOX_STATUS_NODE, safe='')}"
    status = client.get(f"{path}/status")
    if not isinstance(status, dict) or type(status.get("uptime")) is not int or status["uptime"] < 0:
        raise ProxmoxError("Некорректный ответ состояния ноды.")
    cpu = status.get("cpuinfo")
    try:
        storage = resource(client.get(f"{path}/storage/{quote(settings.PROXMOX_STATUS_STORAGE, safe='')}/status"))
    except ProxmoxError:
        storage = None
    return {
        "updated_at": timezone.now(),
        "uptime": status["uptime"],
        "cpu_percent": _usage_percent(status.get("cpu"), 1),
        "cpu_threads": _integer(cpu.get("cpus")) if isinstance(cpu, dict) else None,
        "load": load_averages(status.get("loadavg")),
        "ram": resource(status.get("memory")),
        "storage": storage,
    }


def read_history(period):
    client = ProxmoxClient(settings.PROXMOX_API_ENV)
    path = f"/nodes/{quote(settings.PROXMOX_STATUS_NODE, safe='')}/rrddata"
    rows = client.get(f"{path}?timeframe={period}&cf=AVERAGE")
    if not isinstance(rows, list):
        raise ProxmoxError("Некорректный ответ истории ноды.")
    points = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("time")) is not int or not 0 < row["time"] < 2**32:
            continue
        points.append({
            "time": row["time"],
            "cpu": _usage_percent(row.get("cpu"), 1),
            "ram": _usage_percent(row.get("memused"), row.get("memtotal")),
            "diskspace": _usage_percent(row.get("rootused"), row.get("roottotal")),
            "netin": kib_per_second(row.get("netin")),
            "netout": kib_per_second(row.get("netout")),
        })
    return sorted(points, key=lambda point: point["time"])


def kib_per_second(value):
    return value / 1024 if type(value) in (int, float) and isfinite(value) and value >= 0 else None
