from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404
from django.views.generic import TemplateView

SECTIONS = {
    "virtual-machines": {
        "title": "Виртуальные машины",
        "description": "Управление своими ВМ.",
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

        return super().get_context_data(
            section=section, current_section=SECTIONS[section], **kwargs
        )
