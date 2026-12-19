from datetime import timedelta
from uuid import uuid4
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from .task_mock import MockConfig, release, tick
from .task_models import TaskAttempt, TaskEnvironment, TaskJob, TaskQuota
from .task_runtime import ContainerEngine, RuntimeUnavailable, advance_cpu, claim_cpu, container_name, remove_finished
from .task_scheduler import cancel_job, record_log


class CpuRuntimeTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("cpu")
        self.environment = TaskEnvironment.objects.create(name="Ubuntu", image_id="sha256:" + "a" * 64)
        self.worker = uuid4()
        self.metrics = {"mock": False, "cpus": 8, "load": [0] * 3, "ram_total_mib": 8192, "ram_free_mib": 8192}
        self.engine = Mock(spec=ContainerEngine)
        self.engine.name = TaskAttempt.Runtime.PODMAN

    def job(self, image=None, **options):
        return TaskJob.objects.create(
            name="job", owner=self.owner, environment=self.environment,
            image_id=self.environment.image_id if image is None else image, **options,
        )

    def claim(self, worker=None):
        return claim_cpu(worker or self.worker, self.engine.name, self.metrics, 0.7)

    def test_real_worker_leaves_mock_gpu_and_port_jobs_in_queue(self):
        jobs = [self.job("mock-python"), self.job(gpu_count=1), self.job(container_port=8080)]
        local = self.job()
        self.assertTrue(self.claim())
        for job in jobs:
            job.refresh_from_db()
            self.assertEqual(job.state, TaskJob.State.QUEUED)
            self.assertTrue(job.wait_reason)
        self.assertEqual(local.attempts.get().runtime, TaskAttempt.Runtime.PODMAN)

    def test_adopts_container_after_worker_change_without_creating_again(self):
        job = self.job()
        self.claim()
        attempt = job.attempts.get()
        release(self.worker)
        self.assertFalse(tick(uuid4(), MockConfig()))
        replacement = uuid4()
        self.assertTrue(self.claim(replacement))
        self.engine.inspect.return_value = {"Id": "existing", "State": {"Status": "running"}}
        advance_cpu(self.engine, replacement, attempt.pk)
        self.engine.create.assert_not_called()
        self.engine.require.assert_not_called()
        attempt.refresh_from_db()
        self.assertEqual(attempt.container_id, "existing")
        self.assertEqual(attempt.worker_id, replacement)

    def test_missing_previous_container_is_interrupted_without_restarting(self):
        job = self.job()
        self.claim()
        attempt = job.attempts.get()
        attempt.container_id = "lost"
        attempt.save(update_fields=("container_id",))
        self.engine.inspect.return_value = None
        advance_cpu(self.engine, self.worker, attempt.pk)
        self.engine.create.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.state, TaskJob.State.INTERRUPTED)

    def test_cancel_signals_then_records_termination(self):
        job = self.job()
        self.claim()
        attempt = job.attempts.get()
        self.engine.inspect.return_value = {"Id": "running", "State": {"Status": "running"}}
        cancel_job(job.pk)
        advance_cpu(self.engine, self.worker, attempt.pk)
        self.engine.require.assert_called_once_with("container", "kill", "--signal=TERM", container_name(attempt))
        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.runtime_stop_sent_at)
        with patch("cabinet.task_runtime.timezone.now", return_value=timezone.now() + timedelta(seconds=181)):
            advance_cpu(self.engine, self.worker, attempt.pk)
        self.engine.require.assert_called_with("container", "kill", "--signal=KILL", container_name(attempt))
        self.engine.inspect.return_value = {"Id": "running", "State": {"Status": "exited", "ExitCode": 137}}
        advance_cpu(self.engine, self.worker, attempt.pk)
        job.refresh_from_db()
        self.assertEqual(job.state, TaskJob.State.CANCELLED)
        remove_finished(self.engine)
        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.runtime_removed_at)

    def test_crash_exit_persists_progress_and_log_when_runtime_finishes(self):
        job = self.job()
        self.claim()
        attempt = job.attempts.get()
        self.engine.inspect.return_value = {"Id": "finished", "State": {"Status": "exited", "ExitCode": 17}}

        def output(current):
            record_log(current, 'PROGRESS {"done":1,"total":2}')
            record_log(current, "Actual failure.")

        self.engine.capture.side_effect = output
        advance_cpu(self.engine, self.worker, attempt.pk)
        attempt.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual((attempt.progress_done, attempt.progress_total), (1, 2))
        self.assertIn("Actual failure.", attempt.log)
        self.assertEqual(attempt.exit_code, 17)
        self.assertEqual(job.state, TaskJob.State.FAILED)

    def test_terminal_container_finishes_if_logs_are_unavailable(self):
        job = self.job()
        self.claim()
        attempt = job.attempts.get()
        self.engine.inspect.return_value = {"Id": "dead", "State": {"Status": "dead", "ExitCode": 17}}
        self.engine.capture.side_effect = RuntimeUnavailable("logs")
        advance_cpu(self.engine, self.worker, attempt.pk)
        job.refresh_from_db()
        self.assertEqual(job.state, TaskJob.State.FAILED)

    def compute_job(self, resumable=True, priority=TaskJob.Priority.BACKGROUND):
        self.engine.name = "compute"
        self.metrics.update(boot_id=str(uuid4()), gpu_devices=["gpu0"])
        TaskQuota.objects.create(owner=self.owner, monthly_gpu_hours=10)
        job = self.job(gpu_count=1, priority=priority, resumable=resumable)
        self.claim()
        attempt = job.attempts.get()
        self.engine.inspect.return_value = {"Id": "running", "State": {"Status": "running"}}
        advance_cpu(self.engine, self.worker, attempt.pk)
        return job, attempt

    def test_preempt_checkpoint_then_resume_after_urgent(self):
        job, attempt = self.compute_job(priority=TaskJob.Priority.NORMAL)
        port = job.connections.create(host_port=41011, target=22, status="active")
        urgent = self.job(gpu_count=1, priority=TaskJob.Priority.URGENT)
        self.claim()
        advance_cpu(self.engine, self.worker, attempt.pk)
        self.engine.require.assert_called_once_with("container", "kill", "--signal=TERM", container_name(attempt))
        self.engine.inspect.return_value = {"Id": "exited", "State": {"Status": "exited", "ExitCode": 0}}
        self.engine.capture.side_effect = lambda a: record_log(a, "RH_CHECKPOINT_SAVED")
        advance_cpu(self.engine, self.worker, attempt.pk)
        port.refresh_from_db()
        self.assertFalse(port.released)
        self.assertEqual(port.status, "queued")
        self.claim()
        self.assertEqual(job.attempts.count(), 1)
        advance_cpu(self.engine, self.worker, urgent.attempts.get().pk)
        self.claim()
        self.assertEqual(job.attempts.count(), 2)
        self.assertEqual(job.attempts.get(finished_at=None).gpu_ids, ["gpu0"])

    def test_unconfirmed_checkpoint_does_not_restart(self):
        job, attempt = self.compute_job()
        self.job(gpu_count=1, priority=TaskJob.Priority.URGENT)
        self.claim()
        advance_cpu(self.engine, self.worker, attempt.pk)
        self.engine.inspect.return_value = {"Id": "exited", "State": {"Status": "exited", "ExitCode": 0}}
        advance_cpu(self.engine, self.worker, attempt.pk)
        job.refresh_from_db()
        self.assertEqual(job.state, TaskJob.State.INTERRUPTED)

    def test_reboot_requeues_after_downtime_without_charging_downtime(self):
        job, attempt = self.compute_job()
        self.metrics["boot_id"] = str(uuid4())
        self.engine.inspect.return_value = None
        with patch("cabinet.task_runtime.timezone.now", return_value=attempt.deadline + timedelta(hours=4)):
            self.claim()
            advance_cpu(self.engine, self.worker, attempt.pk)
            self.claim()
        attempt.refresh_from_db()
        self.assertEqual(attempt.finished_at, attempt.last_seen_at)
        self.assertEqual(job.attempts.get(finished_at=None).compute_boot_id, self.metrics["boot_id"])
        self.assertEqual(attempt.charges.get().reserved_seconds, 0)

    def test_reboot_respects_cancel(self):
        job, attempt = self.compute_job()
        cancel_job(job.pk)
        self.metrics["boot_id"] = str(uuid4())
        self.claim()
        self.engine.inspect.return_value = {"State": {"Status": "stopped", "ExitCode": 137}}
        advance_cpu(self.engine, self.worker, attempt.pk)
        job.refresh_from_db()
        self.assertEqual(job.state, TaskJob.State.CANCELLED)

    def test_timeout_grace_and_no_requeue(self):
        job, attempt = self.compute_job()
        with patch("cabinet.task_runtime.timezone.now", return_value=attempt.deadline):
            advance_cpu(self.engine, self.worker, attempt.pk)
        with patch("cabinet.task_runtime.timezone.now", return_value=attempt.deadline + timedelta(seconds=179)):
            advance_cpu(self.engine, self.worker, attempt.pk)
        self.engine.require.assert_called_once_with("container", "kill", "--signal=TERM", container_name(attempt))
        self.engine.inspect.return_value = {"Id": "exited", "State": {"Status": "exited", "ExitCode": 0}}
        self.engine.capture.side_effect = lambda a: record_log(a, "RH_CHECKPOINT_SAVED")
        advance_cpu(self.engine, self.worker, attempt.pk)
        job.refresh_from_db()
        self.assertEqual(job.state, TaskJob.State.INTERRUPTED)

    def test_thermal_failure_replaces_generic_exit_code(self):
        job, attempt = self.compute_job()
        reason = "Защита GPU 0000:03:00.0 — hotspot 96 °C, не ниже 95 °C в течение 3 с."
        self.engine.inspect.return_value = {
            "State": {"Status": "exited", "ExitCode": 2}, "RootHubProtection": reason,
        }
        advance_cpu(self.engine, self.worker, attempt.pk)
        job.refresh_from_db()
        attempt.refresh_from_db()
        self.assertEqual(job.state, TaskJob.State.FAILED)
        self.assertEqual(job.outcome, reason)
        self.assertIn(reason, attempt.log)
        self.assertEqual(attempt.exit_code, 2)

    def test_systemd_oom_replaces_generic_sandbox_exit_code(self):
        job, attempt = self.compute_job()
        reason = "Недостаточно оперативной памяти (OOM). Увеличьте лимит RAM."
        self.engine.inspect.return_value = {
            "State": {"Status": "exited", "ExitCode": 2}, "RootHubFailure": reason,
        }
        advance_cpu(self.engine, self.worker, attempt.pk)
        job.refresh_from_db()
        attempt.refresh_from_db()
        self.assertEqual(job.state, TaskJob.State.FAILED)
        self.assertEqual(job.outcome, reason)
        self.assertIn(reason, attempt.log)
        self.assertEqual(attempt.exit_code, 2)

    def test_exit_diagnostics_use_trusted_evidence(self):
        from .task_runtime import container_failure
        self.assertIn("OOM", container_failure({"State": {"ExitCode": 137, "OOMKilled": True}}))
        self.assertIn("SIGKILL", container_failure({"State": {"ExitCode": 137}}))
        self.assertNotIn("OOM", container_failure({"State": {"ExitCode": 137}}))
        self.assertIn("SIGSEGV", container_failure({"State": {"ExitCode": 139}}))
        self.assertIn("не найдены", container_failure({"State": {"ExitCode": 127}}))
        self.assertIn("лимит процессов/потоков", container_failure({
            "State": {"ExitCode": 2}, "RootHubPidsLimit": True,
        }))
        self.assertIn("место на диске", container_failure({
            "State": {"ExitCode": 1, "Error": "no space left on device"},
        }))
