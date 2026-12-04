from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from businesses.models import Business
from products.models import Product, Category
from sales.models import Sale, SaleItem
from .models import InventoryTransaction, StockCount, StockCountItem, InventoryAlert


class StockCountPageTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Stock Count Shop",
            business_type="RETAIL",
            email="stock-counts@example.com",
            phone_number="0700000000",
        )
        self.user = User.objects.create_user(
            email="stock-count-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.client.force_login(self.user)

    def test_stock_count_page_renders(self):
        response = self.client.get(reverse("inventory:stock_counts"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Stock Counts")


class InventoryExperienceTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Inventory Retail",
            business_type="RETAIL",
            email="inventory-retail@example.com",
        )
        self.owner = User.objects.create_user(
            email="inventory-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.staff = User.objects.create_user(
            email="inventory-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        self.category = Category.objects.create(
            business=self.business,
            name="Food",
        )
        self.sugar = Product.objects.create(
            business=self.business,
            name="Kabras Sugar",
            sku="SUGAR-001",
            category=self.category,
            purchase_price=172,
            selling_price=195,
            current_stock=6,
            reorder_level=20,
            reorder_quantity=60,
            created_by=self.owner,
        )

    def test_stock_levels_and_role_visibility(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("inventory:dashboard"), {"tab": "levels"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Stock value")
        self.assertContains(response, "Kabras Sugar")

        self.client.force_login(self.staff)
        response = self.client.get(reverse("inventory:dashboard"), {"tab": "levels"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Kabras Sugar")
        self.assertNotContains(response, "Stock value")
        self.assertContains(response, "Add stock")

    def test_staff_large_adjustment_requires_owner_approval_and_trails_pending(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("inventory:adjustment"),
            {
                "product": str(self.sugar.id),
                "adjustment_type": "add",
                "quantity": "21",
                "reason": "Correction",
            },
        )
        self.assertEqual(response.status_code, 302)
        pending = InventoryTransaction.objects.get(
            business=self.business,
            product=self.sugar,
        )
        self.assertEqual(pending.status, "PENDING")
        self.sugar.refresh_from_db()
        self.assertEqual(self.sugar.current_stock, 6)

    def test_stock_count_variance_applies_exactly_and_requires_manager(self):
        count = StockCount.objects.create(
            business=self.business,
            count_date=timezone.localdate(),
            status="IN_PROGRESS",
            created_by=self.owner,
        )
        item = StockCountItem.objects.create(
            stock_count=count,
            product=self.sugar,
            expected_quantity=6,
            counted_quantity=4,
            unit_cost=self.sugar.purchase_price,
        )
        self.assertEqual(item.difference, -2)

        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("inventory:stock_count_complete", args=[count.id])
        )
        self.assertEqual(response.status_code, 403)

        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("inventory:stock_count_complete", args=[count.id])
        )
        self.assertEqual(response.status_code, 302)
        self.sugar.refresh_from_db()
        count.refresh_from_db()
        self.assertEqual(self.sugar.current_stock, 4)
        self.assertEqual(count.difference_total, -344)
        movement = InventoryTransaction.objects.get(
            business=self.business,
            product=self.sugar,
            reference_number=count.count_number,
        )
        self.assertEqual(movement.previous_stock, 6)
        self.assertEqual(movement.new_stock, 4)

    def test_inventory_tenant_isolation(self):
        other_business = Business.objects.create(
            name="Private Inventory",
            business_type="RETAIL",
            email="private-inventory@example.com",
        )
        other_owner = User.objects.create_user(
            email="private-inventory-owner@example.com",
            password="test-password",
            role="OWNER",
            business=other_business,
        )
        private_product = Product.objects.create(
            business=other_business,
            name="Private Sugar",
            sku="PRIVATE-SUGAR",
            purchase_price=10,
            selling_price=15,
            current_stock=10,
            created_by=other_owner,
        )
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("inventory:dashboard"),
            {"tab": "levels", "q": "Private"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Private Sugar")
