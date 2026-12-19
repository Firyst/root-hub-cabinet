import re
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from host_agent.policy import valid_name
from .models import VMRoute, VirtualMachine
from .task_models import TaskConnection
from .task_scheduler import lock_node, is_local_image


def parse(data):
    cols = [data.getlist(key) for key in ("kind", "address", "target")]
    if len({len(c) for c in cols}) != 1 or len(cols[0]) > 5:
        raise ValidationError("Можно добавить до пяти полных подключений.")
    rows = []
    for kind, value, target in zip(*cols):
        value = value.strip().lower()
        if not re.fullmatch("[1-9][0-9]{0,4}", target) or int(target) > 65535:
            raise ValidationError("Укажи порт назначения от 1 до 65535.")
        if kind == "tcp" and re.fullmatch("4101[1-9]", value):
            address = int(value)
        elif kind == "https":
            address = value.removesuffix(".root-hub.ru")
            if not valid_name(address):
                raise ValidationError("Укажи свободный поддомен root-hub.ru без протокола.")
            if not settings.HOST_ROUTES_DIGEST or not settings.TASK_COMPUTE_UUID:
                raise ValidationError("HTTPS на Compute ещё не настроен.")
        else:
            raise ValidationError("Входящий TCP-порт должен быть от 41011 до 41019.")
        if any(a == address for a, _ in rows):
            raise ValidationError("Адрес подключения повторяется.")
        rows.append((address, int(target)))
    return rows


# A port of the Compute host itself, for a service that only proxies reach. No domain, nothing public.
INTERNAL = "internal"


def free_ports(sandbox_image=None, snapshot=None):
    from .compute_runtime import ComputeEngine
    from .task_runtime import RuntimeUnavailable
    try:
        response = ComputeEngine("compute").request("ports", sandbox=bool(sandbox_image), snapshot=snapshot)
        if sandbox_image and sandbox_image not in response.get("sandbox_images", []):
            raise ValidationError("На Compute не установлена поддержка песочниц или недоступен выбранный образ.")
        return set(response["free"])
    except (RuntimeUnavailable, KeyError, TypeError):
        raise ValidationError("Не удалось проверить доступность портов Compute.")


def internal_port(free):
    port = next((p for p in range(21000, 21100) if p in free), None)
    if port is None:
        raise ValidationError("Нет свободных внутренних портов.")
    return port


def reserve(job, rows, free):
    if not rows:
        return
    if not is_local_image(job.image_id):
        raise ValidationError("Выбери готовый образ Compute.")
    node = lock_node()
    used = TaskConnection.objects.filter(released=False)
    free = free.difference(used.values_list("host_port", flat=True))
    for address, target in rows:
        domain = ""
        if address is None:
            port = next((p for p in range(41011, 41020) if p in free), None)
            if port is None:
                raise ValidationError("Нет свободных SSH-портов. Попробуй позже.")
        elif address == INTERNAL:
            port = internal_port(free)
        elif isinstance(address, str):
            domain = address
            if (domain in node.reserved_domains or VMRoute.objects.filter(name=domain).exists() or used.filter(domain=domain).exists()
                    or VirtualMachine.objects.filter(subdomain__iexact=domain).exists()):
                raise ValidationError(f"Домен {domain}.root-hub.ru уже занят.")
            port = internal_port(free)
        else:
            port = address
            if port not in free:
                raise ValidationError(f"Порт {port} уже занят.")
        free.remove(port)
        try:
            with transaction.atomic():
                TaskConnection.objects.create(job=job, host_port=port, target=target, domain=domain)
        except IntegrityError:
            raise ValidationError("Подключение уже зарезервировано другой задачей.")


def release_connections(job):
    for row in job.connections.filter(released=False):
        if not row.domain or row.status == "queued":
            row.status = "closed"
            row.released = True
        else:
            row.status = "removing"
            row.revision = uuid.uuid4()
        row.save()
