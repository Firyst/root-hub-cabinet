import json
from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .inference import claim_row, finish_row, release_worker, simulate_inference
from .models import InferenceJob


class InferenceQueueTests(TestCase):
    def setUp(self):
        users = get_user_model()
        self.owner = users.objects.create_user(username="operator")
        self.other = users.objects.create_user(username="another")
        self.queue = reverse("cabinet:inference-queue")
        self.client.force_login(self.owner)

    def upload(self, rows, submission=None, filename="batch.jsonl"):
        submission = submission or uuid4()
        return self.client.post(self.queue, {
            "submission": submission, "jsonl": SimpleUploadedFile(filename, rows),
        })

    def test_upload_validates_lines_and_retries_do_not_duplicate(self):
        submission = uuid4()
        data = b'{"id":42,"prompt":"One"}\n\n{"prompt":"Two"}\n'
        self.assertRedirects(self.upload(data, submission), self.queue)
        self.assertRedirects(self.upload(data, submission), self.queue)
        job = InferenceJob.objects.get(pk=submission, owner=self.owner)
        self.assertEqual(job.total_rows, 2)
        self.assertEqual(list(job.rows.order_by("number").values_list("number", "input_id")), [(1, 42), (2, None)])
        self.assertContains(self.upload(b'{"prompt":"Valid"}\n[]\n'), "Строка 2")
        self.assertContains(self.upload(b'\xff'), "UTF-8")
        self.assertContains(self.upload(b'{"prompt":"\\u0000"}'), "недопустимый символ")
        self.assertEqual(InferenceJob.objects.count(), 1)

    def test_queue_is_private_and_cancel_requires_post(self):
        submission = uuid4()
        self.upload(b'{"prompt":"Hello"}\n', submission)
        cancel = reverse("cabinet:inference-cancel", args=[submission])
        result = reverse("cabinet:inference-result", args=[submission])
        live = reverse("cabinet:inference-live")
        staff = uuid4()
        row = claim_row(staff)
        self.assertTrue(finish_row(staff, row, simulate_inference(row.prompt)))
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(live), "batch.jsonl")
        self.assertEqual(self.client.get(result).status_code, 404)
        self.assertEqual(self.client.post(cancel).status_code, 404)
        self.assertEqual(self.upload(b'{"prompt":"Forged"}', submission).status_code, 404)
        self.client.logout()
        for url in (self.queue, live, result):
            self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(cancel).status_code, 405)

    def test_resumes_after_hard_stop_and_keeps_queue_in_order(self):
        self.upload(b'{"prompt":"One"}\n{"prompt":"Two"}', filename="first.jsonl")
        self.upload(b'{"prompt":"Three"}', filename="second.jsonl")
        first = InferenceJob.objects.get(filename="first.jsonl")
        owner, replacement = uuid4(), uuid4()
        row = claim_row(owner)
        self.assertEqual(row.job_id, first.pk)
        self.assertTrue(finish_row(owner, row, {"text": "one"}))
        interrupted = claim_row(owner)
        self.assertEqual(interrupted.number, 2)
        self.assertIsNone(claim_row(replacement))

        InferenceJob.objects.filter(pk=first.pk).update(lease_until=timezone.now() - timedelta(seconds=1))
        replay = claim_row(replacement)
        self.assertEqual(replay.pk, interrupted.pk)
        self.assertFalse(finish_row(owner, interrupted, {"text": "late"}))
        self.assertTrue(finish_row(replacement, replay, {"text": "two"}))
        first.refresh_from_db()
        self.assertEqual((first.state, first.processed_rows), (InferenceJob.State.DONE, 2))
        self.assertEqual(claim_row(replacement).prompt, "Three")

    def test_graceful_restart_and_running_cancellation_keep_saved_rows(self):
        submission = uuid4()
        self.upload(b'{"id":"first","prompt":"One"}\n{"prompt":"Two"}', submission)
        owner, replacement = uuid4(), uuid4()
        first = claim_row(owner)
        self.assertTrue(finish_row(owner, first, {"text": "one"}))
        release_worker(owner)
        next_row = claim_row(replacement)
        self.assertEqual(next_row.number, 2)
        cancel = reverse("cabinet:inference-cancel", args=[submission])
        self.assertRedirects(self.client.post(cancel), self.queue)
        self.assertFalse(finish_row(replacement, next_row, {"text": "late"}))
        job = InferenceJob.objects.get(pk=submission)
        self.assertEqual((job.state, job.processed_rows), (InferenceJob.State.CANCELLED, 1))
        self.assertIsNone(claim_row(owner))

        download = self.client.get(reverse("cabinet:inference-result", args=[job.pk]))
        self.assertEqual(download["Content-Type"], "application/x-ndjson")
        self.assertEqual([json.loads(line) for line in download.content.splitlines()], [
            {"line": 1, "id": "first", "output": {"text": "one"}},
        ])
