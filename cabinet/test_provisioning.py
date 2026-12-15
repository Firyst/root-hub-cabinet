from unittest.mock import Mock, patch
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.test import TestCase

from .models import VirtualMachine, VirtualMachineRequest
from .provisioning import ProvisionError, Stage, advance_provisioning, provision_target


class ProvisioningTests(TestCase):
    @patch("cabinet.provisioning.ProxmoxClient")
    def test_template_and_storage_preflight(self, client):
        api = client.return_value
        vm = {"type": "qemu", "vmid": 888, "node": "pve1", "status": "stopped"}
        config = {"scsi0": "local-zfs:vm-888-disk-0,size=16G", "ide0": "local:vm-888-cloudinit,media=cdrom"}
        api.get.side_effect = [[vm], config]
        with self.assertRaisesMessage(ProvisionError, "не помечена"):
            provision_target(16384)
        api.get.side_effect = [
            [vm, {"type": "lxc", "vmid": 101}],
            {**config, "tags": "root-hub-ready"}, {"active": 1, "enabled": 1},
        ]
        self.assertEqual(provision_target(16384), ("pve1", {888, 101}))

        path = "/sdn/zones/localnetwork/vmbr100"
        bridge_config = {**config, "tags": "root-hub-ready", "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr100"}
        replies = [[vm], bridge_config, {"active": 1, "enabled": 1}]
        api.get.side_effect = [*replies, {path: {}}]
        with self.assertRaisesMessage(ProvisionError, f"нет права SDN.Use на {path}"):
            provision_target(16384)
        api.get.side_effect = [*replies, {path: {"SDN.Use": 1}}]
        self.assertEqual(provision_target(16384), ("pve1", {888}))

    def setUp(self):
        owner = get_user_model().objects.create_user(username="firyst")
        self.machine = VirtualMachine.objects.create(
            owner=owner, name="sandbox", vmid=104, guest_username="firyst",
            status=VirtualMachine.Status.CREATING, vcpus=2, ram_mib=2048, disk_mib=32768,
        )
        self.job = VirtualMachineRequest.objects.create(
            machine=self.machine, owner=owner, stage=Stage.QUEUED, node="server01",
            operating_system="ubuntu-26.04", password_hash="$6$example",
            vcpus=2, ram_mib=2048, disk_mib=32768,
        )

    @patch("cabinet.provisioning.ProxmoxClient")
    def test_waits_for_each_proxmox_task_before_moving_on(self, client):
        api = client.return_value
        self.job.ssh_public_key = "ssh-ed25519 AAAA"
        self.job.save(update_fields=["ssh_public_key"])
        api.post.side_effect = ["UPID:server01:clone:", "UPID:server01:start:"]
        api.put.side_effect = [None, "UPID:server01:resize:"]
        ok = {"status": "stopped", "exitstatus": "OK"}
        api.get.side_effect = [
            {"status": "running"}, ok,
            {"scsi0": "local-zfs:vm-104-disk-0,size=16G"}, ok, ok,
        ]

        for stage in (Stage.CLONING, Stage.CLONING, Stage.CONFIGURE, Stage.RESIZING,
                      Stage.START, Stage.STARTING, Stage.COMPLETE):
            advance_provisioning(self.job.pk)
            self.job.refresh_from_db()
            self.machine.refresh_from_db()
            self.assertEqual(self.job.stage, stage)
            if stage != Stage.COMPLETE:
                self.assertEqual(self.machine.status, VirtualMachine.Status.CREATING)

        api.post.assert_any_call("/nodes/server01/qemu/888/clone", {
            "newid": 104, "name": "vm-sandbox", "full": 1, "storage": "local-zfs",
        })
        api.put.assert_any_call("/nodes/server01/qemu/104/config", {
            "sockets": 1, "cores": 2, "vcpus": 2, "memory": 2048, "balloon": 0, "onboot": 1,
            "ciuser": "firyst", "cipassword": "$6$example", "ipconfig0": "ip=192.168.100.104/24,gw=192.168.100.1",
            "boot": "order=scsi0", "sshkeys": quote(self.job.ssh_public_key, safe=""),
        })
        api.put.assert_any_call("/nodes/server01/qemu/104/resize", {"disk": "scsi0", "size": "32768M"})
        api.post.assert_called_with("/nodes/server01/qemu/104/status/start")
        self.assertEqual(self.machine.status, VirtualMachine.Status.RUNNING)
        self.assertEqual(self.machine.initialization, VirtualMachine.Initialization.PENDING)
        self.assertEqual(self.job.password_hash, "")

    def test_failed_clone_never_configures_or_starts_guest(self):
        api = Mock()
        api.post.return_value = "UPID:server01:clone:"
        api.get.return_value = {"status": "stopped", "exitstatus": "ERROR"}
        with patch("cabinet.provisioning.ProxmoxClient", return_value=api), self.assertLogs("cabinet.provisioning"):
            advance_provisioning(self.job.pk)
            advance_provisioning(self.job.pk)
            advance_provisioning(self.job.pk)
        self.machine.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual(self.machine.status, VirtualMachine.Status.CREATE_FAILED)
        self.assertEqual(self.job.password_hash, "")
        api.put.assert_not_called()
        api.post.assert_called_once()
