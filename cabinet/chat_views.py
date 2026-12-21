"""The chat page's model session and API access: choose a model, start it, issue a key, connect a client."""
import json

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Sum
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from . import model_keys, model_service
from .task_models import TaskCharge, TaskJob
from .task_scheduler import month_start, quota_status

OPENCODE_KEY = "/home/<user>/.config/opencode/root-hub.key"  # where the instruction has the key kept


def choices():
    """[(name, title, idle minutes)] of the configured models; a broken entry is left out."""
    return [
        (name, entry["title"], entry["idle_seconds"] // 60)
        for name, entry in settings.MODEL_SERVICES.items() if model_service.problem(name, entry) is None
    ]


def can_start(user):
    """Any user with GPU hours left: the load of the session bills to them, its idle to the model's owner."""
    return quota_status(user.pk, timezone.now())["available"] > 0


def quota(user):
    """The month's GPU hours of the user, with what the model took of them."""
    from .task_views import quota_panel  # here: task_views imports the views that import this module
    now = timezone.now()
    panel = quota_panel(user, now)
    panel["model_hours"] = TaskCharge.objects.filter(
        owner=user, period=month_start(now), attempt__job__billing=TaskJob.Billing.USAGE,
    ).aggregate(used=Sum("used_seconds", default=0))["used"] / 3600
    return panel


def opencode_config():
    """The provider block of opencode.json for the configured models, ready to paste. None without MODEL_API_URL."""
    if not settings.MODEL_API_URL:
        return None
    models = {}
    for name, title, _ in choices():
        entry = settings.MODEL_SERVICES[name]
        limit = {client: entry[key] for client, key in (("context", "context_tokens"), ("output", "output_tokens"))
                 if key in entry}
        models[name] = {"name": title, "limit": limit} if limit else {"name": title}
    config = {"$schema": "https://opencode.ai/config.json", "provider": {"root-hub": {
        "npm": "@ai-sdk/openai-compatible", "name": "Root Hub", "options": {
            "baseURL": settings.MODEL_API_URL.rstrip("/"), "apiKey": "{file:" + OPENCODE_KEY + "}"},
        "models": models,
    }}}
    if models:
        config["model"] = "root-hub/" + next(iter(models))
    return json.dumps(config, indent=2, ensure_ascii=False)


def panel(user):
    """What the chat page refreshes on its own: the session, and the user's quota as the session spends it."""
    models = choices()
    return {
        "models": models, "session": model_service.session(user), "quota": quota(user),
        "can_start": bool(models) and can_start(user),
    }


def access(user):
    """The rest of the page: the user's key, wake preference and client instructions."""
    return {
        "model_key": getattr(user, "model_key", None), "opencode": opencode_config(),
        "model_auto_start": user.model_auto_start,
    }


@method_decorator(never_cache, name="dispatch")
class ChatStartView(LoginRequiredMixin, View):
    def post(self, request):
        name = request.POST.get("model")
        if name not in {choice[0] for choice in choices()}:
            raise Http404
        if not can_start(request.user):
            return HttpResponse(status=403)
        try:
            model_service.wake(name, request.user)
        except model_service.ServiceError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"Сессия модели «{settings.MODEL_SERVICES[name]['title']}» поставлена в очередь. "
                                      "Загрузка занимает до 5 минут, состояние видно на этой странице.")
        return redirect("cabinet:section", "chat")


@method_decorator(never_cache, name="dispatch")
class ChatAutoStartView(LoginRequiredMixin, View):
    def post(self, request):
        enabled = request.POST.get("model_auto_start") == "on"
        get_user_model().objects.filter(pk=request.user.pk).update(model_auto_start=enabled)
        messages.success(request, "Настройка автозапуска сохранена.")
        return redirect("cabinet:section", "chat")


@method_decorator(never_cache, name="dispatch")
class ChatKeyView(LoginRequiredMixin, View):
    def post(self, request):
        # The key is shown once, by the page that follows; the cabinet keeps only its digest.
        request.session["model_key"] = model_keys.issue(request.user)
        return redirect("cabinet:section", "chat")


@method_decorator(never_cache, name="dispatch")
class ChatLiveView(LoginRequiredMixin, View):
    def get(self, request):
        return render(request, "cabinet/chat_panel.html", panel(request.user))
