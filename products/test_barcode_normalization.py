from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from businesses.models import Business
from products.barcodes import canonical_gtin
from products.models import Product


class BarcodeNormalizationTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="GTIN Retail",
            business_type="RETAIL",
            email="gtin-retail@example.com",
            phone_number="0700000190",
        )
        self.owner = User.objects.create_user(
            email="gtin-owner@example.com",
            password="test",
            role="OWNER",
            business=self.business,
        )
        self.product = Product.objects.create(
            business=self.business,
            name="UPC stored as EAN",
            sku="GTIN-001",
            barcode="0036000291452",
            selling_price="100.00",
            current_stock=4,
        )
        self.client.force_login(self.owner)

    def test_upc_a_and_ean_13_variants_resolve_to_the_same_product(self):
        self.assertEqual(canonical_gtin("6161104401675"), "06161104401675")
        self.assertIsNone(canonical_gtin("6161104401674"))

        response = self.client.get(
            reverse("products:api_barcode"),
            {"barcode": "036000291452"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], str(self.product.pk))

    def test_equivalent_gtin_lookup_does_not_cross_businesses(self):
        other_business = Business.objects.create(
            name="Other GTIN Retail",
            business_type="RETAIL",
            email="other-gtin-retail@example.com",
            phone_number="0700000191",
        )
        Product.objects.create(
            business=other_business,
            name="Private product",
            sku="PRIVATE-GTIN",
            barcode="036000291452",
        )

        response = self.client.get(
            reverse("products:api_barcode"),
            {"barcode": "036000291452"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], str(self.product.pk))
        self.assertNotEqual(response.json()["name"], "Private product")

    def test_ambiguous_equivalent_barcodes_are_not_matched_arbitrarily(self):
        Product.objects.create(
            business=self.business,
            name="Duplicate equivalent product",
            sku="GTIN-002",
            barcode="036000291452",
        )

        response = self.client.get(
            reverse("products:api_barcode"),
            {"barcode": "036000291452"},
        )

        self.assertEqual(response.status_code, 409)
