from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.views.generic import TemplateView

from .quotas import summarize_vm_quota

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
            owner = self.request.user
            machines = list(owner.virtual_machines.all())
            context["machines"] = machines
            context["quota_summary"] = summarize_vm_quota(
                machines, getattr(owner, "virtual_machine_quota", None)
            )
        return context


class VirtualMachineView(CabinetView):
    template_name = "cabinet/virtual_machine.html"

    def get_context_data(self, pk, **kwargs):
        machine = get_object_or_404(self.request.user.virtual_machines, pk=pk)
        return super().get_context_data(
            section="virtual-machines", machine=machine, **kwargs
        )
