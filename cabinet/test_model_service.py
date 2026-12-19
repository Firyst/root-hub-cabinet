import hashlib
import io
import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from compute import runtime
from . import model_service
from .task_models import ModelUsage, TaskAttempt, TaskCharge, TaskConnection, TaskEnvironment, TaskJob, TaskQuota, TaskVolume
from .task_scheduler import State, can_reserve, finish_attempt, month_start
from .test_routes import AUTH, TOKEN

NAME = "qwen3.8-flash-next"
SERVICE = {
    "title": "Qwen3.8 Flash Next", "owner": "alice", "environment": str(uuid4()),
    "volumes": [str(uuid4()), str(uuid4())], "argv": ["/usr/bin/python3", "/volumes/x/serve.py"],
    "port": 8095, "gpu_count": 2, "vcpus": 14, "ram_mib": 65536, "max_minutes": 1440, "idle_seconds": 600,
}
CONFIG = {"MODEL_WAKE_DIGEST": hashlib.sha256(TOKEN.encode()).hexdigest(), "MODEL_SERVICES": {NAME: SERVICE}}


def running(job, log=""):
    """An attempt of the job on Compute, as the worker records it."""
    now = timezone.now()
    TaskJob.objects.filter(pk=job.pk).update(state=State.RUNNING)
    return TaskAttempt.objects.create(
        job=job, worker_id=uuid4(), container_id="c", runtime=TaskAttempt.Runtime.COMPUTE, log=log,
        started_at=now, deadline=now + timedelta(hours=1),
    )


class Fixture(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("alice")
        TaskEnvironment.objects.create(
            pk=SERVICE["environment"], name="Snapshot", image_id="sha256:" + "a" * 64, state="ready",
        )
        for value in SERVICE["volumes"]:
            TaskVolume.objects.create(pk=value, owner=self.owner, name="Tom", on_compute=True)
        self.enterContext(patch("cabinet.task_connections.free_ports", return_value=set(runtime.PORTS)))


@override_settings(**CONFIG)
class WakeApiTests(Fixture):
    def setUp(self):
        super().setUp()
        self.url = reverse("cabinet:model-wake")

    def wake(self, data=None, **extra):
        return self.client.post(self.url, data or {}, content_type="application/json", **(AUTH | extra))

    def test_disabled_without_the_token_digest(self):
        with self.settings(MODEL_WAKE_DIGEST=""):
            self.assertEqual(self.wake().status_code, 404)
        self.assertFalse(TaskJob.objects.exists())

    def test_wrong_token_and_payload_are_refused(self):
        self.assertEqual(self.client.post(self.url, {}, content_type="application/json").status_code, 401)
        self.assertEqual(self.wake(HTTP_AUTHORIZATION="Bearer " + "x" * 40).status_code, 401)
        for data, content_type in (({}, "text/plain"), ({"model": "other"}, "application/json"),
                                   ({"model": NAME, "extra": 1}, "application/json")):
            with self.subTest(data=data, content_type=content_type):
                self.assertEqual(self.client.post(self.url, data, content_type=content_type, **AUTH).status_code, 400)
        self.assertFalse(TaskJob.objects.exists())

    def test_wake_queues_one_urgent_task_with_an_internal_port_and_the_idle_parameter(self):
        response = self.wake()
        self.assertEqual(response.status_code, 200)
        job = TaskJob.objects.get()
        self.assertEqual(response.json(), {
            "model": NAME, "job": str(job.pk), "state": "queued", "port": 21000,
            "attempt": None, "reason": "", "retry_after": None,
        })
        self.assertEqual(job.owner, self.owner)
        self.assertEqual(job.priority, TaskJob.Priority.URGENT)
        self.assertEqual(job.image_id, job.environment.image_id)
        self.assertEqual(job.name, f"Сервер модели {NAME}")
        self.assertEqual((job.gpu_count, job.vcpus, job.ram_mib, job.max_minutes), (2, 14, 65536, 1440))
        self.assertEqual(job.argv, [*SERVICE["argv"], "--idle", "600"])
        link = job.connections.get()
        self.assertEqual((link.host_port, link.target, link.domain, link.status), (21000, 8095, "", "queued"))
        self.assertTrue(link.internal)
        self.assertEqual(sorted(job.volume_links.values_list("read_only", flat=True)), [False, False])

    def test_repeated_wakes_return_the_same_task(self):
        first = self.wake().json()
        second = self.wake({"model": NAME}).json()
        self.assertEqual(first["job"], second["job"])
        self.assertEqual(TaskJob.objects.count(), 1)

    def test_running_task_reports_its_attempt_and_port(self):
        job = TaskJob.objects.get(pk=self.wake().json()["job"])
        attempt = running(job)
        info = self.wake().json()
        self.assertEqual((info["state"], info["attempt"], info["port"]), ("running", str(attempt.pk), 21000))

    def test_finished_task_is_replaced_by_a_new_one(self):
        first = self.wake().json()["job"]
        TaskJob.objects.filter(pk=first).update(state=State.DONE)
        TaskConnection.objects.update(released=True, status="closed")
        second = self.wake().json()
        self.assertNotEqual(first, second["job"])
        self.assertEqual((second["state"], second["port"]), ("queued", 21000))

    def test_recently_failed_task_is_not_restarted_at_once(self):
        first = self.wake().json()["job"]
        now = timezone.now()
        TaskJob.objects.filter(pk=first).update(state=State.FAILED, outcome="Код 1", finished_at=now)
        TaskConnection.objects.update(released=True, status="closed")
        info = self.wake().json()
        self.assertEqual((info["job"], info["state"], info["reason"], info["retry_after"]),
                         (first, "failed", "Код 1", model_service.RETRY_SECONDS))
        self.assertEqual(TaskJob.objects.count(), 1)
        TaskJob.objects.filter(pk=first).update(finished_at=now - timedelta(seconds=model_service.RETRY_SECONDS + 1))
        self.assertNotEqual(self.wake().json()["job"], first)

    def test_broken_references_refuse_without_a_task(self):
        cases = {
            "owner": SERVICE | {"owner": "nobody"},
            "environment": SERVICE | {"environment": str(uuid4())},
            "volumes": SERVICE | {"volumes": [str(uuid4())]},
            "idle_seconds": SERVICE | {"idle_seconds": 5},
        }
        for field, service in cases.items():
            with self.subTest(field=field), self.settings(MODEL_SERVICES={NAME: service}):
                response = self.wake()
                self.assertEqual(response.status_code, 503)
                self.assertIn(NAME, response.json()["error"])
                self.assertFalse(TaskJob.objects.exists())
        TaskEnvironment.objects.update(state="building")
        self.assertEqual(self.wake().status_code, 503)
        TaskEnvironment.objects.update(state="ready")
        TaskVolume.objects.update(on_compute=False)
        self.assertEqual(self.wake().status_code, 503)
        self.assertFalse(TaskJob.objects.exists())

    def test_volume_of_another_user_must_be_shared(self):
        stranger = get_user_model().objects.create_user("bob")
        TaskVolume.objects.filter(pk=SERVICE["volumes"][0]).update(owner=stranger, access=TaskVolume.Access.SHARED)
        self.assertEqual(self.wake().status_code, 200)
        job = TaskJob.objects.get()
        self.assertEqual(job.volume_links.get(volume_id=SERVICE["volumes"][0]).read_only, True)
        self.assertEqual(job.volume_links.get(volume_id=SERVICE["volumes"][1]).read_only, False)

    def test_busy_internal_port_is_skipped(self):
        other = TaskEnvironment.objects.create(name="Test")
        holder = TaskJob.objects.create(owner=self.owner, environment=other, name="Test")
        TaskConnection.objects.create(job=holder, host_port=21000, target=8080)
        self.assertEqual(self.wake().json()["port"], 21001)

    def test_unreachable_compute_refuses(self):
        self.enterContext(patch("cabinet.task_connections.free_ports", side_effect=ValidationError("Нет связи с Compute.")))
        response = self.wake()
        self.assertEqual(response.status_code, 503)
        self.assertIn("Нет связи с Compute.", response.json()["error"])
        self.assertFalse(TaskJob.objects.exists())


@override_settings(**CONFIG)
class UsageApiTests(Fixture):
    """What the gateway reports about an attempt, and how the cabinet bills it."""

    def setUp(self):
        super().setUp()
        self.url = reverse("cabinet:model-usage")
        self.wake_url = reverse("cabinet:model-wake")
        TaskQuota.objects.create(owner=self.owner, monthly_gpu_hours=100)

    def session(self, held=600):
        """The standing task with an attempt that has held two cards for the given time."""
        job = TaskJob.objects.get(pk=self.client.post(self.wake_url, {}, content_type="application/json", **AUTH).json()["job"])
        attempt = running(job)
        now = timezone.now()
        TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=now - timedelta(seconds=held), gpu_ids=[0, 1])
        attempt.refresh_from_db()  # the attempt of the gateway is read from the database, as here
        return attempt, now

    def report(self, attempt, now, **fields):
        data = {"attempt": str(attempt.pk), "seq": 1, "requests": 0, "busy_seconds": 0, "load_seconds": 0}
        data |= fields
        with patch.object(model_service.timezone, "now", return_value=now):
            return self.client.post(self.url, data, content_type="application/json", **AUTH)

    def test_disabled_without_the_token_digest(self):
        with self.settings(MODEL_WAKE_DIGEST=""):
            self.assertEqual(self.client.post(self.url, {}, content_type="application/json", **AUTH).status_code, 404)
        self.assertEqual(self.client.post(self.url, {}, content_type="application/json").status_code, 401)
        self.assertFalse(ModelUsage.objects.exists())

    def test_wrong_payload_is_refused(self):
        attempt, now = self.session()
        cases = (
            {"attempt": str(attempt.pk)},
            {"attempt": str(attempt.pk), "seq": 0, "requests": 0, "busy_seconds": 0, "load_seconds": 0},
            {"attempt": str(attempt.pk), "seq": 1, "requests": -1, "busy_seconds": 0, "load_seconds": 0},
            {"attempt": str(attempt.pk), "seq": 1, "requests": 0, "busy_seconds": 86401, "load_seconds": 0},
            {"attempt": "not-a-uuid", "seq": 1, "requests": 0, "busy_seconds": 0, "load_seconds": 0},
            {"attempt": str(attempt.pk), "seq": 1, "requests": 0, "busy_seconds": 0, "load_seconds": 0, "extra": 1},
        )
        for data in cases:
            with self.subTest(data=data):
                self.assertEqual(self.client.post(self.url, data, content_type="application/json", **AUTH).status_code, 400)
        self.assertEqual(self.client.post(self.url, cases[0], content_type="text/plain", **AUTH).status_code, 400)
        self.assertFalse(ModelUsage.objects.exists())

    def test_a_report_bills_busy_and_load_in_full_and_the_rest_at_a_tenth(self):
        attempt, now = self.session()
        response = self.report(attempt, now, seq=1, requests=5, busy_seconds=100, load_seconds=20)
        self.assertEqual(response.json(), {"ok": True, "duplicate": False, "stopped": False})
        charge = attempt.charges.get()
        self.assertEqual((charge.period, charge.reserved_seconds), (model_service.month_start(now), 0))
        self.assertEqual(charge.used_seconds, 2 * (100 + 20 + (600 - 120) // 10))
        report = ModelUsage.objects.get()
        self.assertEqual((report.seq, report.requests, report.busy_seconds, report.load_seconds), (1, 5, 100, 20))
        self.report(attempt, now + timedelta(seconds=60), seq=2, requests=1, busy_seconds=30)
        charge.refresh_from_db()
        self.assertEqual(charge.used_seconds, 2 * (100 + 20 + 48 + 30 + 30 // 10))

    def test_a_resent_report_bills_nobody(self):
        attempt, now = self.session()
        self.report(attempt, now, seq=2, requests=2, busy_seconds=40)
        used = attempt.charges.get().used_seconds
        response = self.report(attempt, now + timedelta(seconds=30), seq=2, requests=9, busy_seconds=99)
        self.assertEqual(response.json(), {"ok": True, "duplicate": True, "stopped": False})
        self.assertEqual(ModelUsage.objects.count(), 1)
        self.assertEqual(attempt.charges.get().used_seconds, used)

    def test_a_finished_or_wall_billed_attempt_is_refused(self):
        attempt, now = self.session()
        TaskAttempt.objects.filter(pk=attempt.pk).update(finished_at=now)
        self.assertEqual(self.report(attempt, now).status_code, 410)
        TaskAttempt.objects.filter(pk=attempt.pk).update(finished_at=None)
        TaskJob.objects.filter(pk=attempt.job_id).update(billing=TaskJob.Billing.WALL)
        self.assertEqual(self.report(attempt, now).status_code, 410)
        self.assertFalse(ModelUsage.objects.exists())

    def test_spent_quota_stops_the_session(self):
        TaskQuota.objects.update(monthly_gpu_hours=1)
        attempt, now = self.session(held=2000)
        self.assertEqual(self.report(attempt, now, requests=1, busy_seconds=2000).json()["stopped"], True)
        attempt.refresh_from_db()
        self.assertEqual(attempt.stop_reason, TaskAttempt.Stop.QUOTA)
        self.assertEqual(TaskJob.objects.get(pk=attempt.job_id).state, State.STOPPING)

    def test_a_task_without_reports_bills_only_its_idle_time(self):
        attempt, now = self.session(held=1200)
        TaskJob.objects.filter(pk=attempt.job_id).update(state=State.RUNNING)
        finish_attempt(attempt, now + timedelta(seconds=600), State.DONE, "Завершена.", 0)
        self.assertEqual(attempt.charges.get().used_seconds, 2 * (1800 // 10))

    def test_the_idle_tail_after_the_last_report_bills_at_a_tenth(self):
        attempt, now = self.session()
        self.report(attempt, now, requests=1, busy_seconds=60)
        TaskJob.objects.filter(pk=attempt.job_id).update(state=State.RUNNING)
        finish_attempt(attempt, now + timedelta(seconds=600), State.DONE, "Завершена.", 0)
        self.assertEqual(attempt.charges.get().used_seconds, 2 * (60 + 540 // 10 + 600 // 10))

    def test_a_usage_task_needs_no_reservation_to_start(self):
        TaskQuota.objects.update(monthly_gpu_hours=1)
        job = TaskJob.objects.get(pk=self.client.post(self.wake_url, {}, content_type="application/json", **AUTH).json()["job"])
        self.assertEqual(job.billing, TaskJob.Billing.USAGE)
        self.assertEqual(TaskCharge.objects.count(), 0)
        self.assertTrue(can_reserve(job, timezone.now(), timezone.now() + timedelta(hours=24)))
        TaskCharge.objects.create(
            attempt=running(job), owner=self.owner, period=month_start(timezone.now()), used_seconds=3600)
        self.assertFalse(can_reserve(job, timezone.now(), timezone.now() + timedelta(hours=24)))


@override_settings(**CONFIG)
class ChatPageTests(Fixture):
    def setUp(self):
        super().setUp()
        users = get_user_model().objects
        self.other = users.create_user("bob")
        self.admin = users.create_superuser("admin")
        self.page = reverse("cabinet:section", args=["chat"])
        self.live = reverse("cabinet:chat-live")
        self.start = reverse("cabinet:chat-start")

    def start_session(self, user, model=NAME):
        self.client.force_login(user)
        return self.client.post(self.start, {"model": model})

    def test_page_lists_models_and_offers_a_session_when_nothing_runs(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.page)
        self.assertContains(response, f'<option value="{NAME}" data-idle="10">Qwen3.8 Flash Next</option>')
        self.assertContains(response, "data-show-start")
        self.assertContains(response, "data-start-dialog")
        self.assertContains(response, "до 5 минут")
        self.assertFalse(TaskJob.objects.exists())

    def test_active_session_replaces_the_form_and_shows_how_far_the_model_is(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.start, {"model": NAME}, follow=True)
        self.assertContains(response, "поставлена в очередь")
        job = TaskJob.objects.get()
        page = self.client.get(self.page)
        self.assertContains(page, "В очереди")
        self.assertNotContains(page, "data-show-start")
        self.assertNotContains(page, f'<option value="{NAME}"')
        TaskJob.objects.filter(pk=job.pk).update(wait_reason="Ожидает свободные GPU, CPU или RAM")
        self.assertContains(self.client.get(self.live), "Ожидает свободные GPU, CPU или RAM")
        attempt = running(job, "STRATA_START port=8095\nSTRATA_STATUS seconds=0 quiet=None gpu=03:00.0:edge=40\n")
        self.assertContains(self.client.get(self.live), "Загружается")
        attempt.log = "STRATA_STATUS seconds=60 quiet=None gpu=x\nSTRATA_STATUS seconds=120 quiet=No"
        attempt.save(update_fields=["log"])
        self.assertContains(self.client.get(self.live), "Загружается")  # the last line is caught half-written
        attempt.log = ("STRATA_STATUS seconds=60 quiet=None gpu=x\nSTRATA_READY seconds=123\n"
                       "STRATA_STATUS seconds=180 quiet=10 gpu=x\n")
        attempt.save(update_fields=["log"])
        ready = self.client.get(self.live)
        self.assertContains(ready, "Готова к запросам")
        self.assertContains(ready, "засыпает через 10 минут")
        self.assertContains(ready, f'href="{reverse("cabinet:task-detail", args=[job.pk])}"')
        attempt.log = "a server that prints no markers"
        attempt.save(update_fields=["log"])
        self.assertContains(self.client.get(self.live), "Запущена")
        TaskJob.objects.filter(pk=job.pk).update(state=State.STOPPING)
        self.assertContains(self.client.get(self.live), "Останавливается")

    def test_the_panel_shows_what_the_session_worked_on(self):
        self.client.force_login(self.admin)
        TaskQuota.objects.create(owner=self.owner, monthly_gpu_hours=10)
        self.start_session(self.admin)
        attempt = running(TaskJob.objects.get(), "STRATA_READY seconds=123\n")
        TaskAttempt.objects.filter(pk=attempt.pk).update(
            started_at=timezone.now() - timedelta(seconds=600), gpu_ids=[0, 1],
        )
        self.client.post(reverse("cabinet:model-usage"), {
            "attempt": str(attempt.pk), "seq": 1, "requests": 4, "busy_seconds": 120, "load_seconds": 30,
        }, content_type="application/json", **AUTH)
        page = self.client.get(self.live)
        self.assertContains(page, "Запросов в сессии: 4")
        self.assertContains(page, "списано GPU-часов: 0,11")

    def test_only_admin_and_owner_can_start(self):
        self.assertEqual(self.start_session(self.other).status_code, 403)
        self.assertFalse(TaskJob.objects.exists())
        self.assertNotContains(self.client.get(self.page), "data-show-start")
        self.assertEqual(self.start_session(self.owner).status_code, 302)
        self.assertEqual(TaskJob.objects.get().owner, self.owner)

    def test_unknown_model_is_not_found(self):
        self.assertEqual(self.start_session(self.admin, "other").status_code, 404)
        self.assertFalse(TaskJob.objects.exists())

    def test_unusable_configuration_is_reported_on_the_page(self):
        self.client.force_login(self.admin)
        with self.settings(MODEL_SERVICES={NAME: SERVICE | {"idle_seconds": 5}}):
            page = self.client.get(self.page)
            self.assertNotContains(page, "<select")
            self.assertContains(page, "Модели пока не настроены")
            self.assertEqual(self.client.post(self.start, {"model": NAME}).status_code, 404)
        self.client.force_login(self.other)
        self.assertContains(self.client.get(self.page), "администраторам")


@override_settings(**CONFIG)
class ModelServiceCommandTests(Fixture):
    def test_status_then_wake(self):
        out = io.StringIO()
        call_command("model_service", stdout=out)
        self.assertIn("Qwen3.8 Flash Next, засыпает через 10 мин", out.getvalue())
        self.assertIn("модели спят", out.getvalue())
        out = io.StringIO()
        call_command("model_service", "wake", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["state"], "queued")
        out = io.StringIO()
        call_command("model_service", stdout=out)
        self.assertIn("Сессия: Qwen3.8 Flash Next — В очереди", out.getvalue())

    def test_status_without_configuration_lists_what_it_refers_to(self):
        out = io.StringIO()
        with self.settings(MODEL_SERVICES={}):
            call_command("model_service", stdout=out)
        self.assertIn(f"Окружение Snapshot: {SERVICE['environment']} (sha256:" + "a" * 64 + ")", out.getvalue())
        self.assertIn(f"Том Tom (alice, закрытый): {SERVICE['volumes'][0]}", out.getvalue())

    def test_wake_reports_a_broken_configuration(self):
        with self.settings(MODEL_SERVICES={NAME: SERVICE | {"vcpus": 0}}), self.assertRaisesMessage(CommandError, NAME):
            call_command("model_service", "wake")
        self.assertFalse(TaskJob.objects.exists())
