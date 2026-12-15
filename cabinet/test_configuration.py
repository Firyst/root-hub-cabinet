import base64
import json
from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from .forms import VirtualMachineRequestForm
from .models import VirtualMachine, VirtualMachineChange, VirtualMachineQuota
from .proxmox import ProxmoxError, initialization_state
from .reconfiguration import advance_change

SSH_KEY_BLOB = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
SSH_KEY = "ssh-ed25519 " + base64.b64encode(SSH_KEY_BLOB).decode()


class GuestInitializationTests(SimpleTestCase):
    def test_waits_for_cloud_init_result_and_distinguishes_no_cloud_and_failure(self):
        init = VirtualMachine.Initialization
        now = timezone.now()
        machine = VirtualMachine(initialization=init.PENDING, initialization_started_at=now)
        api = Mock()
        path = "/nodes/pve1/qemu/101"
        api.get.side_effect = ProxmoxError
        self.assertEqual(initialization_state(api, path, machine, "running", now), init.PENDING)
        self.assertEqual(initialization_state(api, path, machine, "running", now + timedelta(minutes=16)), init.UNKNOWN)
        api.get.side_effect = None
        for source, errors, expected in (
            ("DataSourceNoCloud [seed=/dev/sr0]", [], init.READY),
            ("DataSourceNoCloud", ["failed"], init.FAILED),
            ("DataSourceNone", [], init.FAILED),
        ):
            api.get.return_value = {"content": json.dumps({"v1": {"datasource": source, "errors": errors}})}
            self.assertEqual(initialization_state(api, path, machine, "running", now), expected)
        api.get.assert_called_with(path + "/agent/file-read?file=%2Frun%2Fcloud-init%2Fresult.json")

    def test_optional_key_is_cleaned_and_private_keys_are_rejected(self):
        data = {
            "submission_id": uuid4(), "vcpus": 1, "ram_gib": 1, "disk_gib": 16,
            "operating_system": "ubuntu-26.04", "name": "sandbox",
        }
        for raw, expected in (("", ""), (SSH_KEY + " test@example", SSH_KEY)):
            form = VirtualMachineRequestForm({**data, "ssh_public_key": raw})
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.cleaned_data["ssh_public_key"], expected)
        for invalid in ("-----BEGIN OPENSSH PRIVATE KEY-----", "ssh-ed25519 Zm9v", SSH_KEY + "\n" + SSH_KEY):
            self.assertIn("ssh_public_key", VirtualMachineRequestForm({**data, "ssh_public_key": invalid}).errors)


class ConfigurationChangeTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="firyst")
        self.machine = VirtualMachine.objects.create(
            owner=self.owner, name="Sandbox", vmid=105, status="stopped", proxmox_uuid=uuid4(),
            vcpus=2, ram_mib=2048, disk_mib=16384,
        )
        self.client.force_login(self.owner)
        self.url = reverse("cabinet:virtual-machine-change", args=[self.machine.pk])
        self.detail = reverse("cabinet:virtual-machine", args=[self.machine.pk])
        self.data = {"vcpus": 3, "ram_mib": 3072, "disk_mib": 24576}

    def test_confirmation_reserves_only_additional_resources_once(self):
        quota = VirtualMachineQuota.objects.create(owner=self.owner, machine_count=1, vcpus=3, ram_mib=3072, disk_mib=24576)
        overview = reverse("cabinet:section", args=["virtual-machines"])
        confirmation = self.client.post(self.url, self.data)
        self.assertContains(confirmation, "Подтвердить изменение")
        self.assertFalse(VirtualMachineChange.objects.exists())
        result = self.client.post(self.url, {**self.data, "confirmed": "1"})
        self.assertRedirects(result, self.detail)
        self.assertEqual(self.client.post(self.url, {**self.data, "confirmed": "1"}).status_code, 409)
        self.assertEqual(VirtualMachineChange.objects.count(), 1)
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.disk_mib, 16384)
        self.assertContains(self.client.get(overview), "Изменение конфигурации")
        self.assertEqual([row["used"] for row in self.client.get(overview).context["quota_summary"]], [1, 3, 3072, 24576])
        self.assertEqual(self.client.post(reverse("cabinet:virtual-machine-power", args=[self.machine.pk]),
                                         {"action": "start"}).status_code, 409)
        self.assertEqual(quota.machine_count, 1)

    @patch("cabinet.views.refresh_virtual_machines")
    def test_only_disk_is_limited_to_current_size(self, refresh):
        data = {"vcpus": 1, "ram_mib": 1024, "disk_mib": self.machine.disk_mib}
        for page in (self.client.get(self.url), self.client.post(self.url, data)):
            form = page.context["form"]
            self.assertIn('min="16384"', str(form["disk_mib"]))
            for field in ("vcpus", "ram_mib"):
                self.assertIn('min="1"', str(form[field]))
        self.assertRedirects(self.client.post(self.url, {**data, "confirmed": "1"}), self.detail)

    def test_smaller_disk_running_guest_and_expired_quota(self):
        self.assertContains(self.client.post(self.url, {**self.data, "disk_mib": 8192}), "Диск можно только увеличить.")
        self.machine.status = "running"
        self.machine.save(update_fields=["status"])
        response = self.client.post(self.url, {**self.data, "confirmed": "1"})
        self.assertContains(response, "Сначала останови ВМ.", status_code=409)
        self.machine.status = "stopped"
        self.machine.save(update_fields=["status"])
        VirtualMachineQuota.objects.create(owner=self.owner, active_until=timezone.now() - timedelta(days=1))
        self.assertContains(self.client.post(self.url, self.data), "Срок действия квоты истёк.")
        self.assertRedirects(self.client.post(self.url, {
            "vcpus": 1, "ram_mib": 2048, "disk_mib": 16384, "confirmed": "1",
        }), self.detail)

    @patch("cabinet.reconfiguration.ProxmoxClient")
    def test_applies_stopped_configuration_and_reconciles_failed_disk_growth(self, client):
        job = VirtualMachineChange.objects.create(machine=self.machine, owner=self.owner, **self.data)
        api = client.return_value
        path = "/nodes/pve1/qemu/105"
        old = {"cores": 2, "memory": 2048, "scsi0": "local-zfs:vm,size=16G", "smbios1": f"uuid={self.machine.proxmox_uuid}"}
        new = {**old, "cores": 3, "memory": 3072}
        replies = {
            "/cluster/resources?type=vm": [{"node": "pve1", "type": "qemu", "vmid": 105}],
            path + "/status/current": {"status": "stopped"},
        }
        api.get.side_effect = [*replies.values(), old, {"status": "running"},
                               {"status": "stopped", "exitstatus": "ERROR"}, *replies.values(), new]
        api.put.side_effect = [None, "UPID:pve1:resize:"]
        advance_change(self.machine.pk)
        advance_change(self.machine.pk)
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.vcpus, 2)
        self.assertTrue(self.machine.changing_configuration)
        advance_change(self.machine.pk)
        self.machine.refresh_from_db()
        job.refresh_from_db()
        self.assertFalse(job.pending)
        self.assertIn("расширение диска", job.error)
        self.assertEqual((self.machine.vcpus, self.machine.ram_mib, self.machine.disk_mib), (3, 3072, 16384))
        api.put.assert_any_call(path + "/resize", {"disk": "scsi0", "size": "24576M"})
        api.put.assert_any_call(path + "/config", {"sockets": 1, "cores": 3, "vcpus": 3, "memory": 3072, "balloon": 0})

    @patch("cabinet.reconfiguration.ProxmoxClient")
    def test_missing_vm_unblocks_cleanup_after_confirmed_free_id(self, client):
        change = VirtualMachineChange.objects.create(machine=self.machine, owner=self.owner, **self.data)
        client.return_value.get.side_effect = [[], [], "105"]
        advance_change(self.machine.pk)
        change.refresh_from_db()
        self.assertFalse(change.pending)
        self.assertIn("уже удалена", change.error)
        client.return_value.put.assert_not_called()
