from types import SimpleNamespace

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from .models import Business, BusinessSettings
from .capabilities import (
    dashboard_capabilities_for_business,
    dashboard_profile_for_business,
    resolve_business_configuration,
    sale_template_for_business,
)


class RetailConfigurationTests(TestCase):
    def test_business_uses_retail_sale_template(self):
        business = SimpleNamespace(
            business_type="RETAIL",
            enabled_capabilities=["inventory", "customer_credit"],
        )

        template = sale_template_for_business(business)

        self.assertEqual(template["id"], "retail")
        self.assertEqual(template["item_label"], "Products")
        self.assertIn("payment", template["sections"])
        self.assertEqual(template["business_type"], "RETAIL")

    def test_selected_capabilities_drive_dashboard_cards(self):
        business = SimpleNamespace(
            business_type="RETAIL",
            enabled_capabilities=["inventory", "unknown"],
        )

        cards = dashboard_capabilities_for_business(business)

        self.assertEqual([card["id"] for card in cards], ["inventory"])
        self.assertEqual(cards[0]["label"], "Inventory & stock")

    def test_configuration_outputs_retail_dashboard_and_sales(self):
        business = SimpleNamespace(
            business_type="RETAIL",
            enabled_capabilities=["customer_credit"],
        )

        configuration = resolve_business_configuration(business)

        self.assertEqual(configuration["sale_template"]["id"], "retail")
        self.assertEqual(configuration["dashboard_capabilities"][0]["id"], "customer_credit")
        self.assertEqual(configuration["navigation"][0]["label"], "Dashboard")
        self.assertEqual(dashboard_profile_for_business(business)["id"], "retail")


class BusinessSettingsWorkspaceTests(TestCase):
    def test_manager_is_limited_to_allowed_settings_sections(self):
        business = Business.objects.create(
            name="Manager Shop",
            business_type="RETAIL",
            email="manager-shop@example.com",
            phone_number="0700000050",
        )
        manager = User.objects.create_user(
            email="manager-settings@example.com",
            password="test",
            role="MANAGER",
            business=business,
        )
        self.client.force_login(manager)

        response = self.client.get(reverse("businesses:settings"), {"section": "payments"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["section"], "sales")
        denied = self.client.post(reverse("businesses:settings_save"), {
            "section": "payments",
            "accepted_payment_methods": ["CASH"],
            "default_credit_period_days": "14",
            "default_credit_limit": "1000",
        })
        self.assertEqual(denied.status_code, 403)

    def test_payment_settings_save_is_scoped_to_the_owner_business(self):
        first_business = Business.objects.create(
            name="First Settings Shop",
            business_type="RETAIL",
            email="first-settings@example.com",
            phone_number="0700000051",
        )
        other_business = Business.objects.create(
            name="Other Settings Shop",
            business_type="RETAIL",
            email="other-settings@example.com",
            phone_number="0700000052",
        )
        owner = User.objects.create_user(
            email="first-owner-settings@example.com",
            password="test",
            role="OWNER",
            business=first_business,
        )
        first_settings = BusinessSettings.objects.create(
            business=first_business,
            accepted_payment_methods=["CASH"],
        )
        other_settings = BusinessSettings.objects.create(
            business=other_business,
            accepted_payment_methods=["M-PESA"],
            default_credit_period_days=30,
            default_credit_limit=5000,
        )
        self.client.force_login(owner)

        response = self.client.post(reverse("businesses:settings_save"), {
            "section": "payments",
            "accepted_payment_methods": ["CASH", "CARD"],
            "default_credit_period_days": "14",
            "default_credit_limit": "1200",
        })

        self.assertEqual(response.status_code, 302)
        first_settings.refresh_from_db()
        other_settings.refresh_from_db()
        self.assertEqual(first_settings.accepted_payment_methods, ["CASH", "CARD"])
        self.assertEqual(first_settings.default_credit_period_days, 14)
        self.assertEqual(first_settings.default_credit_limit, 1200)
        self.assertEqual(other_settings.accepted_payment_methods, ["M-PESA"])
        self.assertEqual(other_settings.default_credit_period_days, 30)
        self.assertEqual(other_settings.default_credit_limit, 5000)
