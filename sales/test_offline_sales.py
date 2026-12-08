import json
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from businesses.models import Business, BusinessBranch, BusinessSettings
from inventory.models import InventoryAlert
from products.models import Product
from sales.models import Sale
from sales.offline_sales import OfflineSaleError, sync_one_offline_sale


class OfflineRetailSalesTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Offline Retail Test",
            business_type="RETAIL",
            email="offline-retail@example.com",
            phone_number="0700000000",
        )
        self.user = User.objects.create_user(
            email="offline-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.product = Product.objects.create(
            business=self.business,
            name="Offline Test Product",
            sku="OFFLINE-001",
            selling_price=100,
            current_stock=1,
            created_by=self.user,
        )

    def payload(self, *, product=None, quantity=1, **overrides):
        product = product or self.product
        data = {
            "client_sale_id": str(uuid4()),
            "device_id": "DEV12345678",
            "receipt_number": f"OFF-DEV12345678-{uuid4().hex[:6].upper()}",
            "created_at": timezone.now().isoformat(),
            "cashier_id": str(self.user.pk),
            "branch_id": None,
            "customer_id": None,
            "customer_name": "",
            "payment_method": "CASH",
            "payment_reference": "",
            "discount": "0",
            "expected_total": str(100 * quantity),
            "lines": [{
                "product_id": str(product.pk),
                "quantity": quantity,
                "unit_price": "100",
            }],
        }
        data.update(overrides)
        return data

    def test_duplicate_submission_is_idempotent(self):
        payload = self.payload()
        payload["lines"][0]["unit_price"] = "90"
        first = sync_one_offline_sale(user=self.user, business=self.business, payload=payload)
        second = sync_one_offline_sale(user=self.user, business=self.business, payload=payload)

        self.assertEqual(first["status"], "created")
        self.assertEqual(second["status"], "duplicate")
        self.assertTrue(second["total_mismatch"])
        self.assertTrue(second["price_mismatches"])
        self.assertEqual(Sale.objects.filter(business=self.business).count(), 1)

    def test_negative_stock_is_accepted_and_alerted_and_price_is_flagged(self):
        BusinessSettings.objects.create(
            business=self.business,
            allow_out_of_stock_sales=True,
        )
        payload = self.payload(quantity=2, expected_total="160")
        payload["lines"][0]["unit_price"] = "80"

        result = sync_one_offline_sale(user=self.user, business=self.business, payload=payload)

        self.assertEqual(result["status"], "created")
        updated_product = self.product.__class__.objects.get(pk=self.product.pk)
        self.assertEqual(updated_product.current_stock, -1)
        self.assertEqual(updated_product.status, "OUT_OF_STOCK")
        self.assertTrue(result["price_mismatches"])
        self.assertTrue(InventoryAlert.objects.filter(
            business=self.business,
            product=self.product,
            message__icontains="Stock discrepancy after offline sync",
        ).exists())
        sale = Sale.objects.get(client_sale_id=payload["client_sale_id"])
        self.assertTrue(sale.metadata["offline_sync"]["price_mismatches"])
        self.assertEqual(sale.tax, 0)

    def test_out_of_stock_offline_sale_is_blocked_by_default(self):
        payload = self.payload(quantity=2, expected_total="200")

        with self.assertRaisesMessage(OfflineSaleError, "unit(s) of Offline Test Product are in stock"):
            sync_one_offline_sale(user=self.user, business=self.business, payload=payload)

    def test_offline_tax_uses_business_settings(self):
        self.product.is_taxable = True
        self.product.save(update_fields=["is_taxable"])
        BusinessSettings.objects.create(
            business=self.business,
            vat_registered=True,
            tax_rate=16,
            tax_inclusive=False,
        )

        result = sync_one_offline_sale(
            user=self.user,
            business=self.business,
            payload=self.payload(expected_total="116"),
        )

        sale = Sale.objects.get(pk=result["sale_id"])
        self.assertEqual(sale.tax, 16)
        self.assertEqual(sale.total, 116)

    def test_batch_keeps_valid_sale_when_another_sale_fails(self):
        valid = self.payload()
        invalid = self.payload()
        invalid["lines"][0]["product_id"] = str(uuid4())
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("sales:offline_sync"),
            data=json.dumps({"sales": [valid, invalid]}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        results = response.json()["results"]
        self.assertEqual([item["status"] for item in results], ["created", "failed"])
        self.assertEqual(Sale.objects.filter(business=self.business).count(), 1)

    def test_branch_from_another_business_is_rejected(self):
        other_business = Business.objects.create(
            name="Different Retail Business",
            business_type="RETAIL",
            email="different-retail@example.com",
            phone_number="0700000001",
        )
        branch = BusinessBranch.objects.create(
            business=other_business,
            name="Other branch",
            address="Main Road",
            city="Nairobi",
            county="Nairobi",
            phone_number="0700000002",
        )
        payload = self.payload(branch_id=str(branch.pk))

        with self.assertRaisesMessage(OfflineSaleError, "not active in this business"):
            sync_one_offline_sale(user=self.user, business=self.business, payload=payload)

    def test_sync_endpoint_rejects_user_without_sale_permission(self):
        accountant = User.objects.create_user(
            email="offline-accountant@example.com",
            password="test-password",
            role="ACCOUNTANT",
            business=self.business,
        )
        self.client.force_login(accountant)

        response = self.client.post(
            reverse("sales:offline_sync"),
            data=json.dumps({"sales": [self.payload()]}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 403)

    def test_catalog_is_tenant_scoped_and_not_cached(self):
        other_business = Business.objects.create(
            name="Other Retail Catalog",
            business_type="RETAIL",
            email="other-catalog@example.com",
            phone_number="0700000003",
        )
        other_user = User.objects.create_user(
            email="other-catalog-owner@example.com",
            password="test-password",
            role="OWNER",
            business=other_business,
        )
        Product.objects.create(
            business=other_business,
            name="Private Other Product",
            sku="PRIVATE-001",
            selling_price=50,
            current_stock=3,
            created_by=other_user,
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse("sales:offline_catalog"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        product_names = [product["name"] for product in response.json()["products"]]
        self.assertIn(self.product.name, product_names)
        self.assertNotIn("Private Other Product", product_names)

    def test_worker_is_served_for_sales_scope(self):
        response = self.client.get(reverse("sales:offline_worker"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/javascript")
        self.assertEqual(response["Service-Worker-Allowed"], "/sales/")
        self.assertIn(b"offline-sales-", response.content)
        self.assertIn(b"barcode-detector/polyfill-3.2.5.js", response.content)
        self.assertIn(b"zxing-reader-3.1.8.wasm", response.content)

    def test_retail_pos_renders_offline_checkout_panel(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("sales:create"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-offline-sales-panel')
        self.assertContains(response, 'data-offline-checkout')
        self.assertContains(response, 'View pending sales')

    def test_synced_offline_sale_invoice_renders(self):
        result = sync_one_offline_sale(
            user=self.user,
            business=self.business,
            payload=self.payload(),
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse(
            "sales:invoice_pdf",
            kwargs={"sale_id": result["sale_id"]},
        ))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
