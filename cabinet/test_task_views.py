from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from .task_mock import MockConfig, tick
from .task_models import BASE_IMAGE, TaskAttempt, TaskEnvironment, TaskJob, TaskQuota, TaskVolume


class TaskViewsTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user("alice")
        self.other = users.create_user("bob")
        self.admin = users.create_superuser("admin")
        self.environment = TaskEnvironment.objects.create(
            owner=self.owner, name="Python", image_id="mock-python", state=TaskEnvironment.State.READY,
        )
        self.client.force_login(self.owner)

    def submit(self, **overrides):
        data = {
            "name": "Generate output", "environment": self.environment.pk, "gpu_count": 0,
            "vcpus": 1, "ram_mib": 1024, "max_minutes": 60, "priority": TaskJob.Priority.NORMAL,
            "protocol": TaskJob.Protocol.TCP,
        }
        return self.client.post(reverse("cabinet:task-create"), data | overrides)

    def test_tasks_visible_and_jsonl_only_available_through_legacy_url(self):
        response = self.client.get(reverse("cabinet:tasks"))
        self.assertContains(response, "Задачи")
        self.assertContains(response, "Квота GPU-часов")
        self.assertContains(response, "Нет связи с воркером")
        self.assertNotContains(response, 'href="/cabinet/inference/"')
        self.assertContains(self.client.get(reverse("cabinet:inference-queue")), "Инференс (legacy)")

    def test_dashboard_renders_two_gpu_tiles_and_public_queue_without_private_data(self):
        task = TaskJob.objects.create(
            owner=self.other, environment=self.environment, name="Shared name", argv=["secret"], gpu_count=2,
        )
        tick(uuid4(), MockConfig())
        response = self.client.get(reverse("cabinet:tasks-live"))
        self.assertContains(response, "Тестовая GPU", count=2)
        self.assertContains(response, "Shared name")
        self.assertContains(response, "bob")
        self.assertNotContains(response, "secret")
        self.assertNotContains(response, reverse("cabinet:task-detail", args=[task.pk]))
        self.assertEqual(response.headers["Cache-Control"], "max-age=0, no-cache, no-store, must-revalidate, private")

    def test_management_shortcuts_return_to_dashboard(self):
        dashboard = self.client.get(reverse("cabinet:tasks-live"))
        for target in ("task-volumes", "task-environments"):
            url = reverse("cabinet:" + target)
            self.assertContains(dashboard, url + "?from=tasks")
            self.assertContains(self.client.get(url, {"from": "tasks"}), "К задачам")
            self.assertContains(self.client.get(url), "К созданию задачи")

    def test_personal_groups_include_older_active_jobs_and_only_own_history(self):
        def job(state, owner=None):
            return TaskJob(owner=owner or self.owner, environment=self.environment, state=state, name=state)
        TaskJob.objects.bulk_create([job("running"), job("stopping"), job("queued"), job("failed", self.other)]
                                    + [job("done") for _ in range(51)])
        response = self.client.get(reverse("cabinet:tasks-live"))
        groups = response.context["task_groups"]
        self.assertEqual([len(rows) for _, _, rows in groups], [2, 1, 50])
        self.assertTrue(response.context["more_finished"])
        self.assertContains(response, 'class="task-group"', count=3)
        self.assertNotContains(response, 'task-state-failed')
        self.assertContains(response, "последние 50")

    def test_quota_segments_and_label_order(self):
        from unittest.mock import patch
        from django.utils import timezone
        for limit, used, reserved, available, bars in [
            (36000, 10800, 7200, 18000, [18000, 7200, 10800]),
            (0, 1200, 600, 0, [0, 0, 0]),
            (1000, 900, 200, 0, [0, 100, 900]),
        ]:
            quota = dict(limit=limit, used=used, reserved=reserved, available=available, renews=timezone.now())
            with patch("cabinet.task_views.quota_status", return_value=quota):
                response = self.client.get(reverse("cabinet:tasks-live"))
            html = response.content.decode().split('class="quota-bar"')[1]
            self.assertEqual([int(x.split('"')[0]) for x in html.split('flex-grow: ')[1:]], bars)
            labels = [item.split("</dt>")[0] for item in html.split("<dt>")[1:]]
            self.assertEqual(labels, ["Доступно", "Потрачено", "Зарезервировано", "Лимит", "Обновляется"])

    def test_submission_saves_arguments_image_and_volume(self):
        volume = TaskVolume.objects.create(owner=self.owner, name="Test", storage=TaskVolume.Storage.BULK)
        response = self.submit(command='python "run script.py"', container_port=65535, volumes=[volume.pk])
        job = TaskJob.objects.get()
        self.assertRedirects(response, reverse("cabinet:task-detail", args=[job.pk]))
        self.assertEqual(job.argv, ["python", "run script.py"])
        self.assertEqual(job.image_id, "mock-python")
        self.assertEqual(job.volume_links.get().volume, volume)
        self.assertFalse(job.volume_links.get().read_only)
        self.assertEqual(job.container_port, 65535)
        self.environment.image_id = "mock-new"
        self.environment.save()
        job.refresh_from_db()
        self.assertEqual(job.image_id, "mock-python")

    def test_reject_other_users_environment_private_volumes_and_urgent_priority(self):
        volume = TaskVolume.objects.create(owner=self.other, name="Private", storage=TaskVolume.Storage.BULK)
        private = TaskEnvironment.objects.create(
            owner=self.other, name="Other", image_id="mock-other", state=TaskEnvironment.State.READY,
        )
        response = self.submit(environment=private.pk, volumes=[volume.pk], priority=TaskJob.Priority.URGENT)
        self.assertEqual(set(response.context["form"].errors), {"environment", "volumes", "priority"})
        self.assertFalse(TaskJob.objects.exists())

    def test_input_validation_for_gpu_cpu_ports_and_command(self):
        response = self.submit(gpu_count=3, vcpus=0, max_minutes=14401, container_port=65536, command='python "')
        self.assertEqual(set(response.context["form"].errors), {"gpu_count", "vcpus", "max_minutes", "container_port", "command"})
        self.assertFalse(TaskJob.objects.exists())

    def test_a_task_may_run_up_to_ten_days(self):
        self.assertEqual(self.submit(max_minutes=14400).status_code, 302)
        self.assertEqual(TaskJob.objects.get().max_minutes, 14400)
        with transaction.atomic(), self.assertRaises(IntegrityError):  # and the database holds the line itself
            TaskJob.objects.create(owner=self.owner, environment=self.environment, name="Long", max_minutes=14401)

    def test_private_endpoints_allow_owner_and_admin_only(self):
        job = TaskJob.objects.create(owner=self.owner, environment=self.environment, result={"steps": 10})
        detail, live, result = [
            reverse(f"cabinet:task-{endpoint}", args=[job.pk]) for endpoint in ("detail", "detail-live", "result")
        ]
        self.assertEqual(self.client.get(result).json(), {"steps": 10})
        self.client.force_login(self.other)
        for url in (detail, live, result):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(reverse("cabinet:task-cancel", args=[job.pk])).status_code, 404)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(detail).status_code, 200)

    def test_cancel_requires_post(self):
        self.submit()
        job = TaskJob.objects.get()
        url = reverse("cabinet:task-cancel", args=[job.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.state, TaskJob.State.CANCELLED)

    def test_owner_can_watch_logs_and_progress_with_escaping(self):
        self.submit()
        job = TaskJob.objects.get()
        worker = uuid4()
        tick(worker, MockConfig())
        tick(worker, MockConfig())
        attempt = TaskAttempt.objects.get(job=job)
        attempt.log = "<script>alert(1)</script>"
        attempt.save(update_fields=("log",))
        response = self.client.get(reverse("cabinet:task-detail-live", args=[job.pk]))
        self.assertContains(response, "<progress")
        self.assertContains(response, "1 из 10")
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, "<script>")

    def test_environment_sources_use_ubuntu_and_reject_other_bases(self):
        url = reverse("cabinet:task-environments")
        response = self.client.post(url, {
            "name": "custom", "source_type": "dockerfile", "recipe": SimpleUploadedFile("Dockerfile", b"FROM alpine"),
        })
        self.assertIn("recipe", response.context["form"].errors)
        multi = b"FROM ubuntu:26.04 AS foundation\nRUN echo yes\nFROM foundation\n"
        response = self.client.post(url, {
            "name": "custom", "source_type": "dockerfile", "recipe": SimpleUploadedFile("Dockerfile", multi),
        })
        self.assertRedirects(response, url)
        recipe = TaskEnvironment.objects.get(name="custom")
        self.assertEqual((recipe.base_image, recipe.owner, recipe.source), (BASE_IMAGE, self.owner, multi.decode()))
        self.assertEqual(recipe.state, TaskEnvironment.State.PENDING)

    def test_requirements_upload_is_validated_and_private(self):
        url = reverse("cabinet:task-environments")
        payload = {"name": "Private env", "source_type": "requirements"}
        self.assertRedirects(self.client.post(url, {
            **payload, "recipe": SimpleUploadedFile("requirements.txt", b"torch==2.0"),
        }), url)
        self.assertContains(self.client.get(url), "Private env")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(url), "Private env")
        response = self.client.post(url, {
            **payload, "recipe": SimpleUploadedFile("requirements.txt", b"x" * 65537),
        })
        self.assertIn("recipe", response.context["form"].errors)

    def test_superuser_assigns_monthly_quota_in_cabinet(self):
        url = reverse("cabinet:manage-account", args=[self.owner.pk])
        self.assertEqual(self.client.post(url, {"action": "task-quota", "monthly_gpu_hours": 25}).status_code, 403)
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.post(url, {"action": "task-quota", "monthly_gpu_hours": 25}), url)
        self.assertEqual(TaskQuota.objects.get(owner=self.owner).monthly_gpu_hours, 25)
