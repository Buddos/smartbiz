from unittest.mock import patch
from datetime import datetime, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from ai_engine.models import (
    AIInsight,
    AIRecommendation,
    ApprovalRequest,
    EngineActivity,
    PlanItem,
    PlanRun,
)
from analytics.models import BusinessInsight, DashboardNotificationRead
from businesses.models import Business
from customers.models import Customer
from expenses.models import Expense, ExpenseCategory
from inventory.models import InventoryAlert
from products.models import Category, Product
from sales.models import Sale, SaleItem


class DashboardRoutingTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Retail Dashboard Shop",
            business_type="RETAIL",
            email="retail-dashboard@example.com",
        )
        self.owner = User.objects.create_user(
            email="retail-dashboard-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.client.force_login(self.owner)

    def test_dashboard_routes_to_retail_dashboard(self):
        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "retail/dashboard.html")

    def test_authenticated_user_still_lands_on_public_homepage(self):
        admin = User.objects.create_user(
            email="landing-admin@example.com",
            password="test-password",
            role="ADMIN",
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "home.html")
        self.assertNotContains(response, "retail-app-shell")
        self.assertContains(response, f'href="{reverse("accounts:login")}"')
        self.assertContains(response, "Log in")
        self.assertNotContains(response, "Open workspace")

    def test_dashboard_shows_saved_insights_and_inventory_alerts(self):
        product = Product.objects.create(
            business=self.business,
            name="Notification stock",
            sku="NOTIFY-001",
            created_by=self.owner,
        )
        BusinessInsight.objects.create(
            business=self.business,
            insight_type="RISK",
            title="Sales are declining",
            description="Sales are lower than the previous period.",
        )
        InventoryAlert.objects.create(
            business=self.business,
            product=product,
            alert_type="LOW_STOCK",
            message="Only two units remain.",
        )
        AIInsight.objects.create(
            business=self.business,
            insight_type="SALES",
            title="Sales are improving",
            observation="Sales increased this week.",
            interpretation="Keep the promotion running.",
        )

        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sales are declining")
        self.assertContains(response, "Only two units remain.")
        self.assertContains(response, "Sales are improving")

    def test_notification_can_be_marked_read_and_is_scoped_to_the_user(self):
        insight = BusinessInsight.objects.create(
            business=self.business,
            insight_type="RISK",
            title="Read me",
            description="This notification should disappear.",
        )
        notification_url = reverse(
            "analytics:notification_mark_read",
            kwargs={"source_type": "business_insight", "source_id": insight.pk},
        )

        unread = self.client.get(reverse("dashboard"))
        self.assertContains(unread, "Read me")
        self.assertContains(unread, "Mark all as read")
        self.assertIn("csrftoken", unread.cookies)

        marked = self.client.post(notification_url)

        self.assertEqual(marked.status_code, 200)
        self.assertTrue(DashboardNotificationRead.objects.filter(
            business=self.business,
            user=self.owner,
            source_type="business_insight",
            source_id=insight.pk,
        ).exists())
        self.assertFalse(insight.__class__.objects.get(pk=insight.pk).is_read)
        self.assertNotContains(
            self.client.get(reverse("dashboard")),
            f'data-source-id="{insight.pk}"',
        )

        another_owner = User.objects.create_user(
            email="second-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.client.force_login(another_owner)
        self.assertContains(
            self.client.get(reverse("dashboard")),
            f'data-source-id="{insight.pk}"',
        )

    def test_mark_all_notifications_read_removes_visible_sources(self):
        product = Product.objects.create(
            business=self.business,
            name="Read-all stock",
            sku="READ-ALL-001",
            created_by=self.owner,
        )
        BusinessInsight.objects.create(
            business=self.business,
            insight_type="RISK",
            title="Business insight",
            description="Insight text.",
        )
        AIInsight.objects.create(
            business=self.business,
            insight_type="SALES",
            title="AI insight",
            observation="AI notification.",
        )
        InventoryAlert.objects.create(
            business=self.business,
            product=product,
            alert_type="LOW_STOCK",
            message="Inventory notification.",
        )

        response = self.client.post(reverse("analytics:notifications_mark_all_read"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["read_count"], 3)
        self.assertEqual(
            DashboardNotificationRead.objects.filter(
                business=self.business,
                user=self.owner,
            ).count(),
            3,
        )
        dashboard = self.client.get(reverse("dashboard"))
        for source_id in (
            BusinessInsight.objects.get(title="Business insight").pk,
            AIInsight.objects.get(title="AI insight").pk,
            InventoryAlert.objects.get(message="Inventory notification.").pk,
        ):
            self.assertNotContains(dashboard, f'data-source-id="{source_id}"')
        self.assertContains(dashboard, "You're all caught up")

    def test_notification_read_endpoint_rejects_another_tenant(self):
        other_business = Business.objects.create(
            name="Other notifications",
            business_type="RETAIL",
            email="other-notifications@example.com",
        )
        insight = BusinessInsight.objects.create(
            business=other_business,
            insight_type="RISK",
            title="Private notification",
            description="Not for this user.",
        )

        response = self.client.post(reverse(
            "analytics:notification_mark_read",
            kwargs={"source_type": "business_insight", "source_id": insight.pk},
        ))

        self.assertEqual(response.status_code, 404)
        self.assertFalse(DashboardNotificationRead.objects.exists())

    @patch(
        "analytics.templatetags.dashboard_notifications.notification_read_tracking_available",
        return_value=False,
    )
    def test_dashboard_remains_available_before_notification_table_migration(self, _available):
        BusinessInsight.objects.create(
            business=self.business,
            insight_type="RISK",
            title="Migration-safe notification",
            description="This alert remains visible during the migration.",
        )

        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Migration-safe notification")
        self.assertContains(response, "Read controls are temporarily unavailable")
        self.assertNotContains(response, "data-notification-mark-read")
        self.assertNotContains(response, "data-notifications-mark-all")

    @patch(
        "analytics.views.notification_read_tracking_available",
        return_value=False,
    )
    def test_notification_read_endpoint_reports_migration_unavailable(self, _available):
        response = self.client.post(reverse("analytics:notifications_mark_all_read"))

        self.assertEqual(response.status_code, 503)
        self.assertEqual(DashboardNotificationRead.objects.count(), 0)

    @patch("analytics.views.run_intelligence_pipeline", return_value=[])
    def test_generate_insights_uses_ai_engine(self, run_pipeline):
        response = self.client.post(reverse("analytics:generate_insights"))

        self.assertRedirects(response, reverse("dashboard"))
        run_pipeline.assert_called_once_with(self.business)


class RetailDashboardDataTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Dashboard Figures",
            business_type="RETAIL",
            email="dashboard-figures@example.com",
        )
        self.owner = User.objects.create_user(
            email="dashboard-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.staff = User.objects.create_user(
            email="dashboard-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        self.client.force_login(self.owner)

    def create_sale(self, total, *, payment_status="PAID", order_status="COMPLETED", days_ago=0, created_by=None):
        return Sale.objects.create(
            business=self.business,
            created_by=created_by or self.owner,
            sale_date=timezone.now() - timedelta(days=days_ago),
            subtotal=total,
            tax=0,
            discount=0,
            total=total,
            amount_paid=0 if payment_status != "PAID" else total,
            balance_due=0,
            payment_method="CASH",
            payment_status=payment_status,
            order_status=order_status,
        )

    def test_refunds_and_cancelled_sales_do_not_inflate_api_revenue(self):
        self.create_sale(100)
        self.create_sale(500, payment_status="REFUNDED")
        self.create_sale(300, order_status="CANCELLED")

        response = self.client.get(reverse("analytics:api_dashboard"), {"period": "today"})

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["total_revenue"], 100.0)
        self.assertEqual(data["sales_breakdown"]["refunds"], 1)
        self.assertEqual(data["sales_breakdown"]["cancelled"], 1)

    def test_previous_period_comparison_is_returned_by_api(self):
        self.create_sale(100, days_ago=0)
        self.create_sale(50, days_ago=1)

        response = self.client.get(reverse("analytics:api_dashboard"), {"period": "today"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["revenue_change"], 100.0)

    def test_staff_only_sees_owned_sales_and_no_financial_cost_cards(self):
        self.create_sale(100, created_by=self.owner)
        self.create_sale(75, created_by=self.staff)
        self.client.force_login(self.staff)

        page = self.client.get(reverse("dashboard"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Revenue")
        self.assertNotContains(page, "Gross profit")
        self.assertNotContains(page, "Stock value")
        self.assertNotContains(page, "Money owed to us")

        response = self.client.get(reverse("analytics:api_dashboard"), {"period": "today"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_revenue"], 75.0)

    def test_smartbiz_week_card_uses_business_ledger_and_first_open_approval(self):
        EngineActivity.objects.create(
            business=self.business,
            action_key="payments.match_unmatched_mpesa",
            mode="auto",
            status="EXECUTED",
            idempotency_key="dashboard-activity",
            minutes_saved=4,
        )
        AIRecommendation.objects.create(
            business=self.business,
            action_key="profit.pricing_guidance",
            category="Profit",
            title="Accepted price guidance",
            suggestion="Review price.",
            status="ACCEPTED",
            accepted_at=timezone.now(),
            impact_estimate={"monthly_profit_kes": {"low": "100", "high": "250"}},
        )
        run = PlanRun.objects.create(business=self.business, idempotency_key="dashboard-approval-run")
        item = PlanItem.objects.create(
            business=self.business,
            run=run,
            action_key="retail.end_of_day_close",
            status="PENDING_APPROVAL",
            preview={"title": "Today's cash-up"},
        )
        ApprovalRequest.objects.create(
            business=self.business,
            plan_item=item,
            action_key=item.action_key,
            reason="Review the cash-up.",
            expires_at=timezone.now() + timedelta(hours=4),
            approver_roles=["OWNER"],
        )

        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        card = response.context["autopilot_week"]
        self.assertEqual(card["minutes"], 4)
        self.assertEqual(card["actions"], 1)
        self.assertEqual(card["impact_low"], Decimal("100"))
        self.assertEqual(card["impact_high"], Decimal("250"))
        self.assertEqual(card["pending_approval"].plan_item.preview["title"], "Today's cash-up")

    def test_dashboard_api_is_tenant_isolated(self):
        Customer.objects.create(business=self.business, name="Current Customer")
        other_business = Business.objects.create(
            name="Private Dashboard",
            business_type="RETAIL",
            email="private-dashboard@example.com",
        )
        Customer.objects.create(business=other_business, name="Private Customer")
        other_owner = User.objects.create_user(
            email="private-dashboard-owner@example.com",
            password="test-password",
            role="OWNER",
            business=other_business,
        )
        Sale.objects.create(
            business=other_business,
            created_by=other_owner,
            total=999,
            subtotal=999,
            tax=0,
            discount=0,
            amount_paid=999,
            balance_due=0,
            payment_method="CASH",
            payment_status="PAID",
            order_status="COMPLETED",
        )

        response = self.client.get(reverse("analytics:api_dashboard"), {"period": "today"})

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["total_revenue"], 0.0)
        self.assertEqual(data["total_customers"], 1)
        self.assertEqual(data["new_customers"], 1)
        self.assertNotIn("Private Customer", response.content.decode())


class AnalyticsExplorerTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Analytics Shop",
            business_type="RETAIL",
            email="analytics-shop@example.com",
        )
        self.owner = User.objects.create_user(
            email="analytics-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.client.force_login(self.owner)
        self.today = timezone.localdate()
        self.category = Category.objects.create(
            business=self.business,
            name="Staples",
        )
        self.customer = Customer.objects.create(
            business=self.business,
            name="Amina Hassan",
            phone="0711111111",
        )
        self.product = Product.objects.create(
            business=self.business,
            name="Sugar 1kg",
            sku="SUGAR-001",
            category=self.category,
            purchase_price=Decimal("70.00"),
            selling_price=Decimal("100.00"),
            current_stock=10,
        )

    def make_sale(self, sale_date, total, *, customer=None, number="AN-001", method="CASH"):
        sale = Sale.objects.create(
            business=self.business,
            created_by=self.owner,
            sale_number=number,
            customer=customer,
            sale_date=timezone.make_aware(
                datetime.combine(sale_date, datetime.min.time()).replace(hour=12)
            ),
            subtotal=total,
            tax=0,
            discount=0,
            total=total,
            amount_paid=total,
            balance_due=0,
            payment_method=method,
            payment_status="PAID",
            order_status="COMPLETED",
        )
        SaleItem.objects.create(
            sale=sale,
            product=self.product,
            product_name=self.product.name,
            product_sku=self.product.sku,
            unit_price=Decimal("100.00"),
            cost_price=Decimal("70.00"),
            quantity=1,
        )
        return sale

    def test_sales_figures_weekday_peaks_and_chart_filter_links_match_raw_sales(self):
        friday = self.today - timedelta(days=(self.today.weekday() - 4) % 7)
        saturday = friday + timedelta(days=1)
        self.make_sale(friday, Decimal("120.00"), customer=self.customer, number="AN-FRI")
        self.make_sale(saturday, Decimal("80.00"), customer=self.customer, number="AN-SAT")

        response = self.client.get(reverse("analytics:sales"), {
            "period": "custom",
            "date_from": friday.isoformat(),
            "date_to": saturday.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_revenue"], Decimal("200.00"))
        weekday_rows = {row["label"]: row for row in response.context["weekday_rows"]}
        self.assertEqual(weekday_rows["Fri"]["total"], Decimal("120.00"))
        self.assertEqual(weekday_rows["Sat"]["total"], Decimal("80.00"))
        self.assertIn("weekday=6", weekday_rows["Fri"]["href"])
        self.assertContains(response, "Revenue trend")
        filtered_sales = self.client.get(reverse("sales:list"), {
            "date_from": friday.isoformat(),
            "date_to": saturday.isoformat(),
            "weekday": "6",
            "hour": "12",
        })
        self.assertEqual(filtered_sales.context["page_obj"].paginator.count, 1)

    def test_comparison_uses_the_previous_period_of_equal_length(self):
        current_date = self.today
        previous_date = current_date - timedelta(days=1)
        self.make_sale(previous_date, Decimal("50.00"), number="AN-PREV")
        self.make_sale(current_date, Decimal("100.00"), number="AN-CURRENT")

        response = self.client.get(reverse("analytics:sales"), {"period": "7d"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_revenue"], Decimal("150.00"))
        self.assertEqual(response.context["previous_revenue"], Decimal("0.00"))

        custom = self.client.get(reverse("analytics:sales"), {
            "period": "custom",
            "date_from": current_date.isoformat(),
            "date_to": current_date.isoformat(),
        })
        self.assertEqual(custom.context["current_revenue"], Decimal("100.00"))
        self.assertEqual(custom.context["previous_revenue"], Decimal("50.00"))
        self.assertEqual(custom.context["revenue_change"], Decimal("100.0"))

    def test_product_profit_slow_movers_and_expenses_use_business_data(self):
        friday = self.today - timedelta(days=(self.today.weekday() - 4) % 7)
        self.make_sale(friday, Decimal("100.00"), customer=self.customer, number="AN-PRODUCT")
        harpic = Product.objects.create(
            business=self.business,
            name="Harpic",
            sku="HARPIC-001",
            purchase_price=Decimal("80"),
            selling_price=Decimal("120"),
            current_stock=4,
        )
        expense_category = ExpenseCategory.objects.create(
            business=self.business,
            name="Utilities",
        )
        Expense.objects.create(
            business=self.business,
            category=expense_category,
            title="Power",
            amount=Decimal("15.00"),
            expense_date=self.today,
        )

        products = self.client.get(reverse("analytics:products"), {"period": "30d"})
        self.assertEqual(products.status_code, 200)
        self.assertEqual(products.context["top_by_revenue"][0]["product__name"], "Sugar 1kg")
        self.assertEqual(products.context["top_by_profit"][0]["total_profit"], Decimal("30.00"))
        self.assertIn(harpic, products.context["slow_movers"])

        financial = self.client.get(reverse("analytics:financial"), {"period": "30d"})
        self.assertEqual(financial.status_code, 200)
        self.assertEqual(financial.context["gross_profit"], Decimal("30.00"))
        self.assertEqual(financial.context["total_expenses"], Decimal("15.00"))
        self.assertEqual(financial.context["net_profit"], Decimal("15.00"))

    def test_customer_activity_and_purchase_frequency_are_date_scoped(self):
        current_date = self.today
        self.make_sale(
            current_date - timedelta(days=1),
            Decimal("100.00"),
            customer=self.customer,
            number="AN-OLD-CUSTOMER",
        )
        self.make_sale(
            current_date,
            Decimal("100.00"),
            customer=self.customer,
            number="AN-RETURNING",
        )

        response = self.client.get(reverse("analytics:customers"), {
            "period": "custom",
            "date_from": current_date.isoformat(),
            "date_to": current_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["new_customers"], 0)
        self.assertEqual(response.context["returning_customers"], 1)
        self.assertEqual(response.context["purchase_frequency"], None)
        self.assertEqual(response.context["top_customers"][0].name, "Amina Hassan")
        self.assertContains(response, "New versus returning")

    def test_role_visibility_and_tenant_isolation(self):
        self.make_sale(self.today, Decimal("100.00"), number="AN-OWN")
        other_business = Business.objects.create(
            name="Other Analytics Shop",
            business_type="RETAIL",
            email="other-analytics@example.com",
        )
        other_owner = User.objects.create_user(
            email="other-analytics-owner@example.com",
            password="test-password",
            role="OWNER",
            business=other_business,
        )
        Sale.objects.create(
            business=other_business,
            created_by=other_owner,
            sale_number="AN-OTHER",
            total=Decimal("9999.00"),
            subtotal=Decimal("9999.00"),
            amount_paid=Decimal("9999.00"),
            payment_status="PAID",
            order_status="COMPLETED",
        )

        page = self.client.get(reverse("analytics:home"))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["current_revenue"], Decimal("100.00"))
        self.assertNotContains(page, "9999")
        self.assertContains(page, 'data-print-analytics')
        self.assertContains(page, "Print report")

        staff = User.objects.create_user(
            email="analytics-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        self.client.force_login(staff)
        denied = self.client.get(reverse("analytics:home"))
        self.assertRedirects(denied, reverse("dashboard"), fetch_redirect_response=False)

        accountant = User.objects.create_user(
            email="analytics-accountant@example.com",
            password="test-password",
            role="ACCOUNTANT",
            business=self.business,
        )
        self.client.force_login(accountant)
        accountant_page = self.client.get(reverse("analytics:sales"))
        self.assertEqual(accountant_page.status_code, 200)
        self.assertEqual(accountant_page.context["tab"], "financial")
        self.assertContains(accountant_page, "Profit and Expenses")
        self.assertNotContains(accountant_page, "Top 10 by revenue")
