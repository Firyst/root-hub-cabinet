import hashlib
import json
import re
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from host_agent.policy import valid_name, valid_target
from .models import VMRoute, VirtualMachine


@login_required
@require_POST
@transaction.atomic
def configure(request, pk):
    vm = get_object_or_404(request.user.virtual_machines.select_for_update(), pk=pk)
    detail = redirect("cabinet:virtual-machine", pk=pk)
    route = vm.routes.select_for_update().first()
    action = request.POST.get("action")
    if vm.management_blocked or not settings.HOST_ROUTES_DIGEST:
        messages.error(request, "Настройка домена сейчас недоступна.")
    elif request.POST.get("revision", "") != (str(route.revision) if route else ""):
        messages.error(request, "Настройки изменились. Открой диалог заново.")
    elif route and route.remove:
        messages.error(request, "Дождись отключения домена.")
    elif action == "remove" and route:
        route.remove = True
        route.revision = uuid.uuid4()
        route.state = VMRoute.State.PENDING
        route.reported_at = None
        route.requested_at = timezone.now()
        route.save()
        messages.success(request, "Домен отключается. Дождись подтверждения агента.")
    elif action == "save":
        name = request.POST.get("name", "")
        raw = request.POST.get("port", "")
        port = int(raw) if re.fullmatch("[1-9][0-9]{0,4}", raw) else 0
        if not valid_name(name):
            messages.error(request, "Имя зарезервировано или содержит недопустимые символы.")
        elif not valid_target(vm.vmid, port) or not vm.proxmox_uuid:
            messages.error(request, "Проверь порт (1–65535) и привязку ВМ.")
        elif route and name != route.name:
            messages.error(request, "Сначала отключи старый домен.")
        elif vm.subdomain or VirtualMachine.objects.filter(subdomain__iexact=name).exists():
            messages.error(request, "Имя уже используется.")
        else:
            try:
                with transaction.atomic():
                    if route:
                        route.port = port
                        route.state = VMRoute.State.PENDING
                        route.revision = uuid.uuid4()
                        route.reported_at = None
                        route.requested_at = timezone.now()
                        route.save()
                    else:
                        VMRoute.objects.create(machine=vm, name=name, port=port,
                                               vmid=vm.vmid, identity=vm.proxmox_uuid)
            except IntegrityError:
                messages.error(request, "Имя уже используется.")
            else:
                messages.success(request, "Настройки отправлены агенту.")
    else:
        return HttpResponse(status=400)
    return detail


@csrf_exempt
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_variables()
def sync(request):
    digest = settings.HOST_ROUTES_DIGEST
    if not digest:
        return HttpResponse(status=404)
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme != "Bearer" or len(token) < 32 or not constant_time_compare(
        hashlib.sha256(token.encode()).hexdigest(), digest
    ):
        return HttpResponse(status=401)
    if request.method == "GET":
        return JsonResponse({"routes": [
            {"name": row.name, "port": row.port, "vmid": row.vmid, "uuid": str(row.identity),
             "revision": str(row.revision), "remove": row.remove or row.machine.vmid != row.vmid
             or row.machine.proxmox_uuid != row.identity}
            for row in VMRoute.objects.select_related("machine").order_by("name")
        ]})
    try:
        if request.content_type != "application/json" or len(request.body) > 65536:
            raise ValueError
        results = json.loads(request.body)
        if not isinstance(results, dict) or len(results) > 512:
            raise ValueError
        with transaction.atomic():
            for revision, state in results.items():
                if str(uuid.UUID(revision)) != revision:
                    raise ValueError
                rows = VMRoute.objects.filter(revision=revision)
                if state == "removed":
                    rows.filter(remove=True).delete()
                    rows.filter(remove=False).update(state="blocked", reported_at=timezone.now())
                elif state in ("active", "blocked", "error"):
                    rows.filter(remove=False).update(state=state, reported_at=timezone.now())
                    rows.filter(remove=True).update(state="error", reported_at=timezone.now())
                else:
                    raise ValueError
    except (ValueError, TypeError, RecursionError):
        return HttpResponse(status=400)
    return HttpResponse(status=204)
