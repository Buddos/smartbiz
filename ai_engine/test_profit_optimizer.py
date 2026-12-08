from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone

from businesses.models import Business, BusinessSettings
from expenses.models import Expense, ExpenseCategory
from inventory.models import StockCount, StockCountItem
from products.models import Category, Product
from retail.models import (
    RetailCreditDue,
    RetailPurchaseOrder,
    RetailPurchaseOrderItem,
    RetailPurchaseOrderReceipt,
    RetailPurchaseOrderReceiptItem,
    RetailSupplier,
)
from sales.models import Sale, SaleItem

from .action_registry import action_catalog, get_action
from .models import AIRecommendation, AutopilotSettings, FeatureSnapshot, PlanItem, PlanRun
from .profit_optimizer import (
    _credit_assessment,
    _confidence_for_business,
    _margin_leak_findings,
    _proposed_shelf_price,
    compare_price_change_to_controls,
    detect_assortment,
    detect_dead_stock,
    detect_expense_optimization,
    detect_margin_leaks,
    execute_apply_price,
    measure_recommendation_outcomes,
    often_bought_hints,
    preview_apply_price,
    preview_assortment,
    preview_basket_cross_sell,
    preview_credit_optimization,
    preview_dead_stock,
    preview_expense_optimization,
    preview_loss_review,
    preview_margin_leak,
    preview_peak_hours,
    preview_pricing_guidance,
    preview_replenishment_economics,
    thresholded_detector,
    undo_apply_price,
)
from accounts.models import User
from sales.views import _validated_cross_sell_events


class ProfitOptimizerTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Baraka Retail",
            email="baraka-optimizer@example.com",
            phone_number="0700000360",
            business_type="RETAIL",
            timezone="Africa/Nairobi",
        )
        self.settings = BusinessSettings.objects.create(
            business=self.business,
            target_gross_margin_percent=Decimal("12.00"),
        )
        self.category = Category.objects.create(
            business=self.business,
            name="Groceries",
        )
        self.sugar = self.product(
            "Kabras Sugar",
            "SUGAR-001",
            cost="172",
            price="195",
            stock=20,
        )
        self.oil = self.product(
            "Fresh Fri Cooking Oil",
            "OIL-001",
            cost="200",
            price="250",
            stock=0,
        )
        self.milk = self.product(
            "Brookside Milk",
            "MILK-001",
            cost="40",
            price="60",
            stock=9,
        )
        self.harpic = self.product(
            "Harpic",
            "HARPIC-001",
            cost="270",
            price="320",
            stock=12,
        )
        self.tea = self.product(
            "Ketepa Tea",
            "TEA-001",
            cost="100",
            price="150",
            stock=25,
        )
        self.supplier = RetailSupplier.objects.create(
            business=self.business,
            name="Baraka Wholesaler",
            lead_time_days=3,
        )
        self.customer = self._customer("Mercy Wambui", "0712345000")
        self.owner = User.objects.create_user(
            email="baraka-optimizer-owner@example.com",
            password="test",
            role="OWNER",
            business=self.business,
        )
        AutopilotSettings.objects.create(
            business=self.business,
            autonomy="AUTO",
            paused=False,
        )

    def product(self, name, sku, *, cost, price, stock):
        return Product.objects.create(
            business=self.business,
            name=name,
            sku=sku,
            category=self.category,
            purchase_price=Decimal(cost),
            selling_price=Decimal(price),
            current_stock=stock,
            reorder_level=5,
            reorder_quantity=10,
        )

    def _customer(self, name, phone):
        from customers.models import Customer

        return Customer.objects.create(
            business=self.business,
            name=name,
            phone=phone,
        )

    def _sale(self, product, day, *, quantity=1, price=None, customer=None, method="CASH", paid=None):
        price = Decimal(str(price if price is not None else product.selling_price))
        total = price * quantity
        when = datetime.combine(day, time(12), tzinfo=ZoneInfo(self.business.timezone))
        sale = Sale.objects.create(
            business=self.business,
            sale_number=f"OPT-{uuid4().hex[:12]}",
            sale_date=when,
            customer=customer,
            customer_name=customer.name if customer else "",
            customer_phone=customer.phone if customer else "",
            subtotal=total,
            total=total,
            amount_paid=total if paid is None and method != "CREDIT" else Decimal(str(paid or "0")),
            payment_method=method,
            payment_status="PAID" if method != "CREDIT" else "PENDING",
        )
        SaleItem.objects.create(
            sale=sale,
            product=product,
            product_name=product.name,
            product_sku=product.sku,
            unit=product.unit,
            unit_price=price,
            cost_price=product.purchase_price,
            quantity=quantity,
        )
        return sale

    def _sell_daily(self, product, days, *, quantity=1):
        today = timezone.localdate()
        return [
            self._sale(product, today - timedelta(days=offset), quantity=quantity)
            for offset in range(days)
        ]

    def _record_received_cost(self, unit_cost, received_at):
        order = RetailPurchaseOrder.objects.create(
            business=self.business,
            supplier=self.supplier,
            status="RECEIVED",
        )
        item = RetailPurchaseOrderItem.objects.create(
            order=order,
            product=self.sugar,
            quantity=10,
            received_quantity=10,
            unit_cost=Decimal(unit_cost),
        )
        receipt = RetailPurchaseOrderReceipt.objects.create(
            order=order,
            received_at=received_at,
        )
        RetailPurchaseOrderReceiptItem.objects.create(
            receipt=receipt,
            order_item=item,
            quantity=10,
            actual_unit_cost=Decimal(unit_cost),
        )

    def test_p1_detects_sugar_price_lag_and_returns_a_range(self):
        self._sell_daily(self.sugar, 30, quantity=2)
        now = timezone.now()
        self._record_received_cost("168", now - timedelta(days=40))
        self._record_received_cost("172", now - timedelta(days=5))

        finding = _margin_leak_findings(self.business, self.sugar)
        preview = preview_margin_leak(self.business, {"product_id": str(self.sugar.pk)})

        self.assertIn("supplier_cost_increase_not_passed_on", finding["reasons"])
        self.assertEqual(preview["suggested_price"], "198.00")
        self.assertLessEqual(Decimal(preview["suggested_price"]), Decimal("195") * Decimal("1.08"))
        self.assertLess(
            Decimal(preview["impact_estimate"]["monthly_profit_kes"]["low"]),
            Decimal(preview["impact_estimate"]["monthly_profit_kes"]["high"]),
        )
        self.assertTrue(detect_margin_leaks(self.business))

    def test_p2_price_is_capped_and_keeps_target_margin(self):
        today = timezone.localdate()
        for week in range(8):
            self._sale(
                self.sugar,
                today - timedelta(days=week * 7),
                quantity=2,
            )

        preview = preview_pricing_guidance(
            self.business,
            {"product_id": str(self.sugar.pk)},
        )
        proposed = Decimal(preview["suggested_price"])
        self.assertLessEqual(proposed, Decimal(self.sugar.selling_price) * Decimal("1.08"))
        self.assertGreaterEqual(
            (proposed - self.sugar.purchase_price) / proposed * 100,
            self.settings.target_gross_margin_percent,
        )
        self.assertEqual(preview["baseline_metrics"]["control_group_product_ids"], [])
        self.assertFalse(preview["baseline_metrics"]["control_group_product_ids"])
        with self.assertRaisesRegex(ValueError, "8% change limit"):
            preview_pricing_guidance(
                self.business,
                {"product_id": str(self.sugar.pk), "requested_price": "211.00"},
            )
        with self.assertRaisesRegex(ValueError, "target margin"):
            preview_pricing_guidance(
                self.business,
                {"product_id": str(self.sugar.pk), "requested_price": "195.01"},
            )

    def test_p3_uses_only_observed_stockout_days_and_flags_a_items(self):
        today = timezone.localdate()
        self._sell_daily(self.oil, 30, quantity=3)
        self._sell_daily(self.milk, 30, quantity=5)
        FeatureSnapshot.objects.create(
            business=self.business,
            product=self.oil,
            feature_date=today,
            features={"stock_level": 0},
        )
        FeatureSnapshot.objects.create(
            business=self.business,
            product=self.milk,
            feature_date=today,
            features={"stock_level": 0},
        )

        oil = preview_assortment(self.business, {"product_id": str(self.oil.pk)})
        milk = preview_assortment(self.business, {"product_id": str(self.milk.pk)})

        self.assertEqual(oil["abc_class"], "A")
        self.assertEqual(oil["stockout_days"], 1)
        self.assertEqual(milk["abc_class"], "A")
        self.assertEqual(milk["stockout_days"], 1)
        flagged = {row["product_id"] for row in detect_assortment(self.business)}
        self.assertIn(str(self.oil.pk), flagged)
        self.assertIn(str(self.milk.pk), flagged)

    def test_p4_supplier_and_transport_analysis_returns_a_range(self):
        self._sell_daily(self.sugar, 15)
        preview = preview_replenishment_economics(self.business, {})
        self.assertTrue(preview["low_stock_products"])
        self.assertIn("monthly_profit_kes", preview["impact_estimate"])

    def test_p5_harpic_clearance_stays_suggest_only_and_counts_cash(self):
        self.assertIn({"product_id": str(self.harpic.pk)}, detect_dead_stock(self.business))
        preview = preview_dead_stock(self.business, str(self.harpic.pk))
        self.assertEqual(Decimal(preview["cash_tied_up"]), Decimal("3240"))
        self.assertTrue(preview["force_suggest"])
        self.assertIn("margin_given_up_kes", preview["impact_estimate"])

    def test_p6_mercy_score_uses_only_credit_repayment_history(self):
        today = timezone.localdate()
        sale = self._sale(
            self.sugar,
            today - timedelta(days=45),
            quantity=40,
            customer=self.customer,
            method="CREDIT",
            paid=Decimal("1000"),
        )
        RetailCreditDue.objects.create(
            business=self.business,
            sale=sale,
            due_date=today - timedelta(days=15),
        )
        score = _credit_assessment(self.business, self.customer.pk)
        preview = preview_credit_optimization(
            self.business,
            {"customer_id": str(self.customer.pk)},
        )
        self.assertLess(score["score"], 40)
        self.assertIn("pausing further credit", preview["advice"])
        self.assertGreater(
            Decimal(preview["impact_estimate"]["monthly_profit_kes"]["high"]),
            Decimal(preview["impact_estimate"]["monthly_profit_kes"]["low"]),
        )

    def test_p7_loss_review_lists_records_without_accusations(self):
        count = StockCount.objects.create(
            business=self.business,
            count_number="SC-OPT-001",
            status="COMPLETED",
        )
        StockCountItem.objects.create(
            stock_count=count,
            product=self.sugar,
            expected_quantity=10,
            counted_quantity=9,
            difference=-1,
        )
        preview = preview_loss_review(self.business, {})
        self.assertEqual(len(preview["review_items"]["stock_variances"]), 1)
        self.assertIn("No cause is inferred", preview["summary"])

    def test_p8_cross_sell_hints_are_based_on_repeated_shop_baskets(self):
        today = timezone.localdate()
        for offset in range(3):
            day = today - timedelta(days=offset)
            sugar_sale = self._sale(self.sugar, day, quantity=1)
            SaleItem.objects.create(
                sale=sugar_sale,
                product=self.tea,
                product_name=self.tea.name,
                product_sku=self.tea.sku,
                unit=self.tea.unit,
                unit_price=self.tea.selling_price,
                cost_price=self.tea.purchase_price,
                quantity=1,
            )

        hints = often_bought_hints(self.business, [self.sugar.pk])
        preview = preview_basket_cross_sell(self.business, {})
        self.assertEqual(hints[str(self.sugar.pk)]["name"], self.tea.name)
        self.assertEqual(preview["pairs"][0]["basket_count"], 3)

    def test_p8_tracks_validated_extra_items_per_sale_after_acceptance(self):
        today = timezone.localdate()
        for offset in range(3):
            sale = self._sale(self.sugar, today - timedelta(days=offset + 2))
            SaleItem.objects.create(
                sale=sale,
                product=self.tea,
                product_name=self.tea.name,
                product_sku=self.tea.sku,
                unit=self.tea.unit,
                unit_price=self.tea.selling_price,
                cost_price=self.tea.purchase_price,
                quantity=1,
            )
        accepted_at = timezone.now() - timedelta(days=16)
        sale = self._sale(
            self.sugar,
            accepted_at.date() + timedelta(days=7),
        )
        SaleItem.objects.create(
            sale=sale,
            product=self.tea,
            product_name=self.tea.name,
            product_sku=self.tea.sku,
            unit=self.tea.unit,
            unit_price=self.tea.selling_price,
            cost_price=self.tea.purchase_price,
            quantity=2,
        )
        events = _validated_cross_sell_events(
            self.business,
            list(sale.sale_items.all()),
            [{
                "source_product_id": str(self.sugar.pk),
                "suggested_product_id": str(self.tea.pk),
            }],
        )
        self.assertEqual(events[0]["added_quantity"], 2)
        sale.metadata = {"cross_sell_additions": events}
        sale.save(update_fields=["metadata"])
        recommendation = AIRecommendation.objects.create(
            business=self.business,
            category="Profit",
            title="Often bought together",
            suggestion="Review POS hints.",
            status="ACCEPTED",
            action_key="profit.basket_cross_sell",
            accepted_at=accepted_at,
            baseline_metrics={"pairs": [[str(self.sugar.pk), str(self.tea.pk)]]},
            impact_estimate={"monthly_profit_kes": {"low": "1", "high": "5"}},
        )

        measure_recommendation_outcomes(self.business)
        recommendation.refresh_from_db()
        actual = recommendation.outcome_measurements["14"]["actual_metrics"]
        self.assertEqual(actual["extra_items_added"], 2)
        self.assertGreater(actual["extra_items_per_sale"], 0)

    def test_p9_peak_hours_and_p10_electricity_increase(self):
        self._sell_daily(self.sugar, 20)
        peak = preview_peak_hours(self.business, {})
        self.assertTrue(peak["peak_hours"])

        category = ExpenseCategory.objects.create(
            business=self.business,
            name="Electricity",
        )
        today = timezone.localdate()
        Expense.objects.create(
            business=self.business,
            category=category,
            title="Electricity bill",
            vendor="KPLC",
            amount=Decimal("2500"),
            expense_date=today - timedelta(days=45),
        )
        Expense.objects.create(
            business=self.business,
            category=category,
            title="Electricity bill",
            vendor="KPLC",
            amount=Decimal("3500"),
            expense_date=today - timedelta(days=5),
        )
        self.assertTrue(detect_expense_optimization(self.business))
        expense = preview_expense_optimization(self.business, {})
        self.assertTrue(expense["vendor_increases"])
        self.assertIn("monthly_profit_kes", expense["impact_estimate"])

    def test_price_control_comparison_and_impact_ranges_do_not_collapse_to_exact_values(self):
        comparison = compare_price_change_to_controls(
            product_before=100,
            product_after=80,
            control_before=200,
            control_after=210,
        )
        self.assertEqual(comparison["product_unit_change_percent"], "-20.00")
        self.assertEqual(comparison["control_group_used"], True)
        self.assertEqual(_proposed_shelf_price(Decimal("195"), Decimal("172"), Decimal("12")), Decimal("198.00"))

    def test_accepted_recommendations_store_14_and_30_day_outcomes(self):
        today = timezone.localdate()
        self._sell_daily(self.sugar, 20)
        accepted_at = timezone.now() - timedelta(days=31)
        recommendation = AIRecommendation.objects.create(
            business=self.business,
            category="Profit",
            title="Margin review",
            suggestion="Review margin",
            status="ACCEPTED",
            action_key="profit.margin_leak",
            action_params={"product_id": str(self.sugar.pk)},
            accepted_at=accepted_at,
            baseline_metrics={"product_id": str(self.sugar.pk)},
            impact_estimate={
                "monthly_profit_kes": {"low": "10", "high": "20"},
                "confidence": 0.7,
            },
        )

        self.assertEqual(measure_recommendation_outcomes(self.business), 2)
        recommendation.refresh_from_db()
        self.assertEqual(set(recommendation.outcome_measurements), {"14", "30"})
        self.assertIn("actual_metrics", recommendation.outcome_measurements["14"])

    def test_optimizer_registry_is_shop_scoped_and_high_risk_price_never_auto(self):
        action_keys = {action.key for action in action_catalog()}
        self.assertIn("profit.apply_price", action_keys)
        action = get_action("profit.apply_price")
        self.assertEqual(action.risk, "high")
        self.assertEqual(action.maximum_autonomy, "SUGGEST")
        other = Business.objects.create(
            name="Another Shop",
            email="other-optimizer@example.com",
            phone_number="0700000361",
            business_type="RETAIL",
        )
        with self.assertRaisesRegex(ValueError, "no longer active"):
            preview_margin_leak(other, {"product_id": str(self.sugar.pk)})
        with self.assertRaises(ValueError):
            preview_apply_price(other, {
                "product_id": str(self.sugar.pk),
                "new_price": "198.00",
                "recommendation_id": str(uuid4()),
            })

    def test_shop_feedback_tunes_suggestion_threshold_without_cross_shop_data(self):
        other = Business.objects.create(
            name="Feedback Shop",
            email="feedback-shop@example.com",
            phone_number="0700000362",
            business_type="RETAIL",
        )
        for index in range(5):
            AIRecommendation.objects.create(
                business=self.business,
                category="Profit",
                title=f"Dismissed suggestion {index}",
                suggestion="Dismissed by owner.",
                status="DISMISSED",
                action_key="profit.loss_review",
            )
        AIRecommendation.objects.create(
            business=other,
            category="Profit",
            title="Accepted suggestion",
            suggestion="Accepted in another shop.",
            status="ACCEPTED",
            action_key="profit.loss_review",
        )
        _confidence, threshold, acceptance = _confidence_for_business(
            self.business,
            "profit.loss_review",
            0.5,
        )
        self.assertEqual(threshold, 0.6)
        self.assertEqual(acceptance, 0)
        detector = thresholded_detector(
            "profit.loss_review",
            lambda _business, _now: [{}],
            lambda _business, _params: {
                "impact_estimate": {
                    "confidence": 0.5,
                    "shop_feedback": {"minimum_confidence_to_propose": threshold},
                },
            },
        )
        self.assertEqual(detector(self.business), [])

    def test_every_registered_action_enforces_its_bulk_item_limit(self):
        from .autopilot import evaluate_policy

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
            result = evaluate_policy(
                action.key,
                params,
                self.business,
                {"actor": self.owner},
                {"estimated_value": "0", "item_count": action.limits.max_items_per_bulk_change + 1},
            )
            self.assertEqual(result.decision, "DENY", action.key)
            self.assertTrue(
                any("items" in reason for reason in result.reasons),
                f"{action.key}: {result.reasons}",
            )

    def test_owner_approved_price_update_uses_service_and_can_be_undone(self):
        recommendation = AIRecommendation.objects.create(
            business=self.business,
            category="Profit",
            title="Pricing guidance",
            suggestion="Review a small price change.",
            status="ACCEPTED",
            action_key="profit.pricing_guidance",
            accepted_at=timezone.now(),
        )
        run = PlanRun.objects.create(
            business=self.business,
            idempotency_key=f"price-test-{uuid4()}",
        )
        PlanItem.objects.create(
            business=self.business,
            run=run,
            recommendation=recommendation,
            action_key="profit.pricing_guidance",
            status="SUGGESTED",
            preview={
                "product_id": str(self.sugar.pk),
                "suggested_price": "198.00",
            },
        )
        params = {
            "product_id": str(self.sugar.pk),
            "new_price": "198.00",
            "recommendation_id": str(recommendation.pk),
        }
        preview = preview_apply_price(self.business, params)
        result = execute_apply_price(
            self.business,
            params,
            {"actor": self.owner, "approved_by": self.owner, "expected_preview": preview},
        )
        self.sugar.refresh_from_db()
        self.assertEqual(self.sugar.selling_price, Decimal("198.00"))
        undo_apply_price(self.business, preview, result, params)
        self.sugar.refresh_from_db()
        self.assertEqual(self.sugar.selling_price, Decimal("195.00"))
