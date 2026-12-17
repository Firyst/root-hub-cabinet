import base64
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from compute import runtime
from .compute_runtime import ComputeEngine
from .task_models import TaskEnvironment, TaskJob, TaskVolume
from .task_runtime import claim_cpu
from .task_scheduler import cancel_job


KEY = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0 " + bytes(range(32))).decode()


class SandboxTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("firyst", ssh_public_key=KEY)
        self.other = get_user_model().objects.create_user("other")
        self.client.force_login(self.owner)
        self.url = reverse("cabinet:sandbox-create")
        self.settings_url = reverse("cabinet:section", args=["settings"])
        self.env = TaskEnvironment.objects.create(name="Ubuntu", image_id="sha256:" + "a"*64, state="ready")
        self.data = dict(name="box", environment=self.env.pk, gpu_count=0, vcpus=1, ram_mib=512, max_minutes=15)
        self.free = self.enterContext(patch("cabinet.task_connections.free_ports", return_value={41012, 41013, 21000}))

    def test_key_settings(self):
        for value in ("ssh-ed25519 AAAA", KEY+"\n"+KEY, "-----BEGIN OPENSSH PRIVATE KEY-----"):
            self.assertContains(self.client.post(self.settings_url, {"ssh_public_key": value}), "Нужен публичный")
        self.assertEqual(self.client.post(self.settings_url, {"ssh_public_key": ""}).status_code, 302)
        self.assertContains(self.client.get(self.url), "Добавить SSH-ключ")
        self.client.post(self.url, self.data)
        self.free.assert_not_called()
        self.assertFalse(TaskJob.objects.exists())
        self.client.post(self.settings_url, {"ssh_public_key": KEY+" laptop"})
        self.owner.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual(self.owner.ssh_public_key, KEY)
        self.assertFalse(self.other.ssh_public_key)
        self.assertContains(self.client.get(reverse("cabinet:tasks")), "Создать песочницу")

    def test_reservation_and_release(self):
        for port in (41012, 41013):
            self.assertEqual(self.client.post(self.url, self.data | dict(name=str(port))).status_code, 302)
            job = TaskJob.objects.get(name=str(port))
            self.assertEqual(job.connections.get().host_port, port)
        self.assertContains(self.client.post(self.url, self.data), "Нет свободных")
        self.assertEqual(TaskJob.objects.count(), 2)
        cancel_job(job.pk)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)

    def test_permissions(self):
        volume = TaskVolume.objects.create(owner=self.other, name="data", storage="bulk", on_compute=True)
        self.client.post(self.url, self.data | {"volumes": [volume.pk]})
        self.env.owner = self.owner
        self.env.save()
        self.client.post(self.url, self.data)
        self.assertFalse(TaskJob.objects.exists())
        self.free.assert_not_called()

    def test_storage_returns_to_sandbox(self):
        response = self.client.get(reverse("cabinet:task-volumes"), {"from": "sandbox"})
        self.assertContains(response, "К созданию песочницы")
        self.assertContains(self.client.get(self.url), "Домашний каталог")

    def test_persistent_home(self):
        from django.core.exceptions import ValidationError
        from .task_volumes import change_access
        home = TaskVolume.objects.create(owner=self.owner, name="home", storage="reliable", on_compute=True)
        for extra in ({}, {"volumes": [home.pk]}):
            self.assertEqual(self.client.post(self.url, self.data | {"home": home.pk} | extra).status_code, 302)
            job = TaskJob.objects.get(state="queued")
            self.assertTrue(job.volume_links.get().is_home)
            with self.assertRaises(ValidationError):
                change_access(home, "shared")
            cancel_job(job.pk)
        self.client.post(self.url, self.data | {"home": home.pk})
        claim_cpu(uuid4(), "compute", dict(cpus=2, ram_total_mib=2048, ram_free_mib=2048, load=[0]), .7)
        job = TaskJob.objects.get(state="running")
        engine = ComputeEngine("compute")
        with patch.object(engine, "request", return_value=dict(returncode=0, stdout="container")) as request:
            engine.create(job.attempts.get())
        self.assertEqual(request.call_args.kwargs["home"], str(home.pk))
        self.assertContains(self.client.get(reverse("cabinet:task-detail", args=[job.pk])), "Домашний каталог")

    def test_invalid_home(self):
        for owner, access, remote in ((self.other, "shared", True), (self.owner, "shared", True),
                                      (self.owner, "private", False), (self.other, "private", True)):
            home = TaskVolume.objects.create(owner=owner, storage="bulk", on_compute=remote, access=access)
            self.assertEqual(self.client.post(self.url, self.data | {"home": home.pk}).status_code, 200)
        self.assertFalse(TaskJob.objects.exists())

    def test_launch_and_command(self):
        volume = TaskVolume.objects.create(owner=self.other, name="data", storage="bulk", on_compute=True, access="shared")
        self.assertEqual(self.client.post(self.url, self.data | dict(volumes=[volume.pk], command="foo",
                         ssh_login="root", priority=0, address="41019")).status_code, 302)
        job = TaskJob.objects.get()
        self.assertEqual(job.priority, 1)
        self.client.post(self.settings_url, {"ssh_public_key": ""})
        claim_cpu(uuid4(), "compute", dict(cpus=2, ram_total_mib=2048, ram_free_mib=2048, load=[0]), .7)
        attempt = job.attempts.get()
        engine = ComputeEngine("compute")
        with patch.object(engine, "request", return_value=dict(returncode=0, stdout="container")) as request:
            engine.create(attempt)
        options = request.call_args.kwargs
        self.assertEqual(options["sandbox"], ["firyst", KEY])
        self.assertEqual(options["mounts"], [("bulk", str(volume.pk), True)])
        self.assertEqual(options["ports"], [(41012, 2222)])
        self.assertEqual(options["argv"], [])
        with patch.object(runtime, "run", return_value=dict(returncode=0, stdout="a"*64)):
            self.assertIn("--entrypoint=/rh-sandbox", runtime.sandbox_args(options))
            for invalid in ({"argv": ["bash"]}, {"image": "sha256:"+"c"*64}, {"ports": [(41012, 22)]},
                            {"sandbox": ["-o", KEY]}):
                with self.assertRaises(ValueError):
                    runtime.sandbox_args(options | invalid)
        url = reverse("cabinet:task-detail", args=[job.pk])
        job.connections.update(status="active")
        self.assertNotContains(self.client.get(url), "HostKeyAlias")
        attempt.log = "SHA256:" + "x"*43 + "\n"
        attempt.save()
        self.assertContains(self.client.get(url), f"HostKeyAlias=rh-{attempt.pk} -p 41012 firyst@root-hub.ru")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)


class SandboxReadinessTests(TestCase):
    @patch.object(ComputeEngine, "request")
    def test_legacy_compute_and_missing_image(self, request):
        from django.core.exceptions import ValidationError
        from .task_connections import free_ports
        for extra in ({}, {"sandbox_images": ["another"]}):
            request.return_value = {"free": [41012]} | extra
            self.assertEqual(free_ports(), {41012})
            with self.assertRaises(ValidationError):
                free_ports(sandbox_image="ubuntu")
        request.return_value = {"free": [41012], "sandbox_images": ["ubuntu"]}
        self.assertEqual(free_ports(sandbox_image="ubuntu"), {41012})
