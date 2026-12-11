from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from .models import VirtualMachine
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
                "load_average_1m": "0",
                "load_average_5m": "1.25",
                "active_until_0": "2026-12-31",
                "active_until_1": "23:59",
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
                self.assertContains(page, "Запущена")
                self.assertContains(page, "0.00 / 1.25 / —")
                self.assertContains(page, "31.12.2026, 23:59 MSK")

        self.client.force_login(self.second_owner)
        page = self.client.get(reverse("cabinet:section", args=["virtual-machines"]))
        self.assertContains(page, "Неизвестен")
        self.assertNotContains(page, "<time")
        self.assertNotContains(page, "0.00")
