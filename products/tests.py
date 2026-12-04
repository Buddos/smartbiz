from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from businesses.models import Business

from .forms import ProductForm
from .models import Product, Category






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
            {"id", "name", "selling_price", "current_stock", "purchase_price", "margin_percent"},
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


class ProductPageRoleAndBulkActionTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Redesign Retail",
            business_type="RETAIL",
            email="redesign@example.com",
            phone_number="0700000020",
        )
        self.owner = User.objects.create_user(
            email="redesign-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.manager = User.objects.create_user(
            email="redesign-manager@example.com",
            password="test-password",
            role="MANAGER",
            business=self.business,
        )
        self.accountant = User.objects.create_user(
            email="redesign-accountant@example.com",
            password="test-password",
            role="ACCOUNTANT",
            business=self.business,
        )
        self.staff = User.objects.create_user(
            email="redesign-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        self.category = Category.objects.create(
            business=self.business,
            name="Drinks",
        )
        self.product = Product.objects.create(
            business=self.business,
            name="Soda",
            sku="SODA-001",
            barcode="600200000001",
            category=self.category,
            purchase_price="80.00",
            selling_price="100.00",
            current_stock=12,
            reorder_level=5,
            created_by=self.owner,
        )

    def test_owner_manager_and_accountant_see_margin_but_staff_does_not(self):
        for user in (self.owner, self.manager, self.accountant):
            self.client.force_login(user)
            response = self.client.get(reverse("products:list"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Stock value")
            self.assertContains(response, "Margin")
            json_response = self.client.get(
                reverse("products:api_barcode"),
                {"barcode": self.product.barcode},
            )
            self.assertIn("purchase_price", json_response.json())
            self.assertIn("margin_percent", json_response.json())

        self.client.force_login(self.staff)
        response = self.client.get(reverse("products:list"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Stock value")
        self.assertNotContains(response, "Margin")
        json_response = self.client.get(
            reverse("products:api_barcode"),
            {"barcode": self.product.barcode},
        )
        self.assertNotIn("purchase_price", json_response.json())
        self.assertNotIn("margin_percent", json_response.json())

    def test_bulk_price_update_is_tenant_scoped(self):
        other_business = Business.objects.create(
            name="Other Shop",
            business_type="RETAIL",
            email="other-shop@example.com",
            phone_number="0700000021",
        )
        other_product = Product.objects.create(
            business=other_business,
            name="Other Soda",
            sku="OTHER-SODA",
            selling_price="50.00",
        )
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("products:bulk_action"),
            {
                "action": "price",
                "price_mode": "percent",
                "price_amount": "10",
                "product_ids": [str(self.product.id)],
            },
        )
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        other_product.refresh_from_db()
        self.assertEqual(str(self.product.selling_price), "110.00")
        self.assertEqual(str(other_product.selling_price), "50.00")

    def test_duplicate_action_creates_inactive_copy_in_same_tenant(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("products:duplicate", args=[self.product.id])
        )
        self.assertEqual(response.status_code, 302)
        duplicate = Product.objects.get(
            business=self.business,
            name="Soda (Copy)",
        )
        self.assertFalse(duplicate.is_active)
        self.assertEqual(duplicate.category, self.category)
        self.assertEqual(str(duplicate.selling_price), "100.00")

    def test_tenant_isolation_for_update_and_barcode(self):
        other_business = Business.objects.create(
            name="Private Shop",
            business_type="RETAIL",
            email="private-shop@example.com",
            phone_number="0700000022",
        )
        other_product = Product.objects.create(
            business=other_business,
            name="Private Soda",
            sku="PRIVATE-SODA",
            barcode="600200000099",
            selling_price="90.00",
        )
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("products:update", args=[other_product.id])
        )
        self.assertEqual(response.status_code, 404)

    def test_selling_below_buying_price_shows_validation_message(self):
        form = ProductForm(
            data={
                "name": "Loss Product",
                "sku": "LOSS-001",
                "purchase_price": "120.00",
                "selling_price": "100.00",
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
        self.assertFalse(form.is_valid())
        self.assertIn(
            "selling price is below the buying price",
            str(form.errors["selling_price"]),
        )


class CategoryManagerTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Category Retail",
            business_type="RETAIL",
            email="category-retail@example.com",
            phone_number="0700000030",
        )
        self.owner = User.objects.create_user(
            email="category-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.manager = User.objects.create_user(
            email="category-manager@example.com",
            password="test-password",
            role="MANAGER",
            business=self.business,
        )
        self.staff = User.objects.create_user(
            email="category-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        self.beverages = Category.objects.create(
            business=self.business,
            name="Beverages",
            display_order=0,
        )
        self.food = Category.objects.create(
            business=self.business,
            name="Food & Staples",
            display_order=1,
        )
        for index in range(5):
            Product.objects.create(
                business=self.business,
                name=f"Beverage {index}",
                sku=f"BEV-{index}",
                category=self.beverages,
                purchase_price="10",
                selling_price="15",
                current_stock=5,
                created_by=self.owner,
            )
            Product.objects.create(
                business=self.business,
                name=f"Food {index}",
                sku=f"FOOD-{index}",
                category=self.food,
                purchase_price="20",
                selling_price="30",
                current_stock=3,
                created_by=self.owner,
            )

    def test_category_cards_show_product_counts_and_role_gated_stock_value(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("products:categories"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Beverages")
        self.assertContains(response, "5 products")
        self.assertContains(response, "Stock value")

        self.client.force_login(self.staff)
        response = self.client.get(reverse("products:categories"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Beverages")
        self.assertNotContains(response, "Stock value")
        self.assertNotContains(response, "Add category")

    def test_owner_and_manager_can_manage_categories_but_staff_cannot_post(self):
        for user in (self.owner, self.manager):
            self.client.force_login(user)
            create_response = self.client.post(
                reverse("products:category_quick_create"),
                {"name": f"Category {user.role}", "color": "#123456", "icon": "fa-box"},
            )
            self.assertEqual(create_response.status_code, 200)
            category = Category.objects.get(
                business=self.business,
                name=f"Category {user.role}",
            )
            rename_response = self.client.post(
                reverse("products:category_quick_update", args=[category.id]),
                {"name": f"Renamed {user.role}"},
            )
            self.assertEqual(rename_response.status_code, 200)

        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("products:category_quick_create"),
            {"name": "Staff Category"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Category.objects.filter(
            business=self.business,
            name="Staff Category",
        ).exists())

    def test_delete_is_blocked_when_category_has_products(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("products:category_delete", args=[self.beverages.id]),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("Merge or move", response.json()["error"])
        self.assertTrue(Category.objects.filter(pk=self.beverages.pk).exists())

    def test_merge_moves_products_and_updates_counts(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("products:category_merge"),
            {
                "source": str(self.beverages.id),
                "target": str(self.food.id),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Category.objects.filter(pk=self.beverages.pk).exists())
        self.assertEqual(
            Product.objects.filter(
                business=self.business,
                category=self.food,
                is_active=True,
            ).count(),
            10,
        )

    def test_category_reorder_and_tenant_isolation(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("products:category_reorder"),
            {"category_ids": [str(self.food.id), str(self.beverages.id)]},
        )
        self.assertEqual(response.status_code, 200)
        self.food.refresh_from_db()
        self.beverages.refresh_from_db()
        self.assertEqual(self.food.display_order, 0)
        self.assertEqual(self.beverages.display_order, 1)

        other_business = Business.objects.create(
            name="Other Category Shop",
            business_type="RETAIL",
            email="other-category-shop@example.com",
        )
        other_category = Category.objects.create(
            business=other_business,
            name="Private Category",
        )
        merge_response = self.client.post(
            reverse("products:category_merge"),
            {
                "source": str(other_category.id),
                "target": str(self.food.id),
            },
        )
        self.assertEqual(merge_response.status_code, 404)

    def test_retail_template_creates_five_categories(self):
        template_business = Business.objects.create(
            name="Template Retail",
            business_type="RETAIL",
            email="template-retail@example.com",
        )
        template_owner = User.objects.create_user(
            email="template-owner@example.com",
            password="test-password",
            role="OWNER",
            business=template_business,
        )
        self.client.force_login(template_owner)
        response = self.client.post(reverse("products:category_template"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Category.objects.filter(business=template_business).count(),
            5,
        )
