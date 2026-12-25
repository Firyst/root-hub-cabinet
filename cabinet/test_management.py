from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Invitation

from .invitations import token_digest
from .models import VirtualMachine, VirtualMachineQuota


class ManagementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(username="manager")
        cls.staff = get_user_model().objects.create_user(username="staff", is_staff=True)
        cls.owner = get_user_model().objects.create_user(username="owner")
        cls.vm = VirtualMachine.objects.create(
            owner=cls.owner, name="Sandbox", vmid=105, guest_username="old-login",
        )

    def setUp(self):
        self.management = reverse("cabinet:management")
        self.create = reverse("cabinet:invite-create")
        self.accept = reverse("cabinet:invitation-accept")
        self.password = "offline-test-invite-Password73"
        self.invite_data = {
            "username": "friend", "expires_days": 7, "quota_days": 30, "machine_count": 1,
            "vcpus": 2, "ram_gib": 4, "disk_gib": 32,
        }

    def new_invite(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.create, self.invite_data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        link = response.context["invite_url"]
        token = link.split("#", 1)[1]
        invite = Invitation.objects.get(account__username="friend")
        self.assertEqual(invite.token_hash, token_digest(token))
        return invite, token

    def activation(self, token, password=None):
        password = self.password if password is None else password
        return {"token": token, "activate": "1", "new_password1": password, "new_password2": password}

    def test_only_superusers_can_manage_accounts(self):
        account_url = reverse("cabinet:manage-account", args=[self.owner.pk])
        gpu_power_url = reverse("cabinet:gpu-power")
        for url in (self.management, self.create, account_url):
            self.assertRedirects(self.client.get(url), f"{reverse('cabinet:login')}?next={url}")
        self.assertRedirects(self.client.post(gpu_power_url, {"watts": "150"}),
                             f"{reverse('cabinet:login')}?next={gpu_power_url}")
        for user in (self.owner, self.staff):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(reverse("cabinet:home")), '>Управление</a>')
            for url in (self.management, self.create, account_url):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url, self.invite_data).status_code, 403)
            self.assertEqual(self.client.post(gpu_power_url, {"watts": "150"}).status_code, 403)
        self.assertFalse(Invitation.objects.exists())

    def test_assigns_vm_before_activation_and_activates_once(self):
        invite, token = self.new_invite()
        account = invite.account
        self.assertFalse(account.is_active)
        self.assertFalse(account.has_usable_password())
        self.assertFalse(Client().login(username=account.username, password=self.password))

        detail = reverse("cabinet:manage-account", args=[account.pk])
        self.assertContains(self.client.get(detail), "Ожидает активации")
        self.assertRedirects(self.client.post(detail, {"action": "transfer", "machine": self.vm.pk}), detail)
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.owner, account)
        self.assertEqual(self.vm.guest_username, "old-login")
        old_owner = Client()
        old_owner.force_login(self.owner)
        vm_detail = reverse("cabinet:virtual-machine", args=[self.vm.pk])
        self.assertEqual(old_owner.get(vm_detail).status_code, 404)

        guest = Client()
        preview = guest.post(self.accept, {"token": token})
        self.assertContains(preview, "friend")
        self.assertEqual(preview.headers["Referrer-Policy"], "same-origin")
        self.assertContains(guest.post(self.accept, self.activation(token, "123")), "пароль", status_code=200)
        account.refresh_from_db()
        self.assertFalse(account.is_active)
        self.assertContains(guest.post(self.accept, self.activation(token), follow=True), "Аккаунт активирован")
        self.assertTrue(guest.login(username="friend", password=self.password))
        self.assertEqual(guest.get(vm_detail).status_code, 200)

        invite.refresh_from_db()
        quota = VirtualMachineQuota.objects.get(owner=account)
        self.assertEqual(quota.active_until, invite.accepted_at + timedelta(days=30))
        self.assertEqual((quota.machine_count, quota.vcpus, quota.ram_mib, quota.disk_mib), (1, 2, 4096, 32768))
        self.assertIsNone(invite.token_hash)
        self.assertContains(guest.post(self.accept, self.activation(token, "different-password-73")), "недоступно")
        account.refresh_from_db()
        self.assertTrue(account.check_password(self.password))

    def test_expired_revoked_and_reissued_links(self):
        invite, old_token = self.new_invite()
        detail = reverse("cabinet:manage-account", args=[invite.account_id])
        guest = Client()
        Invitation.objects.filter(pk=invite.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertContains(guest.post(self.accept, self.activation(old_token)), "недоступно")
        new_token = self.client.post(detail, {"action": "reissue"}).context["invite_url"].split("#", 1)[1]
        self.assertNotEqual(new_token, old_token)
        self.assertContains(guest.post(self.accept, self.activation(old_token)), "недоступно")
        self.assertContains(guest.post(self.accept, {"token": new_token}), "friend")
        self.assertRedirects(self.client.post(detail, {"action": "revoke"}), detail)
        self.assertContains(guest.post(self.accept, self.activation(new_token)), "недоступно")
        invite.account.refresh_from_db()
        self.assertFalse(invite.account.is_active)

    def test_quota_can_be_edited_and_busy_vm_cannot_be_transferred(self):
        invite, _ = self.new_invite()
        account = invite.account
        detail = reverse("cabinet:manage-account", args=[account.pk])
        self.assertRedirects(self.client.post(detail, {
            "action": "quota", "machine_count": 2, "vcpus": 6, "ram_mib": 8192, "disk_mib": 65536,
            "active_until": "2099-12-31T15:30",
        }), detail)
        self.assertEqual(VirtualMachineQuota.objects.get(owner=account).ram_mib, 8192)
        VirtualMachine.objects.filter(pk=self.vm.pk).update(status=VirtualMachine.Status.CREATING)
        self.assertContains(self.client.post(detail, {"action": "transfer", "machine": self.vm.pk}),
                            "Дождись завершения")
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.owner, self.owner)

    def test_invite_and_activation_require_csrf_and_unique_login(self):
        secured = Client(enforce_csrf_checks=True)
        secured.force_login(self.admin)
        self.assertEqual(secured.post(self.create, self.invite_data).status_code, 403)
        invite, token = self.new_invite()
        for name in ("Admin", "1friend", "team friend", "root"):
            response = self.client.post(self.create, {**self.invite_data, "username": name})
            self.assertIn("username", response.context["form"].errors)
        self.assertContains(self.client.post(self.create, self.invite_data), "Этот логин уже занят")
        self.assertEqual(Invitation.objects.count(), 1)
        self.assertEqual(secured.post(self.accept, self.activation(token)).status_code, 403)
        self.assertFalse(invite.account.is_active)

    @override_settings(VOLUME_COMPUTE_HOST="192.168.100.101")
    def test_admin_gpu_power_control(self):
        gpu_power_url = reverse("cabinet:gpu-power")
        status = {
            "configured": 150,
            "cards": [{"pci": "0000:03:00.0", "watts": 150}, {"pci": "0000:04:00.0", "watts": 150}],
            "min": 50, "max": 200, "step": 10,
        }
        self.client.force_login(self.admin)
        with patch("cabinet.management_views.ComputeEngine.request", return_value=status) as req:
            response = self.client.get(self.management)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Мощность GPU")
            self.assertContains(response, "0000:03:00.0: 150 Вт")
            self.assertContains(response, '<option value="50">50 Вт</option>')
            self.assertContains(response, '<option value="200">200 Вт</option>')
            self.assertContains(response, '<option value="150" selected>150 Вт</option>')
            req.assert_called_once_with("gpu_power")

        with patch("cabinet.management_views.ComputeEngine.request", return_value={"returncode": 0}) as req:
            response = self.client.post(gpu_power_url, {"watts": "180"})
            self.assertRedirects(response, self.management, fetch_redirect_response=False)
            req.assert_called_once_with("set_gpu_power", watts=180)

        with patch("cabinet.management_views.ComputeEngine.request") as req:
            for bad in ("40", "155", "210", "abc"):
                response = self.client.post(gpu_power_url, {"watts": bad})
                self.assertRedirects(response, self.management, fetch_redirect_response=False)
            req.assert_not_called()

        secured = Client(enforce_csrf_checks=True)
        secured.force_login(self.admin)
        self.assertEqual(secured.post(gpu_power_url, {"watts": "150"}).status_code, 403)
