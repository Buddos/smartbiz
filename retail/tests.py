from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from businesses.models import Business
from customers.models import Customer
from inventory.models import InventoryAlert, InventoryTransaction
from products.models import Product
from sales.models import Payment, Sale

from .models import (
    CashDrawerAddition,
    CashDrawerSession,
    RetailPurchaseOrder,
    RetailPurchaseOrderItem,
    RetailPurchaseOrderReceiptItem,
    RetailCreditDue,
    RetailSupplier,
)
from .views import _drawer_totals
from accounts.models import User


class RetailWorkspaceTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Corner Shop",
            email="shop@example.com",
            phone_number="0712345678",
            business_type="RETAIL",
        )
        self.user = User.objects.create_user(
            email="owner@example.com",
            password="test-password",
            first_name="Shop",
            role="OWNER",
            business=self.business,
        )
        self.product = Product.objects.create(
            business=self.business,
            name="Tea",
            sku="TEA-001",
            purchase_price=Decimal("40.00"),
            selling_price=Decimal("60.00"),
            current_stock=5,
        )
        self.client.force_login(self.user)

    def test_dashboard_renders_live_empty_business_values(self):
        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["today_transactions"], 0)
        self.assertEqual(response.context["total_products"], 1)
        self.assertContains(response, "No completed product sales have been recorded today.")
        self.assertContains(response, "Corner Shop")
        self.assertContains(response, 'class="retail-sidebar"')
        self.assertContains(response, "dashboard-readable")
        self.assertLess(
            response.content.index(b"SmartBiz AI"),
            response.content.index(b"Business insights"),
        )
        self.assertContains(response, 'class="retail-app-shell retail-readable dashboard-readable"')
        self.assertContains(response, 'class="retail-account-avatar"')
        self.assertContains(response, "Analytics")
        self.assertContains(response, "Sign out")

    def test_retail_operation_pages_render_in_retail_shell(self):
        for route_name in ("retail:suppliers", "retail:cash_drawer", "retail:credit"):
            with self.subTest(route_name=route_name):
                response = self.client.get(reverse(route_name))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'class="retail-sidebar"')
                self.assertContains(response, 'class="retail-app-shell retail-readable dashboard-readable"')

    def test_credit_reminder_is_prefilled_and_requires_customer_consent(self):
        customer = Customer.objects.create(
            business=self.business,
            name="Alex Customer",
            phone="0712345678",
            message_consent=True,
        )
        sale = Sale.objects.create(
            business=self.business,
            sale_number="CREDIT-REMINDER-001",
            customer=customer,
            customer_name=customer.name,
            customer_phone=customer.phone,
            subtotal=Decimal("250.00"),
            total=Decimal("250.00"),
            amount_paid=Decimal("0.00"),
            balance_due=Decimal("250.00"),
            payment_method="CREDIT",
            payment_status="PENDING",
            order_status="COMPLETED",
            created_by=self.user,
        )
        promised_date = timezone.localdate() + timedelta(days=7)
        RetailCreditDue.objects.create(
            business=self.business,
            sale=sale,
            due_date=promised_date,
            promised_to_pay_date=promised_date,
        )

        response = self.client.get(reverse("retail:credit"))
        row = response.context["rows"][0]
        self.assertIn("https://wa.me/254712345678", row["wa_link"])
        self.assertIn("CREDIT-REMINDER-001", row["wa_link"])
        self.assertContains(response, "WhatsApp reminder")

        customer.message_consent = False
        customer.save(update_fields=["message_consent"])
        response = self.client.get(reverse("retail:credit"))
        self.assertEqual(response.context["rows"][0]["wa_link"], "")
        self.assertContains(response, "WhatsApp consent not recorded")

    def test_existing_business_pages_render_in_retail_shell(self):
        route_names = (
            "sales:list",
            "expenses:list",
            "products:list",
            "inventory:dashboard",
            "inventory:stock_counts",
            "customers:list",
        )
        for route_name in route_names:
            with self.subTest(route_name=route_name):
                response = self.client.get(reverse(route_name))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'class="retail-sidebar"')
                self.assertContains(response, 'class="retail-app-shell retail-readable dashboard-readable"')

    def test_supplier_purchase_order_receives_stock_once(self):
        supplier = RetailSupplier.objects.create(
            business=self.business,
            name="Local Supplier",
        )
        response = self.client.post(reverse("retail:suppliers"), {
            "form_type": "order",
            "order-supplier": str(supplier.pk),
            "order-expected_date": "",
            "order-notes": "",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "20",
            "items-0-product": str(self.product.pk),
            "items-0-quantity": "3",
            "items-0-unit_cost": "40.00",
        })

        self.assertRedirects(response, reverse("retail:suppliers"))
        order = RetailPurchaseOrder.objects.get()
        self.assertEqual(order.total, Decimal("120.00"))
        self.assertEqual(RetailPurchaseOrderItem.objects.filter(order=order).count(), 1)

        receive_url = reverse("retail:purchase_order_receive", args=[order.pk])
        item = order.items.get()
        receiving_page = self.client.get(receive_url)
        self.assertContains(receiving_page, 'data-mode="receiving"')
        self.assertContains(receiving_page, f'name="received_{item.pk}"')
        self.client.post(receive_url, {
            f"received_{item.pk}": "2",
            f"cost_{item.pk}": "41.00",
        })
        item.refresh_from_db()
        self.assertEqual(item.received_quantity, 2)
        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(order.status, "PARTIAL")
        self.assertEqual(self.product.current_stock, 7)
        self.client.post(receive_url, {
            f"received_{item.pk}": "1",
            f"cost_{item.pk}": "43.00",
        })

        self.product.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.product.current_stock, 8)
        self.assertEqual(order.status, "RECEIVED")
        self.assertEqual(self.product.purchase_price, Decimal("43.00"))
        item.refresh_from_db()
        self.assertEqual(item.received_quantity, 3)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                reference_id=str(order.pk),
                transaction_type="RECEIVED",
            ).count(),
            2,
        )
        self.assertEqual(RetailPurchaseOrderReceiptItem.objects.filter(receipt__order=order).count(), 2)

    def test_receipt_records_actual_cost_and_resolves_restock_alerts(self):
        supplier = RetailSupplier.objects.create(
            business=self.business,
            name="Corner Supply",
        )
        self.product.supplier_name = supplier.name
        self.product.current_stock = 0
        self.product.reorder_level = 5
        self.product.purchase_price = Decimal("40.00")
        self.product.save()
        alert = InventoryAlert.objects.create(
            business=self.business,
            product=self.product,
            alert_type="OUT_OF_STOCK",
            severity="CRITICAL",
            message="Tea is out of stock.",
        )
        self.client.post(reverse("retail:suppliers"), {
            "form_type": "order",
            "order-supplier": str(supplier.pk),
            "order-expected_date": "",
            "order-notes": "",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "20",
            "items-0-product": str(self.product.pk),
            "items-0-quantity": "10",
            "items-0-unit_cost": "45.00",
        })
        order = RetailPurchaseOrder.objects.get()
        item = order.items.get()
        receive_url = reverse("retail:purchase_order_receive", args=[order.pk])
        receiving_page = self.client.get(receive_url)
        self.assertContains(receiving_page, "Price up 12.5% since last order.")
        self.assertContains(receiving_page, 'data-baseline="40.00"')

        self.client.post(receive_url, {
            f"received_{item.pk}": "6",
            f"cost_{item.pk}": "45.00",
        })
        self.product.refresh_from_db()
        alert.refresh_from_db()
        order.refresh_from_db()
        transaction_record = InventoryTransaction.objects.get(
            reference_id=str(order.pk),
            product=self.product,
        )
        self.assertEqual(self.product.current_stock, 6)
        self.assertEqual(self.product.purchase_price, Decimal("45.00"))
        self.assertEqual(transaction_record.unit_cost, Decimal("45.00"))
        self.assertEqual(alert.status, "RESOLVED")
        self.assertEqual(order.status, "PARTIAL")

    def test_supplier_order_suggestions_and_detail_are_tenant_scoped(self):
        supplier = RetailSupplier.objects.create(
            business=self.business,
            name="Local Supplier",
        )
        self.product.supplier_name = supplier.name
        self.product.current_stock = 2
        self.product.reorder_level = 5
        self.product.reorder_quantity = 12
        self.product.save()
        suggestions = self.client.get(
            reverse("retail:purchase_order_suggestions"),
            {"supplier": str(supplier.pk)},
        )
        self.assertEqual(suggestions.status_code, 200)
        self.assertEqual(suggestions.json()["items"][0]["quantity"], 10)
        create_page = self.client.get(
            reverse("retail:purchase_order_create"),
            {"supplier": str(supplier.pk)},
        )
        self.assertContains(create_page, "Suggest from low stock")

        self.client.post(reverse("retail:suppliers"), {
            "form_type": "order",
            "order-supplier": str(supplier.pk),
            "order-expected_date": "",
            "order-notes": "",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "20",
            "items-0-product": str(self.product.pk),
            "items-0-quantity": "3",
            "items-0-unit_cost": "40.00",
        })
        order = RetailPurchaseOrder.objects.get()
        self.assertContains(
            self.client.get(reverse("retail:purchase_order_detail", args=[order.pk])),
            order.order_number,
        )
        self.assertContains(
            self.client.get(reverse("retail:supplier_detail", args=[supplier.pk])),
            "Price history by product",
        )
        other_business = Business.objects.create(
            name="Other Shop",
            email="other@example.com",
            phone_number="0798765432",
            business_type="RETAIL",
        )
        other_owner = User.objects.create_user(
            email="other-owner@example.com",
            password="test-password",
            role="OWNER",
            business=other_business,
        )
        self.client.force_login(other_owner)
        detail = self.client.get(reverse("retail:purchase_order_detail", args=[order.pk]))
        self.assertEqual(detail.status_code, 404)
        other_suggestion = self.client.get(
            reverse("retail:purchase_order_suggestions"),
            {"supplier": str(supplier.pk)},
        )
        self.assertEqual(other_suggestion.status_code, 404)

    def test_staff_are_blocked_and_accountants_can_only_view_purchasing(self):
        supplier = RetailSupplier.objects.create(
            business=self.business,
            name="Local Supplier",
        )
        staff = User.objects.create_user(
            email="purchasing-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        self.client.force_login(staff)
        self.assertRedirects(
            self.client.get(reverse("retail:suppliers")),
            reverse("dashboard"),
            fetch_redirect_response=False,
        )

        accountant = User.objects.create_user(
            email="purchasing-accountant@example.com",
            password="test-password",
            role="ACCOUNTANT",
            business=self.business,
        )
        self.client.force_login(accountant)
        self.assertContains(
            self.client.get(reverse("retail:suppliers") + "?tab=suppliers"),
            "Local Supplier",
        )
        self.client.post(reverse("retail:suppliers"), {
            "form_type": "supplier",
            "supplier-name": "New Supplier",
            "supplier-phone": "",
            "supplier-email": "",
            "supplier-lead_time_days": "5",
            "supplier-notes": "",
        })
        self.assertFalse(RetailSupplier.objects.filter(name="New Supplier").exists())
        self.assertTrue(RetailSupplier.objects.filter(pk=supplier.pk).exists())

    def test_drawer_totals_include_cash_sales_and_cash_credit_payments(self):
        session = CashDrawerSession.objects.create(
            business=self.business,
            opened_by=self.user,
            opened_at=timezone.now() - timedelta(minutes=30),
            opening_balance=Decimal("50.00"),
        )
        Sale.objects.create(
            business=self.business,
            sale_number="CASH-001",
            payment_method="CASH",
            subtotal=Decimal("35.00"),
            amount_paid=Decimal("35.00"),
            order_status="COMPLETED",
            created_by=self.user,
        )
        credit_sale = Sale.objects.create(
            business=self.business,
            sale_number="CREDIT-001",
            payment_method="CREDIT",
            subtotal=Decimal("100.00"),
            order_status="COMPLETED",
            created_by=self.user,
            sale_date=timezone.now() - timedelta(days=2),
        )
        Payment.objects.create(
            sale=credit_sale,
            business=self.business,
            amount=Decimal("10.00"),
            payment_method="CASH",
            payment_status="COMPLETED",
            created_by=self.user,
        )

        cash_received, payouts, expected = _drawer_totals(session)

        self.assertEqual(cash_received, Decimal("45.00"))
        self.assertEqual(payouts, Decimal("0"))
        self.assertEqual(expected, Decimal("95.00"))

    def test_drawer_payout_and_variance_reconciliation(self):
        drawer_url = reverse("retail:cash_drawer")
        self.client.post(drawer_url, {
            "action": "open",
            "opening_balance": "100.00",
            "notes": "",
        })
        session = CashDrawerSession.objects.get(closed_at__isnull=True)

        self.client.post(drawer_url, {
            "action": "payout",
            "payout_type": "TRANSPORT",
            "description": "Delivery",
            "recipient": "Courier",
            "amount": "30.00",
        })
        self.client.post(drawer_url, {
            "action": "payout",
            "payout_type": "MISC",
            "description": "Over limit",
            "recipient": "",
            "amount": "80.00",
        })
        self.assertEqual(session.payouts.count(), 1)

        self.client.post(drawer_url, {
            "action": "close",
            "counted_balance": "75.00",
            "variance_reason": "",
        })
        session.refresh_from_db()
        self.assertIsNotNone(session.closed_at)
        self.assertEqual(session.variance, Decimal("5.00"))

    def test_drawer_requires_a_note_for_variance_over_configured_limit(self):
        drawer_url = reverse("retail:cash_drawer")
        self.client.post(drawer_url, {"action": "open", "opening_balance": "100.00"})
        session = CashDrawerSession.objects.get(closed_at__isnull=True)

        self.client.post(drawer_url, {
            "action": "close",
            "session_id": str(session.pk),
            "counted_balance": "700.00",
            "variance_reason": "",
        })
        session.refresh_from_db()
        self.assertIsNone(session.closed_at)

        response = self.client.post(drawer_url, {
            "action": "close",
            "session_id": str(session.pk),
            "counted_balance": "700.00",
            "variance_reason": "Short till investigation pending",
        })
        session.refresh_from_db()
        self.assertIsNotNone(session.closed_at)
        self.assertEqual(session.variance, Decimal("600.00"))
        self.assertRedirects(response, reverse("retail:cash_drawer_detail", args=[session.pk]))
        detail = self.client.get(reverse("retail:cash_drawer_detail", args=[session.pk]))
        self.assertContains(detail, "cash-variance-badge is-alert")

    def test_drawer_cash_additions_and_non_cash_totals(self):
        session = CashDrawerSession.objects.create(
            business=self.business,
            opened_by=self.user,
            opened_at=timezone.now() - timedelta(minutes=30),
            opening_balance=Decimal("3000.00"),
        )
        Sale.objects.create(
            business=self.business,
            sale_number="MPESA-DRAWER-001",
            payment_method="M-PESA",
            subtotal=Decimal("150.00"),
            amount_paid=Decimal("150.00"),
            order_status="COMPLETED",
            created_by=self.user,
        )
        Sale.objects.create(
            business=self.business,
            sale_number="CARD-DRAWER-001",
            payment_method="CARD",
            subtotal=Decimal("80.00"),
            amount_paid=Decimal("80.00"),
            order_status="COMPLETED",
            created_by=self.user,
        )
        self.client.post(reverse("retail:cash_drawer"), {
            "action": "addition",
            "amount": "200.00",
            "note": "Float top-up",
        })
        self.assertEqual(CashDrawerAddition.objects.filter(session=session).count(), 1)
        cash_received, payouts, expected = _drawer_totals(session)
        response = self.client.get(reverse("retail:cash_drawer"))
        self.assertEqual(cash_received, Decimal("0"))
        self.assertEqual(payouts, Decimal("0"))
        self.assertEqual(expected, Decimal("3200.00"))
        self.assertContains(response, "M-Pesa (not in drawer)")
        self.assertContains(response, "Card / bank (not in drawer)")
        self.assertContains(response, "150.00")
        self.assertContains(response, "80.00")
        self.assertContains(response, "3200.00")

    def test_cashier_sessions_are_scoped_and_accountant_is_read_only(self):
        drawer_url = reverse("retail:cash_drawer")
        self.client.post(drawer_url, {"action": "open", "opening_balance": "3000"})
        self.client.post(drawer_url, {"action": "open", "opening_balance": "3500"})
        owner_session = CashDrawerSession.objects.get(opened_by=self.user, closed_at__isnull=True)
        self.assertEqual(
            CashDrawerSession.objects.filter(opened_by=self.user, closed_at__isnull=True).count(),
            1,
        )
        staff = User.objects.create_user(
            email="drawer-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        self.client.force_login(staff)
        staff_page = self.client.get(drawer_url)
        self.assertContains(staff_page, "Open your drawer")
        self.assertNotContains(staff_page, "owner@example.com")
        self.client.post(drawer_url, {"action": "open", "opening_balance": "500"})
        staff_session = CashDrawerSession.objects.get(opened_by=staff, closed_at__isnull=True)
        self.assertNotEqual(owner_session.pk, staff_session.pk)
        self.assertEqual(CashDrawerSession.objects.filter(business=self.business, closed_at__isnull=True).count(), 2)
        self.assertRedirects(
            self.client.get(reverse("retail:cash_drawer_detail", args=[owner_session.pk])),
            drawer_url,
            fetch_redirect_response=False,
        )
        self.client.force_login(self.user)
        self.assertContains(self.client.get(drawer_url), "drawer-staff@example.com")

        accountant = User.objects.create_user(
            email="drawer-accountant@example.com",
            password="test-password",
            role="ACCOUNTANT",
            business=self.business,
        )
        self.client.force_login(accountant)
        self.client.post(drawer_url, {
            "action": "close",
            "session_id": str(owner_session.pk),
            "counted_balance": "3000",
        })
        owner_session.refresh_from_db()
        self.assertIsNone(owner_session.closed_at)
        self.assertContains(self.client.get(drawer_url), "view-only access")

    def test_drawer_detail_is_tenant_scoped(self):
        session = CashDrawerSession.objects.create(
            business=self.business,
            opened_by=self.user,
            opening_balance=Decimal("100"),
        )
        other_business = Business.objects.create(
            name="Other Shop",
            email="other@example.com",
            phone_number="0798765432",
            business_type="RETAIL",
        )
        other_owner = User.objects.create_user(
            email="other-owner@example.com",
            password="test-password",
            role="OWNER",
            business=other_business,
        )
        self.client.force_login(other_owner)
        response = self.client.get(reverse("retail:cash_drawer_detail", args=[session.pk]))
        self.assertEqual(response.status_code, 404)

    def test_credit_payments_update_balance_and_reject_overpayment(self):
        sale = Sale.objects.create(
            business=self.business,
            sale_number="CREDIT-002",
            payment_method="CREDIT",
            subtotal=Decimal("100.00"),
            order_status="COMPLETED",
            created_by=self.user,
        )
        credit_url = reverse("retail:credit")

        self.client.post(credit_url, {
            "action": "payment",
            "sale_id": str(sale.pk),
            "amount": "30.00",
            "payment_method": "CASH",
            "reference_number": "",
            "notes": "",
        })
        sale.refresh_from_db()
        self.assertEqual(sale.balance_due, Decimal("70.00"))
        self.assertEqual(sale.payments.count(), 1)

        self.client.post(credit_url, {
            "action": "payment",
            "sale_id": str(sale.pk),
            "amount": "80.00",
            "payment_method": "CASH",
            "reference_number": "",
            "notes": "",
        })
        self.assertEqual(sale.payments.count(), 1)

    def test_retail_business_can_open_retail_workspace(self):
        response = self.client.get(reverse("retail:cash_drawer"))
        self.assertEqual(response.status_code, 200)

    def test_user_without_business_cannot_open_retail_workspace(self):
        admin = User.objects.create_user(
            email="admin@example.com",
            password="test-password",
            role="ADMIN",
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("retail:cash_drawer"))

        self.assertRedirects(response, reverse("platform_admin_dashboard"))

    def test_admin_without_business_does_not_loop_on_dashboard(self):
        admin = User.objects.create_user(
            email="dashboard-admin@example.com",
            password="test-password",
            role="ADMIN",
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("dashboard"), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain, [(reverse("platform_admin_dashboard"), 302)])
