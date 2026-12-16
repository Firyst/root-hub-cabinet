import hashlib
import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from compute import agent
from .compute_api import record
from .task_models import ComputeNode, TaskNode

TOKEN = "test" * 16
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()


@override_settings(COMPUTE_TOKENS={"core": DIGEST, "next": "0" * 64})
class ComputeTests(TestCase):
    def setUp(self):
        self.url = reverse("cabinet:compute-heartbeat", args=["core"])
        self.live = reverse("cabinet:tasks-live")
        self.data = {
            "uptime": 90000, "cpus": 16, "cpu_percent": 0, "load": [1, 2, 3],
            "ram_total_mib": 78000, "ram_free_mib": 5000,
            "disks": [{"name": "system", "used_gib": 1, "total_gib": 256}],
            "gpus": [{"id": "0000:01:00.0", "name": "Radeon VII", "usage": 0,
                      "total_mib": 16368, "used_mib": 10, "power": 21, "core_mhz": 805,
                      "memory_mhz": 350, "edge": 28, "hotspot": 30, "hbm": None}],
        }

    def send(self, data, token=TOKEN, url=None):
        return self.client.post(url or self.url, json.dumps(data), content_type="application/json",
                                HTTP_AUTHORIZATION="Bearer " + token).status_code

    def test_registration_auth_and_isolation(self):
        self.assertEqual(self.send(self.data, "wrong"), 401)
        self.assertEqual(self.send(self.data, url=reverse("cabinet:compute-heartbeat", args=["next"])), 401)
        with self.settings(COMPUTE_TOKENS={}):
            self.assertEqual(self.send(self.data), 404)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertFalse(ComputeNode.objects.exists())
        self.assertEqual(self.send(self.data), 204)
        self.assertEqual(ComputeNode.objects.get().metrics, self.data)
        self.assertFalse(TaskNode.objects.exists())

    def test_reject_invalid_reports(self):
        self.assertEqual(self.send(self.data), 204)
        card = self.data["gpus"][0]
        for bad in (None, [], {"load": []}, {"load": [1, 2, float("nan")]}, {"cpu_percent": True},
                    {"gpus": [card, card]}, {"gpus": [card | {"usage": 101}]}, {"ram_free_mib": 99000},
                    {"gpus": [card | {"id": "x" * 40000}]}, {"disks": []}, {"mock": True}):
            self.assertEqual(self.send(self.data | bad if isinstance(bad, dict) else bad), 400)
        self.assertEqual(ComputeNode.objects.get().metrics, self.data)

    def test_live_dashboard_and_timeout(self):
        self.assertEqual(self.client.get(self.live).status_code, 302)
        self.client.force_login(get_user_model().objects.create_user("alice"))
        self.assertContains(self.client.get(self.live), "Ожидаем первый отчёт", count=2)
        self.send(self.data)
        page = self.client.get(reverse("cabinet:tasks"))
        for text in ("Radeon VII", "28 / 30 / — °C", "Воркер на связи", "Диск не подключён", "compute-bars"):
            self.assertContains(page, text)
        self.assertNotContains(page, DIGEST)
        ComputeNode.objects.update(updated_at=timezone.now() - timedelta(seconds=16))
        self.assertContains(self.client.get(self.live), "Последние данные")
        self.send(self.data)
        self.assertContains(self.client.get(self.live), "Воркер на связи")

    def test_history_retention(self):
        now = timezone.now()
        for minutes in (61, 2, 0, 0):
            with patch("cabinet.compute_api.timezone.now", return_value=now - timedelta(minutes=minutes)):
                record("core", self.data)
        self.assertEqual(len(ComputeNode.objects.get().history), 2)

    def test_agent_endpoint_and_disks(self):
        with patch.dict(os.environ, COMPUTE_NODE="core", COMPUTE_TOKEN=TOKEN, COMPUTE_URL="https://root-hub.ru"), \
             patch.object(sys, "argv", ["agent", "--once"]), patch.object(agent.time, "sleep"), \
             patch.object(agent, "build_opener") as build, patch.object(agent.os.path, "ismount", side_effect=lambda p: p == "/"), \
             patch.object(agent, "cards", return_value=[]):
            client = build.return_value
            client.open.return_value.__enter__.return_value.status = 204
            agent.main()
            request = client.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://root-hub.ru" + self.url)
            self.assertEqual(request.headers["Authorization"], "Bearer " + TOKEN)
            self.assertEqual(len(json.loads(request.data)["disks"]), 1)
            self.assertEqual(self.send(json.loads(request.data)), 204)

    def test_optional_sensors_and_units(self):
        with TemporaryDirectory() as tmp:
            device = Path(tmp) / "0000:01:00.0"
            render = Path(tmp) / "renderD128"
            render.mkdir()
            (render / "device").symlink_to(device)
            hw = device / "hwmon/hwmon2"
            hw.mkdir(parents=True)
            (device / "vendor").write_text("0x1002")
            (hw / "temp2_label").write_text("junction")
            (hw / "temp2_input").write_text("37500")
            (hw / "power1_input").write_text("22000000")
            (hw / "freq1_input").write_text("805000000")
            card, = agent.cards(Path(tmp))
            self.assertEqual((card["hotspot"], card["power"], card["core_mhz"]), (37.5, 22, 805))
            self.assertIsNone(card["edge"])
            self.assertEqual(self.send(self.data | {"gpus": [card]}), 204)
