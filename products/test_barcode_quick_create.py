from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from businesses.models import Business
from products.models import Category, Product


class BarcodeQuickCreateTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="barcode-quick@smartbiz.test",
            password="StrongPassword1!",
            first_name="Barcode",
            last_name="Owner",
            role="OWNER",
        )
        self.business = Business.objects.create(
            name="Quick Scan Shop",
            email="quickscan@smartbiz.test",
            phone_number="+254700999888",
            created_by=self.owner,
        )
        self.owner.business = self.business
        self.owner.save(update_fields=["business"])
        self.category = Category.objects.create(business=self.business, name="Beverages")

    def test_quick_create_by_barcode_and_duplicate_identification(self):
        self.client.force_login(self.owner)
        resp = self.client.post(
            reverse("products:api_quick_create"),
            {
                "barcode": "600999888777",
                "name": "Mineral Water 500ml",
                "category_id": str(self.category.id),
                "selling_price": "50.00",
                "purchase_price": "30.00",
                "current_stock": "24",
            },
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertEqual(data["name"], "Mineral Water 500ml")
        self.assertEqual(data["category_name"], "Beverages")
        self.assertEqual(data["current_stock"], 24)

        product = Product.objects.get(business=self.business, barcode="600999888777")
        self.assertEqual(product.category, self.category)

        # Duplicate barcode returns 409 with existing product
        dup_resp = self.client.post(
            reverse("products:api_quick_create"),
            {
                "barcode": "600999888777",
                "name": "Duplicate Water",
                "selling_price": "50.00",
                "current_stock": "5",
            },
        )
        self.assertEqual(dup_resp.status_code, 409)

        # Lookup returns minimum identification details
        lookup = self.client.get(reverse("products:api_barcode"), {"barcode": "600999888777"})
        self.assertEqual(lookup.status_code, 200)
        self.assertEqual(lookup.json()["name"], "Mineral Water 500ml")

    def test_products_list_includes_live_camera_scanner_modal(self):
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("products:list"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "live-barcode-modal")
        self.assertContains(resp, "barcode-scanner.js")
        self.assertContains(resp, "data-not-found-message")
        self.assertContains(resp, 'id="sc-stock" name="current_stock" class="input-field mt-1 w-full" min="0" value="0"', html=False)
