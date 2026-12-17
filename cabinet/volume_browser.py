from urllib.parse import unquote, urlencode, urlsplit

from django.contrib import messages
from django.core import signing
from django.db import transaction
from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache

from compute.volume_files import check, component, parts
from . import volume_rpc
from .task_models import TaskVolume
from .task_volumes import importing, used_by_jobs, visible_volumes
from .views import CabinetView
from .volume_rpc import Problem, rpc


def location(volume, path):
    url = reverse("cabinet:volume-files", args=[volume.pk])
    return url + "?" + urlencode({"path": path}) if path else url


def download(volume, path, name):
    process = volume_rpc.start(volume, "download", path=path, name=name)
    try:
        process.stdin.close()
        length = volume_rpc.receive(process)["length"]
        response = StreamingHttpResponse(volume_rpc.stream(process), content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition_header(True, name)
        response["Content-Length"] = length
        response["X-Accel-Buffering"] = "no"
        response["Content-Security-Policy"] = "sandbox"
        return response
    except Exception:
        volume_rpc.close(process)
        raise


def enqueue(volume, path, action, data):
    source = data.get("source", "").strip()
    check(0 < len(source) <= 4096 and source.isascii() and source.isprintable(), "Проверь адрес источника.")
    if action == "model":
        if source.startswith("https://huggingface.co/"):
            source = urlsplit(source).path.strip("/")
        check(len(parts(source)) in (1, 2), "Укажи автора и название модели.")
        default = source.split("/")[-1]
    else:
        url = urlsplit(source)
        check(url.scheme == "https" and url.hostname and url.username is None and url.port in (None, 443),
              "Нужна публичная ссылка HTTPS без логина.")
        default = unquote(url.path.split("/")[-1])
    name = component(data.get("name", "").strip() or default)
    volume.imports.create(path=path, action=action, source=source, name=name)


@method_decorator(never_cache, name="dispatch")
class VolumeBrowser(CabinetView):
    template_name = "cabinet/volume_files.html"

    def get(self, request, pk):
        volume = get_object_or_404(visible_volumes(request.user), pk=pk)
        path = request.GET.get("path", "")
        owner = volume.owner_id == request.user.pk
        try:
            crumbs = parts(path)
            if "download" in request.GET:
                return download(volume, path, component(request.GET["download"]))
            entries = rpc(volume, "list", path=path)
        except (Problem, OSError, ValueError) as error:
            messages.error(request, str(error) if isinstance(error, Problem) else "Не удалось открыть файл или папку.")
            return redirect("cabinet:task-volumes")
        busy = owner and (used_by_jobs(volume).exists() or importing(volume))
        if owner and not busy and volume.on_compute:
            for item in entries:
                if item["kind"] == "file" and item["name"].lower().endswith((".py", ".sh", ".zip")):
                    rel = "/".join([*crumbs, item["name"]])
                    item["run"] = signing.dumps([str(volume.pk), rel], salt="volume-script")
        return self.render_to_response(self.get_context_data(
            section="tasks", volume=volume, owner=owner, path=path, entries=entries, busy=busy,
            parent=location(volume, "/".join(crumbs[:-1])) if crumbs else None,
            imports=volume.imports.order_by("-pk")[:5] if owner else [],
        ))

    @transaction.atomic
    def post(self, request, pk):
        volume = get_object_or_404(TaskVolume.objects.select_for_update(), pk=pk, owner=request.user)
        path = request.POST.get("path", "")
        action = request.POST.get("action")
        if action == "cancel":
            pk = request.POST.get("job", "")
            check_id = pk.isascii() and pk.isdigit() and len(pk) <= 18
            if not check_id:
                return HttpResponse(status=400)
            job = volume.imports.filter(pk=pk)
            job.filter(status="queued").update(status="failed", source="", error="Загрузка отменена.")
            job.filter(status="running").update(status="stopping")
            return redirect(location(volume, path))
        try:
            parts(path)
            check(not used_by_jobs(volume).exists() and not importing(volume), "Том занят.")
            if action in ("url", "model"):
                enqueue(volume, path, action, request.POST)
                messages.success(request, "Загрузка в очереди. Страницу можно закрыть.")
            elif action == "upload":
                upload = request.FILES.get("file")
                check(upload is not None, "Выбери файл.")
                rpc(volume, action, path=path, name=component(upload.name), length=upload.size, upload=upload)
            elif action in ("mkdir", "remove"):
                name = component(request.POST.get("name"))
                check(action != "remove" or request.POST.get("confirm") == "yes", "Подтверди удаление.")
                rpc(volume, action, path=path, name=name)
            elif action == "drop":
                check(request.POST.get("confirm") == "yes", "Подтверди удаление.")
                check(not volume.job_links.exists(), "Том есть в истории задач. Его можно очистить.")
                rpc(volume, action)
                volume.delete()
                messages.success(request, "Том удалён.")
                return redirect("cabinet:task-volumes")
            else:
                return HttpResponse(status=400)
        except Problem as error:
            messages.error(request, str(error))
        except (OSError, ValueError):
            messages.error(request, "Операция не выполнена. Проверь доступность хранилища и имя.")
        return redirect(location(volume, path))
