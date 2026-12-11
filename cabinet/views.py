from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import TemplateView, View

from .forms import VirtualMachineRequestForm
from .models import MIN_VM_RESOURCES, VirtualMachine, VirtualMachineRequest
from .proxmox import (
    HISTORY_PERIODS, POWER_ACTIONS, ProxmoxError, guest_state, refresh_virtual_machines,
    send_power_command, vm_history,
)
from .quotas import quota_is_expired, quota_problem, vm_quota_state

SECTIONS = {
    "virtual-machines": {
        "title": "Виртуальные машины",
        "description": "Ваши ВМ и их идентификаторы.",
    },
    "chat": {
        "title": "Чат-бот",
        "description": "Диалоги с моделями на сервере.",
    },
    "inference": {
        "title": "Инференс",
        "description": "API и очередь GPU-задач.",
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
        return context


class VirtualMachineView(CabinetView):
    template_name = "cabinet/virtual_machine.html"

    def get_context_data(self, pk, **kwargs):
        machine = get_object_or_404(self.request.user.virtual_machines, pk=pk)
        ssh_command = (
            f"ssh -p 4{machine.vmid}0 user@root-hub.ru" if 100 <= machine.vmid <= 999 else None
        )
        return super().get_context_data(
            section="virtual-machines", machine=machine, ssh_command=ssh_command,
            quota=getattr(self.request.user, "virtual_machine_quota", None), **kwargs
        )


class VirtualMachineConsoleView(CabinetView):
    template_name = "cabinet/virtual_machine_console.html"

    def get_context_data(self, pk, **kwargs):
        machine = get_object_or_404(self.request.user.virtual_machines, pk=pk)
        return super().get_context_data(section="virtual-machines", machine=machine, **kwargs)


def vm_overview(owner):
    machines, pending_requests, summary, quota = vm_quota_state(owner)
    return {
        "machines": machines,
        "pending_requests": pending_requests,
        "quota_summary": summary,
        "quota": quota,
        "quota_expired": quota_is_expired(quota),
        "creation_block": quota_problem(summary, MIN_VM_RESOURCES, quota),
    }


@method_decorator(never_cache, name="dispatch")
class VirtualMachineLiveView(LoginRequiredMixin, View):
    def get(self, request, pk=None):
        machines = request.user.virtual_machines.all()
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


class VirtualMachinePowerView(LoginRequiredMixin, View):
    def post(self, request, pk):
        machine = get_object_or_404(request.user.virtual_machines, pk=pk)
        action = request.POST.get("action")
        if action not in POWER_ACTIONS:
            return HttpResponseBadRequest("Неизвестная команда питания.")

        now = timezone.now()
        reserved = VirtualMachine.objects.filter(
            pk=machine.pk, owner=request.user, vmid=machine.vmid
        ).filter(
            Q(power_requested_at__isnull=True)
            | Q(power_requested_at__lte=now - timedelta(seconds=10))
        ).update(power_requested_at=now)
        if not reserved:
            result = ("Команда уже отправлена недавно. Проверь статус ВМ.", 409, messages.WARNING)
        else:
            try:
                send_power_command(machine.vmid, action)
            except ProxmoxError:
                result = ("Не удалось подтвердить приём команды Proxmox. Проверь статус ВМ.", 502, messages.ERROR)
            else:
                VirtualMachine.objects.filter(pk=machine.pk, vmid=machine.vmid).update(proxmox_synced_at=None)
                result = ("Proxmox принял команду. Состояние обновится автоматически.", 202, messages.SUCCESS)

        message, status, level = result
        if request.headers.get("Accept") == "application/json":
            return JsonResponse({"message": message}, status=status)
        messages.add_message(request, level, message)
        return redirect("cabinet:virtual-machine", pk=machine.pk)


@method_decorator(never_cache, name="dispatch")
class VirtualMachineStatisticsView(LoginRequiredMixin, View):
    def get(self, request, pk):
        machine = get_object_or_404(request.user.virtual_machines, pk=pk)
        period = request.GET.get("period", "hour")
        if period not in HISTORY_PERIODS:
            return JsonResponse({"error": "Неизвестный период."}, status=400)
        try:
            points = vm_history(machine.vmid, period)
        except ProxmoxError:
            return JsonResponse({"error": "Не удалось загрузить статистику Proxmox."}, status=502)
        return JsonResponse({"points": points})


class VirtualMachineCreateView(CabinetView):
    template_name = "cabinet/virtual_machine_create.html"

    def get(self, request, *args, **kwargs):
        return self.render_form(VirtualMachineRequestForm())

    def post(self, request, *args, **kwargs):
        form = VirtualMachineRequestForm(request.POST)
        if form.is_valid() and self.save_request(form):
            messages.success(request, "Заявка на создание ВМ сохранена.")
            return redirect("cabinet:section", section="virtual-machines")
        return self.render_form(form)

    def render_form(self, form):
        _, _, summary, quota = vm_quota_state(self.request.user)
        blocked = None if form.is_bound else quota_problem(summary, MIN_VM_RESOURCES, quota)
        context = self.get_context_data(
            section="virtual-machines",
            form=form,
            resource_fields=form.resource_fields(summary),
            blocked=blocked,
        )
        return self.render_to_response(context, status=403 if blocked else 200)

    def save_request(self, form):
        data = form.cleaned_data
        subdomain = data["subdomain"].lower() or None
        resources = form.requested_resources()
        try:
            with transaction.atomic():
                owner = get_object_or_404(
                    get_user_model().objects.select_for_update(), pk=self.request.user.pk
                )
                requests = owner.virtual_machine_requests
                if requests.filter(submission_id=data["submission_id"]).exists():
                    return True

                _, _, summary, quota = vm_quota_state(owner)
                problem = quota_problem(summary, resources, quota)
                if problem:
                    form.add_error(None, problem)
                    return False

                requests.create(
                    vcpus=resources["vcpus"],
                    ram_mib=resources["ram_mib"],
                    disk_mib=resources["disk_mib"],
                    operating_system=data["operating_system"],
                    subdomain=subdomain,
                    submission_id=data["submission_id"],
                )
        except IntegrityError:
            if subdomain and VirtualMachineRequest.objects.filter(subdomain=subdomain).exists():
                form.add_error("subdomain", "Этот субдомен уже указан в другой заявке.")
                return False
            raise
        return True
