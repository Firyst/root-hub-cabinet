import os
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .task_models import TaskNode


class MockWorkerApiTests(TestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.url = reverse("cabinet:task-worker-poll")
        self.worker = uuid4()

    def poll(self, **kwargs):
        payload = {"action": "tick", "worker": str(self.worker), "configuration": {"gpu_count": 2}} | kwargs
        return self.client.post(
            self.url, payload, content_type="application/json", headers={"Authorization": "Bearer worker-key"},
        )

    @override_settings(TASKS_WORKER_TOKEN="")
    def test_endpoint_is_opt_in(self):
        self.assertEqual(self.poll().status_code, 404)

    @override_settings(TASKS_WORKER_TOKEN="worker-key")
    def test_service_auth_and_payload_validation(self):
        response = self.client.post(self.url, {}, content_type="application/json")
        self.assertEqual(response.status_code, 401)
        for payload in (
            {"action": "unknown"}, {"worker": "invalid"}, {"configuration": {"cpus": 0}},
            {"configuration": {"gpu_count": True}}, {"configuration": {"load": "invalid"}},
            {"configuration": {"unavailable_devices": ["mock-0"]}},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.poll(**payload).status_code, 400)
        self.assertFalse(TaskNode.objects.exists())

    @override_settings(TASKS_WORKER_TOKEN="worker-key")
    def test_remote_worker_lease_and_release(self):
        self.assertEqual(self.poll().json(), {"accepted": True})
        self.assertEqual(self.poll(worker=str(uuid4())).json(), {"accepted": False})
        self.assertEqual(self.poll(action="release").json(), {"ok": True})
        replacement = uuid4()
        self.assertEqual(self.poll(worker=str(replacement)).json(), {"accepted": True})
        self.assertEqual(TaskNode.objects.get().worker_id, replacement)

    @patch.dict(os.environ, {"TASKS_WORKER_TOKEN": "worker-key"})
    @patch("cabinet.management.commands.tasks_worker.remote_poll")
    def test_command_can_drive_remote_worker_without_a_local_node(self, remote_poll):
        url = "http://localhost:8000/cabinet/tasks/worker/poll/"
        call_command("tasks_worker", "--once", "--api-url", url)
        commands = [item.args[-1] for item in remote_poll.call_args_list]
        self.assertEqual([item["action"] for item in commands], ["tick", "release"])
        self.assertEqual(commands[0]["worker"], commands[1]["worker"])
        self.assertFalse(TaskNode.objects.exists())
