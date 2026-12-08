from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from businesses.models import Business, BusinessSettings
from customers.models import Customer
from expenses.models import Expense, ExpenseCategory, RecurringExpense
from inventory.models import StockCount, StockCountItem
from products.models import Category, Product
from retail.models import RetailCreditDue, RetailSupplier
from sales.models import CustomerMpesaCredit, MpesaTransaction, Payment, Sale, SaleItem

from .action_registry import action_catalog, get_action
from .autopilot import evaluate_policy
from .models import (
    ActionAutonomy,
    AIInsight,
    AutopilotSettings,
    HeldIntakeItem,
    InsightDelivery,
)
from .retail_actions import (
    detect_cycle_counts,
    detect_held_intake_nudges,
    detect_reorder_drafts,
    execute_allocate_customer_credit,
    execute_categorize_expense,
    execute_clearance_proposal,
    execute_cycle_count,
    execute_data_hygiene,
    execute_digest,
    execute_end_of_day_close,
    execute_held_intake_nudge,
    execute_match_mpesa,
    execute_payment_reminder,
    execute_recurring_expense,
    execute_reorder_drafts,
    execute_reorder_parameters,
    execute_count_variance,
    preview_allocate_customer_credit,
    preview_categorize_expense,
    preview_clearance_proposal,
    preview_cycle_count,
    preview_data_hygiene,
    preview_digest,
    preview_end_of_day_close,
    preview_held_intake_nudge,
    preview_match_mpesa,
    preview_payment_reminder,
    preview_recurring_expense,
    preview_reorder_drafts,
    preview_reorder_parameters,
    preview_count_variance,
    record_held_intake_item,
    undo_allocate_customer_credit,
    undo_categorize_expense,
    undo_clearance_proposal,
    undo_cycle_count,
    undo_data_hygiene,
    undo_digest,
    undo_end_of_day_close,
    undo_held_intake_nudge,
    undo_match_mpesa,
    undo_payment_reminder,
    undo_recurring_expense,
    undo_reorder_drafts,
    undo_reorder_parameters,
    undo_count_variance,
)
from .models import AutopilotSettings, EngineActivity


class RetailActionTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Retail Action Shop",
            email="actions@example.com",
            phone_number="0700000191",
            business_type="RETAIL",
            timezone="Africa/Nairobi",
        )
        self.owner = User.objects.create_user(
            email="retail-actions-owner@example.com",
            password="test",
            role="OWNER",
            business=self.business,
        )
        self.manager = User.objects.create_user(
            email="retail-actions-manager@example.com",
            password="test",
            role="MANAGER",
            business=self.business,
        )
        self.settings = AutopilotSettings.objects.create(
            business=self.business,
            autonomy="AUTO",
            paused=False,
        )
        self.supplier = RetailSupplier.objects.create(
            business=self.business,
            name="Main supplier",
            lead_time_days=4,
        )
        self.product = Product.objects.create(
            business=self.business,
            name="Sugar",
            sku="ACT-SUGAR",
            purchase_price=Decimal("80.00"),
            selling_price=Decimal("100.00"),
            current_stock=2,
            minimum_stock=0,
            maximum_stock=None,
            reorder_level=5,
            reorder_quantity=4,
            supplier_name=self.supplier.name,
        )
        self.customer = Customer.objects.create(
            business=self.business,
            name="Amina Hassan",
            phone="0712345678",
            message_consent=True,
        )
        BusinessSettings.objects.create(business=self.business, email_notifications=False)

    def sale(self, *, number, amount, method="CASH", customer=None, when=None, paid=0):
        return Sale.objects.create(
            business=self.business,
            sale_number=number,
            sale_date=when or timezone.now(),
            customer=customer,
            customer_name=customer.name if customer else "",
            customer_phone=customer.phone if customer else "",
            subtotal=Decimal(str(amount)),
            amount_paid=Decimal(str(paid)),
            payment_method=method,
            payment_status="PENDING",
        )

    def run_and_undo(self, action_key, params, dry_run, execute, undo):
        action = get_action(action_key)
        preview = dry_run(self.business, params)
        result = execute(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        undo(self.business, preview, result, params)
        return preview, result

    def test_action_registry_has_detectors_typed_inputs_limits_and_undo(self):
        definitions = action_catalog()
        self.assertEqual(len(definitions), 25)
        for action in definitions:
            with self.subTest(action=action.key):
                self.assertTrue(callable(action.detector))
                self.assertTrue(callable(action.dry_run))
                self.assertTrue(callable(action.executor))
                self.assertEqual(action.reversible, callable(action.undo_handler))
                if action.key.startswith("profit.") and action.key != "profit.apply_price":
                    self.assertFalse(action.reversible)
                self.assertTrue(action.input_schema["type"] == "object")
                self.assertGreaterEqual(action.minimum_readiness, 0)
                self.assertGreaterEqual(action.limits.max_per_day, 1)

    def test_each_action_enforces_its_limit_and_readiness_policy(self):
        readiness = {
            "score": 0,
            "history_days": 0,
            "active_products": 0,
            "checks": [],
            "fixes": ["Add cost prices and sales history."],
        }
        for action in action_catalog():
            if action.key == "expenses.record_assistant_expense":
                params = {
                    "title": "Transport",
                    "amount": "50001",
                    "expense_date": "2026-01-01",
                    "payment_method": "CASH",
                    "vendor": "",
                    "notes": "",
                }
            else:
                params = {}
                for name, schema in action.input_schema.get("properties", {}).items():
                    if schema.get("format") == "uuid":
                        params[name] = str(uuid4())
                    elif schema.get("type") == "string":
                        params[name] = (
                            "1"
                            if name == "new_price"
                            else (schema.get("enum") or ["2026-01-01"])[0]
                        )
            config, _ = ActionAutonomy.objects.update_or_create(
                business=self.business,
                action_key=action.key,
                defaults={"autonomy": action.default_autonomy},
            )
            ActionAutonomy.objects.filter(pk=config.pk).update(
                created_at=timezone.now() - timedelta(days=20),
            )
            with self.subTest(action=action.key, case="readiness"), override_settings():
                from unittest.mock import patch

                with patch("ai_engine.autopilot.calculate_data_readiness", return_value=readiness):
                    result = evaluate_policy(
                        action.key,
                        params,
                        self.business,
                        {"actor": self.owner},
                        {"estimated_value": "0", "item_count": 0},
                    )
                if action.minimum_readiness or action.minimum_history_days:
                    self.assertIn(result.effective_mode, {"suggest", "shadow"})
            with self.subTest(action=action.key, case="limit"):
                over_limit = Decimal(action.limits.max_value_per_action) + Decimal("1")
                preview = {
                    "estimated_value": str(over_limit),
                    "total_value": str(over_limit),
                    "item_count": 1,
                }
                if action.value_from_preview(preview) <= 0:
                    continue
                result = evaluate_policy(
                    action.key,
                    params,
                    self.business,
                    {"actor": self.owner},
                    preview,
                )
                self.assertEqual(result.decision, "DENY")
                self.assertTrue(any("per-action limit" in reason for reason in result.reasons))
        for action in action_catalog():
            if action.risk == "high":
                self.assertNotIn(action.maximum_autonomy, {"PREPARE", "AUTO"})

    def test_mpesa_detector_requires_one_exact_recent_sale_and_undoes_match(self):
        sale = self.sale(
            number="MPESA-EXACT",
            amount=370,
            method="M-PESA",
            customer=self.customer,
            when=timezone.now() - timedelta(minutes=5),
        )
        transaction = MpesaTransaction.objects.create(
            business=self.business,
            transaction_type="C2B",
            phone=self.customer.phone,
            amount=Decimal("370.00"),
            status="success",
            mpesa_receipt="QGH1234567",
            raw_callback={"BillRefNumber": ""},
        )
        params = {"transaction_id": str(transaction.pk)}
        self.assertEqual(detect_reorder_drafts(self.business), [{}])
        preview = preview_match_mpesa(self.business, params)
        self.assertTrue(preview["auto_safe"])
        self.assertEqual(preview["sale_id"], str(sale.pk))
        result = execute_match_mpesa(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        self.assertEqual(Payment.objects.filter(business=self.business).count(), 1)
        undo_match_mpesa(self.business, preview, result, params)
        self.assertEqual(Payment.objects.filter(business=self.business).count(), 0)
        transaction.refresh_from_db()
        sale.refresh_from_db()
        self.assertIsNone(transaction.sale_id)
        self.assertEqual(sale.amount_paid, Decimal("0"))

    def test_mpesa_ambiguous_sale_is_suggestion_only(self):
        self.sale(number="MPESA-A", amount=370, method="M-PESA")
        self.sale(number="MPESA-B", amount=370, method="M-PESA")
        transaction = MpesaTransaction.objects.create(
            business=self.business,
            transaction_type="C2B",
            phone=self.customer.phone,
            amount=Decimal("370.00"),
            status="success",
            mpesa_receipt="QGH7654321",
        )
        preview = preview_match_mpesa(self.business, {"transaction_id": str(transaction.pk)})
        self.assertFalse(preview["auto_safe"])
        self.assertTrue(preview["force_suggest"])
        self.assertIn("customer_credit_option", preview)
        self.assertEqual(Payment.objects.filter(business=self.business).count(), 0)

    def test_mpesa_match_window_uses_provider_event_time(self):
        event_time = timezone.now() - timedelta(minutes=5)
        sale = self.sale(
            number="MPESA-EVENT-TIME",
            amount=370,
            method="M-PESA",
            customer=self.customer,
            when=event_time - timedelta(minutes=1),
        )
        transaction = MpesaTransaction.objects.create(
            business=self.business,
            transaction_type="C2B",
            phone=self.customer.phone,
            amount=Decimal("370.00"),
            status="success",
            mpesa_receipt="EVENTTIME123",
            raw_callback={"TransTime": event_time.isoformat()},
        )
        MpesaTransaction.objects.filter(pk=transaction.pk).update(
            created_at=event_time - timedelta(hours=3),
        )
        preview = preview_match_mpesa(
            self.business,
            {"transaction_id": str(transaction.pk)},
        )
        self.assertTrue(preview["auto_safe"])
        self.assertEqual(preview["sale_id"], str(sale.pk))

    def test_mpesa_does_not_duplicate_a_paid_sale(self):
        event_time = timezone.now() - timedelta(minutes=5)
        self.sale(
            number="MPESA-ALREADY-PAID",
            amount=370,
            method="M-PESA",
            customer=self.customer,
            when=event_time - timedelta(minutes=1),
            paid=370,
        )
        transaction = MpesaTransaction.objects.create(
            business=self.business,
            transaction_type="C2B",
            phone=self.customer.phone,
            amount=Decimal("370.00"),
            status="success",
            mpesa_receipt="PAIDSALE123",
            raw_callback={"TransTime": event_time.isoformat()},
        )
        preview = preview_match_mpesa(
            self.business,
            {"transaction_id": str(transaction.pk)},
        )
        self.assertFalse(preview["auto_safe"])
        self.assertTrue(preview["force_suggest"])
        self.assertEqual(Payment.objects.filter(business=self.business).count(), 0)

    def test_customer_credit_allocates_oldest_sale_first_and_undoes(self):
        oldest = self.sale(
            number="CREDIT-OLD",
            amount=600,
            method="CREDIT",
            customer=self.customer,
            when=timezone.now() - timedelta(days=3),
        )
        newer = self.sale(
            number="CREDIT-NEW",
            amount=700,
            method="CREDIT",
            customer=self.customer,
            when=timezone.now() - timedelta(days=1),
        )
        txn = MpesaTransaction.objects.create(
            business=self.business,
            transaction_type="C2B",
            phone=self.customer.phone,
            amount=Decimal("1000"),
            status="success",
            mpesa_receipt="CREDIT12345",
        )
        credit = CustomerMpesaCredit.objects.create(
            business=self.business,
            customer=self.customer,
            transaction=txn,
            amount=Decimal("1000"),
            created_by=self.owner,
        )
        params = {"credit_id": str(credit.pk)}
        preview = preview_allocate_customer_credit(self.business, params)
        self.assertEqual(preview["allocations"][0]["sale_id"], str(oldest.pk))
        result = execute_allocate_customer_credit(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        oldest.refresh_from_db()
        newer.refresh_from_db()
        credit.refresh_from_db()
        self.assertEqual(oldest.balance_due, Decimal("0"))
        self.assertEqual(newer.balance_due, Decimal("300"))
        self.assertEqual(credit.amount, Decimal("0"))
        undo_allocate_customer_credit(self.business, preview, result, params)
        oldest.refresh_from_db()
        newer.refresh_from_db()
        credit.refresh_from_db()
        self.assertEqual(oldest.amount_paid, Decimal("0"))
        self.assertEqual(newer.amount_paid, Decimal("0"))
        self.assertEqual(credit.amount, Decimal("1000"))

    def test_expense_categorization_uses_repeated_vendor_history_and_undoes(self):
        category = ExpenseCategory.objects.create(business=self.business, name="Transport")
        for index in range(3):
            Expense.objects.create(
                business=self.business,
                category=category,
                title=f"Delivery {index}",
                vendor="Fast Courier",
                amount=Decimal("100"),
            )
        target = Expense.objects.create(
            business=self.business,
            title="Courier delivery",
            vendor="Fast Courier",
            amount=Decimal("150"),
        )
        params = {"expense_id": str(target.pk)}
        preview = preview_categorize_expense(self.business, params)
        self.assertTrue(preview["high_confidence"])
        result = execute_categorize_expense(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        target.refresh_from_db()
        self.assertEqual(target.category_id, category.pk)
        undo_categorize_expense(self.business, preview, result, params)
        target.refresh_from_db()
        self.assertIsNone(target.category_id)

    def test_recurring_expense_is_prepared_and_reversible(self):
        schedule = RecurringExpense.objects.create(
            business=self.business,
            title="Shop rent",
            amount=Decimal("12000"),
            next_due_date=timezone.localdate(),
            created_by=self.owner,
        )
        params = {"schedule_id": str(schedule.pk)}
        preview = preview_recurring_expense(self.business, params)
        result = execute_recurring_expense(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        self.assertEqual(Expense.objects.filter(recurring_schedule=schedule).count(), 1)
        undo_recurring_expense(self.business, preview, result, params)
        schedule.refresh_from_db()
        self.assertEqual(Expense.objects.filter(recurring_schedule=schedule).count(), 0)
        self.assertEqual(schedule.next_due_date, date.fromisoformat(preview["due_date"]))

    def test_reorder_parameters_use_sales_history_and_undo(self):
        self.product.reorder_level = 0
        self.product.save(update_fields=["reorder_level"])
        sale = self.sale(number="LEVEL-SALE", amount=1000, when=timezone.now() - timedelta(days=2))
        SaleItem.objects.create(
            sale=sale,
            product=self.product,
            quantity=14,
            unit_price=Decimal("100"),
            cost_price=Decimal("80"),
            tax_rate=Decimal("0"),
        )
        params = {"product_id": str(self.product.pk)}
        preview = preview_reorder_parameters(self.business, params)
        self.assertTrue(preview["autofill_only"])
        result = execute_reorder_parameters(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        self.product.refresh_from_db()
        self.assertGreater(self.product.maximum_stock, 0)
        undo_reorder_parameters(self.business, preview, result, params)
        self.product.refresh_from_db()
        self.assertIsNone(self.product.maximum_stock)
        self.assertEqual(self.product.reorder_level, 0)

    def test_purchase_orders_group_by_supplier_and_can_be_undone(self):
        suppliers = {}
        products = []
        for name in ("Sugar Co", "Oil Co", "Milk Co"):
            supplier = RetailSupplier.objects.create(
                business=self.business,
                name=name,
                lead_time_days=3,
            )
            suppliers[name] = supplier
            products.append(Product.objects.create(
                business=self.business,
                name=name.split()[0],
                sku=f"ACT-TEST-{name.split()[0].upper()}",
                purchase_price=Decimal("50"),
                selling_price=Decimal("70"),
                current_stock=1,
                reorder_level=3,
                reorder_quantity=2,
                supplier_name=name,
            ))
        preview = preview_reorder_drafts(self.business, {})
        self.assertEqual(preview["order_count"], 4)
        result = execute_reorder_drafts(
            self.business,
            {},
            {"actor": self.owner, "expected_preview": preview},
        )
        orders = list(self.business.retail_purchase_orders.all())
        self.assertEqual(len(orders), 4)
        self.assertEqual(
            {order.supplier.name for order in orders},
            {supplier.name for supplier in suppliers.values()} | {self.supplier.name},
        )
        self.assertTrue(all(order.status == "DRAFT" for order in orders))
        undo_reorder_drafts(self.business, preview, result, {})
        self.assertEqual(self.business.retail_purchase_orders.count(), 0)

    def test_cycle_count_detector_prepares_short_count_task_and_undoes(self):
        monday = timezone.make_aware(datetime.combine(date(2026, 12, 7), time(12)))
        self.assertEqual(detect_cycle_counts(self.business, monday), [{}])
        preview = preview_cycle_count(self.business, {})
        result = execute_cycle_count(
            self.business,
            {},
            {"actor": self.owner, "expected_preview": preview},
        )
        count = StockCount.objects.get(pk=result["stock_count_id"])
        self.assertEqual(count.status, "DRAFT")
        self.assertEqual(count.items.count(), 1)
        undo_cycle_count(self.business, preview, result, {})
        self.assertFalse(StockCount.objects.filter(pk=count.pk).exists())

    def test_count_variance_requires_manager_and_undoes_stock_adjustment(self):
        count = StockCount.objects.create(
            business=self.business,
            status="IN_PROGRESS",
            created_by=self.owner,
        )
        StockCountItem.objects.create(
            stock_count=count,
            product=self.product,
            expected_quantity=2,
            counted_quantity=1,
            unit_cost=Decimal("80"),
        )
        params = {"stock_count_id": str(count.pk)}
        preview = preview_count_variance(self.business, params)
        result = execute_count_variance(
            self.business,
            params,
            {"approved_by": self.manager, "expected_preview": preview},
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 1)
        undo_count_variance(self.business, preview, result, params)
        self.product.refresh_from_db()
        count.refresh_from_db()
        self.assertEqual(self.product.current_stock, 2)
        self.assertEqual(count.status, "IN_PROGRESS")

    def test_end_of_day_close_creates_a_reversible_in_app_cashup(self):
        today = timezone.localdate()
        sale = self.sale(number="CASHUP-1", amount=500, method="CASH", paid=500)
        params = {"close_date": today.isoformat()}
        preview = preview_end_of_day_close(self.business, params)
        self.assertEqual(preview["cash_received"], "500")
        result = execute_end_of_day_close(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        self.assertTrue(AIInsight.objects.filter(
            business=self.business,
            pk=result["insight_id"],
            insight_kind="autopilot_cashup",
        ).exists())
        undo_end_of_day_close(self.business, preview, result, params)
        self.assertFalse(AIInsight.objects.filter(pk=result["insight_id"]).exists())

    def test_payment_reminder_respects_consent_promises_language_and_wa_link(self):
        sale = self.sale(
            number="REMINDER-1",
            amount=900,
            method="CREDIT",
            customer=self.customer,
            paid=0,
        )
        self.customer.preferred_language = "sw"
        self.customer.save(update_fields=["preferred_language"])
        due = RetailCreditDue.objects.create(
            business=self.business,
            sale=sale,
            due_date=timezone.localdate() - timedelta(days=4),
            promised_to_pay_date=timezone.localdate() - timedelta(days=1),
        )
        params = {"credit_due_id": str(due.pk)}
        preview = preview_payment_reminder(self.business, params)
        self.assertIn("Hujambo", preview["message"])
        self.assertIn("wa.me/254712345678", preview["wa_link"])
        result = execute_payment_reminder(
            self.business,
            params,
            {"approved_by": self.owner, "expected_preview": preview},
        )
        self.assertEqual(result["delivery"], "owner_whatsapp_link")
        undo_payment_reminder(self.business, preview, result, params)
        self.assertFalse(AIInsight.objects.filter(pk=result["insight_id"]).exists())

    def test_data_hygiene_fills_only_brand_supported_blank_category(self):
        category = Category.objects.create(
            business=self.business,
            name="Groceries",
        )
        for index in range(3):
            Product.objects.create(
                business=self.business,
                name=f"Brand item {index}",
                sku=f"BRAND-{index}",
                category=category,
                metadata={"brand": "House Brand"},
                purchase_price=Decimal("10"),
                selling_price=Decimal("15"),
            )
        target = Product.objects.create(
            business=self.business,
            name="Brand item new",
            sku="BRAND-NEW",
            metadata={"brand": "House Brand"},
        )
        params = {"product_id": str(target.pk)}
        preview = preview_data_hygiene(self.business, params)
        self.assertTrue(preview["auto_safe"])
        result = execute_data_hygiene(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        target.refresh_from_db()
        self.assertEqual(target.category_id, category.pk)
        undo_data_hygiene(self.business, preview, result, params)
        target.refresh_from_db()
        self.assertIsNone(target.category_id)

    def test_held_intake_detector_nudges_only_after_24_hours_and_undoes(self):
        held_at = timezone.now() - timedelta(hours=25)
        item = record_held_intake_item(
            business=self.business,
            source_key="inbound-1",
            summary="Customer asked whether cooking oil is available.",
            held_at=held_at,
        )
        self.assertEqual(detect_held_intake_nudges(self.business), [{"held_item_id": str(item.pk)}])
        params = {"held_item_id": str(item.pk)}
        preview = preview_held_intake_nudge(self.business, params)
        result = execute_held_intake_nudge(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        item.refresh_from_db()
        self.assertIsNotNone(item.last_notified_at)
        undo_held_intake_nudge(self.business, preview, result, params)
        item.refresh_from_db()
        self.assertIsNone(item.last_notified_at)
        self.assertFalse(AIInsight.objects.filter(pk=result["insight_id"]).exists())

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_weekly_digest_uses_enabled_email_and_undo_keeps_delivery_audit(self):
        settings = BusinessSettings.objects.get(business=self.business)
        settings.email_notifications = True
        settings.save(update_fields=["email_notifications"])
        sale = self.sale(number="DIGEST-1", amount=125, paid=125)
        params = {
            "period": "weekly",
            "period_start": timezone.localdate().isoformat(),
            "period_end": timezone.localdate().isoformat(),
        }
        preview = preview_digest(self.business, params)
        result = execute_digest(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(InsightDelivery.objects.filter(
            insight_id=result["insight_id"],
            status="SENT",
        ).exists())
        undo_digest(self.business, preview, result, params)
        insight = AIInsight.objects.get(pk=result["insight_id"])
        self.assertEqual(insight.status, "dismissed")
        self.assertTrue(InsightDelivery.objects.filter(insight=insight, status="SENT").exists())

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_daily_digest_does_not_send_an_immediate_email(self):
        settings = BusinessSettings.objects.get(business=self.business)
        settings.email_notifications = True
        settings.alert_weekly_summary = True
        settings.save(update_fields=["email_notifications", "alert_weekly_summary"])
        params = {
            "period": "daily",
            "period_start": timezone.localdate().isoformat(),
            "period_end": timezone.localdate().isoformat(),
        }
        preview = preview_digest(self.business, params)
        result = execute_digest(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(InsightDelivery.objects.filter(
            insight_id=result["insight_id"],
            channel="EMAIL",
        ).exists())

    def test_clearance_is_a_suggestion_and_never_changes_price(self):
        Product.objects.filter(pk=self.product.pk).update(
            created_at=timezone.now() - timedelta(days=120),
        )
        params = {"product_id": str(self.product.pk)}
        preview = preview_clearance_proposal(self.business, params)
        self.assertTrue(preview["force_suggest"])
        before_price = self.product.selling_price
        result = execute_clearance_proposal(
            self.business,
            params,
            {"actor": self.owner, "expected_preview": preview},
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.selling_price, before_price)
        undo_clearance_proposal(self.business, preview, result, params)
        self.assertFalse(AIInsight.objects.filter(pk=result["insight_id"]).exists())

    def test_foreign_business_records_are_not_visible_to_actions(self):
        other = Business.objects.create(
            name="Other retail shop",
            email="other-actions@example.com",
            phone_number="0700000192",
        )
        foreign = MpesaTransaction.objects.create(
            business=other,
            transaction_type="C2B",
            amount=Decimal("370"),
            status="success",
            mpesa_receipt="OTHER12345",
        )
        with self.assertRaises(ValueError):
            preview_match_mpesa(self.business, {"transaction_id": str(foreign.pk)})
        self.assertEqual(detect_held_intake_nudges(self.business), [])
        self.assertFalse(AIInsight.objects.filter(business=self.business, related_entity_id=str(foreign.pk)).exists())
