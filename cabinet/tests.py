import uuid
from datetime import timedelta
from urllib.parse import quote
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from .models import VirtualMachine, VirtualMachineQuota, VirtualMachineRequest
from .proxmox import ProxmoxError
from .views import SECTIONS


class CabinetAccessTests(TestCase):
    def test_anonymous_visitors_are_redirected_to_login(self):
        login = reverse("cabinet:login")
        cabinet_pages = [reverse("cabinet:home")]
        cabinet_pages.extend(reverse("cabinet:section", args=[slug]) for slug in SECTIONS)
        for url in cabinet_pages:
            with self.subTest(url=url):
                self.assertRedirects(self.client.get(url), f"{login}?next={url}")

    def test_login_returns_to_the_requested_section(self):
        get_user_model().objects.create_user(
            username="operator", password="local-test-password"
        )
        settings_url = reverse("cabinet:section", args=["settings"])
        response = self.client.post(
            reverse("cabinet:login"),
            {"username": "operator", "password": "local-test-password", "next": settings_url},
            follow=True,
        )
        self.assertRedirects(response, settings_url)
        self.assertContains(response, "operator")

    def test_logout_requires_post_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        user = get_user_model().objects.create_user(username="operator")
        client.force_login(user)
        client.get(reverse("cabinet:home"))
        logout = reverse("cabinet:logout")

        self.assertEqual(client.get(logout).status_code, 405)
        self.assertEqual(client.post(logout).status_code, 403)
        self.assertRedirects(
            client.post(logout, {"csrfmiddlewaretoken": client.cookies["csrftoken"].value}),
            reverse("cabinet:login"),
        )
        self.assertNotIn("_auth_user_id", client.session)


class VirtualMachineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.first_owner = users.create_user(username="first-owner")
        cls.second_owner = users.create_user(username="second-owner")
        cls.first_machine = VirtualMachine.objects.create(
            owner=cls.first_owner, name="Orchid", vmid=101
        )
        cls.second_machine = VirtualMachine.objects.create(
            owner=cls.second_owner, name="Juniper", vmid=102
        )

    def test_each_owner_can_only_list_and_open_their_machines(self):
        list_url = reverse("cabinet:section", args=["virtual-machines"])
        owner_pairs = (
            (self.first_owner, self.first_machine, self.second_machine),
            (self.second_owner, self.second_machine, self.first_machine),
        )
        for owner, own_machine, other_machine in owner_pairs:
            with self.subTest(owner=owner.username):
                self.client.force_login(owner)
                own_url = reverse("cabinet:virtual-machine", args=[own_machine.pk])
                other_url = reverse("cabinet:virtual-machine", args=[other_machine.pk])

                page = self.client.get(list_url)
                self.assertContains(page, own_machine.name)
                self.assertContains(page, f'href="{own_url}"')
                self.assertNotContains(page, other_machine.name)
                self.assertNotContains(page, other_url)
                self.assertContains(self.client.get(own_url), str(own_machine.vmid))
                self.assertEqual(self.client.get(other_url).status_code, 404)

    def test_machine_detail_requires_login(self):
        url = reverse("cabinet:virtual-machine", args=[self.first_machine.pk])
        self.assertRedirects(
            self.client.get(url), f"{reverse('cabinet:login')}?next={url}"
        )

    def test_admin_can_assign_a_machine_and_cannot_reuse_its_vmid(self):
        admin_user = get_user_model().objects.create_superuser(username="vm-admin")
        self.client.force_login(admin_user)
        url = reverse("admin:cabinet_virtualmachine_add")
        response = self.client.post(
            url, {"owner": self.first_owner.pk, "name": "Willow", "vmid": 103}
        )
        self.assertRedirects(response, reverse("admin:cabinet_virtualmachine_changelist"))
        self.assertEqual(VirtualMachine.objects.get(vmid=103).owner, self.first_owner)

        for invalid_vmid in (99, 103, 1_000_000_000):
            with self.subTest(vmid=invalid_vmid):
                response = self.client.post(
                    url, {"owner": self.second_owner.pk, "name": "Maple", "vmid": invalid_vmid}
                )
                self.assertIn("vmid", response.context["adminform"].form.errors)

        self.assertEqual(VirtualMachine.objects.filter(vmid=103).count(), 1)

    def test_admin_metrics_are_shown_on_the_card_and_detail_page(self):
        admin_user = get_user_model().objects.create_superuser(username="metrics-admin")
        self.client.force_login(admin_user)
        edit_url = reverse("admin:cabinet_virtualmachine_change", args=[self.first_machine.pk])
        response = self.client.post(
            edit_url,
            {
                "owner": self.first_owner.pk,
                "name": self.first_machine.name,
                "vmid": self.first_machine.vmid,
                "status": VirtualMachine.Status.RUNNING,
                "vcpus": 2,
                "ram_mib": 2048,
                "disk_mib": 16384,
            },
        )
        self.assertRedirects(response, reverse("admin:cabinet_virtualmachine_changelist"))

        self.client.force_login(self.first_owner)
        for url in (
            reverse("cabinet:section", args=["virtual-machines"]),
            reverse("cabinet:virtual-machine", args=[self.first_machine.pk]),
        ):
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertContains(page, "ID 101")
                self.assertContains(page, "Работает")
                self.assertContains(page, '<dd class="machine-uptime">—</dd>', html=True)
                self.assertContains(page, "Uptime")
        self.assertContains(page, "2 ГиБ")
        self.assertContains(page, "16 ГиБ")

        self.client.force_login(self.second_owner)
        page = self.client.get(reverse("cabinet:section", args=["virtual-machines"]))
        self.assertContains(page, "Неизвестен")
        self.assertNotContains(page, "<time")
        self.assertNotContains(page, "0.00")


class VirtualMachineQuotaTests(TestCase):
    def test_usage_sums_owned_machines_and_marks_partial_totals(self):
        users = get_user_model().objects
        owner = users.create_user(username="quota-owner")
        other = users.create_user(username="other-owner")
        VirtualMachineQuota.objects.create(
            owner=owner, machine_count=1, vcpus=6, ram_mib=1024
        )
        VirtualMachine.objects.create(
            owner=owner, name="Stop", vmid=101, status=VirtualMachine.Status.STOPPED,
            vcpus=4, ram_mib=2048,
        )
        VirtualMachine.objects.create(owner=owner, name="Legacy", vmid=102, vcpus=2)
        VirtualMachine.objects.create(
            owner=other, name="Unrelated", vmid=103, vcpus=48, ram_mib=16384, disk_mib=65536
        )

        self.client.force_login(owner)
        response = self.client.get(reverse("cabinet:section", args=["virtual-machines"]))
        summary = response.context["quota_summary"]
        self.assertEqual(
            [(row["used"], row["limit"], row["incomplete"], row["over_limit"]) for row in summary],
            [
                (2, 1, False, True),
                (6, 6, False, False),
                (2048, 1024, True, True),
                (None, None, True, False),
            ],
        )
        self.assertContains(response, "Данные неполные", count=2)
        self.assertContains(response, "Лимит превышен", count=2)

    def test_admin_sets_independent_limits_from_account_page(self):
        users = get_user_model().objects
        owner = users.create_user(username="quota-owner")
        self.client.force_login(users.create_superuser(username="quota-admin"))
        url = reverse("admin:accounts_user_change", args=[owner.pk])
        response = self.client.post(url, {
            "username": owner.username,
            "is_active": "on",
            "date_joined_0": "2026-12-11",
            "date_joined_1": "12:00",
            "virtual_machine_quota-TOTAL_FORMS": "1",
            "virtual_machine_quota-INITIAL_FORMS": "0",
            "virtual_machine_quota-0-owner": owner.pk,
            "virtual_machine_quota-0-machine_count": "0",
            "virtual_machine_quota-0-vcpus": "8",
            "virtual_machine_quota-0-ram_mib": "16384",
            "virtual_machine_quota-0-disk_mib": "",
            "virtual_machine_quota-0-active_until_0": "2099-12-31",
            "virtual_machine_quota-0-active_until_1": "23:59",
        })
        self.assertRedirects(response, reverse("admin:accounts_user_changelist"))
        quota = VirtualMachineQuota.objects.get(owner=owner)
        self.assertEqual((quota.machine_count, quota.vcpus, quota.ram_mib, quota.disk_mib),
                         (0, 8, 16384, None))

        self.client.force_login(owner)
        response = self.client.get(reverse("cabinet:section", args=["virtual-machines"]))
        count, vcpus, ram, disk = response.context["quota_summary"]
        self.assertEqual([row["used"] for row in (count, vcpus, ram, disk)], [0, 0, 0, 0])
        self.assertEqual(count["limit"], 0)
        self.assertFalse(count["over_limit"])
        self.assertContains(response, "Лимит не задан", count=1)
        self.assertContains(response, "31.12.2099, 23:59 MSK")


class VirtualMachineRequestTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="request-owner")
        self.client.force_login(self.owner)
        self.form_url = reverse("cabinet:virtual-machine-create")
        self.list_url = reverse("cabinet:section", args=["virtual-machines"])
        self.target = self.enterContext(patch("cabinet.views.provision_target", side_effect=lambda _: ("pve1", {102})))

    def request_data(self, **overrides):
        return {
            "submission_id": uuid.uuid4(),
            "vcpus": 1,
            "ram_gib": 1,
            "disk_gib": 16,
            "operating_system": VirtualMachineRequest.OperatingSystem.UBUNTU_2604,
            "name": "Sandbox-1",
            "confirmed": "1",
            **overrides,
        }

    def test_valid_request_is_visible_and_reserves_exactly_one_slot(self):
        VirtualMachineQuota.objects.create(
            owner=self.owner, machine_count=1, vcpus=1, ram_mib=1024, disk_mib=16384
        )
        self.assertContains(self.client.get(self.list_url), f'href="{self.form_url}"')
        self.assertEqual(self.client.get(self.form_url).status_code, 200)
        data = self.request_data()
        confirmation = self.client.post(self.form_url, {**data, "confirmed": ""})
        self.assertContains(confirmation, "Подтвердить создание")
        self.assertFalse(VirtualMachine.objects.exists())
        self.target.assert_not_called()
        issued = self.client.post(self.form_url, data)
        self.assertContains(issued, "Он показывается только один раз")
        self.assertIn("no-store", issued.headers["Cache-Control"])
        password = issued.context["password"]
        self.assertEqual(len(password), 10)

        self.assertRedirects(self.client.post(self.form_url, data), self.list_url)
        request = VirtualMachineRequest.objects.get(owner=self.owner)
        self.assertEqual((request.vcpus, request.ram_mib, request.disk_mib), (1, 1024, 16384))
        self.assertEqual(request.machine.name, "sandbox-1")
        self.assertEqual(request.machine.guest_username, "request-owner")
        self.assertEqual(request.machine.vmid, 101)
        self.assertTrue(request.password_hash.startswith("$6$"))
        self.assertNotIn(password, request.password_hash)

        page = self.client.get(self.list_url)
        self.assertNotContains(page, f'href="{self.form_url}"')
        self.assertContains(page, "sandbox-1")
        self.assertContains(page, "Создание")
        self.assertNotContains(page, password)
        self.assertEqual([item["used"] for item in page.context["quota_summary"]], [1, 1, 1024, 16384])
        self.assertEqual(self.client.get(self.form_url).status_code, 403)
        self.assertContains(self.client.post(self.form_url, self.request_data()), "Недостаточно квоты")
        self.assertEqual(VirtualMachineRequest.objects.count(), 1)

    def test_rejects_form_below_minimum_and_requests_above_remaining_ram(self):
        VirtualMachineQuota.objects.create(owner=self.owner, ram_mib=2048)
        response = self.client.post(self.form_url, self.request_data(vcpus=0, ram_gib=0, disk_gib=15))
        self.assertEqual(set(response.context["form"].errors), {"vcpus", "ram_gib", "disk_gib"})
        self.assertEqual(self.client.get(self.form_url).status_code, 200)
        self.assertContains(
            self.client.post(self.form_url, self.request_data(ram_gib=3)),
            "Недостаточно квоты на ОЗУ",
        )
        self.assertFalse(VirtualMachineRequest.objects.exists())

    def test_incomplete_inventory_blocks_only_configured_resource_limits(self):
        VirtualMachine.objects.create(owner=self.owner, name="Legacy", vmid=101)
        quota = VirtualMachineQuota.objects.create(owner=self.owner, disk_mib=32768)
        page = self.client.get(self.list_url)
        self.assertNotContains(page, f'href="{self.form_url}"')
        self.assertContains(page, "Не удаётся проверить квоту на Диск")
        quota.disk_mib = None
        quota.save()
        self.assertContains(self.client.post(self.form_url, self.request_data()), "ВМ «sandbox-1» создаётся")
        self.assertEqual(VirtualMachineRequest.objects.get().machine.vmid, 103)

    def test_rejects_invalid_names_and_exhausted_id_range(self):
        for name in ("-sandbox", "1sandbox", "sandbox-", "a_b", "песочница", "abcdefghijklmnopq"):
            with self.subTest(name=name):
                response = self.client.post(self.form_url, self.request_data(name=name))
                self.assertIn("name", response.context["form"].errors)
        self.target.side_effect = None
        self.target.return_value = ("pve1", set(range(101, 200)))
        self.assertContains(self.client.post(self.form_url, self.request_data()), "Все VMID от 101 до 199 заняты.")
        self.assertFalse(VirtualMachine.objects.exists())

    def test_removing_a_pending_request_releases_its_reservation(self):
        VirtualMachineQuota.objects.create(owner=self.owner, machine_count=1)
        pending = VirtualMachineRequest.objects.create(
            owner=self.owner, operating_system="debian", vcpus=1, ram_mib=1024, disk_mib=16384,
        )
        self.assertEqual(self.client.get(self.form_url).status_code, 403)

        admin_user = get_user_model().objects.create_superuser(username="request-admin")
        self.client.force_login(admin_user)
        self.assertContains(
            self.client.get(reverse("admin:cabinet_virtualmachinerequest_change", args=[pending.pk])),
            "request-owner",
        )
        self.client.post(
            reverse("admin:cabinet_virtualmachinerequest_delete", args=[pending.pk]),
            {"post": "yes"},
        )

        self.client.force_login(self.owner)
        self.assertFalse(VirtualMachineRequest.objects.filter(pk=pending.pk).exists())
        self.assertEqual(self.client.get(self.form_url).status_code, 200)

    def test_creation_form_shows_remaining_resources_after_reservations(self):
        VirtualMachineQuota.objects.create(
            owner=self.owner, machine_count=4, vcpus=10, ram_mib=8192, disk_mib=65536
        )
        VirtualMachine.objects.create(
            owner=self.owner, name="Existing", vmid=101, vcpus=2, ram_mib=1536, disk_mib=16384
        )
        VirtualMachineRequest.objects.create(
            owner=self.owner, operating_system="debian", vcpus=3, ram_mib=2048, disk_mib=16384
        )

        for response in (
            self.client.get(self.form_url),
            self.client.post(self.form_url, self.request_data(ram_gib=5)),
        ):
            fields = response.context["resource_fields"]
            self.assertEqual([field.field.widget.attrs["max"] for field in fields], [5, 4, 32])
            for available in (5, 4, 32):
                self.assertContains(response, f"Осталось {available}")
        self.assertEqual(VirtualMachineRequest.objects.filter(owner=self.owner).count(), 1)


    def test_expired_quota_blocks_creation_and_renewing_restores_it(self):
        quota = VirtualMachineQuota.objects.create(
            owner=self.owner, active_until=timezone.now() - timedelta(hours=1)
        )
        overview = self.client.get(self.list_url)
        self.assertContains(overview, "Срок истёк")
        self.assertContains(overview, "Срок действия квоты истёк")
        self.assertEqual(self.client.get(self.form_url).status_code, 403)
        self.assertContains(self.client.post(self.form_url, self.request_data()), "Срок действия квоты истёк")
        self.assertFalse(VirtualMachineRequest.objects.exists())

        quota.active_until = timezone.now() + timedelta(hours=1)
        quota.save(update_fields=["active_until"])
        self.assertContains(self.client.post(self.form_url, self.request_data()), "ВМ «sandbox-1» создаётся")


class ProxmoxLiveTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user(username="live-owner")
        other = users.create_user(username="other-live-owner")
        self.machine = VirtualMachine.objects.create(
            owner=self.owner, name="Local name", vmid=100, vcpus=1, ram_mib=1024,
            disk_mib=16384, load_average_1m=2,
        )
        self.other_machine = VirtualMachine.objects.create(owner=other, name="Other", vmid=102)
        self.client.force_login(self.owner)

    def test_updates_only_owned_vm_resources_and_uses_them_for_quota(self):
        VirtualMachineQuota.objects.create(owner=self.owner, vcpus=8)
        replies = {
            "/cluster/resources?type=vm": [
                {"type": "qemu", "vmid": 100, "node": "pve1"},
                {"type": "qemu", "vmid": 102, "node": "pve1"},
            ],
            "/nodes/pve1/qemu/100/status/current": {"status": "running", "qmpstatus": "paused", "uptime": 90060, "cpu": 0.125, "mem": 536870912, "maxmem": 2147483648},
            "/nodes/pve1/qemu/100/config?current=1": {
                "sockets": 2, "cores": 3, "vcpus": 4, "memory": "current=2048",
                "ide0": "file=local:cloudinit,media=cdrom",
                "ide2": "local:iso/install.iso,media=cdrom,size=3G",
                "scsi0": "local:vm-100-disk-0,size=96G",
                "scsi1": "local:vm-100-disk-1,size=512M",
                "unused0": "local:vm-100-disk-2,size=12G",
            },
        }
        with patch("cabinet.proxmox.ProxmoxClient") as client:
            client.return_value.get.side_effect = replies.__getitem__
            response = self.client.get(reverse("cabinet:virtual-machines-live"))
            self.assertEqual(response.context["quota_summary"][1]["used"], 6)
            self.assertEqual(client.return_value.get.call_count, 3)
            self.assertContains(response, "Приостановлена")
            self.assertContains(response, "1 д 1 ч 1 мин")
            self.assertContains(response, "12,5%")
            self.assertContains(response, "25,0%")
            self.assertContains(response, 'class="machine-list-updated"', count=1)
            self.assertContains(response, "(обновлено <time", count=1)
            detail = self.client.get(reverse("cabinet:virtual-machine-live", args=[self.machine.pk]))
            self.assertContains(detail, "(обновлено <time", count=1)
            self.assertNotContains(detail, 'class="machine-list-updated"')
            self.assertEqual(client.return_value.get.call_count, 3)
            self.assertEqual(
                self.client.get(reverse("cabinet:virtual-machine-live", args=[self.other_machine.pk])).status_code,
                404,
            )
        self.machine.refresh_from_db()
        self.other_machine.refresh_from_db()
        self.assertEqual((self.machine.vcpus, self.machine.ram_mib, self.machine.disk_mib), (6, 2048, 98816))
        self.assertEqual((self.machine.owner, self.machine.name, self.machine.load_average_1m),
                         (self.owner, "Local name", 2))
        self.assertEqual(self.machine.uptime_seconds, 90060)
        self.assertEqual((self.machine.cpu_usage_percent, self.machine.ram_usage_percent), (12.5, 25.0))
        self.assertIsNone(self.other_machine.proxmox_synced_at)

    def test_refresh_failure_keeps_previous_resources(self):
        with patch("cabinet.proxmox.ProxmoxClient", side_effect=ProxmoxError):
            response = self.client.get(reverse("cabinet:virtual-machine-live", args=[self.machine.pk]))
        self.assertContains(response, "Показаны последние сохранённые значения")
        self.machine.refresh_from_db()
        self.assertEqual((self.machine.vcpus, self.machine.ram_mib, self.machine.disk_mib), (1, 1024, 16384))
        self.assertIsNone(self.machine.proxmox_synced_at)

    def test_detail_shows_ssh_command_and_guest_agent_addresses(self):
        self.machine.status = VirtualMachine.Status.RUNNING
        self.machine.proxmox_synced_at = timezone.now()
        self.machine.save(update_fields=["status", "proxmox_synced_at"])
        detail = self.client.get(reverse("cabinet:virtual-machine", args=[self.machine.pk]))
        self.assertContains(detail, 'value="ssh -p 41000 user@root-hub.ru"')
        html = detail.content.decode()
        self.assertLess(html.index("<h1>Local name</h1>"), html.index(">К списку ВМ</a>"))

        with patch("cabinet.proxmox.ProxmoxClient") as client:
            client.return_value.get.side_effect = [
                [{"type": "qemu", "vmid": 100, "node": "pve1"}],
                {"result": [
                    {"name": "lo", "ip-addresses": [{"ip-address": "127.0.0.1", "prefix": 8}]},
                    {"name": "ens18", "ip-addresses": [
                        {"ip-address": "192.0.2.100", "prefix": 24},
                        {"ip-address": "2001:db8::1", "prefix": 64},
                    ]},
                ]},
                {"result": [{"mountpoint": "/", "used-bytes": 1073741824, "total-bytes": 2147483648}]},
            ]
            response = self.client.get(reverse("cabinet:virtual-machine-live", args=[self.machine.pk]))
        client.return_value.get.assert_any_call("/nodes/pve1/qemu/100/agent/network-get-interfaces")
        self.assertContains(response, "ens18")
        self.assertContains(response, "192.0.2.100/24")
        self.assertNotContains(response, "2001:db8::1/64")
        self.assertContains(response, "1 ГиБ из 2 ГиБ")
        self.assertNotContains(response, "127.0.0.1")

    def test_console_page_is_scoped_to_vm_owner(self):
        detail = self.client.get(reverse("cabinet:virtual-machine", args=[self.machine.pk]))
        path = reverse("cabinet:virtual-machine-console", args=[self.machine.pk])
        self.assertContains(detail, f'href="{path}"')
        self.assertContains(self.client.get(path), "data-console-screen")
        self.assertEqual(
            self.client.get(reverse("cabinet:virtual-machine-console", args=[self.other_machine.pk])).status_code,
            404,
        )

    def test_history_is_owner_scoped_and_retains_gaps(self):
        url = reverse("cabinet:virtual-machine-statistics", args=[self.machine.pk])
        history = [
            {"time": 1700000000, "cpu": 0.2, "mem": 512, "maxmem": 1024, "netin": 2048},
            {"time": 1700000060},
        ]
        with patch("cabinet.proxmox.ProxmoxClient") as client:
            client.return_value.get.side_effect = [
                [{"vmid": self.machine.vmid, "type": "qemu", "node": "pve1"}],
                history,
            ]
            response = self.client.get(url, {"period": "day"})
            client.return_value.get.assert_called_with(
                f"/nodes/pve1/qemu/{self.machine.vmid}/rrddata?timeframe=day&cf=AVERAGE"
            )
            self.assertEqual(self.client.get(url, {"period": "unsupported"}).status_code, 400)
            foreign = reverse("cabinet:virtual-machine-statistics", args=[self.other_machine.pk])
            self.assertEqual(self.client.get(foreign).status_code, 404)
            self.assertEqual(client.return_value.get.call_count, 2)

        self.assertEqual(response.status_code, 200)
        first, gap = response.json()["points"]
        self.assertEqual((first["cpu"], first["ram"], first["netin"]), (20, 50, 2))
        self.assertIsNone(gap["cpu"])
        self.assertIsNone(gap["diskwrite"])

    def test_only_owner_can_submit_supported_power_command(self):
        url = reverse("cabinet:virtual-machine-power", args=[self.machine.pk])
        foreign = reverse("cabinet:virtual-machine-power", args=[self.other_machine.pk])
        with patch("cabinet.proxmox.ProxmoxClient") as client:
            api = client.return_value
            api.get.return_value = [{"type": "qemu", "vmid": self.machine.vmid, "node": "pve1"}]
            api.post.return_value = "UPID:pve1:00000001:00000001:00000001:qmshutdown:100:service@pve!power:"
            self.assertEqual(self.client.get(url).status_code, 405)
            self.assertEqual(self.client.post(foreign, {"action": "stop"}).status_code, 404)
            self.assertEqual(self.client.post(url, {"action": "reset"}).status_code, 400)
            for action in ("start", "stop", "reboot"):
                VirtualMachine.objects.filter(pk=self.machine.pk).update(power_requested_at=None)
                self.assertRedirects(
                    self.client.post(url, {"action": action}),
                    reverse("cabinet:virtual-machine", args=[self.machine.pk]),
                )
                self.client.post(url, {"action": action})
        self.assertEqual(
            [request.args[0] for request in api.post.call_args_list],
            [f"/nodes/pve1/qemu/{self.machine.vmid}/status/{action}"
             for action in ("start", "shutdown", "reboot")],
        )

    def test_power_dialog_checks_proxmox_task_until_completion(self):
        submit = reverse("cabinet:virtual-machine-power", args=[self.machine.pk])
        status = reverse("cabinet:virtual-machine-power-status", args=[self.machine.pk])
        foreign = reverse("cabinet:virtual-machine-power-status", args=[self.other_machine.pk])
        upid = "UPID:pve1:00000001:00000001:00000001:qmreboot:100:service@pve!power:"
        with patch("cabinet.proxmox.ProxmoxClient") as client:
            api = client.return_value
            api.get.side_effect = [
                [{"type": "qemu", "vmid": self.machine.vmid, "node": "pve1"}],
                {"status": "running"},
                ProxmoxError(),
                {"status": "stopped", "exitstatus": "OK"},
            ]
            api.post.return_value = upid
            response = self.client.post(submit, {"action": "reboot"}, HTTP_ACCEPT="application/json")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["message"], "Proxmox принял команду. Состояние обновится автоматически.")
            self.assertNotIn(upid, response.content.decode())
            task = {"task": response.json()["task"]}
            self.assertEqual(self.client.get(foreign, task).status_code, 404)
            self.assertEqual(self.client.get(status, {"task": upid}).status_code, 409)
            repeat = self.client.post(submit, {"action": "reboot"}, HTTP_ACCEPT="application/json")
            self.assertEqual(repeat.status_code, 409)

            self.assertEqual(self.client.get(status, task).json(), {"state": "pending"})
            self.assertEqual(self.client.get(status, task).status_code, 502)
            VirtualMachine.objects.filter(pk=self.machine.pk).update(proxmox_synced_at=timezone.now())
            expected = {"state": "success", "message": "ВМ перезагружена."}
            self.assertEqual(self.client.get(status, task).json(), expected)
            self.machine.refresh_from_db()
            self.assertIsNone(self.machine.proxmox_synced_at)
            self.assertEqual(self.client.get(status, task).json(), expected)
            api.get.assert_called_with(f"/nodes/pve1/tasks/{quote(upid, safe='')}/status")
            self.assertEqual(api.get.call_count, 4)
            api.post.assert_called_once_with(f"/nodes/pve1/qemu/{self.machine.vmid}/status/reboot")

    def test_power_task_reports_failure_and_rejects_replaced_receipt(self):
        submit = reverse("cabinet:virtual-machine-power", args=[self.machine.pk])
        status = reverse("cabinet:virtual-machine-power-status", args=[self.machine.pk])
        upid = "UPID:pve1:00000001:00000001:00000001:qmshutdown:100:service@pve!power:"
        with patch("cabinet.views.send_power_command", return_value=upid):
            response = self.client.post(submit, {"action": "stop"}, HTTP_ACCEPT="application/json")
        task = {"task": response.json()["task"]}
        with patch("cabinet.proxmox.ProxmoxClient") as client:
            client.return_value.get.return_value = {"status": "stopped", "exitstatus": "internal details"}
            response = self.client.get(status, task)
        self.assertEqual(response.json()["state"], "failed")
        self.assertNotContains(response, "internal details")
        VirtualMachine.objects.filter(pk=self.machine.pk).update(
            power_requested_at=timezone.now() - timedelta(seconds=11),
        )
        with patch("cabinet.views.send_power_command", return_value=upid):
            response = self.client.post(submit, {"action": "stop"}, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 202)
        with patch("cabinet.views.read_power_task") as check:
            self.assertEqual(self.client.get(status, task).status_code, 409)
        check.assert_not_called()

    def test_quota_expiry_is_shown_in_live_information(self):
        VirtualMachineQuota.objects.create(owner=self.owner, active_until=timezone.now() + timedelta(days=1))
        response = self.client.get(reverse("cabinet:virtual-machine", args=[self.machine.pk]))
        html = response.content.decode()
        first_info = html.split('id="vm-info-title"', 1)[1]
        self.assertLess(first_info.index("Квота до"), first_info.index("vCPU"))
        self.assertIn("<time datetime=", first_info)
