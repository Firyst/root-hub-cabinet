import hashlib
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from host_agent import routes
from .models import VMRoute, VirtualMachine

TOKEN = "routes" * 10
AUTH = {"HTTP_AUTHORIZATION": "Bearer " + TOKEN}


@override_settings(HOST_ROUTES_DIGEST=hashlib.sha256(TOKEN.encode()).hexdigest())
class RouteTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("alice")
        self.vm = VirtualMachine.objects.create(owner=self.owner, name="test", vmid=105, proxmox_uuid=uuid4())
        self.url = reverse("cabinet:vm-domain", args=[self.vm.pk])
        self.detail = reverse("cabinet:virtual-machine", args=[self.vm.pk])
        self.api = reverse("cabinet:host-routes")
        self.client.force_login(self.owner)
        self.data = {"action": "save", "name": "lab-3", "port": "8080"}

    def test_access(self):
        self.assertContains(self.client.get(self.detail), "Настроить домен")
        self.assertEqual(self.client.get(self.api).status_code, 401)
        with self.settings(HOST_ROUTES_DIGEST=""):
            self.assertNotContains(self.client.get(self.detail), "Настроить домен")
            self.assertEqual(self.client.get(self.api, **AUTH).status_code, 404)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(self.url, self.data).status_code, 403)
        self.client.force_login(get_user_model().objects.create_user("other"))
        self.assertEqual(self.client.post(self.url, self.data).status_code, 404)
        self.assertFalse(VMRoute.objects.exists())

    def test_validation_and_unique_name(self):
        for field, values in (("name", ["api", "a.b", "-bad", "bad-", "a\n", "я", "x"*64, "xn--a"]),
                              ("port", ["", "-1", "0", "65536", "12.5", " 80", "８０"])):
            for value in values:
                self.client.post(self.url, self.data | {field: value})
                self.assertFalse(VMRoute.objects.exists())
        self.client.post(self.url, self.data)
        vm = VirtualMachine.objects.create(owner=self.owner, name="next", vmid=106, proxmox_uuid=uuid4())
        self.client.post(reverse("cabinet:vm-domain", args=[vm.pk]), self.data)
        self.assertEqual(VMRoute.objects.count(), 1)

    def report(self, revision, state):
        return self.client.post(self.api, {revision: state}, content_type="application/json", **AUTH)

    @patch("cabinet.views.request_remote_deletion")
    def test_lifecycle(self, delete):
        self.client.post(self.url, self.data)
        row, = self.client.get(self.api, **AUTH).json()["routes"]
        self.assertEqual(row["uuid"], str(self.vm.proxmox_uuid))
        self.assertEqual(self.report(row["revision"], "active").status_code, 204)
        self.assertContains(self.client.get(self.detail), "https://lab-3.root-hub.ru/")
        self.client.post(self.url, self.data | {"revision": row["revision"], "port": 65535})
        route = VMRoute.objects.get()
        self.assertEqual(route.port, 65535)
        self.client.post(self.url, {"action": "remove", "revision": str(route.revision)})
        self.client.post(reverse("cabinet:virtual-machine-delete", args=[self.vm.pk]), {"confirmation": "alice-105"})
        delete.assert_not_called()
        self.report(row["revision"], "removed")
        route.refresh_from_db()
        self.assertTrue(route.remove)
        self.report(str(route.revision), "removed")
        self.assertFalse(VMRoute.objects.exists())


class HostTests(SimpleTestCase):
    def setUp(self):
        self.row = {"name": "lab", "port": 443, "vmid": 105, "uuid": str(uuid4()),
                    "revision": str(uuid4()), "remove": False}

    def test_closed_grammar(self):
        for bad in ({"name": "www"}, {"name": "hello\n"}, {"name": "*.x"}, {"name": "a;"},
                    {"port": True}, {"port": "80"}, {"vmid": 100}, {"vmid": 101}, {"vmid": 200},
                    {"uuid": "invalid"}, {"extra": "value"}, {"remove": 0}):
            with self.assertRaises(ValueError):
                routes.server(self.row | bad)
        with self.assertRaises(ValueError):
            routes.parse(json.dumps({"routes": [self.row, self.row]}))
        body = routes.server(self.row)
        self.assertIn("proxy_pass http://192.168.100.105:443;", body)
        self.assertIn("proxy_set_header Upgrade", body)

    def test_identity(self):
        line = "smbios1: uuid=" + self.row["uuid"]
        with patch.object(Path, "read_text", return_value=line):
            self.assertTrue(routes.matches(self.row))
        with patch.object(Path, "read_text", return_value="name: vm\n[old]\n" + line):
            self.assertFalse(routes.matches(self.row))

    def test_rollback_and_noop(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(routes, "CONF", Path(tmp)/"routes.conf"), \
                patch.object(routes, "running", return_value=True), patch.object(routes.subprocess, "run") as run:
            routes.CONF.write_bytes(b"previous")
            run.return_value.returncode = 1
            run.return_value.stderr = b""
            with self.assertRaises(RuntimeError):
                routes.apply([self.row])
            self.assertEqual(routes.CONF.read_bytes(), b"previous")
            run.return_value.returncode = 0
            routes.apply([self.row])
            run.reset_mock()
            routes.apply([self.row])
            run.assert_not_called()

    def test_cache_rechecks_local_identity_when_cabinet_is_down(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(routes, "CACHE", Path(tmp)/"verified.json"), \
                patch.object(routes, "RESERVED_FILE", Path(tmp)/"reserved"), patch.object(routes, "apply") as apply, \
                patch.object(routes, "matches") as matches, patch.object(routes, "exchange") as exchange:
            routes.RESERVED_FILE.write_text("private")
            other = self.row | {"name": "private", "revision": str(uuid4())}
            exchange.return_value = json.dumps({"routes": [self.row, other]}).encode()
            matches.return_value = True
            routes.reconcile()
            apply.assert_called_with([self.row])
            self.assertEqual(json.loads(exchange.call_args.args[0])[other["revision"]], "blocked")
            exchange.return_value = b"invalid"
            with patch("sys.stderr"):
                routes.reconcile()
                apply.assert_called_with([self.row])
                matches.return_value = False
                routes.reconcile()
                apply.assert_called_with([])
                self.assertEqual(routes.parse(routes.CACHE.read_bytes()), [])

    def test_unconfirmed_reload_restores_config(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(routes, "CONF", Path(tmp)/"routes.conf"), \
                patch.object(routes, "running", return_value=False), patch.object(routes.subprocess, "run") as run, \
                patch.object(routes.time, "sleep"):
            routes.CONF.write_bytes(b"old")
            run.return_value.returncode = 0
            run.return_value.stderr = b""
            with self.assertRaises(RuntimeError):
                routes.apply([self.row])
            self.assertEqual(routes.CONF.read_bytes(), b"old")
            self.assertEqual(run.call_count, 3)
