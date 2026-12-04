from decimal import Decimal
from io import StringIO

from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command, CommandError
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from businesses.models import Business
from expenses.models import Expense, ExpenseCategory, RecurringExpense
from inventory.models import InventoryTransaction
from products.models import Product
from sales.models import Payment, Sale, SaleItem

from .models import DemoRecord, RetailCreditDue


class SeedRetailDemoCommandTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Demo Corner Shop",
            email="demo-shop@example.com",
            phone_number="0712345678",
            business_type="RETAIL",
        )
        self.other_business = Business.objects.create(
            name="Unrelated Shop",
            email="other-shop@example.com",
            phone_number="0712345679",
            business_type="RETAIL",
        )
        self.other_product = Product.objects.create(
            business=self.other_business,
            name="Unrelated product",
            sku="OTHER-001",
            purchase_price=Decimal("10.00"),
            selling_price=Decimal("15.00"),
            current_stock=7,
        )
        self.preexisting_product = Product.objects.create(
            business=self.business,
            name="Existing business product",
            sku="REAL-001",
            purchase_price=Decimal("20.00"),
            selling_price=Decimal("30.00"),
            current_stock=11,
        )

    def seed(self, days=1):
        stdout = StringIO()
        stderr = StringIO()
        call_command(
            "seed_retail_demo",
            business=str(self.business.pk),
            days=days,
            stdout=stdout,
            stderr=stderr,
        )
        self.seed_stdout = stdout.getvalue()
        self.seed_stderr = stderr.getvalue()

    def test_seed_is_idempotent_and_matches_requested_stock_and_credit_balances(self):
        self.seed()

        self.assertIn("Expected insights found:", self.seed_stdout)
        self.assertNotIn("Expected insights missing:", self.seed_stderr)
        self.assertEqual(
            Product.objects.filter(business=self.business).count(), 26
        )

        sale_ids = {
            str(sale_id)
            for sale_id in Sale.objects.filter(business=self.business).values_list(
                "pk", flat=True
            )
        }
        tracked_sale_ids = set(
            DemoRecord.objects.filter(
                business=self.business,
                content_type=ContentType.objects.get_for_model(Sale),
            ).values_list("object_id", flat=True)
        )
        self.assertEqual(tracked_sale_ids, sale_ids)
        expected_stock = {
            "FS-001": 48,
            "FS-002": 6,
            "FS-003": 34,
            "FS-004": 0,
            "FS-005": 27,
            "BV-001": 72,
            "BV-002": 9,
            "BV-003": 58,
            "BV-004": 31,
            "BV-005": 14,
            "HC-001": 40,
            "HC-002": 22,
            "HC-003": 12,
            "HC-004": 25,
            "HC-005": 80,
            "PC-001": 36,
            "PC-002": 41,
            "PC-003": 19,
            "PC-004": 28,
            "PC-005": 17,
            "SC-001": 30,
            "SC-002": 45,
            "SC-003": 38,
            "SC-004": 52,
            "SC-005": 11,
        }
        actual_stock = dict(
            Product.objects.filter(
                business=self.business, sku__in=expected_stock
            ).values_list("sku", "current_stock")
        )
        self.assertEqual(actual_stock, expected_stock)
        barcodes = list(
            Product.objects.filter(
                business=self.business, sku__in=expected_stock
            ).values_list("barcode", flat=True)
        )
        self.assertEqual(len(set(barcodes)), 25)
        for barcode in barcodes:
            self.assertEqual(len(barcode), 13)
            self.assertTrue(barcode.startswith("2000"))
            checksum = sum(
                int(digit) * (1 if index % 2 == 0 else 3)
                for index, digit in enumerate(barcode[:12])
            )
            self.assertEqual(int(barcode[-1]), (-checksum) % 10)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                business=self.business,
                transaction_type="SALE",
                reference_type="SALE",
            ).count(),
            SaleItem.objects.filter(sale__business=self.business).count(),
        )
        self.assertTrue(
            Payment.objects.filter(
                business=self.business,
                payment_method="M-PESA",
                payment_status="COMPLETED",
                is_verified=True,
                mpesa_receipt__startswith="SAMPLE",
            ).exists()
        )

        expected_balances = {
            "Otieno Odhiambo": Decimal("2300.00"),
            "Amina Hassan": Decimal("4850.00"),
            "Mercy Wambui": Decimal("6200.00"),
        }
        for customer_name, expected_balance in expected_balances.items():
            balance = sum(
                sale.balance_due
                for sale in Sale.objects.filter(
                    business=self.business,
                    customer__name=customer_name,
                    order_status="COMPLETED",
                )
            )
            self.assertEqual(balance, expected_balance)

        due_dates = {
            due.sale.customer.name: due.due_date
            for due in RetailCreditDue.objects.filter(business=self.business).select_related(
                "sale__customer"
            )
        }
        from django.utils import timezone
        from datetime import timedelta

        today = timezone.localdate()
        self.assertEqual(due_dates["Otieno Odhiambo"], today + timedelta(days=3))
        self.assertEqual(due_dates["Amina Hassan"], today - timedelta(days=12))
        self.assertEqual(due_dates["Mercy Wambui"], today - timedelta(days=35))
        self.assertFalse(DemoRecord.objects.filter(business=self.other_business).exists())
        self.assertEqual(self.other_product.current_stock, 7)

        with self.assertRaisesMessage(CommandError, "already has tracked demo data"):
            self.seed()

    def test_seeded_expenses_match_expense_workspace_highlights(self):
        from datetime import timedelta
        from django.utils import timezone

        self.seed()
        owner = User.objects.get(business=self.business, role="OWNER")
        self.client.force_login(owner)

        response = self.client.get(reverse("expenses:list"), {"tab": "category"})

        self.assertEqual(response.status_code, 200)
        names = [row["category__name"] for row in response.context["expense_breakdown"]]
        self.assertEqual(names[:2], ["Rent", "Salary"])
        self.assertContains(response, "Electricity is 35% higher than last month.")
        rent_schedule = RecurringExpense.objects.get(business=self.business, title="Rent")
        self.assertEqual(rent_schedule.next_due_date, timezone.localdate() + timedelta(days=4))
        self.assertTrue(
            Expense.objects.filter(
                business=self.business,
                title="Shop rent",
                amount=Decimal("15000"),
            ).exists()
        )
        product_analytics = self.client.get(
            reverse("analytics:products"),
            {"period": "30d"},
        )
        expected_top_products = list(
            SaleItem.objects.filter(
                sale__business=self.business,
                sale__order_status__in=["COMPLETED", "DELIVERED"],
                sale__sale_date__date__range=(
                    timezone.localdate() - timedelta(days=29),
                    timezone.localdate(),
                ),
                product__business=self.business,
            )
            .exclude(sale__payment_status="REFUNDED")
            .values("product__name")
            .annotate(revenue=Sum("total"))
            .order_by("-revenue", "product__name")
            .values_list("product__name", flat=True)[:10]
        )
        self.assertEqual(
            [row["product__name"] for row in product_analytics.context["top_by_revenue"]],
            expected_top_products,
        )
        self.assertTrue(
            any(product.name == "Harpic Toilet Cleaner 500ml"
                for product in product_analytics.context["slow_movers"])
        )

    def test_seed_records_payments_for_multi_day_history(self):
        self.seed(days=5)

        self.assertTrue(
            Payment.objects.filter(
                business=self.business,
                payment_method="M-PESA",
                payment_status="COMPLETED",
                is_verified=True,
                mpesa_receipt__startswith="SAMPLE",
            ).exists()
        )
        self.assertTrue(
            Payment.objects.filter(
                business=self.business,
                reference_number__startswith="DEMO-CREDIT-SETTLE",
                payment_status="COMPLETED",
            ).exists()
        )

    def test_clear_preserves_preexisting_expense_categories(self):
        category = ExpenseCategory.objects.create(
            business=self.business,
            name="Utilities",
            description="Existing real category.",
        )
        self.seed()

        call_command(
            "seed_retail_demo",
            business=str(self.business.pk),
            clear=True,
            stdout=StringIO(),
        )

        category.refresh_from_db()
        self.assertEqual(category.description, "Existing real category.")
        self.assertTrue(ExpenseCategory.objects.filter(pk=category.pk).exists())

    def test_clear_removes_only_tracked_demo_rows(self):
        self.seed()
        created_demo_ids = set(
            Product.objects.filter(business=self.business)
            .exclude(pk=self.preexisting_product.pk)
            .values_list("pk", flat=True)
        )
        owner = User.objects.get(business=self.business, role="OWNER")
        self.client.force_login(owner)
        dashboard = self.client.get(reverse("dashboard"))
        self.assertNotContains(dashboard, "Demo data")
        self.assertNotContains(dashboard, reverse("retail:clear_demo_data"))

        call_command(
            "seed_retail_demo",
            business=str(self.business.pk),
            clear=True,
            stdout=StringIO(),
        )

        self.assertFalse(Product.objects.filter(pk__in=created_demo_ids).exists())
        self.assertTrue(Product.objects.filter(pk=self.preexisting_product.pk).exists())
        self.assertTrue(Product.objects.filter(pk=self.other_product.pk).exists())
        self.assertFalse(DemoRecord.objects.filter(business=self.business).exists())
        self.assertEqual(Sale.objects.filter(business=self.business).count(), 0)

    def test_refuses_business_with_real_sales_without_force(self):
        Sale.objects.create(
            business=self.business,
            sale_number="REAL-001",
            payment_method="CASH",
            subtotal=Decimal("100.00"),
            order_status="COMPLETED",
        )

        with self.assertRaisesMessage(CommandError, "already has sales"):
            self.seed()

        self.assertQuerySetEqual(
            Product.objects.filter(business=self.business).values_list("pk", flat=True),
            [self.preexisting_product.pk],
        )
