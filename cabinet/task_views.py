from datetime import timedelta

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import View

from .task_forms import TaskEnvironmentForm, TaskJobForm
from .task_models import BASE_IMAGE, ComputeNode, TaskAttempt, TaskEnvironment, TaskJob, TaskNode
from .task_scheduler import cancel_job, quota_status
from .views import CabinetView

ACTIVE_STATES = (TaskJob.State.RUNNING, TaskJob.State.STOPPING)


def capacity(used, total):
    return {"used_gib": used, "total_gib": total, "percent": used / total * 100 if total else 0}


def latest_node():
    return TaskNode.objects.filter(pk=1).first()


def history_bars(history, now, device=None):
    start = int(now.timestamp()) // 60 - 59
    bars = []
    for point in history:
        index = point["minute"] - start
        value = point["cpu"] if device is None else point["gpu"].get(device)
        if 0 <= index < 60 and value is not None:
            bars.append((index * 4, 100 - round(value)))
    return bars


def compute_panels(now, occupied=None):
    nodes = ComputeNode.objects.in_bulk(settings.COMPUTE_TOKENS.keys())
    for name in sorted(settings.COMPUTE_TOKENS):
        node = nodes.get(name)
        if not node:
            yield {"name": name}
            continue
        metrics = node.metrics
        disks = {disk["name"]: capacity(disk["used_gib"], disk["total_gib"]) for disk in metrics["disks"]}
        yield {
            "name": name, "updated_at": node.updated_at, "metrics": metrics,
            "fresh": node.updated_at > now - timedelta(seconds=15),
            "ram": capacity((metrics["ram_total_mib"] - metrics["ram_free_mib"]) / 1024,
                            metrics["ram_total_mib"] / 1024),
            "system": disks.get("system"), "bulk": disks.get("bulk"),
            "cpu_history": history_bars(node.history, now),
            "cards": [{**card, "attempt": (occupied or {}).get(card["id"]), "bars": history_bars(node.history, now, card["id"])}
                      for card in metrics["gpus"]],
        }


def dashboard(owner):
    now = timezone.now()
    node = None if settings.COMPUTE_TOKENS else latest_node()
    metrics = node.metrics if node else {}
    fresh = bool(node and node.lease_until and node.lease_until > now and node.updated_at >= now - timedelta(seconds=15))
    active = TaskAttempt.objects.filter(finished_at__isnull=True).select_related("job__owner")
    occupied = {device: attempt for attempt in active for device in attempt.gpu_ids}
    gpus = [{**card, "attempt": occupied.get(card["id"])} for card in metrics.get("gpus", ())]
    queues = {key: [] for key in TaskJob.Priority.values}
    for job in TaskJob.objects.filter(state=TaskJob.State.QUEUED).select_related("owner").order_by("created_at", "pk"):
        queues[job.priority].append(job)
    quota = quota_status(owner.pk, now)
    quota.update({key + "_hours": quota[key] / 3600 for key in ("limit", "used", "reserved", "available")})
    return {
        "compute": list(compute_panels(now, occupied)), "node": node, "metrics": metrics, "fresh": fresh, "gpus": gpus, "quota": quota,
        "ram": capacity((metrics["ram_total_mib"] - metrics["ram_free_mib"]) / 1024, metrics["ram_total_mib"] / 1024)
        if metrics else None,
        "disks": [(disk["name"], capacity(disk["used_gib"], disk["total_gib"])) for disk in metrics.get("disks", ())],
        "queues": [(label, queues[key]) for key, label in TaskJob.Priority.choices],
        "my_tasks": owner.task_jobs.order_by("-created_at")[:50],
    }


def get_task(owner, pk):
    tasks = TaskJob.objects.select_related("owner", "environment")
    if not owner.is_superuser:
        tasks = tasks.filter(owner=owner)
    return get_object_or_404(tasks, pk=pk)


def task_detail(owner, pk):
    job = get_task(owner, pk)
    attempts = list(job.attempts.all())
    return {
        "job": job, "attempt": attempts[0] if attempts else None, "attempts": attempts,
        "volumes": job.volume_links.select_related("volume").order_by("volume__name"),
        "can_cancel": job.state in (*ACTIVE_STATES, TaskJob.State.QUEUED),
    }


@method_decorator(never_cache, name="dispatch")
class TasksView(CabinetView):
    template_name = "cabinet/tasks.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(section="tasks", **dashboard(self.request.user), **kwargs)


@method_decorator(never_cache, name="dispatch")
class TasksLiveView(LoginRequiredMixin, View):
    def get(self, request):
        return render(request, "cabinet/tasks_dashboard.html", dashboard(request.user))


class TaskCreateView(CabinetView):
    template_name = "cabinet/task_create.html"

    def get_context_data(self, **kwargs):
        if "form" not in kwargs:
            kwargs["form"] = TaskJobForm(owner=self.request.user)
        return super().get_context_data(section="tasks", **kwargs)

    def post(self, request):
        form = TaskJobForm(request.POST, owner=request.user)
        if form.is_valid():
            try:
                job = form.save()
            except ValidationError as error:
                form.add_error("volumes", error)
            else:
                return redirect("cabinet:task-detail", pk=job.pk)
        return self.render_to_response(self.get_context_data(form=form))


class TaskEnvironmentsView(CabinetView):
    template_name = "cabinet/task_environments.html"

    def get_context_data(self, **kwargs):
        if "form" not in kwargs:
            kwargs["form"] = TaskEnvironmentForm()
        return super().get_context_data(
            section="tasks", base_image=BASE_IMAGE,
            environments=TaskEnvironment.objects.filter(owner=self.request.user), **kwargs,
        )

    def post(self, request):
        form = TaskEnvironmentForm(request.POST, request.FILES)
        if form.is_valid():
            form.save(request.user)
            return redirect("cabinet:task-environments")
        return self.render_to_response(self.get_context_data(form=form))


@method_decorator(never_cache, name="dispatch")
class TaskDetailView(CabinetView):
    template_name = "cabinet/task_detail.html"

    def get_context_data(self, pk, **kwargs):
        return super().get_context_data(section="tasks", **task_detail(self.request.user, pk), **kwargs)


@method_decorator(never_cache, name="dispatch")
class TaskDetailLiveView(LoginRequiredMixin, View):
    def get(self, request, pk):
        return render(request, "cabinet/task_detail_panel.html", task_detail(request.user, pk))


class TaskCancelView(LoginRequiredMixin, View):
    def post(self, request, pk):
        job = get_task(request.user, pk)
        cancel_job(job.pk)
        return redirect("cabinet:task-detail", pk=job.pk)


@method_decorator(never_cache, name="dispatch")
class TaskResultView(LoginRequiredMixin, View):
    def get(self, request, pk):
        job = get_task(request.user, pk)
        if job.result is None:
            raise Http404
        response = JsonResponse(job.result, json_dumps_params={"ensure_ascii": False, "indent": 2})
        response["Content-Disposition"] = f'attachment; filename="task-{job.pk}.json"'
        return response
