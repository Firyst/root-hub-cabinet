import shlex
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import View

from .task_forms import TaskEnvironmentForm, TaskJobForm
from .task_load import load_panel
from .task_models import ComputeNode, TaskAttempt, TaskEnvironment, TaskJob, TaskNode
from .task_volumes import UNFINISHED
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


def quota_panel(owner, now):
    """The month's GPU hours of a user, with the shares of the quota bar: spent, then reserved up to the limit."""
    quota = quota_status(owner.pk, now)
    # A quota may have been reduced after a reservation was made.
    quota["used_bar"] = min(quota["used"], quota["limit"])
    quota["reserved_bar"] = min(quota["reserved"], quota["limit"] - quota["used_bar"])
    quota.update({key + "_hours": quota[key] / 3600 for key in ("limit", "used", "reserved", "available")})
    return quota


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
    mine = owner.task_jobs.only("name", "state", "gpu_count", "ssh_login", "created_at")
    running = list(mine.filter(state__in=ACTIVE_STATES).order_by("-created_at"))
    waiting = list(mine.filter(state="queued").order_by("priority", "created_at"))
    finished = list(mine.exclude(state__in=UNFINISHED).order_by("-finished_at", "-created_at")[:51])
    quota = quota_panel(owner, now)
    return {
        "compute": list(compute_panels(now, occupied)), "node": node, "metrics": metrics, "fresh": fresh, "gpus": gpus, "quota": quota,
        "ram": capacity((metrics["ram_total_mib"] - metrics["ram_free_mib"]) / 1024, metrics["ram_total_mib"] / 1024)
        if metrics else None,
        "disks": [(disk["name"], capacity(disk["used_gib"], disk["total_gib"])) for disk in metrics.get("disks", ())],
        "queues": [(label, queues[key]) for key, label in TaskJob.Priority.choices],
        "task_groups": [("running", "Выполняются", running), ("queued", "В очереди", waiting),
                        ("finished", "Завершены", finished[:50])],
        "more_finished": len(finished) > 50,
        "load_rows": load_panel(now),
    }


def get_task(owner, pk):
    tasks = TaskJob.objects.select_related("owner", "environment")
    if not owner.is_superuser:
        tasks = tasks.filter(owner=owner)
    return get_object_or_404(tasks, pk=pk)


def who_paid(attempt):
    """The users an attempt billed, as "login — GPU hours (requests)" lines of a standing model task."""
    requests = defaultdict(int)
    for report in attempt.usage_reports.values_list("users", flat=True):
        for share in report:
            requests[share["user"]] += share["requests"]
    charges = attempt.charges.select_related("owner").order_by("owner__username")
    return [
        f"{charge.owner.username} — {(charge.used_seconds / 3600):.2f}"
        + (f" ({requests[charge.owner_id]} зап.)" if requests[charge.owner_id] else "")
        for charge in charges
    ]


def task_detail(owner, pk):
    job = get_task(owner, pk)
    attempts = list(job.attempts.all())
    for item in attempts:
        totals = item.usage_reports.aggregate(
            requests=Sum("requests", default=0), busy_seconds=Sum("busy_seconds", default=0),
            load_seconds=Sum("load_seconds", default=0),
        )
        item.usage = totals if totals["requests"] or totals["busy_seconds"] or totals["load_seconds"] else None
        item.billed = item.charges.aggregate(
            used=Sum("used_seconds", default=0), reserved=Sum("reserved_seconds", default=0),
        )
        item.billed["hours"] = item.billed["used"] / 3600
        item.paid = who_paid(item) if job.billing == TaskJob.Billing.USAGE else []
    return {
        "job": job, "attempt": attempts[0] if attempts else None, "attempts": attempts,
        "snapshot": (attempts[0].snapshots.filter(owner=owner).exclude(state="archived").order_by("-created_at").first()
                     if attempts and job.ssh_login and job.owner_id == owner.pk else None),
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
            initial = {}
            if "run" in self.request.GET:
                try:
                    pk, rel = signing.loads(self.request.GET["run"], salt="volume-script")
                except signing.BadSignature:
                    raise Http404
                volume = get_object_or_404(self.request.user.task_volumes, pk=pk, on_compute=True)
                runner = ["/bin/sh"] if rel.lower().endswith(".sh") else ["python", "-u"]
                initial = dict(name=rel.split("/")[-1][:100], volumes=[volume.pk],
                               command=shlex.join([*runner, volume.mount_path + "/" + rel]))
            kwargs["form"] = TaskJobForm(owner=self.request.user, initial=initial)
        return super().get_context_data(section="tasks", **kwargs)

    def post(self, request):
        form = TaskJobForm(request.POST, request.FILES, owner=request.user)
        if form.is_valid():
            try:
                job = form.save()
            except ValidationError as error:
                form.add_error(None, error)
            else:
                return redirect("cabinet:task-detail", pk=job.pk)
        return self.render_to_response(self.get_context_data(form=form))


@method_decorator(never_cache, name="dispatch")
class TaskEnvironmentsView(CabinetView):
    template_name = "cabinet/task_environments.html"

    def get_template_names(self):
        if self.request.GET.get("panel") and self.request.method == "GET":
            return ["cabinet/environment_panel.html"]
        return super().get_template_names()

    def get_context_data(self, **kwargs):
        if "form" not in kwargs:
            kwargs["form"] = TaskEnvironmentForm()
        return super().get_context_data(
            section="tasks",
            environments=TaskEnvironment.objects.filter(owner=self.request.user).exclude(state="archived").defer("source"), **kwargs,
        )

    def post(self, request):
        if "action" in request.POST:
            return self.change_environment(request)
        form = TaskEnvironmentForm(request.POST, request.FILES)
        if form.is_valid():
            form.save(request.user)
            return self.back_to_environments()
        return self.render_to_response(self.get_context_data(form=form))

    def back_to_environments(self):
        if self.request.GET.get("from") == "tasks":
            return redirect(self.request.path + "?from=tasks")
        return redirect("cabinet:task-environments")

    @transaction.atomic
    def change_environment(self, request):
        action = request.POST["action"]
        try:
            env = get_object_or_404(TaskEnvironment.objects.select_for_update(), owner=request.user,
                                    pk=request.POST.get("environment"))
        except ValidationError:
            raise Http404
        if action not in ("delete", "rebuild") or env.state not in ("ready", "failed"):
            raise Http404
        if action == "rebuild" and env.source_type == "snapshot":
            raise Http404
        if env.taskjob_set.filter(state__in=UNFINISHED).exists():
            messages.error(request, "Дождись завершения задач с этим окружением.")
        elif action == "delete" and request.POST.get("confirm") != "yes":
            messages.error(request, "Подтверди удаление окружения.")
        else:
            env.state = "pending" if action == "rebuild" else "deleting"
            env.build_log = ""
            env.save(update_fields=("state", "build_log"))
        return self.back_to_environments()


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
