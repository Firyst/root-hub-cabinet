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

    def test_resources_come_from_the_worker_report(self):
        from .task_models import TaskNode
        node, _ = TaskNode.objects.get_or_create(pk=1)  # a worker with 24 logical CPUs, as on Compute
        node.metrics = {"cpus": 24, "ram_total_mib": 69632}
        node.save()
        self.assertContains(self.client.get(self.url), 'max="24"')
        self.assertEqual(self.client.post(self.url, self.data | {"vcpus": 24, "ram_mib": 69632}).status_code, 302)
        self.assertEqual(TaskJob.objects.get().vcpus, 24)
        response = self.client.post(self.url, self.data | {"name": "wide", "vcpus": 25})
        self.assertContains(response, "На Compute доступно до 24 vCPU и 69632 МиБ RAM.")
        self.assertEqual(TaskJob.objects.count(), 1)
        TaskJob.objects.all().delete()
        node.delete()  # no report yet: the form does not guess a limit, the scheduler waits for the worker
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

    def test_a_sandbox_is_always_urgent(self):
        self.enterContext(patch("cabinet.task_connections.free_ports",
                                 return_value={41011, 41012, 41013}))  # a port per sandbox
        refused = []
        for gpus in (0, 1, 2):
            response = self.client.post(self.url, self.data | dict(name=f"box{gpus}", gpu_count=gpus))
            if response.status_code != 302:
                refused.append((gpus, response.context["form"].errors, [str(m) for m in response.context["messages"]]))
        self.assertEqual(refused, [])
        self.assertEqual(set(TaskJob.objects.values_list("priority", flat=True)), {TaskJob.Priority.URGENT})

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
        self.assertEqual(job.priority, TaskJob.Priority.URGENT)  # posted priority=0 changes nothing: it is always urgent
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


class SnapshotTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner", ssh_public_key=KEY)
        self.other = get_user_model().objects.create_user("other", ssh_public_key=KEY)
        self.client.force_login(self.owner)
        env = TaskEnvironment.objects.create(name="Ubuntu", state="ready", image_id="sha256:"+"a"*64)
        self.job = TaskJob.objects.create(name="box", owner=self.owner, environment=env,
                                          image_id=env.image_id, ssh_login="owner", ssh_key=KEY)
        claim_cpu(uuid4(), "compute", dict(cpus=2, ram_total_mib=2048, ram_free_mib=2048, load=[0]), .7)
        self.attempt = self.job.attempts.get()
        self.attempt.container_id = "b"*64
        self.attempt.save()
        self.url = reverse("cabinet:sandbox-save", args=[self.job.pk])
        self.detail = reverse("cabinet:task-detail", args=[self.job.pk])
        self.env_url = reverse("cabinet:task-environments")

    def test_only_running_owned_sandbox(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.url, {"name": "other"}).status_code, 404)
        self.client.force_login(self.owner)
        for state, login in (("done", "owner"), ("running", ""), ("stopping", "owner")):
            TaskJob.objects.filter(pk=self.job.pk).update(state=state, ssh_login=login)
            self.assertEqual(self.client.post(self.url, {"name": "test"}).status_code, 404)
        self.assertFalse(self.attempt.snapshots.exists())

    def test_save_and_reuse(self):
        from .management.commands.task_builds import build_one
        from .sandboxes import SandboxForm
        self.assertContains(self.client.get(self.detail), "Сохранить как окружение")
        self.client.post(self.url, {"name": "   "})
        self.assertFalse(self.attempt.snapshots.exists())
        for _ in range(2):
            self.client.post(self.url, {"name": "my tools", "source": str(uuid4()), "owner": self.other.pk})
        saved = self.attempt.snapshots.get()
        self.assertEqual((saved.owner, saved.source_type, saved.source), (self.owner, "snapshot", ""))
        self.assertNotContains(self.client.get(self.detail), "Сохранить как окружение")
        digest = "sha256:" + "d"*64
        with patch("cabinet.management.commands.task_builds.remote_build", return_value=[{"image": digest}]):
            build_one()
        saved.refresh_from_db()
        self.assertEqual(saved.state, "ready")
        self.assertEqual(self.client.post(self.env_url, dict(action="rebuild", environment=saved.pk)).status_code, 404)
        data = dict(name="restored", environment=saved.pk, gpu_count=0, vcpus=1, ram_mib=512, max_minutes=5)
        self.assertFalse(SandboxForm(data, owner=self.other).is_valid())
        form = SandboxForm(data, owner=self.owner)
        self.assertTrue(form.is_valid(), form.errors)
        with patch("cabinet.task_connections.free_ports", return_value={41012}) as check:
            job = form.save()
        check.assert_called_once_with(sandbox_image=digest, snapshot=str(saved.pk))
        self.assertEqual(job.image_id, digest)
        self.assertEqual(job.ssh_key, KEY)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(self.env_url), "my tools")
        self.assertNotContains(self.client.get(reverse("cabinet:task-create")), "my tools")

    def test_public_snapshot_passes_id_to_compute(self):
        from datetime import timedelta
        from django.utils import timezone
        from .sandboxes import SandboxForm
        from .task_models import TaskAttempt
        from .task_runtime import InvalidContainer

        digest = "sha256:" + "d"*64
        saved = TaskEnvironment.objects.create(name="Shared snapshot", source_type="snapshot",
                                               snapshot_attempt=self.attempt, state="ready", image_id=digest)
        data = dict(name="shared box", environment=saved.pk, gpu_count=0, vcpus=1, ram_mib=512, max_minutes=5)
        form = SandboxForm(data, owner=self.other)
        self.assertTrue(form.is_valid(), form.errors)
        with patch("cabinet.task_connections.free_ports", return_value={41012}) as check:
            job = form.save()
        check.assert_called_once_with(sandbox_image=digest, snapshot=str(saved.pk))

        now = timezone.now()
        attempt = TaskAttempt.objects.create(job=job, worker_id=uuid4(), runtime=TaskAttempt.Runtime.COMPUTE,
                                             started_at=now, deadline=now + timedelta(minutes=5))
        engine = ComputeEngine("compute")
        with patch.object(engine, "request", return_value=dict(returncode=0, stdout="container")) as request:
            engine.create(attempt)
        self.assertEqual(request.call_args.kwargs["snapshot"], str(saved.pk))
        saved.owner = self.owner
        saved.save(update_fields=["owner"])
        attempt.refresh_from_db()
        with self.assertRaises(InvalidContainer):
            engine.create(attempt)

    def test_snapshot_is_not_an_upload_format(self):
        self.assertNotContains(self.client.get(self.env_url), 'value="snapshot"')
        self.client.post(self.env_url, dict(name="evil", base_image="ubuntu:26.04", source_type="snapshot",
                                            source=str(self.attempt.pk)))
        self.assertFalse(TaskEnvironment.objects.filter(owner=self.owner).exists())

    def test_finished_before_worker(self):
        from .management.commands.task_builds import build_one
        from django.test import override_settings
        self.client.post(self.url, {"name": "late"})
        cancel_job(self.job.pk)
        with override_settings(VOLUME_COMPUTE_HOST="compute"), patch("subprocess.Popen") as popen:
            build_one()
            popen.assert_not_called()
        self.assertEqual(self.attempt.snapshots.get().state, "failed")

    def test_container_policy(self):
        req = dict(id=str(uuid4()), image=self.job.image_id, argv=[], cpu=1, ram=512, seconds=60, mounts=[])
        with patch.object(runtime, "sandbox_images", return_value=[req["image"]]), patch.object(runtime, "run") as run:
            runtime.create(req, "regular")
            flags = run.call_args.args
            self.assertIn("--read-only", flags)
            self.assertIn("--userns=host", flags)
            self.assertIn("--user=0:0", flags)
            self.assertIn("--cap-drop=ALL", flags)
            self.assertNotIn("--cap-add=SETUID,SETGID,CHOWN,DAC_OVERRIDE,FOWNER", flags)
            self.assertIn("--security-opt=no-new-privileges", flags)
            runtime.create(req | dict(sandbox=["owner", KEY], ports=[[41011, 2222]]), "box")
            flags = run.call_args.args
            self.assertNotIn("--read-only", flags)
            self.assertIn("--user=0:0", flags)
            self.assertIn("--security-opt=no-new-privileges", flags)
            self.assertIn("--cap-drop=ALL", flags)
            self.assertFalse(any("SYS_ADMIN" in f or "privileged" in f for f in flags))
        with patch.object(runtime.os, "geteuid", return_value=0), self.assertRaises(ValueError):
            runtime.create(req, "box")

    def test_snapshot_image_binding(self):
        identity = str(uuid4())
        with patch.object(runtime, "run", return_value=dict(returncode=0, stdout="wrong")):
            self.assertEqual(list(runtime.sandbox_images(identity)), [])
        with self.assertRaises(ValueError):
            list(runtime.sandbox_images("../user"))

    def test_commit_policy(self):
        from compute import build
        import json
        attempt = str(self.attempt.pk)
        req = dict(source=attempt, kind="snapshot", id=str(uuid4()))
        labels = {runtime.LABEL: attempt}
        info = dict(Id="f"*64, Config=dict(Labels=labels), State=dict(Status="running"))
        with patch.object(build.os.path, "ismount", return_value=True), patch.object(build.shutil, "disk_usage") as disk, \
                patch.object(build, "image", return_value="f"*64), patch.object(build, "pod") as pod:
            disk.return_value.free = 20*2**30
            pod.return_value = json.dumps([info])
            with self.assertRaises(ValueError):
                build.build(req, print)
            for gpu in ("", "gpu"):
                labels.update({"org.roothub.sandbox": "1", runtime.GPU_LABEL: gpu})
                pod.return_value = json.dumps([info])
                build.build(req, lambda _: None)
                flags = pod.call_args.args
                self.assertNotIn("--include-volumes", flags)
                self.assertIn("--pause=false" if gpu else "--pause=true", flags)
                self.assertIn("ENTRYPOINT []", flags)
                self.assertIn("LABEL org.roothub.task.gpu=", flags)
                self.assertIn("ENV RH_SANDBOX_HOME=", flags)
