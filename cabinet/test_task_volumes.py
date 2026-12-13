from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from .task_forms import TaskJobForm
from .task_models import TaskEnvironment, TaskJob, TaskJobVolume, TaskVolume
from .task_volumes import change_access, create_volume, volume_path, volume_size


class TaskVolumeTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.reliable = Path(directory, "reliable")
        self.bulk = Path(directory, "bulk")
        self.enterContext(self.settings(TASK_VOLUME_RELIABLE_ROOT=self.reliable, TASK_VOLUME_BULK_ROOT=self.bulk))
        users = get_user_model().objects
        self.owner = users.create_user("alice")
        self.other = users.create_user("bob")
        self.admin = users.create_superuser("admin")
        self.volume_list = reverse("cabinet:task-volumes")
        self.client.force_login(self.owner)

    def volume(self, owner=None, *, storage=TaskVolume.Storage.RELIABLE, access=TaskVolume.Access.PRIVATE, name="Workspace"):
        return create_volume(owner or self.owner, {"name": name, "storage": storage, "access": access})

    def job(self, volume, owner=None, *, state=TaskJob.State.QUEUED):
        environment = TaskEnvironment.objects.create(name="Test")
        job = TaskJob.objects.create(owner=owner or self.owner, environment=environment, name="Test", state=state)
        TaskJobVolume.objects.create(job=job, volume=volume, read_only=job.owner_id != volume.owner_id)
        return job

    def test_create_uses_chosen_directory_and_does_not_treat_name_as_path(self):
        for storage, root in ((TaskVolume.Storage.RELIABLE, self.reliable), (TaskVolume.Storage.BULK, self.bulk)):
            with self.subTest(storage=storage):
                response = self.client.post(self.volume_list, {"name": "../Data", "storage": storage, "access": "private"})
                self.assertRedirects(response, self.volume_list)
                volume = TaskVolume.objects.get(storage=storage)
                self.assertEqual(volume_path(volume), root / str(volume.pk))
                self.assertTrue(volume_path(volume).is_dir())
                self.assertEqual(volume_size(volume), 0)

    def test_forged_or_unavailable_storage_does_not_create_database_row(self):
        response = self.client.post(self.volume_list, {"name": "foo", "storage": "/tmp", "access": "private"})
        self.assertIn("storage", response.context["form"].errors)
        self.reliable.touch()
        response = self.client.post(self.volume_list, {"name": "foo", "storage": "reliable", "access": "private"})
        self.assertIn("storage", response.context["form"].errors)
        self.assertFalse(TaskVolume.objects.exists())

    def test_owner_usage_counts_both_disks_and_excludes_shared_toms_owned_by_others(self):
        first = self.volume(name="First")
        second = self.volume(name="Second", storage=TaskVolume.Storage.BULK, access=TaskVolume.Access.SHARED)
        borrowed = self.volume(self.other, name="Shared by Bob", access=TaskVolume.Access.SHARED)
        self.volume(self.other, name="Private from Bob")
        for volume, size in ((first, 1024), (second, 2048), (borrowed, 4096)):
            (volume_path(volume) / "data").write_bytes(b"x" * size)
        response = self.client.get(self.volume_list)
        self.assertEqual(response.context["total"].size, 3072)
        self.assertContains(response, "Shared by Bob")
        self.assertNotContains(response, "Private from Bob")

    def test_admin_sees_each_owners_usage_and_regular_user_cannot(self):
        shared = self.volume(access=TaskVolume.Access.SHARED)
        private = self.volume(self.other, storage=TaskVolume.Storage.BULK)
        (volume_path(shared) / "a").write_bytes(b"a" * 1024)
        (volume_path(private) / "b").write_bytes(b"b" * 512)
        url = reverse("cabinet:volume-usage")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admin)
        page = self.client.get(url)
        sizes = {account.username: usage.size for account, usage in page.context["usage_rows"]}
        self.assertEqual(sizes, {"admin": 0, "alice": 1024, "bob": 512})

    def test_attach_shared_volume_read_only_and_revalidate_access_on_save(self):
        environment = TaskEnvironment.objects.create(name="Ready", state=TaskEnvironment.State.READY)
        shared = self.volume(self.other, access=TaskVolume.Access.SHARED)
        payload = {
            "name": "Job", "environment": environment.pk, "gpu_count": 0, "vcpus": 1, "ram_mib": 1024,
            "max_minutes": 60, "priority": TaskJob.Priority.NORMAL, "protocol": "tcp", "volumes": [shared.pk],
        }
        form = TaskJobForm(payload, owner=self.owner)
        self.assertTrue(form.is_valid(), form.errors)
        link = form.save().volume_links.get()
        self.assertTrue(link.read_only)
        self.assertEqual(link.volume, shared)
        self.assertContains(self.client.get(reverse("cabinet:task-detail", args=[link.job_id])), shared.mount_path)
        link.job.state = TaskJob.State.DONE
        link.job.save(update_fields=("state",))
        stale = TaskJobForm(payload, owner=self.owner)
        self.assertTrue(stale.is_valid(), stale.errors)
        change_access(shared, TaskVolume.Access.PRIVATE)
        with self.assertRaises(ValidationError):
            stale.save()
        self.assertEqual(TaskJob.objects.count(), 1)

    def test_only_owner_changes_access_and_can_revoke_after_foreign_job_finishes(self):
        shared = self.volume(access=TaskVolume.Access.SHARED)
        own_job = self.job(shared)
        foreign_job = self.job(shared, self.other)
        url = reverse("cabinet:task-volume-access", args=[shared.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, {"access": "private"}).status_code, 404)
        self.client.force_login(self.owner)
        response = self.client.post(url, {"access": "private"}, follow=True)
        self.assertContains(response, "незавершённых задачах других пользователей")
        shared.refresh_from_db()
        self.assertEqual(shared.access, TaskVolume.Access.SHARED)
        foreign_job.state = TaskJob.State.CANCELLED
        foreign_job.save(update_fields=("state",))
        self.assertRedirects(self.client.post(url, {"access": "private"}), self.volume_list)
        shared.refresh_from_db()
        self.assertEqual(shared.access, TaskVolume.Access.PRIVATE)
        own_job.refresh_from_db()
        self.assertEqual(own_job.state, TaskJob.State.QUEUED)

    def test_clearing_requires_owner_confirmation_and_idle_volume(self):
        volume = self.volume(access=TaskVolume.Access.SHARED)
        path = volume_path(volume)
        nested = path / "directory"
        nested.mkdir()
        (nested / "file").write_bytes(b"keep until confirmed")
        url = reverse("cabinet:task-volume-clear", args=[volume.pk])
        self.assertContains(self.client.get(url), "Удалить все файлы")
        self.assertEqual(self.client.post(url).status_code, 400)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, {"confirm": "yes"}).status_code, 404)
        self.client.force_login(self.owner)
        job = self.job(volume)
        for state in (TaskJob.State.QUEUED, TaskJob.State.RUNNING, TaskJob.State.STOPPING):
            job.state = state
            job.save(update_fields=("state",))
            self.assertNotContains(self.client.get(url), "Удалить все файлы")
            self.assertRedirects(self.client.post(url, {"confirm": "yes"}), self.volume_list)
            self.assertTrue((nested / "file").exists())
        job.state = TaskJob.State.DONE
        job.save(update_fields=("state",))
        self.assertRedirects(self.client.post(url, {"confirm": "yes"}), self.volume_list)
        self.assertTrue(TaskVolume.objects.filter(pk=volume.pk).exists())
        self.assertEqual(list(path.iterdir()), [])
        self.assertEqual(volume_size(volume), 0)

    def test_symlinks_do_not_affect_usage_or_clear_files_outside_volume(self):
        first = self.volume()
        second = self.volume(storage=TaskVolume.Storage.BULK)
        file = volume_path(second) / "data"
        file.write_bytes(b"untouched")
        (volume_path(first) / "external").symlink_to(volume_path(second), target_is_directory=True)
        self.assertEqual(volume_size(first), 0)
        url = reverse("cabinet:task-volume-clear", args=[first.pk])
        self.assertRedirects(self.client.post(url, {"confirm": "yes"}), self.volume_list)
        self.assertFalse((volume_path(first) / "external").is_symlink())
        self.assertEqual(file.read_bytes(), b"untouched")

        volume_path(first).rmdir()
        volume_path(first).symlink_to(volume_path(second), target_is_directory=True)
        self.assertIsNone(volume_size(first))
        page = self.client.post(url, {"confirm": "yes"}, follow=True)
        self.assertContains(page, "Не удалось полностью очистить том.")
        self.assertEqual(file.read_bytes(), b"untouched")
