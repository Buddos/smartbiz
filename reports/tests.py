from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from businesses.models import Business
from customers.models import Customer
from expenses.models import Expense
from products.models import Product
from retail.models import RetailCreditDue
from reports.models import Report
from reports.services import REPORTS
from sales.models import Sale, SaleItem


class ReportPeriodTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Report Test Shop",
            business_type="RETAIL",
            email="reports@example.com",
            phone_number="0700000000",
        )
        self.owner = User.objects.create_user(
            email="reports-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.client.force_login(self.owner)

    def test_generate_accepts_legacy_localized_date_parameters(self):
        response = self.client.get(
            reverse("reports:generate"),
            {
                "start": "Sept. 9, 2026",
                "end": "Oct. 9, 2026",
                "type": "PERFORMANCE",
            },
        )

        report = Report.objects.get(business=self.business)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(report.period_start.isoformat(), "2026-09-09")
        self.assertEqual(report.period_end.isoformat(), "2026-10-09")

    def test_report_library_shows_report_groups(self):
        response = self.client.get(
            reverse("reports:list"),
            {"start": "Sept. 9, 2026", "end": "Oct. 9, 2026"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sales summary")
        self.assertContains(response, "Profit and loss")
        self.assertContains(response, "Stock valuation")
        self.assertContains(response, "Debtors ageing")
        self.assertContains(response, "Daily cash reconciliation")
        self.assertNotContains(response, "Sept. 9, 2026")

    def test_generate_rejects_invalid_period_date(self):
        response = self.client.get(
            reverse("reports:generate"),
            {"start": "not-a-date"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Select both a start date and an end date.", status_code=400)
        self.assertFalse(Report.objects.filter(business=self.business).exists())

    def test_generate_requires_both_dates(self):
        response = self.client.get(
            reverse("reports:generate"),
            {"start": "2026-09-09"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Report.objects.filter(business=self.business).exists())

    def test_generate_rejects_start_date_after_end_date(self):
        response = self.client.get(
            reverse("reports:generate"),
            {"start": "2026-10-10", "end": "2026-10-09"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Report.objects.filter(business=self.business).exists())


class ReportLibraryTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Report Library Shop",
            business_type="RETAIL",
            email="library@example.com",
            phone_number="0700000001",
        )
        self.owner = User.objects.create_user(
            email="library-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.client.force_login(self.owner)
        self.today = timezone.localdate()
        self.product = Product.objects.create(
            business=self.business,
            name="Cooking Oil",
            sku="OIL-1",
            purchase_price=Decimal("60.00"),
            selling_price=Decimal("100.00"),
            current_stock=10,
        )
        self.sale = Sale.objects.create(
            business=self.business,
            sale_number="INV-REPORT-001",
            sale_date=timezone.now(),
            subtotal=Decimal("100.00"),
            amount_paid=Decimal("100.00"),
            created_by=self.owner,
        )
        SaleItem.objects.create(
            sale=self.sale,
            product=self.product,
            product_name=self.product.name,
            product_sku=self.product.sku,
            unit_price=Decimal("100.00"),
            cost_price=Decimal("60.00"),
            quantity=1,
        )
        Expense.objects.create(
            business=self.business,
            title="Transport",
            amount=Decimal("15.00"),
            expense_date=self.today,
            created_by=self.owner,
        )

    def report_url(self, report_key, **query):
        return reverse("reports:run", kwargs={"report_key": report_key}), {
            "period": "custom",
            "start": self.today.isoformat(),
            "end": self.today.isoformat(),
            **query,
        }

    def test_profit_loss_and_stock_valuation_use_source_records(self):
        url, params = self.report_url("profit-loss")
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200)
        cards = {
            card["label"]: card["value"]
            for card in response.context["report_data"]["summary_cards"]
        }
        self.assertEqual(cards["Revenue"], Decimal("100.00"))
        self.assertEqual(cards["Cost of goods"], Decimal("60.00"))
        self.assertEqual(cards["Gross profit"], Decimal("40.00"))
        self.assertEqual(cards["Expenses"], Decimal("15.00"))
        self.assertEqual(cards["Net"], Decimal("25.00"))

        url, params = self.report_url("stock-valuation")
        response = self.client.get(url, params)
        cards = {
            card["label"]: card["value"]
            for card in response.context["report_data"]["summary_cards"]
        }
        self.assertEqual(cards["Stock value"], Decimal("600.00"))

    def test_debtors_ageing_includes_open_credit_as_of_end_date(self):
        customer = Customer.objects.create(
            business=self.business,
            name="Mercy",
            credit_limit=Decimal("10000.00"),
        )
        balances = (Decimal("2300.00"), Decimal("4850.00"), Decimal("6200.00"))
        for index, balance in enumerate(balances, start=1):
            sale = Sale.objects.create(
                business=self.business,
                sale_number=f"INV-CREDIT-{index}",
                sale_date=timezone.now() - timedelta(days=40 - index),
                customer=customer,
                customer_name=customer.name,
                payment_method="CREDIT",
                subtotal=balance,
                amount_paid=0,
                created_by=self.owner,
            )
            RetailCreditDue.objects.create(
                business=self.business,
                sale=sale,
                due_date=self.today - timedelta(days=index),
            )

        url, params = self.report_url("debtors-ageing")
        response = self.client.get(url, params)
        cards = {
            card["label"]: card["value"]
            for card in response.context["report_data"]["summary_cards"]
        }
        self.assertEqual(cards["Outstanding credit"], Decimal("13350.00"))
        self.assertEqual(cards["Open credit sales"], 3)

    def test_comparison_uses_the_previous_matching_period(self):
        Sale.objects.create(
            business=self.business,
            sale_number="INV-REPORT-PREVIOUS",
            sale_date=timezone.now() - timedelta(days=1),
            subtotal=Decimal("50.00"),
            amount_paid=Decimal("50.00"),
            created_by=self.owner,
        )
        url, params = self.report_url("sales-summary", compare="1")
        response = self.client.get(url, params)
        cards = {
            card["label"]: card
            for card in response.context["report_data"]["summary_cards"]
        }
        self.assertEqual(cards["Revenue"]["previous_value"], Decimal("50.00"))
        self.assertEqual(cards["Revenue"]["change_percent"], Decimal("100.0"))

    def test_each_report_type_renders(self):
        for definition in REPORTS:
            with self.subTest(report=definition["key"]):
                url, params = self.report_url(definition["key"])
                response = self.client.get(url, params)
                self.assertEqual(response.status_code, 200)

    def test_exports_match_report_and_are_audit_logged(self):
        _, params = self.report_url("profit-loss")
        responses = {}
        for export_format in ("csv", "excel", "pdf"):
            responses[export_format] = self.client.get(
                reverse("reports:export", kwargs={"report_key": "profit-loss"}),
                {**params, "format": export_format},
            )
            self.assertEqual(responses[export_format].status_code, 200)

        csv_response = responses["csv"]
        self.assertIn(b"Revenue,100\r\n", csv_response.content)

        excel_response = responses["excel"]
        from openpyxl import load_workbook

        workbook = load_workbook(BytesIO(excel_response.content), read_only=True)
        sheet = workbook.active
        exported_values = [cell.value for row in sheet.iter_rows() for cell in row]
        self.assertTrue(
            any(
                Decimal(str(value)) == Decimal("100.00")
                for value in exported_values
                if isinstance(value, (int, float, Decimal))
            )
        )
        self.assertEqual(
            self.business.exports.filter(parameters__report_key="profit-loss").count(),
            3,
        )

        pdf_response = responses["pdf"]
        self.assertTrue(pdf_response.content.startswith(b"%PDF"))

    def test_saved_filters_are_business_scoped_and_reusable(self):
        response = self.client.post(
            reverse("reports:save_filter"),
            {
                "report_key": "sales-summary",
                "name": "This morning",
                "period": "custom",
                "start": self.today.isoformat(),
                "end": self.today.isoformat(),
                "compare": "1",
            },
        )
        self.assertEqual(response.status_code, 302)
        saved = Report.objects.get(business=self.business)
        self.assertTrue(saved.summary["saved_filter"])
        response = self.client.get(reverse("reports:list"))
        self.assertContains(response, "This morning")
        self.assertContains(response, reverse("reports:run", kwargs={"report_key": "sales-summary"}))

    def test_access_roles_and_tenant_isolation(self):
        manager = User.objects.create_user(
            email="library-manager@example.com",
            password="test-password",
            role="MANAGER",
            business=self.business,
        )
        accountant = User.objects.create_user(
            email="library-accountant@example.com",
            password="test-password",
            role="ACCOUNTANT",
            business=self.business,
        )
        staff = User.objects.create_user(
            email="library-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        for user in (manager, accountant):
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse("reports:list")).status_code, 200)

        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse("reports:list")).status_code, 302)

        other_business = Business.objects.create(
            name="Other Report Shop",
            business_type="RETAIL",
            email="other-reports@example.com",
            phone_number="0700000002",
        )
        Product.objects.create(
            business=other_business,
            name="Private Product",
            sku="PRIVATE-1",
            purchase_price=Decimal("20.00"),
            current_stock=50,
        )
        self.client.force_login(self.owner)
        url, params = self.report_url("stock-valuation")
        response = self.client.get(url, params)
        self.assertNotContains(response, "Private Product")
