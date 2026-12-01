from types import SimpleNamespace

from django.test import TestCase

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
