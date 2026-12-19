"""The chat page's model session: choose a model, start it, watch it load."""
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from . import model_service


def choices():
    """[(name, title, idle minutes)] of the configured models; a broken entry is left out."""
    return [
        (name, entry["title"], entry["idle_seconds"] // 60)
        for name, entry in settings.MODEL_SERVICES.items() if model_service.problem(name, entry) is None
    ]


def can_start(user, name):
    """Superusers and the model's owner: the task's GPU hours are charged to the owner."""
    owner = settings.MODEL_SERVICES.get(name, {}).get("owner")
    return user.is_superuser or bool(owner) and user.username == owner


def panel(user):
    models = choices()
    return {
        "models": models, "session": model_service.session(),
        "can_start": any(can_start(user, name) for name, _, _ in models),
    }


@method_decorator(never_cache, name="dispatch")
class ChatStartView(LoginRequiredMixin, View):
    def post(self, request):
        name = request.POST.get("model")
        if name not in {choice[0] for choice in choices()}:
            raise Http404
        if not can_start(request.user, name):
            return HttpResponse(status=403)
        try:
            model_service.wake(name)
        except model_service.ServiceError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"Сессия модели «{settings.MODEL_SERVICES[name]['title']}» поставлена в очередь. "
                                      "Загрузка занимает до 5 минут, состояние видно на этой странице.")
        return redirect("cabinet:section", "chat")


@method_decorator(never_cache, name="dispatch")
class ChatLiveView(LoginRequiredMixin, View):
    def get(self, request):
        return render(request, "cabinet/chat_panel.html", panel(request.user))
