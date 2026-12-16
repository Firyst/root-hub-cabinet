import hashlib
import json
import re
from datetime import timedelta

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST

from .models import StorageReport

LABELS = {
    "temperature": "Температура, °C", "hours": "Наработка, ч", "cycles": "Включения",
    "busy": "Контроллер занят, мин", "host_reads": "Команды чтения", "host_writes": "Команды записи",
    "load_cycles": "Парковки головок",
    "reallocated": "Переназначенные сектора", "reported": "Неисправимые ошибки",
    "timeouts": "Таймауты команд", "events": "Переназначения", "pending": "Нестабильные сектора",
    "offline_bad": "Неисправимые сектора", "crc": "Ошибки CRC", "ata_log": "Записи ошибок ATA",
    "critical": "Предупреждения NVMe", "wear": "Износ, %", "spare": "Резерв, %",
    "threshold": "Порог резерва, %", "media": "Ошибки носителя", "log": "Записи ошибок NVMe",
    "unsafe": "Нештатные отключения", "written": "Записано, блоки 512 000 Б",
    "read": "Прочитано, блоки 512 000 Б", "warm_minutes": "Выше порога, мин",
    "hot_minutes": "Критическая температура, мин", "grown": "Дефекты SAS",
    "corrected_read": "Исправлено при чтении SAS", "corrected_write": "Исправлено при записи SAS",
    "corrected_verify": "Исправлено при проверке SAS",
    "sas_read": "Ошибки чтения SAS", "sas_write": "Ошибки записи SAS", "sas_verify": "Ошибки проверки SAS",
}
ERRORS = set("reallocated reported timeouts events crc ata_log media log unsafe warm_minutes hot_minutes grown sas_read sas_write sas_verify".split())
GAUGES = {"temperature", "pending", "offline_bad", "critical", "spare", "threshold"}
ZFS = {"read": "Чтение", "write": "Запись", "checksum": "Контрольная сумма"}


def require(ok):
    if not ok:
        raise ValueError


def fields(obj, names):
    require(isinstance(obj, dict) and obj.keys() == set(names.split()))


def text(value):
    require(isinstance(value, str) and len(value) <= 128 and value.isprintable())


def counts(values, keys):
    require(isinstance(values, dict) and values.keys() <= set(keys))
    require(all(type(value) is int and 0 <= value < 2**128 for value in values.values()))


def validate(data):
    fields(data, "disks pools smart_ok zfs_ok")
    require(type(data["smart_ok"]) is bool and type(data["zfs_ok"]) is bool)
    require(isinstance(data["disks"], list) and len(data["disks"]) <= 128)
    for disk in data["disks"]:
        fields(disk, "id slot state model attributes values")
        text(disk["slot"])
        text(disk["model"])
        require(disk["id"] == "" or re.fullmatch("[a-f0-9]{64}", disk["id"]))
        require(disk["state"] in ("PASSED", "FAILED", "WARNING", "UNKNOWN"))
        counts(disk["values"], LABELS)
        require(isinstance(disk["attributes"], list) and len(disk["attributes"]) <= 256)
        for attr in disk["attributes"]:
            text(attr["name"])
            counts({k: v for k, v in attr.items() if k != "name"}, {"id", "value", "worst", "threshold", "raw"})
    require(isinstance(data["pools"], list) and len(data["pools"]) <= 64)
    for pool in data["pools"]:
        fields(pool, "name state members errors scan")
        text(pool["name"])
        text(pool["state"])
        require(type(pool["errors"]) is bool and pool["scan"] in ("idle", "scrub", "resilver"))
        require(isinstance(pool["members"], list) and 0 < len(pool["members"]) <= 512)
        for node in pool["members"]:
            fields(node, "id label state values")
            require(re.fullmatch("[a-f0-9]{64}", node["id"]))
            text(node["label"])
            text(node["state"])
            fields(node["values"], "read write checksum")
            counts(node["values"], ZFS)


@csrf_exempt
@require_POST
@sensitive_variables()
def submit(request):
    if not settings.HOST_STORAGE_DIGEST:
        return HttpResponse(status=404)
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme != "Bearer" or len(token) < 32 or not constant_time_compare(
            hashlib.sha256(token.encode()).hexdigest(), settings.HOST_STORAGE_DIGEST):
        return HttpResponse(status=401)
    try:
        require(request.content_type == "application/json" and len(request.body) <= 524288)
        data = json.loads(request.body)
        validate(data)
    except (KeyError, TypeError, ValueError, RecursionError):
        return HttpResponse(status=400)
    StorageReport.objects.create(payload=data)
    StorageReport.objects.filter(received__lt=timezone.now() - timedelta(hours=26)).delete()
    return HttpResponse(status=204)


def compare(item, previous, labels):
    item["rows"] = []
    old = previous.get(item["id"], {})
    for key, label in labels.items():
        if key not in item["values"]:
            continue
        value = item["values"][key]
        change = None
        if key in old and key not in GAUGES:
            delta = value - old[key]
            if delta < 0:
                change = "сброс"
            elif delta > 0:
                change = f"+{delta}"
                if labels is ZFS or key in ERRORS:
                    item["alert"] = True
        item["rows"].append((label, value, change))


def overview():
    if not settings.HOST_STORAGE_DIGEST:
        return {"storage_enabled": False}
    last = StorageReport.objects.order_by("-received").first()
    if not last:
        return {"storage_enabled": True}
    first = StorageReport.objects.filter(received__gte=last.received - timedelta(days=1),
                                         received__lt=last.received).order_by("received").first()
    baseline = first.payload if first else {"disks": [], "pools": []}
    previous = {d["id"]: d["values"] for d in baseline["disks"] if d["id"]}
    disks = last.payload["disks"]
    for disk in disks:
        disk["alert"] = disk["state"] != "PASSED"
        compare(disk, previous, LABELS)
        disk["historical"] = any(disk["values"].get(k) for k in ERRORS)
    groups = last.payload["pools"]
    members = {m["id"]: m["values"] for p in baseline["pools"] for m in p["members"]}
    for pool in groups:
        pool["alert"] = pool["state"] != "ONLINE" or pool["errors"]
        for node in pool["members"]:
            node["alert"] = node["state"] != "ONLINE"
            compare(node, members, ZFS)
            pool["alert"] |= node["alert"]
            if any(node["values"].values()):
                pool["historical"] = True
    return {"storage_enabled": True, "storage": last.payload, "received": last.received,
            "stale": timezone.now() - last.received > timedelta(minutes=15),
            "since": first.received if first else None,
            "missing": len(previous.keys() - {d["id"] for d in disks}),
            "missing_pools": len({p["name"] for p in baseline["pools"]} - {p["name"] for p in groups})}


@login_required
@never_cache
def panel(request):
    return render(request, "cabinet/storage_health.html", overview())
