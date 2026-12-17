from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import View

from .volume_rpc import Problem
from .management_views import ManagementView
from .task_forms import TaskVolumeAccessForm, TaskVolumeForm
from .task_models import TaskVolume
from .task_volumes import (
    VolumeUsage, change_access, clear_volume, create_volume, importing, usage_by_owner, used_by_jobs, visible_volumes, volume_sizes,
)
from .views import CabinetView


@method_decorator(never_cache, name="dispatch")
class TaskVolumesView(CabinetView):
    template_name = "cabinet/task_volumes.html"

    def get_context_data(self, **kwargs):
        kwargs.setdefault("form", TaskVolumeForm())
        owned = self.request.user.task_volumes.all()
        total = VolumeUsage()
        rows = []
        for volume, size in volume_sizes(owned):
            total.add(size)
            rows.append((volume, size))
        shared = visible_volumes(self.request.user).exclude(owner=self.request.user).select_related("owner")
        return super().get_context_data(
            section="tasks", volume_rows=rows, shared_volumes=shared, total=total,
            access_choices=TaskVolume.Access.choices, **kwargs,
        )

    def post(self, request):
        form = TaskVolumeForm(request.POST)
        if form.is_valid():
            try:
                create_volume(request.user, form.cleaned_data)
            except (OSError, RuntimeError, Problem):
                form.add_error("storage", "Не удалось создать папку на выбранном хранилище.")
            else:
                messages.success(request, "Том создан.")
                origin = request.GET.get("from")
                if origin in ("tasks", "sandbox"):
                    return redirect(request.path + "?from=" + origin)
                return redirect("cabinet:task-volumes")
        return self.render_to_response(self.get_context_data(form=form))


class TaskVolumeAccessView(LoginRequiredMixin, View):
    def post(self, request, pk):
        volume = get_object_or_404(request.user.task_volumes, pk=pk)
        form = TaskVolumeAccessForm(request.POST)
        if not form.is_valid():
            return HttpResponseBadRequest("Неизвестный режим доступа.")
        try:
            change_access(volume, form.cleaned_data["access"])
        except ValidationError as error:
            messages.error(request, error.message)
        else:
            messages.success(request, "Доступ к тому обновлён.")
        return redirect("cabinet:task-volumes")


@method_decorator(never_cache, name="dispatch")
class TaskVolumeClearView(CabinetView):
    template_name = "cabinet/task_volume_clear.html"

    def get_context_data(self, pk, **kwargs):
        volume = get_object_or_404(self.request.user.task_volumes, pk=pk)
        return super().get_context_data(section="tasks", volume=volume, busy=used_by_jobs(volume).exists() or importing(volume), **kwargs)

    def post(self, request, pk):
        volume = get_object_or_404(request.user.task_volumes, pk=pk)
        if request.POST.get("confirm") != "yes":
            return HttpResponseBadRequest("Подтвердите очистку тома.")
        try:
            clear_volume(volume)
        except ValidationError as error:
            messages.error(request, error.message)
        except (OSError, RuntimeError, Problem):
            messages.error(request, "Не удалось полностью очистить том. Проверьте доступность хранилища.")
        else:
            messages.success(request, "Том очищен.")
        return redirect("cabinet:task-volumes")


class VolumeUsageView(ManagementView):
    template_name = "cabinet/volume_usage.html"

    def get_context_data(self, **kwargs):
        totals = usage_by_owner(TaskVolume.objects.all())
        accounts = get_user_model().objects.order_by("username")
        return super().get_context_data(
            usage_rows=[(account, totals[account.pk]) for account in accounts],
            **kwargs,
        )
