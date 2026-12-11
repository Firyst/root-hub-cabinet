from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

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
