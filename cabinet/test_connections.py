from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, SimpleTestCase, override_settings
from django.urls import reverse

from compute import runtime, relay
from host_agent import routes
from . import task_connections
from .task_models import TaskConnection, TaskJob, TaskEnvironment
from .task_scheduler import cancel_job, finish_attempt
from .task_runtime import claim_cpu
from .models import VirtualMachine, VMRoute
from .test_routes import AUTH, TOKEN
import hashlib


@override_settings(TASK_COMPUTE_UUID=str(uuid4()), HOST_ROUTES_DIGEST=hashlib.sha256(TOKEN.encode()).hexdigest())
class ConnectionsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("test")
        self.client.force_login(self.user)
        env = TaskEnvironment.objects.create(name="test", image_id="sha256:"+"a"*64, state="ready")
        self.form = dict(environment=env.pk, name="test", gpu_count=0, vcpus=1, ram_mib=512, max_minutes=1,
                         priority=1, kind=["tcp","https"], address=["41011","demo.root-hub.ru"], target=["22","8888"])
        self.url = reverse("cabinet:task-create")
        self.api = reverse("cabinet:host-routes")
        self.free = self.enterContext(patch("cabinet.task_connections.free_ports", return_value=set(runtime.PORTS)))

    def post(self, **kw):
        return self.client.post(self.url, self.form | kw)

    def test_queue_ownership_and_cancel(self):
        self.assertEqual(self.post().status_code, 302)
        job = TaskJob.objects.get()
        self.assertContains(self.client.get(reverse("cabinet:task-detail", args=[job.pk])), "root-hub.ru:41011")
        self.assertEqual(self.client.get(self.api, **AUTH).json()["routes"], [])
        self.assertContains(self.post(address=["41011","other"]), "уже занят")
        self.assertContains(self.post(address=["41012","DEMO"]), "уже занят")
        self.assertEqual(TaskJob.objects.count(), 1)
        self.assertEqual(TaskConnection.objects.count(), 2)
        cancel_job(job.pk)
        self.assertEqual(self.post().status_code, 302)

    def test_internal_port_is_reserved_without_a_domain(self):
        job = TaskJob.objects.create(owner=self.user, environment=TaskEnvironment.objects.get(name="test"),
                                     image_id="sha256:" + "a" * 64, name="Server")
        task_connections.reserve(job, [(task_connections.INTERNAL, 8095)], set(runtime.PORTS))
        link = job.connections.get()
        self.assertEqual((link.host_port, link.target, link.domain, link.internal), (21000, 8095, "", True))
        self.assertEqual(self.client.get(self.api, **AUTH).json()["routes"], [])
        detail = self.client.get(reverse("cabinet:task-detail", args=[job.pk]))
        self.assertContains(detail, "внутренний порт 21000")
        self.assertNotContains(detail, "root-hub.ru:")
        self.assertContains(detail, "Зарезервировано")
        TaskConnection.objects.update(status="active")
        self.assertContains(self.client.get(reverse("cabinet:task-detail", args=[job.pk])), "Доступен на Compute")

    def test_https_removal_waits_for_nginx(self):
        self.post()
        job = TaskJob.objects.get()
        claim_cpu(uuid4(), "compute", dict(cpus=2, ram_total_mib=2048, ram_free_mib=2048, load=[0]), .7)
        job.connections.update(status="pending")
        row, = self.client.get(self.api, **AUTH).json()["routes"]
        self.assertIn("192.168.100.101:21000", routes.server(row))
        finish_attempt(job.attempts.get(), job.created_at, "done", "ok", 0)
        removal, = self.client.get(self.api, **AUTH).json()["routes"]
        self.assertTrue(removal["remove"])
        self.client.post(self.api, {row["revision"]:"active"}, content_type="application/json", **AUTH)
        self.assertContains(self.post(), "уже занят")
        self.client.post(self.api, {removal["revision"]:"removed"}, content_type="application/json", **AUTH)
        self.assertEqual(self.post().status_code, 302)

    def test_vm_conflicts_both_ways(self):
        vm = VirtualMachine.objects.create(owner=self.user, name="test", vmid=105, proxmox_uuid=uuid4())
        url = reverse("cabinet:vm-domain", args=[vm.pk])
        self.post()
        self.client.post(url, dict(action="save", name="demo", port="8080"))
        self.assertFalse(VMRoute.objects.exists())
        self.client.post(url, dict(action="save", name="other", port="8080"))
        self.assertContains(self.post(address=["41012","other"]), "уже занят")

    def test_custom_hypervisor_reservations(self):
        self.client.post(self.api, {"_reserved": ["demo"]}, content_type="application/json", **AUTH)
        self.assertContains(self.post(), "уже занят")
        self.assertFalse(TaskJob.objects.exists())

    def test_full_and_invalid(self):
        for values in (dict(address=["41010","demo"]),dict(address=["41020","demo"]),
                       dict(address=["41019","api"]), dict(target=["0","80"]),dict(target=["1","65536"]),
                       dict(kind=["tcp"]),dict(kind=["tcp"]*6,address=["41011"]*6,target=["22"]*6),
                       dict(kind=["tcp","tcp"],address=["41012","41012"])):
            self.assertEqual(self.post(**values).status_code, 200)
        self.assertFalse(TaskJob.objects.exists())
        self.free.return_value = {21000}
        self.assertContains(self.post(), "уже занят")
        self.free.return_value = set(runtime.PORTS)
        self.assertEqual(self.post(kind=["tcp"]*5,address=list(range(41011,41016)),target=[22]*5).status_code,302)


class PortPolicyTests(SimpleTestCase):
    def test_fixed_network(self):
        base = ["--network=pasta:-4,--no-map-gw", "--dns=1.1.1.1", "--dns=9.9.9.9",
                "--dns-search=.", "--no-hosts", "--http-proxy=false"]
        self.assertEqual(runtime.network([]), base)
        self.assertEqual(runtime.network(None), base)
        self.assertEqual(runtime.network([[41011, 22]]),
                         base + ["--sysctl=net.ipv4.ip_unprivileged_port_start=0", "--publish", "127.0.0.1:41011:22/tcp"])
        for bad in ([[41010,22]],[[21000,0]],[[21000,True]],[[41011,1]]*2,[[41011+i,1] for i in range(6)]):
            with self.assertRaises(ValueError):
                runtime.network(bad)

    def test_podman_range(self):
        uid = str(uuid4())
        row = {"Labels":{relay.LABEL:uid}, "Names":["root-hub-task-"+uid],
               "Ports":[dict(host_ip="127.0.0.1", protocol="tcp", host_port=41010, range=3)]}
        self.assertEqual(relay.bindings([row]), {41011:uid,41012:uid})
        row["Ports"][0]["host_ip"]="0.0.0.0"
        self.assertEqual(relay.bindings([row]), {})

    @patch("compute.runtime.Path.read_bytes", return_value=b"rules")
    @patch("compute.runtime.subprocess.run")
    def test_firewall_verification(self, check, read):
        check.return_value.returncode = 0
        check.return_value.stdout = b"rules"
        self.assertTrue(runtime.egress_ready())
        check.return_value.stdout = b"changed"
        self.assertFalse(runtime.egress_ready())
        read.side_effect = FileNotFoundError
        with patch.object(runtime, "run") as podman:
            for action in ("create", "start"):
                result = runtime.execute(dict(id=str(uuid4()), action=action))
                self.assertNotEqual(result["returncode"], 0)
            podman.assert_not_called()
