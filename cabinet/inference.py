from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import InferenceJob, InferenceRow

LEASE = timedelta(seconds=15)
State = InferenceJob.State


@transaction.atomic
def claim_row(worker):
    # Lock the oldest unfinished job, even when another worker currently holds its lease.
    # This keeps one processing slot and resumes that job before starting the next one.
    job = InferenceJob.objects.select_for_update().filter(
        state__in=(State.QUEUED, State.RUNNING),
    ).order_by("created_at", "pk").first()
    if job is None:
        return None

    now = timezone.now()
    if job.lease_owner != worker and job.lease_until and job.lease_until > now:
        return None

    row = job.rows.get(number=job.processed_rows + 1)
    job.state = State.RUNNING
    job.lease_owner = worker
    job.lease_until = now + LEASE
    job.save(update_fields=["state", "lease_owner", "lease_until"])
    return row


@transaction.atomic
def finish_row(worker, row, result):
    job = InferenceJob.objects.select_for_update().filter(
        pk=row.job_id, state=State.RUNNING, lease_owner=worker, processed_rows=row.number - 1,
    ).first()
    if job is None or job.lease_until <= timezone.now():
        return False

    if result is None:
        job.state = State.FAILED
    else:
        InferenceRow.objects.filter(pk=row.pk).update(result=result)
        job.processed_rows = row.number
        if job.processed_rows == job.total_rows:
            job.state = State.DONE

    if not job.active:
        job.lease_owner = None
        job.lease_until = None
    job.save(update_fields=["processed_rows", "state", "lease_owner", "lease_until"])
    return True


def release_worker(worker):
    InferenceJob.objects.filter(state=State.RUNNING, lease_owner=worker).update(
        state=State.QUEUED, lease_owner=None, lease_until=None,
    )


def simulate_inference(prompt):
    return {"text": f"Тестовый ответ: {prompt}"}
