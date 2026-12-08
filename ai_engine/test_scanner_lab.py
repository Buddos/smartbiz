from django.test import TestCase
from django.urls import reverse

from accounts.models import User


class ScannerLabAccessTests(TestCase):
    def test_platform_admin_can_open_lab_without_a_business(self):
        admin = User.objects.create_user(
            email="scanner-admin@example.com",
            password="test",
            role="ADMIN",
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("ai_engine:scanner_lab"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Image files stay in this browser")
        self.assertContains(response, 'data-mode="scanner-lab"')
        self.assertContains(response, "zxing-reader-3.1.8.wasm")
        self.assertContains(response, "data-photo-input")
        self.assertContains(response, "data-lab-result")

    def test_business_user_cannot_open_platform_scanner_lab(self):
        user = User.objects.create_user(
            email="scanner-owner@example.com",
            password="test",
            role="OWNER",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("ai_engine:scanner_lab"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("dashboard"))
