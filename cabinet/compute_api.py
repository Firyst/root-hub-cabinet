import hashlib
import json
import re

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST

from .task_models import ComputeNode


def check(condition):
    if not condition:
        raise ValueError


def numeric(value, maximum, minimum=0, optional=False):
    if optional and value is None:
        return
    check(type(value) in (int, float) and minimum <= value <= maximum)


def validate(data):
    check(isinstance(data, dict) and data.keys() == {
        "uptime", "cpus", "cpu_percent", "load", "ram_total_mib", "ram_free_mib", "disks", "gpus",
    })
    for key, limit, minimum in (("uptime", 10**10, 0), ("cpus", 8192, 1),
                                ("ram_total_mib", 2**32, 1), ("ram_free_mib", data["ram_total_mib"], 0)):
        check(type(data[key]) is int)
        numeric(data[key], limit, minimum)
    numeric(data["cpu_percent"], 100, optional=True)
    check(isinstance(data["load"], list) and len(data["load"]) == 3)
    for value in data["load"]:
        numeric(value, 10**7)
    check(isinstance(data["disks"], list) and len(data["disks"]) <= 2)
    names = set()
    for disk in data["disks"]:
        check(isinstance(disk, dict) and disk.keys() == {"name", "used_gib", "total_gib"})
        check(disk["name"] in ("system", "bulk") and disk["name"] not in names)
        names.add(disk["name"])
        numeric(disk["total_gib"], 10**9, 0.01)
        numeric(disk["used_gib"], disk["total_gib"])
    check("system" in names)
    check(isinstance(data["gpus"], list) and len(data["gpus"]) <= 32)
    devices = set()
    for gpu in data["gpus"]:
        check(isinstance(gpu, dict) and gpu.keys() == {
            "id", "name", "usage", "used_mib", "total_mib", "edge", "hotspot", "hbm",
            "power", "core_mhz", "memory_mhz",
        })
        check(re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", gpu["id"]))
        check(gpu["id"] not in devices)
        devices.add(gpu["id"])
        check(isinstance(gpu["name"], str) and gpu["name"].isprintable() and 1 <= len(gpu["name"]) <= 100)
        numeric(gpu["usage"], 100, optional=True)
        numeric(gpu["total_mib"], 10**7, optional=True)
        numeric(gpu["used_mib"], gpu["total_mib"] or 10**7, optional=True)
        for field in ("edge", "hotspot", "hbm"):
            numeric(gpu[field], 250, -100, True)
        for field in ("power", "core_mhz", "memory_mhz"):
            numeric(gpu[field], 100000, optional=True)


@transaction.atomic
def record(name, data):
    node, _ = ComputeNode.objects.select_for_update().get_or_create(
        name=name, defaults={"metrics": data, "updated_at": timezone.now()},
    )
    now = timezone.now()
    minute = int(now.timestamp()) // 60
    history = [point for point in node.history if minute - 60 < point["minute"] <= minute]
    if not history or history[-1]["minute"] != minute:
        history.append({"minute": minute, "cpu": data["cpu_percent"], "gpu": {
            card["id"]: card["usage"] for card in data["gpus"]
        }})
    node.metrics, node.updated_at, node.history = data, now, history
    node.save()


@csrf_exempt
@require_POST
@sensitive_variables()
def heartbeat(request, name):
    digest = settings.COMPUTE_TOKENS.get(name)
    if not digest:
        return HttpResponse(status=404)
    scheme, _, secret = request.headers.get("Authorization", "").partition(" ")
    if scheme != "Bearer" or len(secret) < 32 or not constant_time_compare(
        hashlib.sha256(secret.encode()).hexdigest(), digest
    ):
        return HttpResponse(status=401)
    try:
        check(request.content_type == "application/json" and 0 < int(request.META.get("CONTENT_LENGTH") or 0) <= 32768)
        data = json.loads(request.body)
        validate(data)
    except (ValueError, TypeError, KeyError, RecursionError):
        return HttpResponse(status=400)
    record(name, data)
    return HttpResponse(status=204)
