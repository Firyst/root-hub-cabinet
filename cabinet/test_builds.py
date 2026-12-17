import base64
import shlex
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from compute import build, runtime
from .management.commands.task_builds import build_one
from .task_models import TaskEnvironment, TaskJob, TaskVolume


class RecipeTests(SimpleTestCase):
    def test_only_known_base_and_instructions(self):
        for line in ["COPY . /app", "ADD https://example.org /tmp", "RUN --mount=type=bind echo",
                     "FROM other", "FROM ubuntu:26.04", "VOLUME /data", "USER root",
                     "ONBUILD RUN echo", "RUN --network=host true", "CMD 123"]:
            with self.subTest(line=line), self.assertRaises(ValueError):
                build.recipe(build.PYTHON, "dockerfile", "FROM " + build.PYTHON + "\n" + line)
        with self.assertRaises(ValueError):
            build.recipe("untrusted", "dockerfile", "FROM untrusted")
        self.assertEqual(build.recipe(build.PYTHON, "dockerfile",
                          "FROM python:3.12-slim-bookworm\nRUN pip install numpy\nRUN echo hi\nCMD [\"python\"]"),
                         (["numpy"], ["echo hi"], ["python"]))

    def test_no_paths_options_or_urls_in_requirements(self):
        for source in ["--extra-index-url https://example.org", "-r other", "/etc/passwd", "file:///etc",
                       "pkg @ https://example.org", "git+https://example.org", "a; ls", "x$(id)", "../pkg"]:
            with self.subTest(source=source), self.assertRaises(ValueError):
                build.recipe(build.PYTHON, "requirements", source)
        self.assertEqual(build.recipe(build.PYTHON, "requirements", "# test\nrequests==2.32.5 # ok")[0],
                         ["requests==2.32.5"])

    def test_only_fixed_downloader_has_network(self):
        uid = str(uuid4())
        req = dict(id=uid, base=build.PYTHON, kind="dockerfile",
                   source="FROM python:3.12-slim-bookworm\nRUN pip install numpy\nRUN echo user_command")
        with patch.object(build.os.path, "ismount", return_value=True), patch.object(build.shutil, "disk_usage") as disk, \
                patch.object(build, "pod"), patch.object(build, "image", return_value="a"*64), \
                patch.object(build, "step") as step, patch.object(build.subprocess, "run"):
            disk.return_value.free = 16 * 2**30
            build.build(req, lambda s: None)
            download, offline = [call.args[1] for call in step.call_args_list]
            self.assertNotIn("user_command", str(download))
            self.assertIn("--network=none", offline)
            self.assertIn("user_command", offline[-1])
            self.assertIn("rh-build-"+uid+"-wheels:/wheels:ro", offline)
            self.assertNotIn("/srv/", str(offline))
            self.assertNotIn("--device", str(offline))

    @patch.object(runtime, "egress_ready", return_value=True)
    def test_script_filename_is_not_a_host_path(self, ready):
        uid = str(uuid4())
        with TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)), \
                patch.object(runtime, "run", return_value={"returncode": 0}) as run:
            req = dict(id=uid, image="sha256:"+"a"*64, cpu=1, ram=512, seconds=60, mounts=[], argv=[],
                       script=dict(ext="py", name="../../secret", data=base64.b64encode(b"pass").decode()))
            runtime.execute(dict(req, action="create"))
            self.assertEqual(runtime.script_file(uid).read_bytes(), b"pass")
            self.assertIn("target=/rh-script.py,readonly", str(run.call_args))
            self.assertNotIn("secret", str(run.call_args))
            runtime.execute(dict(action="rm", id=uid))
            self.assertFalse(runtime.script_file(uid).exists())


class BuildWorkflowTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice")
        self.other = get_user_model().objects.create_user("bob")
        self.client.force_login(self.user)
        self.url = reverse("cabinet:task-environments")
        self.create = reverse("cabinet:task-create")
        self.env = TaskEnvironment.objects.create(owner=self.user, name="env", source="numpy",
                                                   source_type="requirements", base_image=build.PYTHON)
        self.action = dict(environment=self.env.pk, action="delete", confirm="yes")

    @patch("cabinet.management.commands.task_builds.remote_build")
    def test_build_rebuild_delete_history(self, remote):
        remote.return_value = [{"log": "<script>bad()</script>"}, {"image": "sha256:"+"b"*64}]
        self.assertTrue(build_one())
        self.env.refresh_from_db()
        self.assertEqual(self.env.state, "ready")
        response = self.client.get(self.url, {"panel": 1})
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, "Добавить окружение")
        self.client.post(self.url, self.action | dict(action="rebuild"))
        self.assertTrue(build_one())
        self.client.post(self.url, self.action)
        remote.return_value = [{"deleted": True}]
        self.assertTrue(build_one())
        self.env.refresh_from_db()
        self.assertEqual(self.env.state, "archived")
        self.assertEqual(self.env.source, "")
        self.assertNotIn(self.env, self.client.get(self.create).context["form"].fields["environment"].queryset)

    def test_ownership_and_busy_checks(self):
        self.env.state = "ready"
        self.env.save()
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.url, self.action).status_code, 404)
        self.client.force_login(self.user)
        TaskJob.objects.create(name="task", owner=self.user, environment=self.env)
        for action in ["delete", "rebuild"]:
            self.client.post(self.url, self.action | dict(action=action))
            self.env.refresh_from_db()
            self.assertEqual(self.env.state, "ready")

    def test_failure_does_not_publish(self):
        with patch("cabinet.management.commands.task_builds.remote_build", return_value=[{"error": "failed"}]):
            build_one()
        self.env.refresh_from_db()
        self.assertEqual(self.env.state, "failed")
        self.assertEqual(self.env.image_id, "")

    def test_script_upload_with_arguments(self):
        self.env.state = "ready"
        self.env.save()
        data = dict(environment=self.env.pk, name="test", gpu_count=0, vcpus=1, ram_mib=512,
                    max_minutes=5, protocol="tcp", priority=1, command='--value "a b"')
        bad = self.client.post(self.create, data | dict(script=SimpleUploadedFile("bad.exe", b"bad")))
        self.assertIn("script", bad.context["form"].errors)
        self.client.post(self.create, data | dict(script=SimpleUploadedFile("demo.py", b"print(1)")))
        job = TaskJob.objects.get()
        self.assertEqual(job.argv, ["python", "-u", "/rh-script.py", "--value", "a b"])
        self.assertEqual(job.script.content, b"print(1)")
        self.assertNotIn("data", job.assets[0])

    def test_launch_from_volume(self):
        v = TaskVolume.objects.create(owner=self.user, on_compute=True, storage="bulk", name="a")
        with patch("cabinet.volume_browser.rpc", return_value=[dict(kind="file", name="my test.py", size=5)]):
            response = self.client.get(reverse("cabinet:volume-files", args=[v.pk]), dict(path="space here"))
        token = response.context["entries"][0]["run"]
        initial = self.client.get(self.create, dict(run=token)).context["form"].initial
        self.assertEqual(shlex.split(initial["command"]), ["python", "-u", v.mount_path+"/space here/my test.py"])
        self.assertEqual(initial["volumes"], [v.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.create, dict(run=token)).status_code, 404)
