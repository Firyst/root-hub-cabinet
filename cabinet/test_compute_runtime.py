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


CARDS = ("0000:03:00.0", "0000:04:00.0")


class ComputeTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(runtime, "egress_ready", return_value=True))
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
        with patch.object(runtime.os, "sched_getaffinity", return_value=set(range(24))), \
                patch.object(runtime, "run") as run:
            for invalid in [dict(image="--privileged"), dict(id="../etc"), dict(cpu=25),
                            dict(seconds=runtime.MAX_SECONDS + 1), dict(seconds=runtime.MAX_SECONDS * 2),
                            dict(job_id="bad", attempt=1), dict(job_id=str(uuid4()), attempt=True),
                            dict(mounts=[("bulk", "../etc", False)]), dict(action="exec")]:
                with self.assertRaises((ValueError, KeyError)):
                    runtime.execute(req | invalid)
            run.assert_not_called()
            # The whole machine for the whole longest task of the cabinet: nothing less is cut off.
            runtime.execute(req | dict(cpu=24, seconds=runtime.MAX_SECONDS, argv=[], mounts=[]))
            self.assertEqual(run.call_args.args[run.call_args.args.index("--cpus")+1], "24")
            run.reset_mock()
            runtime.execute(req | dict(job_id=str(self.job.pk), attempt=2))
            args = run.call_args.args
            self.assertIn("RH_JOB_ID=" + str(self.job.pk), args)
            self.assertIn("RH_RESUMED=1", args)
            self.assertIn("RH_ATTEMPT=2", args)
            self.assertEqual(args[args.index("--timeout")+1], "255")
            self.assertIn("--network=pasta:-4,--no-map-gw", args)
            self.assertIn("--userns=host", args)
            self.assertIn("--user=0:0", args)
            self.assertIn("--read-only", args)
            self.assertIn("--cap-drop=ALL", args)
            self.assertIn("--security-opt=no-new-privileges", args)
            self.assertNotIn("--userns=keep-id", args)
            self.assertEqual(args[-2:], ("a"*64, "--privileged"))

    def test_a_task_may_take_the_whole_machine_for_the_cabinets_longest_time(self):
        from compute import gpu_start
        from .task_models import MAX_MINUTES
        # Both scripts are installed apart from the cabinet and cannot import it: they keep its limits.
        self.assertEqual(runtime.MAX_SECONDS, MAX_MINUTES * 60)
        self.assertEqual((gpu_start.MAX_SECONDS, gpu_start.RAM_MIB), (runtime.MAX_SECONDS, runtime.RAM_MIB))
        with patch.object(runtime.os, "sched_getaffinity", return_value=set(range(24))), \
                patch.object(runtime, "available", return_value=()):
            self.assertEqual(runtime.execute(dict(action="metrics"))["cpus"], 24)  # what the scheduler admits by
        req = dict(id=str(uuid4()), cards=[CARDS[0]], cpu=24, ram=runtime.RAM_MIB, seconds=runtime.MAX_SECONDS)
        with patch.object(gpu_start, "render", return_value="/dev/dri/renderD128"), \
                patch.object(gpu_start, "cool"), patch.object(gpu_start.pwd, "getpwnam"), \
                patch.object(gpu_start.os, "sched_getaffinity", return_value=set(range(24))), \
                patch.object(gpu_start.subprocess, "run") as run:
            gpu_start.launch(req)
            self.assertIn(f"CPUQuota={24 * 100}%", run.call_args.args[0])
            self.assertIn(f"RuntimeMaxSec={MAX_MINUTES * 60 + 205}", run.call_args.args[0])
            run.reset_mock()
            for bad in (dict(cpu=25), dict(seconds=runtime.MAX_SECONDS + 1), dict(ram=runtime.RAM_MIB + 1)):
                with self.assertRaises(ValueError):
                    gpu_start.launch(req | bad)
            run.assert_not_called()

    def test_home_requires_writable_sandbox_mount(self):
        uid = str(uuid4())
        req = dict(action="create", id=str(uuid4()), image=self.env.image_id, mounts=[],
                   ram=256, cpu=1, seconds=60, argv=[], home=uid)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(runtime.ROOTS, reliable=Path(tmp)), \
                patch.object(runtime, "sandbox_args", return_value=[]), patch.object(runtime, "run") as run:
            (Path(tmp) / uid).mkdir()
            for sandbox, mounts in ((None, [("reliable", uid, False)]), (["login", "key"], []),
                                    (["login", "key"], [("reliable", uid, True)])):
                with self.assertRaises(ValueError):
                    runtime.execute(req | dict(sandbox=sandbox, mounts=mounts))
            run.assert_not_called()
            runtime.execute(req | dict(sandbox=["login", "key"], mounts=[("reliable", uid, False)]))
            self.assertIn("RH_SANDBOX_HOME=/volumes/" + uid, run.call_args.args)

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

    def test_two_parallel_cards_and_waiter_after_cancel(self):
        from .task_models import TaskQuota
        from .task_scheduler import cancel_job, finish_attempt
        from django.utils import timezone

        TaskQuota.objects.create(owner=self.user, monthly_gpu_hours=10)
        self.metrics["gpu_devices"] = list(CARDS)
        jobs = [TaskJob.objects.create(owner=self.user, environment=self.env, image_id=self.env.image_id,
                                       gpu_count=1) for _ in range(3)]
        worker = uuid4()

        def tick():
            self.assertTrue(claim_cpu(worker, "compute", self.metrics, 0.7))

        tick()
        a, b = (job.attempts.get() for job in jobs[:2])
        self.assertEqual(a.gpu_ids + b.gpu_ids, list(CARDS))
        self.assertFalse(jobs[2].attempts.exists())
        cancel_job(a.job_id)
        tick()
        self.assertFalse(jobs[2].attempts.exists())
        finish_attempt(a, timezone.now(), TaskJob.State.CANCELLED, "cancel", 137)
        tick()
        self.assertEqual(jobs[2].attempts.get().gpu_ids, a.gpu_ids)
        self.assertEqual(jobs[1].attempts.count(), 1)

    def test_dual_card_job_needs_quota_and_both_cards(self):
        from .task_models import TaskQuota
        self.job.gpu_count = 2
        self.job.save()
        worker = uuid4()
        self.metrics["gpu_devices"] = list(CARDS)
        claim_cpu(worker, "compute", self.metrics, 0.7)
        self.assertFalse(self.job.attempts.exists())
        TaskQuota.objects.create(owner=self.user, monthly_gpu_hours=3)
        self.metrics["gpu_devices"] = list(CARDS[:1])
        claim_cpu(worker, "compute", self.metrics, 0.7)
        self.assertFalse(self.job.attempts.exists())
        self.metrics["gpu_devices"] = list(CARDS)
        claim_cpu(worker, "compute", self.metrics, 0.7)
        self.assertEqual(self.job.attempts.get().gpu_ids, list(CARDS))

    def test_gpu_network_device_is_only_for_launcher(self):
        from compute import gpu_start
        req = dict(id=str(uuid4()), cards=[CARDS[0]], cpu=2, ram=2048, seconds=60)
        with patch.object(gpu_start, "render", return_value="/dev/dri/renderD128"), \
                patch.object(gpu_start, "cool"), patch.object(gpu_start.pwd, "getpwnam"), \
                patch.object(gpu_start.subprocess, "run") as run:
            gpu_start.launch(req)
        args = run.call_args.args[0]
        self.assertIn("DevicePolicy=closed", args)
        self.assertIn(f"ExecStopPost=/usr/bin/python3 -I {gpu_start.SCRIPT} --report-exit {req['id']}", args)
        self.assertEqual({arg for arg in args if arg.startswith("DeviceAllow=")}, {
            "DeviceAllow=/dev/net/tun rw", "DeviceAllow=/dev/kfd rw", "DeviceAllow=/dev/dri/renderD128 rw",
        })
        with patch.object(runtime, "available", return_value=CARDS), \
                patch.object(Path, "glob", return_value=[Path("renderD128")]), patch.object(runtime, "run") as podman:
            runtime.create(req | dict(image=self.env.image_id, argv=[], mounts=[]), "test")
        self.assertNotIn("/dev/net/tun", str(podman.call_args))
        self.assertIn("--device=/dev/dri/renderD128", podman.call_args.args)

    def test_launcher_rejects_invalid_parameters(self):
        from compute import gpu_start
        req = dict(id=str(uuid4()), cards=[CARDS[0]], cpu=2, ram=2048, seconds=60)
        with patch.object(gpu_start, "render", return_value="/dev/dri/renderD128"), \
                patch.object(gpu_start, "cool"), patch.object(gpu_start.subprocess, "run") as run:
            for bad in [dict(cards=[]), dict(cards=req["cards"]*2), dict(cpu=True),
                        dict(ram=100000), dict(seconds=-1), dict(id="other")]:
                with self.assertRaises(ValueError):
                    gpu_start.launch(req | bad)
            run.assert_not_called()
        with self.assertRaises(ValueError):
            gpu_start.render("../../etc")

    def test_gpu_start_never_falls_back_to_unrestricted_start(self):
        import json
        spec = json.dumps(dict(cards=[CARDS[0]], cpu=2, ram=2048, seconds=60))
        uid = str(uuid4())
        labels = {runtime.LABEL: uid, runtime.GPU_LABEL: spec}
        info = dict(returncode=0, stdout=json.dumps([{"Config": {"Labels": labels}}]))
        with patch.object(runtime, "run", side_effect=[info, dict(returncode=0, stdout="configured")]) as run, \
                patch.object(runtime.subprocess, "run") as sudo:
            sudo.return_value.returncode = 1
            self.assertNotEqual(runtime.execute(dict(action="start", id=uid))["returncode"], 0)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(sudo.call_args.args[0], ["/usr/bin/sudo", "-n", runtime.GPU_HELPER])

    def test_gpu_discovery_tracks_pci_changes_and_requires_exact_pair(self):
        from compute import gpu_start
        from host_agent import cooling
        with tempfile.TemporaryDirectory() as directory:
            driver = Path(directory)
            for idx, slot in enumerate((*CARDS, "0000:05:00.0")):
                dev = driver / slot
                dev.mkdir()
                (dev / "vendor").write_text("0x1002\n")
                (dev / "device").write_text("0x66a1\n" if idx == 1 else "0x66af\n")
                for module in (gpu_start, runtime, cooling):
                    self.assertEqual(module.radeon_cards(driver), CARDS if slot == CARDS[1] else ())
            (dev / "device").write_text("0x1234")
            self.assertEqual(runtime.radeon_cards(driver), CARDS)


class ThermalTests(TestCase):
    def setUp(self):
        from compute import gpu_start
        self.guard = gpu_start
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.since = {}
        for card in CARDS:
            hw = self.root / card / "hwmon/hwmon0"
            hw.mkdir(parents=True)
            (hw / "power1_cap").write_text("150000000")
            for i, label in enumerate(("edge", "junction", "mem"), 1):
                (hw / f"temp{i}_label").write_text(label)
                (hw / f"temp{i}_input").write_text("30000")

    def sample(self, second, card=0, index=2, value=95000):
        hw = self.root / CARDS[card] / "hwmon/hwmon0"
        (hw / f"temp{index}_input").write_text(str(value))
        with patch.object(self.guard.time, "monotonic", return_value=second):
            self.guard.cool(CARDS, self.since, self.root)

    def test_timers_are_per_card_and_sensor_and_reset_on_cooling(self):
        self.sample(0)
        self.sample(2, value=94999)
        self.sample(3, card=1)
        self.sample(4, index=3, value=85000)
        self.sample(5.9)
        with self.assertRaisesRegex(self.guard.ProtectionError, "04:00.0.*hotspot 95.*3 с"):
            self.sample(6)

    def test_immediate_limits_and_missing_sensor(self):
        for i, limit in enumerate((90000, 100000, 90000), 1):
            with self.assertRaisesRegex(self.guard.ProtectionError, "аварийный"):
                self.sample(0, index=i, value=limit)
            self.sample(1, index=i, value=30000)
        with self.assertRaisesRegex(self.guard.ProtectionError, "недостоверные"):
            self.sample(2, value=0)

    def test_no_grace_at_admission(self):
        self.sample(0, index=3, value=85000)
        with self.assertRaisesRegex(self.guard.ProtectionError, "HBM.*порог запуска"):
            self.guard.cool(CARDS, pci=self.root)

    def test_reason_is_scoped_to_attempt_and_removed(self):
        import json
        import os
        uid = str(uuid4())
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), patch("sys.stderr"), \
                patch.object(runtime, "run", return_value=dict(returncode=0, stdout="[{}]")):
            self.guard.report_stop(uid, self.guard.ProtectionError("Защита GPU 03"))
            self.assertFalse(runtime.stop_reason(str(uuid4())))
            reply = runtime.execute(dict(action="inspect", id=uid))
            self.assertEqual(json.loads(reply["stdout"])[0]["RootHubProtection"], "Защита GPU 03")
            runtime.execute(dict(action="rm", id=uid))
            self.assertFalse(runtime.stop_file(uid).exists())

    def test_systemd_oom_result_survives_collected_unit(self):
        import json
        import os
        uid = str(uuid4())
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), SERVICE_RESULT="oom-kill"), \
                patch("sys.stderr"), patch.object(runtime, "run", return_value=dict(returncode=0, stdout="[{}]")):
            self.guard.report_exit(uid)
            self.guard.report_exit(uid)
            self.assertIn("OOM", runtime.failure_reason(uid))
            self.assertFalse(runtime.failure_reason(str(uuid4())))
            reply = runtime.execute(dict(action="inspect", id=uid))
            self.assertIn("OOM", json.loads(reply["stdout"])[0]["RootHubFailure"])
            runtime.pids_file(uid).touch()
            reply = runtime.execute(dict(action="inspect", id=uid))
            self.assertTrue(json.loads(reply["stdout"])[0]["RootHubPidsLimit"])
            runtime.execute(dict(action="rm", id=uid))
            self.assertFalse(runtime.failure_file(uid).exists())
            self.assertFalse(runtime.pids_file(uid).exists())

    def test_normal_unit_exit_has_no_failure_reason(self):
        import os
        uid = str(uuid4())
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), SERVICE_RESULT="success"):
            self.guard.report_exit(uid)
            self.assertFalse(runtime.failure_reason(uid))

    def test_old_power_limit_blocks_gpu_immediately(self):
        cap = self.root / CARDS[0] / "hwmon/hwmon0/power1_cap"
        cap.write_text("210000000")
        with self.assertRaisesRegex(self.guard.ProtectionError, "лимит мощности"):
            self.sample(0)
        cap.write_text("200000000")
        self.sample(1)

    def test_gpu_power_helper_validates_persists_and_rolls_back(self):
        from compute import gpu_power
        state = self.root / "gpu-power-watts"
        for bad in (40, 55, 205, 210, 0, -50, True, "150", 150.0):
            with self.assertRaises(ValueError):
                gpu_power.set_power(bad, state_file=state)
        self.assertFalse(state.exists())

        with patch.object(gpu_power.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(gpu_power.set_power(180, state_file=state), 180)
            self.assertEqual(state.read_text(encoding="utf-8"), "180\n")
            self.assertEqual(run.call_args.args[0], ["/usr/bin/systemctl", "restart", gpu_power.SERVICE])

        with patch.object(gpu_power.subprocess, "run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "service failed"
            run.return_value.stdout = ""
            with self.assertRaisesRegex(RuntimeError, "service failed"):
                gpu_power.set_power(200, state_file=state)
            self.assertEqual(state.read_text(encoding="utf-8"), "180\n")

    def test_runtime_gpu_power_actions(self):
        state = self.root / "gpu-power-watts"
        state.write_text("170\n")
        with patch.object(runtime, "radeon_cards", return_value=CARDS):
            status = runtime.gpu_power_status(pci=self.root, state_file=state)
        self.assertEqual(status["configured"], 170)
        self.assertEqual(status["cards"], [{"pci": CARDS[0], "watts": 150}, {"pci": CARDS[1], "watts": 150}])
        with patch.object(runtime.subprocess, "run") as sudo, \
                patch.object(runtime, "gpu_power_status", return_value=status):
            sudo.return_value.returncode = 0
            sudo.return_value.stdout = '{"watts": 180}\n'
            sudo.return_value.stderr = ""
            reply = runtime.execute(dict(action="set_gpu_power", watts=180))
            self.assertEqual(reply["returncode"], 0)
            self.assertEqual(sudo.call_args.args[0], ["/usr/bin/sudo", "-n", runtime.GPU_POWER_HELPER])
            for bad in (40, 155, 210, True):
                with self.assertRaises(ValueError):
                    runtime.execute(dict(action="set_gpu_power", watts=bad))

    def test_transient_smu_read_error_uses_hold_window_during_monitoring(self):
        temp = self.root / CARDS[0] / "hwmon/hwmon0/temp1_input"
        orig = Path.read_text
        fail = {"on": True}

        def flaky(path, *args, **kwargs):
            if fail["on"] and path == temp:
                raise OSError("SMU busy")
            return orig(path, *args, **kwargs)

        with patch.object(Path, "read_text", flaky):
            # Admission still fails immediately.
            with self.assertRaisesRegex(self.guard.ProtectionError, "недостоверные показания ядро"):
                self.guard.cool(CARDS, pci=self.root)
            # Running job tolerates transient glitches under HOLD_SECONDS.
            with patch.object(self.guard.time, "monotonic", return_value=10.0):
                self.guard.cool(CARDS, self.since, self.root)
            with patch.object(self.guard.time, "monotonic", return_value=12.5):
                self.guard.cool(CARDS, self.since, self.root)
            # Successful read resets the glitch timer.
            fail["on"] = False
            with patch.object(self.guard.time, "monotonic", return_value=12.8):
                self.guard.cool(CARDS, self.since, self.root)
            fail["on"] = True
            with patch.object(self.guard.time, "monotonic", return_value=14.0):
                self.guard.cool(CARDS, self.since, self.root)
            with patch.object(self.guard.time, "monotonic", return_value=17.0):
                with self.assertRaisesRegex(self.guard.ProtectionError, "недостоверные показания ядро"):
                    self.guard.cool(CARDS, self.since, self.root)

    def test_inspect_reconciles_container_when_conmon_is_dead(self):
        import json
        uid = str(uuid4())
        ghost = [{"State": {"Status": "running", "Pid": 999998, "ConmonPid": 999999}, "Config": {"Labels": {}}}]
        exited = [{"State": {"Status": "exited", "Pid": 0, "ExitCode": -1}, "Config": {"Labels": {}}}]
        with patch.object(runtime, "_conmon_dead", return_value=True), \
                patch.object(runtime, "run", side_effect=[
                    dict(returncode=0, stdout=json.dumps(ghost)),
                    dict(returncode=125, stdout="", stderr="conmon exited prematurely"),
                    dict(returncode=0, stdout=json.dumps(exited)),
                ]) as run:
            reply = runtime.execute(dict(action="inspect", id=uid))
        self.assertEqual(json.loads(reply["stdout"])[0]["State"]["Status"], "exited")
        self.assertEqual(run.call_args_list[1].args, ("container", "stop", "-t", "1", runtime.PREFIX + uid))
