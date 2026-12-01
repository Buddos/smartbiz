from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from ai_engine.models import AIInsight
from analytics.models import BusinessInsight
from businesses.models import Business
from inventory.models import InventoryAlert
from products.models import Product


class DashboardRoutingTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Retail Dashboard Shop",
            business_type="RETAIL",
            email="retail-dashboard@example.com",
        )
        self.owner = User.objects.create_user(
            email="retail-dashboard-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.client.force_login(self.owner)

    def test_dashboard_routes_to_retail_dashboard(self):
        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "retail/dashboard.html")

    def test_dashboard_shows_saved_insights_and_inventory_alerts(self):
        product = Product.objects.create(
            business=self.business,
            name="Notification stock",
            sku="NOTIFY-001",
            created_by=self.owner,
        )
        BusinessInsight.objects.create(
            business=self.business,
            insight_type="RISK",
            title="Sales are declining",
            description="Sales are lower than the previous period.",
        )
        InventoryAlert.objects.create(
            business=self.business,
            product=product,
            alert_type="LOW_STOCK",
            message="Only two units remain.",
        )
        AIInsight.objects.create(
            business=self.business,
            insight_type="SALES",
            title="Sales are improving",
            observation="Sales increased this week.",
            interpretation="Keep the promotion running.",
        )

        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sales are declining")
        self.assertContains(response, "Only two units remain.")
        self.assertContains(response, "Sales are improving")

    @patch("analytics.views.run_intelligence_pipeline", return_value=[])
    def test_generate_insights_uses_ai_engine(self, run_pipeline):
        response = self.client.post(reverse("analytics:generate_insights"))

        self.assertRedirects(response, reverse("analytics:dashboard"))
        run_pipeline.assert_called_once_with(self.business)

    def test_business_admin_dashboard_is_available_to_owner(self):
        response = self.client.get(reverse("business_admin"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Business control center")

    def test_business_admin_dashboard_rejects_non_owners(self):
        manager = User.objects.create_user(
            email="retail-manager@example.com",
            password="test-password",
            role="MANAGER",
            business=self.business,
        )
        self.client.force_login(manager)

        response = self.client.get(reverse("business_admin"))

        self.assertEqual(response.status_code, 403)
