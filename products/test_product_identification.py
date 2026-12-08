import io
import json
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from accounts.models import User
from businesses.models import Business, BusinessSettings
from sales.models import Sale, SaleItem

from .barcodes import barcode_lookup_values, canonical_gtin
from .identification import (
    _external_cache_key,
    _NEGATIVE_RESULT,
    identify_gtin,
    record_product_confirmation,
)
from .models import (
    Product,
    ProductDirectoryContribution,
    ProductDirectoryEntry,
    ProductIdentificationRequest,
    ProductIdentificationUsage,
)


VISION_RESPONSE = {
    key: {"value": value, "confidence": 0.9}
    for key, value in {
        "printed_digits": "6161104401675",
        "brand": "Kabras",
        "name": "Kabras Sugar",
        "size": "1 kg",
        "unit": "BAG",
        "category": "Sugar",
    }.items()
}


class ProductIdentificationTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Identification Shop",
            business_type="RETAIL",
            email="identify@example.com",
            phone_number="0700000194",
        )
        self.owner = User.objects.create_user(
            email="identify-owner@example.com",
            password="test",
            role="OWNER",
            business=self.business,
        )
        self.settings = BusinessSettings.objects.create(business=self.business)
        self.client.force_login(self.owner)
        cache.clear()

    def image_upload(self, color=(240, 240, 240)):
        output = io.BytesIO()
        Image.new("RGB", (240, 160), color).save(output, format="PNG")
        return SimpleUploadedFile(
            "product.png",
            output.getvalue(),
            content_type="image/png",
        )

    def vision_message(self, fields=None):
        return {
            "content": json.dumps(fields or VISION_RESPONSE),
            "_usage": {"prompt_tokens": 64, "completion_tokens": 22},
        }

    def test_gtin_normalization_and_shop_variant_lookup_precede_directory(self):
        self.assertEqual(canonical_gtin("6161104401675"), "06161104401675")
        self.assertIsNone(canonical_gtin("6161104401674"))
        self.assertIn("036000291452", barcode_lookup_values("0036000291452"))
        product = Product.objects.create(
            business=self.business,
            name="Shop Sugar",
            sku="SUGAR-01",
            barcode="0036000291452",
            selling_price="100.00",
            current_stock=4,
        )
        directory = ProductDirectoryEntry.objects.create(
            gtin="00036000291452",
            name="Directory Sugar",
            source="PLATFORM_CSV",
            status="APPROVED",
        )

        result = identify_gtin(self.business, "036000291452")

        self.assertEqual(result["status"], "found_in_shop")
        self.assertEqual(result["product"]["id"], str(product.pk))
        self.assertNotEqual(result["product"]["name"], directory.name)
        self.assertNotIn("purchase_price", result["product"])

    def test_staff_can_hold_a_product_request_and_requests_are_tenant_scoped(self):
        response = self.client.post(reverse("products:identification_request"), {
            "barcode": "6161104401675",
            "name": "Unlisted Chocolate",
            "brand": "Sample brand",
            "size": "50 g",
            "source": "directory",
        })
        self.assertEqual(response.status_code, 201)
        request = ProductIdentificationRequest.objects.get(business=self.business)
        self.assertEqual(request.name, "Unlisted Chocolate")
        self.assertEqual(request.status, "PENDING")
        self.assertFalse(hasattr(request, "purchase_price"))

        other_business = Business.objects.create(
            name="Other Request Shop",
            business_type="RETAIL",
            email="other-request@example.com",
            phone_number="0700000195",
        )
        staff = User.objects.create_user(
            email="other-request-staff@example.com",
            password="test",
            role="STAFF",
            business=other_business,
        )
        self.client.force_login(staff)
        other_response = self.client.post(reverse("products:identification_request"), {
            "barcode": "6161104401675",
            "name": "Different Chocolate",
        })
        self.assertEqual(other_response.status_code, 201)
        self.assertEqual(ProductIdentificationRequest.objects.filter(gtin=request.gtin).count(), 2)

        self.client.force_login(self.owner)
        list_response = self.client.get(reverse("products:list"))
        self.assertContains(list_response, "Unlisted Chocolate")
        self.assertNotContains(list_response, "Different Chocolate")

    def test_directory_entry_is_approved_after_three_distinct_shop_confirmations(self):
        entry = None
        for index in range(3):
            business = Business.objects.create(
                name=f"Confirming Shop {index}",
                business_type="RETAIL",
                email=f"confirm-{index}@example.com",
                phone_number=f"070000019{index}",
            )
            user = User.objects.create_user(
                email=f"confirm-owner-{index}@example.com",
                password="test",
                role="OWNER",
                business=business,
            )
            BusinessSettings.objects.create(business=business)
            product = Product.objects.create(
                business=business,
                name="Kabras Sugar",
                sku=f"KABRAS-{index}",
                barcode="6161104401675",
                selling_price="120.00",
                purchase_price="90.00",
                current_stock=20,
                created_by=user,
            )
            entry = record_product_confirmation(product, user)
            if index < 2:
                self.assertEqual(entry.status, "PENDING")

        entry.refresh_from_db()
        self.assertEqual(entry.status, "APPROVED")
        self.assertEqual(entry.confirmations_count, 3)
        self.assertEqual(ProductDirectoryContribution.objects.filter(entry=entry).count(), 3)
        self.assertFalse({
            "business", "business_id", "selling_price", "purchase_price", "current_stock",
        } & {field.name for field in ProductDirectoryEntry._meta.get_fields()})

    def test_conflicting_names_are_held_for_admin_review(self):
        first = Product.objects.create(
            business=self.business,
            name="Kabras Sugar",
            sku="SUGAR-1",
            barcode="6161104401675",
            created_by=self.owner,
        )
        entry = record_product_confirmation(first, self.owner)
        other_business = Business.objects.create(
            name="Other Shop",
            business_type="RETAIL",
            email="other-identify@example.com",
            phone_number="0700000193",
        )
        other_owner = User.objects.create_user(
            email="other-identify-owner@example.com",
            password="test",
            role="OWNER",
            business=other_business,
        )
        BusinessSettings.objects.create(business=other_business)
        other_product = Product.objects.create(
            business=other_business,
            name="Different Product",
            sku="OTHER-1",
            barcode="6161104401675",
            created_by=other_owner,
        )

        record_product_confirmation(other_product, other_owner)

        entry.refresh_from_db()
        self.assertTrue(entry.review_required)
        self.assertEqual(entry.status, "PENDING")
        third_business = Business.objects.create(
            name="No Shop Product",
            business_type="RETAIL",
            email="no-shop-product@example.com",
            phone_number="0700000195",
        )
        self.assertEqual(
            identify_gtin(third_business, "6161104401675")["status"],
            "unknown",
        )

    def test_contributions_respect_opt_out_and_create_audit_events(self):
        product = Product.objects.create(
            business=self.business,
            name="Kabras Sugar",
            sku="SUGAR-1",
            barcode="6161104401675",
            created_by=self.owner,
        )
        entry = record_product_confirmation(product, self.owner)

        self.assertEqual(entry.confirmations_count, 1)
        self.assertTrue(self.owner.activities.filter(
            model_name="ProductDirectoryContribution",
            changes__gtin="06161104401675",
        ).exists())
        self.settings.help_improve_product_directory = False
        self.settings.save(update_fields=["help_improve_product_directory"])
        self.assertIsNone(record_product_confirmation(product, self.owner))

    def test_turning_sharing_off_removes_shop_confirmations(self):
        product = Product.objects.create(
            business=self.business,
            name="Kabras Sugar",
            sku="SUGAR-1",
            barcode="6161104401675",
            created_by=self.owner,
        )
        entry = record_product_confirmation(product, self.owner)
        from .identification import remove_business_directory_contributions

        remove_business_directory_contributions(self.business)
        entry.refresh_from_db()

        self.assertEqual(entry.confirmations_count, 0)
        self.assertEqual(entry.status, "PENDING")

    @override_settings(PRODUCT_IDENTIFICATION_EXTERNAL_ENABLED=True)
    def test_external_cache_includes_negative_results_and_returns_cached_suggestions(self):
        gtin = "06161104401675"
        cache.set(_external_cache_key(gtin), _NEGATIVE_RESULT, 60)
        with patch("products.identification._queue_open_food_facts_lookup") as queue:
            result = identify_gtin(self.business, gtin)
        queue.assert_not_called()
        self.assertEqual(result["status"], "unknown")

        cache.set(_external_cache_key(gtin), {
            "status": "found",
            "product": {
                "gtin": gtin,
                "name": "Kabras Sugar",
                "source": "Open Food Facts",
                "confidence": 0.65,
            },
        }, 60)
        result = identify_gtin(self.business, gtin)
        self.assertEqual(result["status"], "found_external")
        self.assertEqual(result["suggestion"]["source"], "Open Food Facts")

    @override_settings(PRODUCT_IDENTIFICATION_VISION_ENABLED=True)
    def test_photo_with_valid_digits_returns_shop_product_and_records_usage(self):
        product = Product.objects.create(
            business=self.business,
            name="Kabras Sugar",
            sku="SUGAR-1",
            barcode="6161104401675",
            selling_price="150.00",
            current_stock=7,
        )
        with patch(
            "products.identification_views.identify_product_from_image",
            return_value=self.vision_message(),
        ) as vision:
            response = self.client.post(
                reverse("api:product_identify_photo"),
                {"photo": self.image_upload()},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "found_in_shop")
        self.assertEqual(response.json()["product"]["id"], str(product.pk))
        vision.assert_called_once()
        usage = ProductIdentificationUsage.objects.get(business=self.business)
        self.assertEqual(usage.vision_calls, 1)
        self.assertGreater(usage.image_bytes, 0)
        self.assertEqual(usage.input_tokens, 64)
        self.assertEqual(usage.output_tokens, 22)

    @override_settings(PRODUCT_IDENTIFICATION_VISION_ENABLED=True)
    def test_photo_rejects_invalid_check_digits_and_returns_fuzzy_candidates(self):
        Product.objects.create(
            business=self.business,
            name="Kabras Sugar 1 kg",
            sku="SUGAR-1",
            selling_price="150.00",
            current_stock=7,
        )
        invalid = {
            **VISION_RESPONSE,
            "printed_digits": {"value": "6161104401674", "confidence": 0.99},
        }
        with patch(
            "products.identification_views.identify_product_from_image",
            return_value=self.vision_message(invalid),
        ):
            response = self.client.post(
                reverse("api:product_identify_photo"),
                {"photo": self.image_upload((220, 220, 220))},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "unknown")
        self.assertEqual(response.json()["reason"], "no_verified_barcode")
        self.assertEqual(response.json()["vision"]["printed_digits"]["value"], "")
        self.assertEqual(response.json()["suggestions"][0]["name"], "Kabras Sugar 1 kg")

    @override_settings(PRODUCT_IDENTIFICATION_VISION_ENABLED=True)
    def test_photo_with_no_digits_can_return_candidates_and_junk_is_rejected(self):
        no_digits = {
            **VISION_RESPONSE,
            "printed_digits": {"value": "", "confidence": 0},
        }
        with patch(
            "products.identification_views.identify_product_from_image",
            return_value=self.vision_message(no_digits),
        ):
            response = self.client.post(
                reverse("api:product_identify_photo"),
                {"photo": self.image_upload((210, 230, 240))},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reason"], "no_verified_barcode")

        junk = SimpleUploadedFile("junk.png", b"not an image", content_type="image/png")
        with patch("products.identification_views.identify_product_from_image") as vision:
            response = self.client.post(
                reverse("api:product_identify_photo"),
                {"photo": junk},
            )
        self.assertEqual(response.status_code, 400)
        vision.assert_not_called()

    @override_settings(PRODUCT_IDENTIFICATION_VISION_ENABLED=True)
    def test_photo_daily_limit_is_per_business_and_cached_hash_does_not_consume_again(self):
        self.settings.product_identification_photo_daily_limit = 1
        self.settings.save(update_fields=["product_identification_photo_daily_limit"])
        image = self.image_upload((180, 190, 200))
        with patch(
            "products.identification_views.identify_product_from_image",
            return_value=self.vision_message(),
        ) as vision:
            first = self.client.post(
                reverse("api:product_identify_photo"),
                {"photo": image},
            )
            cached = self.client.post(
                reverse("api:product_identify_photo"),
                {"photo": self.image_upload((180, 190, 200))},
            )
            limited = self.client.post(
                reverse("api:product_identify_photo"),
                {"photo": self.image_upload((120, 130, 140))},
            )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(cached.status_code, 200)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(ProductIdentificationUsage.objects.get(business=self.business).vision_calls, 1)
        vision.assert_called_once()

    def test_lookup_and_photo_results_are_tenant_scoped(self):
        other_business = Business.objects.create(
            name="Private Shop",
            business_type="RETAIL",
            email="private-identify@example.com",
            phone_number="0700000192",
        )
        Product.objects.create(
            business=other_business,
            name="Private Sugar",
            sku="PRIVATE-1",
            barcode="6161104401675",
        )
        response = self.client.get(
            reverse("api:product_identify"),
            {"gtin": "6161104401675"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "unknown")
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_scanned_product_can_be_added_and_checked_out_from_pos(self):
        created = self.client.post(reverse("products:scan_quick_create"), {
            "barcode": "6161104401675",
            "name": "Kabras Chocolate",
            "purchase_price": "40",
            "selling_price": "65",
            "quantity": "3",
            "unit": "PCS",
        })

        self.assertEqual(created.status_code, 201)
        product = Product.objects.get(pk=created.json()["id"], business=self.business)
        pos_page = self.client.get(reverse("sales:create"))
        self.assertEqual(pos_page.status_code, 200)
        self.assertContains(pos_page, 'data-barcode-scanner')
        self.assertContains(pos_page, 'data-mode="pos"')
        self.assertContains(pos_page, 'data-pos-scan-trigger')
        self.assertContains(pos_page, 'document.addEventListener("smartbiz:barcode-found"')

        sale_response = self.client.post(reverse("sales:create"), {
            "customer": "",
            "customer_name": "Walk-in Customer",
            "customer_phone": "",
            "customer_email": "",
            "payment_method": "CASH",
            "discount": "0",
            "transaction_code": "",
            "notes": "",
            "sale_items-TOTAL_FORMS": "1",
            "sale_items-INITIAL_FORMS": "0",
            "sale_items-MIN_NUM_FORMS": "1",
            "sale_items-MAX_NUM_FORMS": "1000",
            "sale_items-0-product": product.name,
            "sale_items-0-quantity": "1",
            "sale_items-0-unit_price": "65",
        })

        sale = Sale.objects.get(business=self.business)
        self.assertRedirects(
            sale_response,
            reverse("sales:detail", kwargs={"sale_id": sale.pk}),
        )
        self.assertEqual(SaleItem.objects.get(sale=sale).product, product)
