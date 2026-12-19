from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.signing import Signer
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import TemplateView, View

from . import chat_views, node_status, storage_health
from .deletion import DeletionError, request_remote_deletion
from .forms import VirtualMachineChangeForm, VirtualMachineRequestForm
from .models import MIN_VM_RESOURCES, VirtualMachine, VirtualMachineChange, VirtualMachineRequest
from .proxmox import (
    HISTORY_PERIODS, POWER_ACTIONS, ProxmoxError, guest_state, read_power_task,
    refresh_virtual_machines, send_power_command, vm_history,
)
from .provisioning import GUEST_LOGIN, VM_IDS, ProvisionError, new_password, provision_target
from .quotas import quota_is_expired, quota_problem, vm_quota_state
from .reconfiguration import FIELDS

SECTIONS = {
    "node-status": {
        "title": "Состояние ноды",
        "description": "Нагрузка и статистика сервера.",
    },
    "virtual-machines": {
        "title": "Виртуальные машины",
        "description": "Ваши ВМ и их идентификаторы.",
    },
    "chat": {
        "title": "Чат-бот",
        "description": "Диалоги с моделями на сервере.",
    },
    "tasks": {
        "title": "Задачи",
        "description": "Контейнеры и очередь задач CPU и GPU.",
    },
    "settings": {
        "title": "Настройки",
        "description": "Данные вашего аккаунта.",
    },
}


class CabinetView(LoginRequiredMixin, TemplateView):
    template_name = "cabinet/welcome.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(sections=SECTIONS, **kwargs)


@method_decorator(never_cache, name="dispatch")
class NodeStatusView(CabinetView):
    template_name = "cabinet/node_status.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(section="node-status", **node_status.snapshot(), **storage_health.overview(), **kwargs)


@method_decorator(never_cache, name="dispatch")
class NodeMetricsView(LoginRequiredMixin, View):
    def get(self, request):
        return render(request, "cabinet/node_metrics.html", node_status.snapshot())


@method_decorator(never_cache, name="dispatch")
class NodeHistoryView(LoginRequiredMixin, View):
    def get(self, request):
        period = request.GET.get("period", "hour")
        if period not in HISTORY_PERIODS:
            return JsonResponse({"error": "Неизвестный период."}, status=400)
        points, fresh = node_status.history(period)
        if points is None:
            return JsonResponse({"error": "Не удалось загрузить статистику Proxmox."}, status=502)
        return JsonResponse({"points": points, "stale": not fresh})


@method_decorator(never_cache, name="dispatch")
class SectionView(CabinetView):
    template_name = "cabinet/section.html"

    def get_context_data(self, section, **kwargs):
        if section not in SECTIONS:
            raise Http404

        context = super().get_context_data(
            section=section, current_section=SECTIONS[section], **kwargs
        )
        if section == "virtual-machines":
            context.update(vm_overview(self.request.user))
        elif section == "chat":
            # A new API key is shown by this one page and nowhere else.
            context.update({**chat_views.panel(self.request.user), **chat_views.access(self.request.user),
                            "new_key": self.request.session.pop("model_key", None)})
        return context


class VirtualMachineView(CabinetView):
    template_name = "cabinet/virtual_machine.html"

    def get_context_data(self, pk, **kwargs):
        machine = get_object_or_404(self.request.user.virtual_machines, pk=pk)
        route = machine.routes.first()
        can_route = bool(settings.HOST_ROUTES_DIGEST and (route or (
            machine.proxmox_uuid and 102 <= machine.vmid <= 199 and not machine.subdomain
        )))
        ssh_command = (
            f"ssh -p 4{machine.vmid}0 {machine.guest_username or 'user'}@root-hub.ru" if 100 <= machine.vmid <= 999 else None
        )
        return super().get_context_data(
            section="virtual-machines", machine=machine, ssh_command=ssh_command, route=route, can_route=can_route,
            quota=getattr(self.request.user, "virtual_machine_quota", None), **kwargs
        )


class VirtualMachineConsoleView(CabinetView):
    template_name = "cabinet/virtual_machine_console.html"

    def get_context_data(self, pk, **kwargs):
        machine = get_object_or_404(self.request.user.virtual_machines, pk=pk)
        if machine.management_blocked:
            raise Http404
        return super().get_context_data(section="virtual-machines", machine=machine, **kwargs)


def vm_overview(owner):
    machines, pending_requests, summary, quota = vm_quota_state(owner)
    return {
        "machines": machines,
        "machines_synced_at": max(
            (machine.proxmox_synced_at for machine in machines if machine.proxmox_synced_at),
            default=None,
        ),
        "pending_requests": pending_requests,
        "quota_summary": summary,
        "quota": quota,
        "quota_expired": quota_is_expired(quota),
        "creation_block": quota_problem(summary, MIN_VM_RESOURCES, quota),
    }


@method_decorator(never_cache, name="dispatch")
class VirtualMachineLiveView(LoginRequiredMixin, View):
    def get(self, request, pk=None):
        machines = request.user.virtual_machines.select_related("configuration_change")
        if pk is not None:
            machine = get_object_or_404(machines, pk=pk)
            updated = refresh_virtual_machines([machine])
            machine = get_object_or_404(machines, pk=pk)
            return render(request, "cabinet/virtual_machine_snapshot.html", {
                "machine": machine,
                "proxmox_unavailable": not updated,
                "guest": guest_state(machine) if updated else {},
                "quota": getattr(request.user, "virtual_machine_quota", None),
            })

        updated = refresh_virtual_machines(machines)
        context = vm_overview(request.user)
        context["proxmox_unavailable"] = not updated
        return render(request, "cabinet/virtual_machine_overview.html", context)


POWER_SUCCESS_MESSAGES = {
    "start": "ВМ запущена.",
    "stop": "ВМ остановлена.",
    "reboot": "ВМ перезагружена.",
}


def power_task_receipt(machine, requested_at):
    signer = Signer(salt="cabinet.vm-power")
    return signer.signature(f"{machine.owner_id}:{machine.pk}:{machine.vmid}:{requested_at.isoformat()}")


class VirtualMachineDeleteView(LoginRequiredMixin, View):
    @transaction.atomic
    def post(self, request, pk):
        machine = get_object_or_404(request.user.virtual_machines.select_for_update(), pk=pk)
        detail = redirect("cabinet:virtual-machine", pk=machine.pk)
        overview = redirect("cabinet:section", section="virtual-machines")
        expected = f"{request.user.get_username()}-{machine.vmid}"
        if request.POST.get("confirmation") != expected:
            messages.error(request, "Удаление не подтверждено. Введи логин и VMID через дефис.")
            return detail
        if machine.deletion_requested_at is not None:
            return overview
        if machine.routes.exists():
            messages.error(request, "Сначала отключи домен и дождись подтверждения агента.")
            return detail
        if machine.changing_configuration:
            messages.error(request, "Дождись изменения конфигурации.")
            return detail
        if machine.status == VirtualMachine.Status.CREATING:
            messages.error(request, "Дождись завершения создания ВМ.")
            return detail
        if machine.power_requested_at and timezone.now() - machine.power_requested_at < timedelta(seconds=10):
            messages.error(request, "Дождись завершения команды питания.")
            return detail
        try:
            upid = request_remote_deletion(machine)
        except DeletionError as error:
            messages.error(request, str(error))
            return detail
        except ProxmoxError as error:
            if getattr(error.__cause__, "code", None) == 403:
                messages.error(request, "Proxmox отклонил запрос. Проверь право VM.Allocate у сервисного токена.")
            else:
                messages.error(request, "Proxmox не подтвердил удаление. Проверь состояние ВМ.")
            return detail
        if upid:
            machine.deletion_requested_at = timezone.now()
            machine.deletion_upid = upid
            machine.deletion_failed = False
            machine.save(update_fields=["deletion_requested_at", "deletion_upid", "deletion_failed"])
            messages.success(request, "Proxmox принял запрос на удаление ВМ.")
        else:
            machine.delete()
            messages.success(request, "ВМ уже удалена из Proxmox. Запись убрана из кабинета.")
        return overview


class VirtualMachinePowerView(LoginRequiredMixin, View):
    @transaction.atomic
    def post(self, request, pk):
        machine = get_object_or_404(request.user.virtual_machines.select_for_update(), pk=pk)
        if machine.management_blocked:
            return JsonResponse({"message": "ВМ ещё недоступна для управления."}, status=409)
        action = request.POST.get("action")
        if action not in POWER_ACTIONS:
            return HttpResponseBadRequest("Неизвестная команда питания.")

        now = timezone.now()
        machines = request.user.virtual_machines.filter(pk=machine.pk, vmid=machine.vmid)
        reserved = machines.filter(
            Q(power_requested_at__isnull=True)
            | Q(power_requested_at__lte=now - timedelta(seconds=10)),
            deletion_requested_at__isnull=True,
        ).update(power_requested_at=now, power_task_upid="", power_task_action=action, power_task_result="")
        if not reserved:
            result = ("Команда уже отправлена недавно. Проверь статус ВМ.", 409, messages.WARNING)
        else:
            try:
                upid = send_power_command(machine.vmid, action)
            except ProxmoxError:
                result = ("Не удалось подтвердить приём команды Proxmox. Проверь статус ВМ.", 502, messages.ERROR)
            else:
                machines.filter(power_requested_at=now).update(power_task_upid=upid, proxmox_synced_at=None)
                result = ("Proxmox принял команду. Состояние обновится автоматически.", 202, messages.SUCCESS)

        message, status, level = result
        if request.headers.get("Accept") == "application/json":
            payload = {"message": message}
            if status == 202:
                payload["task"] = power_task_receipt(machine, now)
            return JsonResponse(payload, status=status)
        messages.add_message(request, level, message)
        return redirect("cabinet:virtual-machine", pk=machine.pk)


@method_decorator(never_cache, name="dispatch")
class VirtualMachinePowerStatusView(LoginRequiredMixin, View):
    def get(self, request, pk):
        machines = request.user.virtual_machines.filter(pk=pk)
        machine = get_object_or_404(machines)
        if (
            not machine.power_task_upid or not machine.power_requested_at
            or not constant_time_compare(
                request.GET.get("task", ""), power_task_receipt(machine, machine.power_requested_at),
            )
        ):
            return JsonResponse({"message": "Статус этой команды больше недоступен."}, status=409)

        result = machine.power_task_result
        if not result:
            try:
                result = read_power_task(machine.power_task_upid)
            except ProxmoxError:
                return JsonResponse({"message": "Не удалось проверить статус команды."}, status=502)
            if result != "pending":
                machines.filter(
                    vmid=machine.vmid, power_requested_at=machine.power_requested_at, power_task_result="",
                ).update(power_task_result=result, proxmox_synced_at=None)

        if result == "pending":
            return JsonResponse({"state": result})
        message = (
            POWER_SUCCESS_MESSAGES[machine.power_task_action] if result == "success"
            else "Proxmox завершил команду с ошибкой. Проверь состояние ВМ."
        )
        return JsonResponse({"state": result, "message": message})


@method_decorator(never_cache, name="dispatch")
class VirtualMachineStatisticsView(LoginRequiredMixin, View):
    def get(self, request, pk):
        machine = get_object_or_404(request.user.virtual_machines, pk=pk)
        if machine.management_blocked:
            return JsonResponse({"points": []})
        period = request.GET.get("period", "hour")
        if period not in HISTORY_PERIODS:
            return JsonResponse({"error": "Неизвестный период."}, status=400)
        try:
            points = vm_history(machine.vmid, period)
        except ProxmoxError:
            return JsonResponse({"error": "Не удалось загрузить статистику Proxmox."}, status=502)
        return JsonResponse({"points": points})


@method_decorator(never_cache, name="dispatch")
class VirtualMachineChangeView(CabinetView):
    template_name = "cabinet/virtual_machine_change.html"

    def get(self, request, pk):
        machine = get_object_or_404(request.user.virtual_machines, pk=pk)
        refresh_virtual_machines([machine])
        machine = get_object_or_404(request.user.virtual_machines, pk=pk)
        return self.render_form(machine, VirtualMachineChangeForm(initial={
            field: getattr(machine, field) for field in FIELDS
        }), blocked=self.block_reason(machine))

    @transaction.atomic
    def post(self, request, pk):
        owner = get_user_model().objects.select_for_update().get(pk=request.user.pk)
        machine = get_object_or_404(owner.virtual_machines.select_for_update(), pk=pk)
        form = VirtualMachineChangeForm(request.POST)
        blocked = self.block_reason(machine)
        if blocked or not form.is_valid():
            return self.render_form(machine, form, blocked=blocked)

        data = form.cleaned_data
        if data["disk_mib"] < machine.disk_mib:
            form.add_error("disk_mib", "Диск можно только увеличить.")
            return self.render_form(machine, form)
        delta = {field: max(0, data[field] - getattr(machine, field)) for field in FIELDS}
        _, _, summary, quota = vm_quota_state(owner)
        problem = quota_problem(summary, {"machine_count": 0, **delta}, quota, increases_only=True)
        if problem:
            form.add_error(None, problem)
        if not form.errors and all(data[field] == getattr(machine, field) for field in FIELDS):
            form.add_error(None, "Конфигурация не изменилась.")
        if form.errors:
            return self.render_form(machine, form)
        if request.POST.get("confirmed") != "1":
            return self.render_form(machine, form, confirm=True)
        VirtualMachineChange.objects.update_or_create(machine=machine, defaults={
            **data, "owner": owner, "pending": True, "task_upid": "", "reconcile": False,
            "error": "", "requested_at": timezone.now(),
        })
        messages.success(request, "Изменение конфигурации поставлено в очередь.")
        return redirect("cabinet:virtual-machine", pk=machine.pk)

    def block_reason(self, machine):
        if machine.management_blocked:
            return "Дождись завершения текущей операции с ВМ."
        if machine.power_requested_at and timezone.now() - machine.power_requested_at < timedelta(seconds=10):
            return "Дождись завершения команды питания."
        if machine.status != VirtualMachine.Status.STOPPED:
            return "Сначала останови ВМ."
        if not machine.proxmox_uuid or any(getattr(machine, field) is None for field in FIELDS):
            return "Кабинет ещё не получил конфигурацию этой ВМ из Proxmox."
        return None

    def render_form(self, machine, form, *, confirm=False, blocked=None):
        if machine.disk_mib:
            form.fields["disk_mib"].widget.attrs["min"] = machine.disk_mib
        return self.render_to_response(self.get_context_data(
            section="virtual-machines", machine=machine, form=form, confirm=confirm, blocked=blocked,
        ), status=409 if blocked else 200)


@method_decorator(never_cache, name="dispatch")
class VirtualMachineCreateView(CabinetView):
    template_name = "cabinet/virtual_machine_create.html"

    def get(self, request, *args, **kwargs):
        return self.render_form(VirtualMachineRequestForm())

    def post(self, request, *args, **kwargs):
        form = VirtualMachineRequestForm(request.POST)
        if not form.is_valid():
            return self.render_form(form)
        owner = request.user
        data = form.cleaned_data
        resources = form.requested_resources()
        existing = owner.virtual_machine_requests.filter(submission_id=data["submission_id"])
        if existing.exists():
            return redirect("cabinet:section", section="virtual-machines")
        _, _, summary, quota = vm_quota_state(owner)
        problem = quota_problem(summary, resources, quota)
        if not problem and (not GUEST_LOGIN.fullmatch(owner.username) or owner.username == "root"):
            problem = "Имя аккаунта должно быть допустимым именем пользователя Linux."
        if problem:
            form.add_error(None, problem)
            return self.render_form(form)
        if request.POST.get("confirmed") != "1":
            return self.render_form(form, confirm=True)

        try:
            node, busy = provision_target(resources["disk_mib"])
            password, password_hash = new_password()
            machine = self.reserve(form, node, busy, password_hash)
        except ProvisionError as error:
            form.add_error(None, str(error))
        except ProxmoxError as error:
            code = getattr(error.__cause__, "code", None)
            form.add_error(None, "Proxmox отклонил доступ. Проверь права токена на ВМ 888 и local-zfs."
                           if code == 403 else "Не удалось проверить доступность Proxmox.")
        else:
            if machine is None:  # A repeat submission must not reveal another password.
                return redirect("cabinet:section", section="virtual-machines")
            return render(request, "cabinet/virtual_machine_created.html", {
                "sections": SECTIONS, "section": "virtual-machines", "machine": machine, "password": password,
            })
        return self.render_form(form)

    def render_form(self, form, confirm=False):
        _, _, summary, quota = vm_quota_state(self.request.user)
        blocked = None if form.is_bound else quota_problem(summary, MIN_VM_RESOURCES, quota)
        context = self.get_context_data(
            section="virtual-machines", form=form, resource_fields=form.resource_fields(summary),
            blocked=blocked, confirm=confirm,
        )
        return self.render_to_response(context, status=403 if blocked else 200)

    @transaction.atomic
    def reserve(self, form, node, busy, password_hash):
        owner = get_user_model().objects.select_for_update().get(pk=self.request.user.pk)
        data = form.cleaned_data
        resources = form.requested_resources()
        requests = owner.virtual_machine_requests
        if requests.filter(submission_id=data["submission_id"]).exists():
            return None

        _, _, summary, quota = vm_quota_state(owner)
        problem = quota_problem(summary, resources, quota)
        if problem:
            raise ProvisionError(problem)

        busy |= set(VirtualMachine.objects.filter(vmid__in=VM_IDS).values_list("vmid", flat=True))
        specs = {field: resources[field] for field in ("vcpus", "ram_mib", "disk_mib")}
        for vmid in VM_IDS:
            if vmid in busy:
                continue
            try:
                with transaction.atomic():
                    machine = VirtualMachine.objects.create(
                        owner=owner, name=data["name"], vmid=vmid, status=VirtualMachine.Status.CREATING,
                        guest_username=owner.username, **specs,
                    )
            except IntegrityError:
                if not VirtualMachine.objects.filter(vmid=vmid).exists():
                    raise
                continue
            requests.create(
                machine=machine, stage=VirtualMachineRequest.Stage.QUEUED, node=node, password_hash=password_hash,
                operating_system=data["operating_system"], submission_id=data["submission_id"],
                ssh_public_key=data["ssh_public_key"], **specs,
            )
            return machine
        raise ProvisionError("Все VMID от 101 до 199 заняты.")
