from datetime import datetime, time, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .task_load import DAYS, HOURS, load_panel
from .task_models import ModelUsage, TaskAttempt, TaskEnvironment, TaskJob


class TaskLoadTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user("alice")
        self.other = users.create_user("bob")
        self.environment = TaskEnvironment.objects.create(
            owner=self.owner, name="Test", image_id="mock-test", state=TaskEnvironment.State.READY,
        )
        self.client.force_login(self.owner)
        self.tz = timezone.get_current_timezone()
        self.now = timezone.make_aware(datetime(2026, 1, 5, 12, 0), self.tz)

    def at(self, day, hour, minute=0):
        return timezone.make_aware(datetime.combine(day, time(hour, minute)), self.tz)

    def job(self, name, *, owner=None, billing=TaskJob.Billing.WALL, ssh_login="", gpu_count=1):
        return TaskJob.objects.create(
            owner=owner or self.owner, environment=self.environment, name=name,
            billing=billing, ssh_login=ssh_login, gpu_count=gpu_count,
        )

    def attempt(self, job, start, end, gpu_ids=None):
        return TaskAttempt.objects.create(
            job=job, worker_id=uuid4(), container_id="test-container",
            runtime=TaskAttempt.Runtime.COMPUTE, gpu_ids=gpu_ids if gpu_ids is not None else ["gpu-0"],
            started_at=start, deadline=end, finished_at=end,
        )

    def test_grid_has_five_days_and_only_elapsed_hours_today(self):
        rows = load_panel(self.now)
        self.assertEqual(len(rows), DAYS)
        self.assertTrue(all(len(row) == HOURS for row in rows))
        self.assertEqual(sum(cell["visible"] for cell in rows[0]), 12)
        self.assertFalse(rows[0][12]["visible"])
        self.assertTrue(all(cell["visible"] for row in rows[1:] for cell in row))
        self.assertEqual(rows[0][0]["start"].date(), self.now.date())
        self.assertEqual(rows[1][0]["start"].date(), self.now.date() - timedelta(days=1))

    def test_partial_attempt_is_occupied_but_muted(self):
        day = self.now.date()
        job = self.job("Ordinary task")
        self.attempt(job, self.at(day, 10), self.at(day, 10, 30))
        cell = load_panel(self.now)[0][10]
        self.assertEqual(cell["coverage"], 0.5)
        self.assertEqual(cell["background"], "rgba(143, 202, 122, 0.500)")
        self.assertEqual(cell["tasks"][0]["name"], "Ordinary task")
        self.assertEqual(cell["tasks"][0]["owner"], "alice")
        self.assertEqual(load_panel(self.now)[0][11]["tasks"], [])

    def test_multiple_types_make_a_gradient(self):
        day = self.now.date()
        jobs = [
            self.job("Сервер модели test", billing=TaskJob.Billing.USAGE, gpu_count=2),
            self.job("Sandbox", ssh_login="alice"),
            self.job("Ordinary task"),
        ]
        for job in jobs:
            self.attempt(job, self.at(day, 10), self.at(day, 11))
        cell = load_panel(self.now)[0][10]
        self.assertEqual(cell["coverage"], 1.0)
        self.assertIn("conic-gradient", cell["background"])
        self.assertEqual({task["kind"] for task in cell["tasks"]}, {"model", "sandbox", "task"})
        for color in ("121, 229, 218", "255, 171, 88", "143, 202, 122"):
            self.assertIn(color, cell["background"])

    def test_model_tooltip_aggregates_user_requests_by_report_hour(self):
        day = self.now.date()
        job = self.job("Сервер модели test", billing=TaskJob.Billing.USAGE, gpu_count=2)
        attempt = self.attempt(job, self.at(day, 10), self.at(day, 11))
        first = ModelUsage.objects.create(
            attempt=attempt, seq=1, requests=2, busy_seconds=20,
            users=[{"user": self.other.pk, "requests": 2, "busy_seconds": 20}],
        )
        ModelUsage.objects.filter(pk=first.pk).update(created_at=self.at(day, 10, 15))
        second = ModelUsage.objects.create(
            attempt=attempt, seq=2, requests=4, busy_seconds=30,
            users=[
                {"user": self.other.pk, "requests": 3, "busy_seconds": 30},
                {"user": None, "requests": 1, "busy_seconds": 0},
            ],
        )
        ModelUsage.objects.filter(pk=second.pk).update(created_at=self.at(day, 10, 45))
        cell = load_panel(self.now)[0][10]
        users = {item["name"]: item for item in cell["tasks"][0]["model_users"]}
        self.assertEqual(users["bob"]["requests"], 5)
        self.assertEqual(users["bob"]["busy_seconds"], 50)
        self.assertEqual(users["alice · ключ сервера"]["requests"], 1)

    def test_cpu_only_attempt_does_not_occupy_a_gpu(self):
        day = self.now.date()
        job = self.job("CPU task", gpu_count=0)
        self.attempt(job, self.at(day, 10), self.at(day, 11), gpu_ids=[])
        cell = load_panel(self.now)[0][10]
        self.assertEqual(cell["tasks"], [])
        self.assertEqual(cell["background"], "")

    def test_dashboard_places_panel_and_tooltip_between_queue_and_my_tasks(self):
        day = self.now.date()
        job = self.job("Ordinary task")
        self.attempt(job, self.at(day, 10), self.at(day, 11))
        with patch("cabinet.task_views.timezone.now", return_value=self.now):
            response = self.client.get(reverse("cabinet:tasks"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertLess(html.index('id="task-queue"'), html.index('id="task-load-title"'))
        self.assertLess(html.index('id="task-load-title"'), html.index('id="task-mine"'))
        self.assertContains(response, ">История загрузки</h2>")
        self.assertNotContains(response, "Каждый квадратик — один час")
        self.assertContains(response, 'class="task-load-cell task-load-cell--future"', count=12)
        self.assertContains(response, "Ordinary task")
        self.assertContains(response, "data-task-load-popup")
        self.assertContains(response, "task_load.js")
