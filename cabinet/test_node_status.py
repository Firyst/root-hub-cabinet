from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from .proxmox import ProxmoxError


class NodeStatusTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.page = reverse("cabinet:node-status")
        self.metrics = reverse("cabinet:node-metrics")
        self.history = reverse("cabinet:node-history")

    def login(self):
        self.client.force_login(
            get_user_model().objects.create_user(username="ordinary-user"))

    @patch("cabinet.node_status.ProxmoxClient")
    def test_dashboard_and_metric_endpoints_require_login(self, proxmox):
        for url in (self.page, self.metrics, self.history):
            with self.subTest(url=url):
                self.assertRedirects(self.client.get(
                    url), f"{reverse('cabinet:login')}?next={url}")
        proxmox.assert_not_called()

    @patch("cabinet.node_status.ProxmoxClient")
    def test_overview_shares_cache_and_uses_safe_aggregate_fields(self, proxmox):
        api = proxmox.return_value
        api.get.side_effect = [
            {"uptime": 90060, "cpu": 0.034, "cpuinfo": {"cpus": 12, "model": "PRIVATE-Cpu"},
             "memory": {"used": 8 * 1024**3, "total": 16 * 1024**3},
             "loadavg": ["0.11", "0.82", "0.94"], "pveversion": "PRIVATE-Version"},
            {"used": 101 * 1024**3, "total": 200 *
                1024**3, "content": "PRIVATE-Storage"},
        ]
        self.login()
        full = self.client.get(self.page)
        self.assertContains(full, f'href="{self.page}" aria-current="page"')
        live = self.client.get(self.metrics)
        for response in (full, live):
            self.assertContains(response, "Активно")
            self.assertContains(response, "1 д 1 ч 1 мин")
            self.assertContains(response, "50,5%")
            self.assertNotContains(response, "PRIVATE-")
        self.assertEqual(api.get.call_count, 2)

        cache.delete("node:server01:status")
        api.get.side_effect = ProxmoxError
        stale = self.client.get(self.metrics)
        self.assertContains(stale, "Нет ответа от Proxmox")
        self.assertContains(stale, "Последние данные")
        self.assertContains(stale, "50,5%")
        self.assertContains(self.client.get(self.metrics), "50,5%")
        self.assertEqual(api.get.call_count, 3)

    @patch("cabinet.node_status.ProxmoxClient")
    def test_history_returns_only_expected_series_and_validates_period(self, proxmox):
        self.login()
        api = proxmox.return_value
        api.get.return_value = [
            {"time": 1700000060},
            {"time": 1700000000, "cpu": 0.25, "memused": 3, "memtotal": 4, "rootused": 1, "roottotal": 4,
             "netin": 2048, "netout": -1, "hostname": "PRIVATE"},
        ]
        self.assertEqual(self.client.get(
            self.history, {"period": "raw"}).status_code, 400)
        response = self.client.get(
            self.history, {"period": "day", "node": "other"})
        api.get.assert_called_once_with(
            "/nodes/server01/rrddata?timeframe=day&cf=AVERAGE")
        self.assertEqual(response.json(), {"stale": False, "points": [
            {"time": 1700000000, "cpu": 25, "ram": 75,
                "diskspace": 25, "netin": 2, "netout": None},
            {"time": 1700000060, "cpu": None, "ram": None,
                "diskspace": None, "netin": None, "netout": None},
        ]})
