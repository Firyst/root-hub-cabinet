import json
from uuid import uuid4

from django import forms
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import Case, When
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import View

from .models import InferenceJob, InferenceRow
from .views import CabinetView

MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_ROWS = 1000


class InferenceUploadForm(forms.Form):
    submission = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    jsonl = forms.FileField(label="Файл JSONL", widget=forms.ClearableFileInput(attrs={"accept": ".jsonl,.ndjson"}))

    def clean_jsonl(self):
        file = self.cleaned_data["jsonl"]
        if file.size > MAX_UPLOAD_BYTES:
            raise forms.ValidationError("Размер файла должен быть не больше 2 МиБ.")
        try:
            content = file.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            raise forms.ValidationError("Сохрани JSONL в кодировке UTF-8.") from None
        rows = []
        for number, raw in enumerate(content.split("\n"), start=1):
            if not raw.strip():
                continue
            if len(rows) == MAX_ROWS:
                raise forms.ValidationError("В одном файле может быть не больше 1000 запросов.")
            try:
                item = json.loads(raw)
            except (ValueError, RecursionError):
                raise forms.ValidationError(f"Строка {number}: некорректный JSON.") from None
            prompt = item.get("prompt") if isinstance(item, dict) else None
            request_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(prompt, str) or not prompt.strip():
                raise forms.ValidationError(f"Строка {number}: нужно непустое текстовое поле prompt.")
            if request_id is not None and type(request_id) not in (str, int):
                raise forms.ValidationError(f"Строка {number}: поле id должно быть строкой или целым числом.")
            for value in (prompt, request_id):
                if isinstance(value, str) and (
                    "\x00" in value or any("\ud800" <= char <= "\udfff" for char in value)
                ):
                    raise forms.ValidationError(f"Строка {number}: недопустимый символ в prompt или id.")
            rows.append(InferenceRow(number=len(rows) + 1, prompt=prompt, input_id=request_id))
        if not rows:
            raise forms.ValidationError("Добавь хотя бы один запрос.")
        self.rows = rows
        return file


def list_jobs(user):
    return user.inference_jobs.annotate(
        priority=Case(
            When(state=InferenceJob.State.RUNNING, then=0),
            When(state=InferenceJob.State.QUEUED, then=1),
            default=2,
        ),
    ).order_by("priority", "-created_at")[:50]


@method_decorator(never_cache, name="dispatch")
class InferenceQueueView(CabinetView):
    template_name = "cabinet/inference_queue.html"

    def get_context_data(self, **kwargs):
        kwargs.setdefault("form", InferenceUploadForm())
        return super().get_context_data(section="inference", jobs=list_jobs(self.request.user), **kwargs)

    def post(self, request):
        form = InferenceUploadForm(request.POST, request.FILES)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        with transaction.atomic():
            job, created = InferenceJob.objects.get_or_create(
                pk=form.cleaned_data["submission"], defaults={
                    "owner": request.user, "filename": form.cleaned_data["jsonl"].name, "total_rows": len(form.rows),
                },
            )
            if job.owner_id != request.user.pk:
                raise Http404
            if created:
                for row in form.rows:
                    row.job = job
                InferenceRow.objects.bulk_create(form.rows)
        return redirect("cabinet:inference-queue")


@method_decorator(never_cache, name="dispatch")
class InferenceLiveView(LoginRequiredMixin, View):
    def get(self, request):
        return render(request, "cabinet/inference_jobs.html", {"jobs": list_jobs(request.user)})


class InferenceCancelView(LoginRequiredMixin, View):
    @transaction.atomic
    def post(self, request, pk):
        job = get_object_or_404(request.user.inference_jobs.select_for_update(), pk=pk)
        if job.active:
            job.state = InferenceJob.State.CANCELLED
            job.lease_owner = None
            job.lease_until = None
            job.save(update_fields=["state", "lease_owner", "lease_until"])
        return redirect("cabinet:inference-queue")


@method_decorator(never_cache, name="dispatch")
class InferenceResultView(LoginRequiredMixin, View):
    def get(self, request, pk):
        job = get_object_or_404(request.user.inference_jobs, pk=pk, processed_rows__gt=0)
        rows = job.rows.filter(number__lte=job.processed_rows).order_by("number")
        lines = []
        for number, request_id, result in rows.values_list("number", "input_id", "result"):
            item = {"line": number, "output": result}
            if request_id is not None:
                item["id"] = request_id
            lines.append(json.dumps(item, ensure_ascii=True))
        response = HttpResponse("\n".join(lines) + "\n", content_type="application/x-ndjson")
        response["Content-Disposition"] = f'attachment; filename="inference-{job.pk}.jsonl"'
        return response
