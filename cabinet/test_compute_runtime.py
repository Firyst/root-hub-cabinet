from unittest.mock import patch
from uuid import uuid4
from pathlib import Path
import tempfile

from django.contrib.auth import get_user_model
from django.test import TestCase

from compute import runtime
from .compute_runtime import ComputeEngine
from .task_models import TaskEnvironment, TaskJob, TaskVolume
from .task_runtime import claim_cpu
from .task_volumes import save_job_with_volumes


class ComputeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice")
        self.other = get_user_model().objects.create_user("bob")
        self.engine = ComputeEngine("compute")
        self.env = TaskEnvironment.objects.create(name="Ubuntu", image_id="sha256:" + "a"*64)
        self.job = TaskJob(owner=self.user, environment=self.env, image_id=self.env.image_id)
        self.metrics = dict(cpus=4, ram_total_mib=4096, ram_free_mib=4096, load=[0]*3)

    def test_mounts(self):
        own = TaskVolume.objects.create(owner=self.user, storage="bulk", on_compute=True)
        shared = TaskVolume.objects.create(owner=self.other, storage="reliable", access="shared", on_compute=True)
        save_job_with_volumes(self.job, [own.pk, shared.pk])
        self.assertTrue(claim_cpu(uuid4(), "compute", self.metrics, 0.7))
        with patch.object(self.engine, "request", return_value=dict(returncode=0, stdout="abc")) as request:
            self.engine.create(self.job.attempts.get())
        self.assertCountEqual(request.call_args.kwargs["mounts"], [
            ("bulk", str(own.pk), False), ("reliable", str(shared.pk), True)])

    def test_local_volume_stays_queued(self):
        v = TaskVolume.objects.create(owner=self.user, storage="bulk")
        save_job_with_volumes(self.job, [v.pk])
        claim_cpu(uuid4(), "compute", self.metrics, 0.7)
        self.assertFalse(self.job.attempts.exists())

    def test_restricted_requests(self):
        req = dict(action="create", id=str(uuid4()), image=self.env.image_id, mounts=[],
                   ram=256, cpu=1, seconds=60, argv=["--privileged"])
        with patch.object(runtime, "run") as run:
            for invalid in [dict(image="--privileged"), dict(id="../etc"), dict(cpu=15),
                            dict(mounts=[("bulk", "../etc", False)]), dict(action="exec")]:
                with self.assertRaises((ValueError, KeyError)):
                    runtime.execute(req | invalid)
            run.assert_not_called()
            runtime.execute(req)
            args = run.call_args.args
            self.assertIn("--network=none", args)
            self.assertEqual(args[-2:], ("a"*64, "--privileged"))

    def test_symlink_and_missing_mount(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runtime, "run") as run:
            root = Path(tmp)
            uid = str(uuid4())
            (root / uid).symlink_to(root.parent)
            with patch.dict(runtime.ROOTS, reliable=root, bulk=root):
                for storage in ("reliable", "bulk"):
                    reply = runtime.execute(dict(action="create", id=str(uuid4()), image=self.env.image_id,
                        mounts=[(storage, uid, False)], ram=256, cpu=1, seconds=60, argv=[]))
                    self.assertNotEqual(reply["returncode"], 0)
            run.assert_not_called()
