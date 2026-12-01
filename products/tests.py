from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from businesses.models import Business

from .forms import ProductForm
from .models import Product






class BarcodeLookupAndValidationTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Barcode Retail",
            business_type="RETAIL",
            email="barcode-owner@example.com",
            phone_number="0700000010",
        )
        self.owner = User.objects.create_user(
            email="barcode-owner-user@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.product = Product.objects.create(
            business=self.business,
            name="Tea",
            sku="TEA-001",
            barcode="600100000001",
            selling_price=125,
            current_stock=8,
            created_by=self.owner,
        )
        self.client.force_login(self.owner)

    def test_barcode_api_returns_minimum_fields_and_does_not_leak_other_business_products(self):
        other_business = Business.objects.create(
            name="Other Barcode Shop",
            business_type="RETAIL",
            email="other-barcode@example.com",
            phone_number="0700000011",
        )
        Product.objects.create(
            business=other_business,
            name="Private Tea",
            sku="PRIVATE-TEA",
            barcode="600100000002",
        )

        own_response = self.client.get(
            reverse("products:api_barcode"),
            {"barcode": self.product.barcode},
        )
        other_response = self.client.get(
            reverse("products:api_barcode"),
            {"barcode": "600100000002"},
        )
        unknown_response = self.client.get(
            reverse("products:api_barcode"),
            {"barcode": "600100000099"},
        )

        self.assertEqual(own_response.status_code, 200)
        self.assertEqual(
            set(own_response.json()),
            {"id", "name", "selling_price", "current_stock"},
        )
        self.assertEqual(own_response.json()["name"], "Tea")
        self.assertEqual(other_response.status_code, 404)
        self.assertEqual(other_response.json()["error"], "Product not found")
        self.assertEqual(unknown_response.status_code, 404)
        self.assertEqual(unknown_response.json()["error"], "Product not found")

    def test_duplicate_barcode_is_rejected_with_existing_product_reference(self):
        duplicate = ProductForm(
            data={
                "name": "Tea Box",
                "sku": "TEA-002",
                "barcode": self.product.barcode,
                "purchase_price": "100.00",
                "selling_price": "150.00",
                "unit": "PCS",
                "current_stock": "0",
                "minimum_stock": "0",
                "reorder_level": "5",
                "reorder_quantity": "10",
                "is_active": "on",
                "is_taxable": "on",
            },
            business=self.business,
        )

        self.assertFalse(duplicate.is_valid())
        self.assertEqual(duplicate.duplicate_barcode_product, self.product)
        self.assertIn("already assigned", str(duplicate.errors["barcode"]))

        other_business = Business.objects.create(
            name="Second Barcode Shop",
            business_type="RETAIL",
            email="second-barcode@example.com",
            phone_number="0700000012",
        )
        allowed = ProductForm(
            data={
                "name": "Tea Box",
                "sku": "TEA-002",
                "barcode": self.product.barcode,
                "purchase_price": "100.00",
                "selling_price": "150.00",
                "unit": "PCS",
                "current_stock": "0",
                "minimum_stock": "0",
                "reorder_level": "5",
                "reorder_quantity": "10",
                "is_active": "on",
                "is_taxable": "on",
            },
            business=other_business,
        )
        self.assertTrue(allowed.is_valid(), allowed.errors)

    def test_create_product_prefills_barcode_from_query_parameter(self):
        response = self.client.get(
            reverse("products:create"),
            {"barcode": "600100000003"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="600100000003"', html=False)
