from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from .deletion import confirm_remote_deletion
from .models import VirtualMachine, VirtualMachineQuota, VirtualMachineRequest
from .proxmox import ProxmoxError


class VirtualMachineDeletionTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="firyst")
        self.machine = VirtualMachine.objects.create(
            owner=self.owner, name="Sandbox", vmid=105, status=VirtualMachine.Status.STOPPED, proxmox_uuid=uuid4(),
        )
        self.url = reverse("cabinet:virtual-machine-delete", args=[self.machine.pk])
        self.detail = reverse("cabinet:virtual-machine", args=[self.machine.pk])
        self.overview = reverse("cabinet:section", args=["virtual-machines"])
        self.confirmation = {"confirmation": "firyst-105"}
        self.client.force_login(self.owner)

    @patch("cabinet.deletion.ProxmoxClient")
    def test_requires_owner_post_csrf_and_exact_confirmation(self, proxmox):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertContains(self.client.get(self.detail), "firyst-105")
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.owner)
        self.assertEqual(csrf_client.post(self.url, self.confirmation).status_code, 403)
        for value in ("", "Firyst-105", "firyst-104", "firyst-105 "):
            response = self.client.post(self.url, {"confirmation": value}, follow=True)
            self.assertContains(response, "Удаление не подтверждено")
        other = get_user_model().objects.create_user(username="other")
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.url, {"confirmation": "other-105"}).status_code, 404)
        proxmox.assert_not_called()

    @patch("cabinet.deletion.ProxmoxClient")
    def test_removes_stale_record_and_releases_quota_only_on_positive_check(self, proxmox):
        api = proxmox.return_value
        VirtualMachineQuota.objects.create(owner=self.owner, machine_count=1)
        VirtualMachineRequest.objects.create(
            owner=self.owner, machine=self.machine, operating_system="ubuntu-26.04", vcpus=1,
            ram_mib=1024, disk_mib=16384, stage=VirtualMachineRequest.Stage.COMPLETE,
        )
        api.get.side_effect = [[], ProxmoxError("Unavailable")]
        self.assertContains(self.client.post(self.url, self.confirmation, follow=True), "не подтвердил удаление")
        self.assertTrue(VirtualMachine.objects.filter(pk=self.machine.pk).exists())

        api.get.side_effect = [[], "105"]
        result = self.client.post(self.url, self.confirmation, follow=True)
        self.assertRedirects(result, self.overview)
        self.assertContains(result, "Запись убрана из кабинета")
        self.assertFalse(VirtualMachine.objects.filter(pk=self.machine.pk).exists())
        self.assertFalse(VirtualMachineRequest.objects.filter(machine=self.machine).exists())
        self.assertEqual(result.context["quota_summary"][0]["used"], 0)
        api.delete.assert_not_called()

    @patch("cabinet.deletion.ProxmoxClient")
    def test_will_not_delete_running_or_replaced_guest(self, proxmox):
        api = proxmox.return_value
        inventory = [{"type": "qemu", "node": "pve1", "vmid": 105}]
        api.get.side_effect = [inventory, {"status": "running"}]
        self.assertContains(self.client.post(self.url, self.confirmation, follow=True), "Сначала останови ВМ")
        api.get.side_effect = [inventory, {"status": "stopped"}, {"smbios1": f"uuid={uuid4()}"}]
        self.assertContains(self.client.post(self.url, self.confirmation, follow=True), "не смог подтвердить")
        api.delete.assert_not_called()

    @patch("cabinet.deletion.read_power_task")
    @patch("cabinet.deletion.ProxmoxClient")
    def test_retains_record_until_remote_task_succeeds(self, proxmox, task_status):
        api = proxmox.return_value
        inventory = [{"type": "qemu", "node": "pve1", "vmid": 105}]
        api.get.side_effect = [
            inventory, {"status": "stopped"}, {"smbios1": f"uuid={self.machine.proxmox_uuid}"},
        ]
        api.delete.return_value = "UPID:pve1:delete:"
        task_status.side_effect = ["pending", "success"]
        self.assertRedirects(self.client.post(self.url, self.confirmation), self.overview)
        self.assertContains(self.client.get(self.overview), "Удаление")
        self.assertRedirects(self.client.post(self.url, self.confirmation), self.overview)
        api.delete.assert_called_once_with("/nodes/pve1/qemu/105")
        confirm_remote_deletion(self.machine.pk)
        self.assertTrue(VirtualMachine.objects.filter(pk=self.machine.pk).exists())
        confirm_remote_deletion(self.machine.pk)
        self.assertFalse(VirtualMachine.objects.filter(pk=self.machine.pk).exists())
