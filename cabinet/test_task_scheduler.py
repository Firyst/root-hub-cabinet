from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from .task_mock import LEASE, MockConfig, release, tick
from .task_models import TaskAttempt, TaskCharge, TaskEnvironment, TaskJob, TaskNode, TaskQuota
from .task_scheduler import Priority, State, Stop, cancel_job, month_start, quota_status, record_log


class TaskSchedulerTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("alice")
        self.quota = TaskQuota.objects.create(owner=self.owner, monthly_gpu_hours=10)
        self.environment = TaskEnvironment.objects.create(
            name="Python", state=TaskEnvironment.State.READY, image_id="mock-python",
        )
        self.worker = uuid4()
        self.now = datetime(2026, 12, 10, 10, tzinfo=timezone.utc)

    def job(self, gpu_count=1, **kwargs):
        return TaskJob.objects.create(
            owner=self.owner, environment=self.environment, image_id=self.environment.image_id,
            name="test", gpu_count=gpu_count, **kwargs,
        )

    def step(self, seconds=1, config=None, worker=None):
        self.now += timedelta(seconds=seconds)
        result = tick(worker or self.worker, config or MockConfig(), now=self.now)
        return result

    def state(self, job):
        job.refresh_from_db()
        return job.state

    def test_two_single_gpu_jobs_can_run_in_parallel(self):
        first, second, third = (self.job() for _ in range(3))
        self.step()
        self.assertEqual([self.state(job) for job in (first, second, third)], [State.RUNNING, State.RUNNING, State.QUEUED])
        self.assertEqual(first.attempts.get().gpu_ids, ["mock-0"])
        self.assertEqual(second.attempts.get().gpu_ids, ["mock-1"])
        self.assertIn("свободные", third.wait_reason)

    def test_two_gpu_job_reserves_free_card_while_waiting(self):
        running = self.job()
        self.step()
        large = self.job(2)
        small = self.job()
        self.step()
        self.assertEqual(self.state(large), State.QUEUED)
        self.assertEqual(self.state(small), State.QUEUED)
        cancel_job(running.pk, now=self.now)
        self.step()
        self.assertEqual(large.attempts.get().gpu_ids, ["mock-0", "mock-1"])
        self.assertEqual(self.state(small), State.QUEUED)

    def test_priority_and_fifo_within_priority(self):
        normal = self.job()
        first = self.job(priority=Priority.URGENT)
        second = self.job(priority=Priority.URGENT)
        self.step(config=MockConfig(gpu_count=1))
        self.assertEqual(self.state(first), State.RUNNING)
        self.assertEqual(self.state(second), State.QUEUED)
        self.assertEqual(self.state(normal), State.QUEUED)

    def test_cpu_load_only_gates_new_cpu_jobs(self):
        cpu = self.job(0)
        gpu = self.job()
        self.step(config=MockConfig(load=5.6))
        self.assertEqual(self.state(cpu), State.QUEUED)
        self.assertIn("CPU", cpu.wait_reason)
        self.assertEqual(self.state(gpu), State.RUNNING)
        self.step()
        self.assertEqual(self.state(cpu), State.RUNNING)
        self.step(config=MockConfig(load=6))
        self.assertEqual(self.state(cpu), State.RUNNING)
        self.assertEqual(cpu.attempts.get().progress_done, 1)
        self.assertFalse(TaskCharge.objects.filter(attempt__job=cpu).exists())

    def test_admission_checks_cpu_ram_and_free_memory(self):
        self.job(vcpus=2, ram_mib=2048)
        cpu_bound = self.job(0, vcpus=2, ram_mib=128)
        memory_bound = self.job(0, vcpus=1, ram_mib=2049)
        fits = self.job(0, vcpus=1, ram_mib=2048)
        self.step(config=MockConfig(cpus=3, ram_mib=4096))
        self.assertEqual(self.state(cpu_bound), State.QUEUED)
        self.assertEqual(self.state(memory_bound), State.QUEUED)
        self.assertEqual(self.state(fits), State.RUNNING)
        job = self.job(0, ram_mib=256)
        self.step(config=MockConfig(ram_free_mib=128))
        self.assertEqual(self.state(job), State.QUEUED)

    def test_concurrent_admission_does_not_spend_free_memory_twice(self):
        first, second = (self.job(0, ram_mib=1024) for _ in range(2))
        self.step(config=MockConfig(ram_free_mib=1024))
        self.assertEqual(self.state(first), State.RUNNING)
        self.assertEqual(self.state(second), State.QUEUED)

    def test_preempt_checkpoint_and_resume_creates_a_second_attempt(self):
        config = MockConfig(gpu_count=1)
        background = self.job(priority=Priority.BACKGROUND, resumable=True)
        self.step(config=config)
        urgent = self.job(priority=Priority.URGENT)
        self.step(config=config)
        self.assertEqual(self.state(background), State.STOPPING)
        self.assertEqual(self.state(urgent), State.QUEUED)
        self.step(config=config)
        self.assertEqual(self.state(background), State.QUEUED)
        self.assertEqual(background.checkpoint, 1)
        self.assertEqual(self.state(urgent), State.RUNNING)
        cancel_job(urgent.pk, now=self.now)
        self.step(config=config)
        self.assertEqual(self.state(background), State.RUNNING)
        self.assertEqual(background.attempts.count(), 2)
        self.assertEqual(background.attempts.first().mock_step, 1)
        self.step(config=config)
        self.assertEqual(background.attempts.first().progress_done, 2)

    def test_urgent_does_not_stop_non_resumable_jobs(self):
        background = self.job(priority=Priority.BACKGROUND)
        normal = self.job(resumable=False)
        self.step()
        urgent = self.job(2, priority=Priority.URGENT)
        self.step()
        self.assertEqual([self.state(job) for job in (background, normal, urgent)], [State.RUNNING, State.RUNNING, State.QUEUED])

    def test_urgent_can_preempt_normal_with_checkpoint(self):
        config = MockConfig(gpu_count=1)
        normal = self.job(priority=Priority.NORMAL, resumable=True)
        self.step(config=config)
        urgent = self.job(priority=Priority.URGENT)
        self.step(config=config)
        self.assertEqual(self.state(normal), State.STOPPING)
        self.step(config=config)
        self.assertEqual(self.state(normal), State.QUEUED)
        self.assertEqual(self.state(urgent), State.RUNNING)

    def test_an_urgent_job_without_gpus_waits_instead_of_preempting(self):
        config = MockConfig(gpu_count=1, cpus=2)
        normal = self.job(priority=Priority.NORMAL, resumable=True)
        self.step(config=config)
        sandbox = self.job(gpu_count=0, priority=Priority.URGENT, vcpus=2)  # a sandbox: urgent, but no card to take
        self.step(config=config)
        self.assertEqual((self.state(normal), self.state(sandbox)), (State.RUNNING, State.QUEUED))
        self.assertEqual(normal.attempts.get().stop_reason, "")
        self.assertIn("свободные", sandbox.wait_reason)

    def test_urgent_prefers_background_before_normal(self):
        background = self.job(priority=Priority.BACKGROUND, resumable=True)
        normal = self.job(priority=Priority.NORMAL, resumable=True)
        self.step()
        urgent = self.job(priority=Priority.URGENT)
        self.step()
        self.assertEqual(self.state(background), State.STOPPING)
        self.assertEqual(self.state(normal), State.RUNNING)
        self.assertEqual(self.state(urgent), State.QUEUED)

    def test_urgent_does_not_preempt_other_urgent(self):
        config = MockConfig(gpu_count=1)
        first = self.job(priority=Priority.URGENT, resumable=True)
        self.step(config=config)
        second = self.job(priority=Priority.URGENT)
        self.step(config=config)
        self.assertEqual(self.state(first), State.RUNNING)
        self.assertEqual(self.state(second), State.QUEUED)

    def test_urgent_does_not_evict_when_already_waiting_for_enough_resources(self):
        config = MockConfig(checkpoint_delay=3)
        first, second = (self.job(priority=Priority.BACKGROUND, resumable=True) for _ in range(2))
        self.step(config=config)
        urgent = self.job(priority=Priority.URGENT)
        self.step(config=config)
        self.step(config=config)
        self.assertEqual({self.state(first), self.state(second)}, {State.RUNNING, State.STOPPING})
        self.assertEqual(self.state(urgent), State.QUEUED)

    def test_forced_stop_uses_last_checkpoint_if_available(self):
        config = MockConfig(gpu_count=1, checkpoint_delay=60)
        background = self.job(priority=Priority.BACKGROUND, resumable=True)
        self.step(config=config)
        self.step(config=config)
        self.step(config=config)
        self.job(priority=Priority.URGENT)
        self.step(config=config)
        self.step(seconds=10, config=config)
        self.assertEqual(self.state(background), State.QUEUED)
        self.assertEqual(background.checkpoint, 3)
        self.assertEqual(background.attempts.get().exit_code, 137)

    def test_forced_stop_without_checkpoint_is_interrupted(self):
        config = MockConfig(gpu_count=1, checkpoint_delay=60)
        background = self.job(priority=Priority.BACKGROUND, resumable=True)
        self.step(config=config)
        self.job(priority=Priority.URGENT)
        self.step(config=config)
        self.step(seconds=10, config=config)
        self.assertEqual(self.state(background), State.INTERRUPTED)

    def test_cancel_queued_is_idempotent_and_running_releases_after_worker_ack(self):
        first, second = self.job(), self.job()
        self.assertTrue(cancel_job(second.pk, now=self.now))
        self.assertFalse(cancel_job(second.pk, now=self.now))
        self.step()
        self.assertEqual(second.attempts.count(), 0)
        self.assertTrue(cancel_job(first.pk, now=self.now))
        self.assertTrue(cancel_job(first.pk, now=self.now))
        self.assertEqual(self.state(first), State.STOPPING)
        self.assertIsNone(first.attempts.get().finished_at)
        self.step(seconds=30)
        self.assertEqual(self.state(first), State.CANCELLED)
        attempt = first.attempts.get()
        self.assertEqual(attempt.stop_reason, Stop.CANCEL)
        self.assertEqual(attempt.charges.get().used_seconds, 30)

    def test_timeout_failed_and_successful_exits_are_distinct(self):
        timeout = self.job(0, max_minutes=1)
        self.step()
        self.step(seconds=60)
        self.assertEqual(self.state(timeout), State.INTERRUPTED)
        self.assertEqual(timeout.attempts.get().exit_code, 124)
        failed = self.job(0)
        self.step()
        self.step(config=MockConfig(fail_jobs=True))
        self.assertEqual(self.state(failed), State.FAILED)
        done = self.job(0)
        for _ in range(11):
            self.step()
        self.assertEqual(self.state(done), State.DONE)
        self.assertEqual(done.attempts.get().progress_done, 10)
        self.assertEqual(done.result, {"mock": True, "steps": 10})

    def test_lease_fences_other_workers_and_takeover_does_not_restart_job(self):
        job = self.job()
        self.step()
        new_worker = uuid4()
        self.assertFalse(self.step(worker=new_worker))
        self.assertIsNone(job.attempts.get().progress_done)
        self.assertTrue(self.step(seconds=LEASE.seconds, worker=new_worker))
        self.assertFalse(self.step(worker=self.worker))
        self.assertEqual(job.attempts.count(), 1)
        self.assertEqual(job.attempts.get().progress_done, 1)
        self.assertEqual(job.attempts.get().worker_id, new_worker)
        self.assertEqual(TaskCharge.objects.count(), 1)
        release(self.worker)
        self.assertEqual(TaskNode.objects.get().worker_id, new_worker)

    def test_two_gpu_hours_reserve_twice_and_release_unused_budget(self):
        self.quota.monthly_gpu_hours = 2
        self.quota.save()
        first = self.job(2)
        self.step()
        totals = quota_status(self.owner.pk, self.now)
        self.assertEqual((totals["reserved"], totals["available"]), (7200, 0))
        cancel_job(first.pk, now=self.now)
        self.step(seconds=120)
        totals = quota_status(self.owner.pk, self.now)
        self.assertEqual((totals["reserved"], totals["used"], totals["available"]), (0, 240, 6960))

    def test_quota_reservation_limits_parallel_jobs_of_same_user(self):
        self.quota.monthly_gpu_hours = 1
        self.quota.save()
        first, second = self.job(), self.job()
        self.step()
        self.assertEqual(self.state(first), State.RUNNING)
        self.assertEqual(self.state(second), State.QUEUED)
        self.assertIn("GPU-часов", second.wait_reason)

    def test_new_month_allows_work_and_spanning_run_charges_each_month(self):
        self.now = datetime(2026, 12, 31, 20, 59, 29, tzinfo=timezone.utc)
        job = self.job(2, max_minutes=1)
        self.step()
        attempt = job.attempts.get()
        self.assertEqual(list(attempt.charges.order_by("period").values_list("reserved_seconds", flat=True)), [60, 60])
        december = self.now
        self.step(seconds=45)
        cancel_job(job.pk, now=self.now)
        self.step()
        self.assertEqual(month_start(self.now).month, 1)
        self.assertEqual(quota_status(self.owner.pk, december)["used"], 60)
        self.assertEqual(quota_status(self.owner.pk, self.now)["used"], 32)
        self.assertEqual(quota_status(self.owner.pk, self.now)["reserved"], 0)

    def test_port_allocation_is_exclusive_reused_after_exit_and_independent_of_container_port(self):
        config = MockConfig(ports=range(45000, 45001))
        first = self.job(0, container_port=65535, protocol=TaskJob.Protocol.UDP)
        second = self.job(0, container_port=1)
        self.step(config=config)
        self.assertEqual(first.attempts.get().host_port, 45000)
        self.assertEqual(self.state(second), State.QUEUED)
        self.assertIn("порт", second.wait_reason)
        cancel_job(first.pk, now=self.now)
        self.step(config=config)
        self.assertEqual(second.attempts.get().host_port, 45000)

    def test_port_blocked_urgent_job_does_not_evict_background_job(self):
        config = MockConfig(gpu_count=1, ports=range(45000, 45001))
        background = self.job(priority=Priority.BACKGROUND, resumable=True, container_port=80)
        self.step(config=config)
        urgent = self.job(priority=Priority.URGENT, container_port=443)
        self.step(config=config)
        self.assertEqual(self.state(background), State.RUNNING)
        self.assertEqual(self.state(urgent), State.QUEUED)
        self.assertIn("порт", urgent.wait_reason)

    def test_gpu_quota_comes_back_at_moscow_midnight_on_the_first(self):
        self.quota.monthly_gpu_hours = 1
        self.quota.save()
        old = self.job()
        self.now = datetime(2026, 12, 30, 20, tzinfo=timezone.utc)
        self.step()
        first_attempt = old.attempts.get()
        cancel_job(old.pk, now=self.now)
        self.step(seconds=3600)
        self.assertEqual(first_attempt.charges.get().used_seconds, 3600)
        next_job = self.job()
        self.step()
        self.assertEqual(self.state(next_job), State.QUEUED)
        self.now = datetime(2026, 12, 31, 20, 59, 59, tzinfo=timezone.utc)
        self.step()
        self.assertEqual(self.state(next_job), State.RUNNING)
        self.assertEqual(quota_status(self.owner.pk, self.now)["used"], 0)

    def test_failed_device_is_not_reallocated(self):
        first = self.job(2)
        self.step()
        second = self.job(2)
        self.step(config=replace(MockConfig(), unavailable_devices=("mock-1",)))
        self.assertEqual(self.state(first), State.INTERRUPTED)
        self.assertEqual(self.state(second), State.QUEUED)
        self.assertIn("карт", second.wait_reason)

    def test_mock_build_and_failure(self):
        ok = TaskEnvironment.objects.create(name="Python", source="httpx==0.28")
        self.step()
        ok.refresh_from_db()
        self.assertEqual(ok.state, TaskEnvironment.State.READY)
        self.assertTrue(ok.image_id.startswith("mock-"))
        failure = TaskEnvironment.objects.create(name="Failure")
        self.step(config=MockConfig(fail_builds=True))
        failure.refresh_from_db()
        self.assertEqual(failure.state, TaskEnvironment.State.FAILED)
        self.assertEqual(failure.image_id, "")

    def test_management_command_once_uses_the_same_queue(self):
        job = self.job(0)
        call_command("tasks_worker", "--once", "--gpus", "0")
        self.assertEqual(self.state(job), State.RUNNING)


class TaskLogTests(TestCase):
    def test_structured_progress_and_bounded_untrusted_logs(self):
        attempt = TaskAttempt()
        record_log(attempt, 'PROGRESS {"done": 1, "total": 4}')
        self.assertEqual((attempt.progress_done, attempt.progress_total), (1, 4))
        self.assertEqual(attempt.log, "")
        for message in ("PROGRESS not-json", 'PROGRESS {"done": true, "total": 4}', 'PROGRESS {"done": 5, "total": 4}'):
            record_log(attempt, message)
            self.assertIn(message, attempt.log)
        record_log(attempt, "x" * 20_000)
        self.assertEqual(len(attempt.log), 16_384)
        self.assertEqual(attempt.progress_done, 1)
