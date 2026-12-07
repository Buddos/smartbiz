from dataclasses import replace
from datetime import time, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserActivity
from businesses.models import Business, BusinessSettings
from products.models import Product
from retail.models import RetailPurchaseOrder, RetailSupplier

from .action_registry import REGISTRY, get_action, validate_registry
from .autopilot import (
    calculate_data_readiness,
    decide_approval,
    evaluate_policy,
    request_action,
    undo_activity,
)
from .models import (
    ActionAutonomy,
    ApprovalRequest,
    AutopilotSettings,
    EngineActivity,
    PlanItem,
    PlanRun,
)


class AutopilotTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Autopilot Test Shop",
            email="autopilot@example.com",
            phone_number="0700000042",
            business_type="RETAIL",
        )
        self.owner = User.objects.create_user(
            email="autopilot-owner@example.com",
            password="test",
            role="OWNER",
            business=self.business,
        )
        self.accountant = User.objects.create_user(
            email="autopilot-accountant@example.com",
            password="test",
            role="ACCOUNTANT",
            business=self.business,
        )
        self.supplier = RetailSupplier.objects.create(
            business=self.business,
            name="Autopilot Supplier",
            lead_time_days=3,
        )
        self.product = Product.objects.create(
            business=self.business,
            name="Autopilot Item",
            sku="AUTOPILOT-001",
            purchase_price=Decimal("25.00"),
            selling_price=Decimal("40.00"),
            current_stock=1,
            reorder_level=5,
            reorder_quantity=2,
            supplier_name=self.supplier.name,
        )
        self.action = REGISTRY["retail.reorder_drafts"]
        AutopilotSettings.objects.create(
            business=self.business,
            autonomy="AUTO",
            paused=False,
        )

    def set_mode(self, mode, age_days=15):
        config, _ = ActionAutonomy.objects.update_or_create(
            business=self.business,
            action_key=self.action.key,
            defaults={"autonomy": mode, "updated_by": self.owner},
        )
        ActionAutonomy.objects.filter(id=config.id).update(
            created_at=timezone.now() - timedelta(days=age_days),
        )

    def readiness(self, *args, **kwargs):
        return {
            "score": 100,
            "history_days": 28,
            "active_products": 1,
            "checks": [],
            "fixes": [],
        }

    def test_registry_is_valid_and_rejects_high_risk_auto_defaults(self):
        self.assertTrue(validate_registry())
        high_risk = replace(self.action, key="test.high_risk", risk="high", default_autonomy="AUTO")
        with self.assertRaisesRegex(ValueError, "high-risk actions"):
            validate_registry({high_risk.key: high_risk})
        for unregistered in ("llm.database_write", "messaging.whatsapp"):
            with self.assertRaisesRegex(ValueError, "Unregistered Autopilot action"):
                get_action(unregistered)

    def test_data_readiness_returns_a_bounded_score_and_specific_fixes(self):
        result = calculate_data_readiness(self.business)
        self.assertGreaterEqual(result["score"], 0)
        self.assertLessEqual(result["score"], 100)
        self.assertTrue(any("sales history" in fix.lower() for fix in result["fixes"]))

    def test_paused_business_denies_requests_and_shadow_never_executes(self):
        settings = AutopilotSettings.objects.get(business=self.business)
        settings.paused = True
        settings.save(update_fields=["paused"])
        denied = request_action(
            self.business,
            self.action.key,
            actor=self.owner,
            idempotency_key="paused-action",
        )
        self.assertEqual(denied["activity"].status, "DENIED")
        self.assertEqual(RetailPurchaseOrder.objects.filter(business=self.business).count(), 0)

        settings.paused = False
        settings.save(update_fields=["paused"])
        self.set_mode("SHADOW")
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            shadow = request_action(
                self.business,
                self.action.key,
                actor=self.owner,
                idempotency_key="shadow-action",
            )
        self.assertEqual(shadow["activity"].status, "SHADOW")
        self.assertIn("would_have_done", shadow["activity"].result)
        self.assertEqual(RetailPurchaseOrder.objects.filter(business=self.business).count(), 0)

    def test_request_idempotency_prevents_duplicate_plan_or_execution(self):
        self.set_mode("SUGGEST")
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            first = request_action(
                self.business,
                self.action.key,
                actor=self.owner,
                idempotency_key="one-request",
            )
            duplicate = request_action(
                self.business,
                self.action.key,
                actor=self.owner,
                idempotency_key="one-request",
            )
        self.assertEqual(first["activity"].id, duplicate["activity"].id)
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(PlanRun.objects.filter(business=self.business).count(), 1)
        self.assertEqual(PlanItem.objects.filter(business=self.business).count(), 1)
        with self.assertRaisesRegex(ValueError, "different action"):
            request_action(
                self.business,
                self.action.key,
                {"product_ids": [str(self.product.id)]},
                actor=self.owner,
                idempotency_key="one-request",
            )

    def test_readiness_downgrades_prepare_to_suggest(self):
        self.set_mode("PREPARE")
        low_readiness = {
            "score": 10,
            "history_days": 2,
            "active_products": 1,
            "checks": [],
            "fixes": ["Add cost prices."],
        }
        with patch("ai_engine.autopilot.calculate_data_readiness", return_value=low_readiness):
            result = evaluate_policy(
                self.action.key,
                {},
                self.business,
                {"actor": self.owner},
                self.action.dry_run(self.business, {}),
            )
        self.assertEqual(result.decision, "NEEDS_APPROVAL")
        self.assertEqual(result.effective_mode, "suggest")
        self.assertTrue(any("Add cost prices." in reason for reason in result.reasons))

    def test_business_autonomy_is_a_ceiling_for_action_modes(self):
        self.set_mode("PREPARE")
        AutopilotSettings.objects.filter(business=self.business).update(autonomy="SUGGEST")
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            result = evaluate_policy(
                self.action.key,
                {},
                self.business,
                {"actor": self.owner},
                self.action.dry_run(self.business, {}),
            )
        self.assertEqual(result.effective_mode, "suggest")
        self.assertTrue(any("Business-level autonomy" in reason for reason in result.reasons))

    def test_high_risk_action_is_never_allowed_in_auto_mode(self):
        high_risk = replace(
            self.action,
            key="test.high_risk",
            risk="high",
            minimum_readiness=0,
            minimum_history_days=0,
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        )
        config = ActionAutonomy.objects.create(
            business=self.business,
            action_key=high_risk.key,
            autonomy="AUTO",
        )
        ActionAutonomy.objects.filter(id=config.id).update(
            created_at=timezone.now() - timedelta(days=20),
        )
        with (
            patch("ai_engine.autopilot.get_action", return_value=high_risk),
            patch("ai_engine.autopilot.calculate_data_readiness", self.readiness),
            patch("ai_engine.autopilot._trust_summary", return_value={"eligible_for_auto": True}),
        ):
            result = evaluate_policy(
                high_risk.key,
                {},
                self.business,
                {"actor": self.owner},
                high_risk.dry_run(self.business, {}),
            )
        self.assertEqual(result.effective_mode, "suggest")
        self.assertTrue(any("capped at Suggest" in reason for reason in result.reasons))

    def test_action_value_limit_and_recent_dismissal_are_enforced(self):
        self.set_mode("SUGGEST")
        oversized_preview = {
            "orders": [],
            "order_count": 1,
            "item_count": 1,
            "total_value": "6000.00",
        }
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            limited = evaluate_policy(
                self.action.key,
                {},
                self.business,
                {"actor": self.owner},
                oversized_preview,
            )
        self.assertEqual(limited.decision, "DENY")
        self.assertTrue(any("per-action limit" in reason for reason in limited.reasons))

        from .models import AIRecommendation

        AIRecommendation.objects.create(
            business=self.business,
            category="Inventory",
            title="Previously dismissed",
            suggestion="Review",
            status="DISMISSED",
            action_key=self.action.key,
            action_params={},
        )
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            cooling_off = evaluate_policy(
                self.action.key,
                {},
                self.business,
                {"actor": self.owner},
                self.action.dry_run(self.business, {}),
            )
        self.assertEqual(cooling_off.decision, "DENY")
        self.assertIn("dismissed within the last 14 days", cooling_off.reasons[0])

    def test_daily_execution_count_and_value_limits_are_enforced(self):
        self.set_mode("SUGGEST")
        for index in range(self.action.limits.max_per_day):
            EngineActivity.objects.create(
                business=self.business,
                action_key=self.action.key,
                mode="auto",
                status="EXECUTED",
                estimated_value=Decimal("1.00"),
                idempotency_key=f"daily-count-{index}",
            )
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            count_limited = evaluate_policy(
                self.action.key,
                {},
                self.business,
                {"actor": self.owner},
                self.action.dry_run(self.business, {}),
            )
        self.assertEqual(count_limited.decision, "DENY")
        self.assertTrue(any("Daily action limit" in reason for reason in count_limited.reasons))

        EngineActivity.objects.filter(business=self.business).delete()
        EngineActivity.objects.create(
            business=self.business,
            action_key=self.action.key,
            mode="auto",
            status="EXECUTED",
            estimated_value=Decimal("9990.00"),
            idempotency_key="daily-value",
        )
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            value_limited = evaluate_policy(
                self.action.key,
                {},
                self.business,
                {"actor": self.owner},
                self.action.dry_run(self.business, {}),
            )
        self.assertEqual(value_limited.decision, "DENY")
        self.assertTrue(any("Daily KES limit" in reason for reason in value_limited.reasons))

    def test_auto_requires_trust_and_is_downgraded_during_quiet_hours(self):
        auto_action = replace(self.action, maximum_autonomy="AUTO")
        self.set_mode("AUTO")
        preview = auto_action.dry_run(self.business, {})
        with (
            patch("ai_engine.autopilot.calculate_data_readiness", self.readiness),
            patch("ai_engine.autopilot._trust_summary", return_value={"eligible_for_auto": False}),
            patch("ai_engine.autopilot.get_action", return_value=auto_action),
        ):
            trust_limited = evaluate_policy(
                auto_action.key,
                {},
                self.business,
                {"actor": self.owner},
                preview,
            )
        self.assertEqual(trust_limited.effective_mode, "suggest")
        self.assertTrue(any("20 proposals" in reason for reason in trust_limited.reasons))

        BusinessSettings.objects.create(
            business=self.business,
            quiet_hours_start=time(0, 0),
            quiet_hours_end=time(23, 59, 59),
        )
        with (
            patch("ai_engine.autopilot.calculate_data_readiness", self.readiness),
            patch("ai_engine.autopilot._trust_summary", return_value={"eligible_for_auto": True}),
            patch("ai_engine.autopilot.get_action", return_value=auto_action),
        ):
            quiet_limited = evaluate_policy(
                auto_action.key,
                {},
                self.business,
                {"actor": self.owner},
                preview,
            )
        self.assertEqual(quiet_limited.effective_mode, "suggest")
        self.assertTrue(any("Quiet hours" in reason for reason in quiet_limited.reasons))

    def test_safety_monitor_pauses_after_repeated_undo(self):
        now = timezone.now()
        for index in range(3):
            EngineActivity.objects.create(
                business=self.business,
                action_key=self.action.key,
                mode="auto",
                status="UNDONE",
                reversible=True,
                reversed_at=now - timedelta(minutes=index),
                idempotency_key=f"undone-{index}",
            )
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            result = evaluate_policy(
                self.action.key,
                {},
                self.business,
                {"actor": self.owner},
                self.action.dry_run(self.business, {}),
                now=now,
            )
        self.assertEqual(result.decision, "DENY")
        settings = AutopilotSettings.objects.get(business=self.business)
        self.assertTrue(settings.paused)
        self.assertTrue(settings.anomaly_paused)
        self.assertTrue(settings.pause_reason.startswith("3 Autopilot actions were undone"))

    def test_prepare_edit_approve_and_undo_use_registry_and_business_scope(self):
        self.set_mode("PREPARE")
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            prepared = request_action(
                self.business,
                self.action.key,
                actor=self.owner,
                idempotency_key="prepare-action",
            )
        approval = ApprovalRequest.objects.get(business=self.business)
        self.assertEqual(prepared["activity"].status, "PENDING_APPROVAL")
        self.assertEqual(RetailPurchaseOrder.objects.filter(business=self.business).count(), 0)

        other_business = Business.objects.create(
            name="Other Shop",
            email="other-autopilot@example.com",
            phone_number="0700000043",
        )
        with self.assertRaisesRegex(ValueError, "not found"):
            decide_approval(
                approval.id,
                other_business,
                self.accountant,
                "approve",
            )

        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            edited = decide_approval(
                approval.id,
                self.business,
                self.accountant,
                "edit",
                edited_params={"product_ids": [str(self.product.id)]},
            )
            self.assertIsNone(edited)
            approval.refresh_from_db()
            self.assertEqual(approval.status, "PENDING")
            self.assertEqual(approval.params["product_ids"], [str(self.product.id)])
            executed = decide_approval(
                approval.id,
                self.business,
                self.accountant,
                "approve",
            )
        approval.refresh_from_db()
        self.assertEqual(approval.status, "APPROVED")
        self.assertEqual(executed.status, "EXECUTED")
        self.assertEqual(RetailPurchaseOrder.objects.filter(business=self.business).count(), 1)
        undo_activity(executed.id, self.business, self.owner)
        self.assertEqual(RetailPurchaseOrder.objects.filter(business=self.business).count(), 0)
        executed.refresh_from_db()
        self.assertEqual(executed.status, "UNDONE")

    def test_rejection_requires_a_reason_and_records_it_in_the_ledger(self):
        self.set_mode("PREPARE")
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            requested = request_action(
                self.business,
                self.action.key,
                actor=self.owner,
                idempotency_key="reject-reason",
            )
        approval = ApprovalRequest.objects.get(business=self.business)
        with self.assertRaisesRegex(ValueError, "Provide a reason"):
            decide_approval(
                approval.id,
                self.business,
                self.accountant,
                "reject",
            )
        decide_approval(
            approval.id,
            self.business,
            self.accountant,
            "reject",
            rejection_reason="Supplier quote is outdated.",
        )
        approval.refresh_from_db()
        requested["activity"].refresh_from_db()
        self.assertEqual(approval.status, "REJECTED")
        self.assertEqual(approval.rejection_reason, "Supplier quote is outdated.")
        self.assertEqual(
            requested["activity"].result["rejection_reason"],
            "Supplier quote is outdated.",
        )

    def test_approval_is_blocked_if_data_differs_from_the_shown_preview(self):
        self.set_mode("PREPARE")
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            request_action(
                self.business,
                self.action.key,
                actor=self.owner,
                idempotency_key="stale-preview",
            )
        approval = ApprovalRequest.objects.get(business=self.business)
        self.product.reorder_quantity = 3
        self.product.save(update_fields=["reorder_quantity"])
        with (
            patch("ai_engine.autopilot.calculate_data_readiness", self.readiness),
            self.assertRaisesRegex(ValueError, "data changed after preparation"),
        ):
            decide_approval(
                approval.id,
                self.business,
                self.accountant,
                "approve",
            )
        approval.refresh_from_db()
        self.assertEqual(approval.status, "PENDING")
        self.assertEqual(RetailPurchaseOrder.objects.filter(business=self.business).count(), 0)

    def test_finance_action_requires_accountant_approval(self):
        financial_action = replace(self.action, financial=True)
        with (
            patch("ai_engine.autopilot.get_action", return_value=financial_action),
            patch("ai_engine.autopilot.calculate_data_readiness", self.readiness),
        ):
            result = evaluate_policy(
                financial_action.key,
                {},
                self.business,
                {"actor": self.owner, "explicit_approval": True},
                financial_action.dry_run(self.business, {}),
            )
        self.assertEqual(result.decision, "DENY")
        self.assertIn("Accountant", result.reasons[0])

    def test_actor_from_another_business_cannot_request_an_action(self):
        other_business = Business.objects.create(
            name="Unrelated Shop",
            email="unrelated@example.com",
            phone_number="0700000044",
        )
        other_owner = User.objects.create_user(
            email="unrelated-owner@example.com",
            password="test",
            role="OWNER",
            business=other_business,
        )
        self.set_mode("SUGGEST")
        with patch("ai_engine.autopilot.calculate_data_readiness", self.readiness):
            result = evaluate_policy(
                self.action.key,
                {},
                self.business,
                {"actor": other_owner},
                self.action.dry_run(self.business, {}),
            )
        self.assertEqual(result.decision, "DENY")
        self.assertIn("another business", result.reasons[0])

    def test_business_auto_requires_owner_confirmation_and_is_audited(self):
        AutopilotSettings.objects.filter(business=self.business).update(autonomy="SUGGEST")
        self.client.force_login(self.owner)
        url = reverse("ai_engine:autopilot_business_autonomy")

        rejected = self.client.post(url, {"autonomy": "AUTO"})
        self.assertEqual(rejected.status_code, 302)
        self.assertEqual(
            AutopilotSettings.objects.get(business=self.business).autonomy,
            "SUGGEST",
        )

        accepted = self.client.post(url, {
            "autonomy": "AUTO",
            "owner_confirmation": "yes",
        })
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(
            AutopilotSettings.objects.get(business=self.business).autonomy,
            "AUTO",
        )
        self.assertTrue(UserActivity.objects.filter(
            business=self.business,
            user=self.owner,
            model_name="AutopilotSettings",
        ).exists())

    def test_pause_switch_takes_effect_and_is_audited(self):
        self.client.force_login(self.owner)
        url = reverse("ai_engine:autopilot_pause")
        self.client.post(url, {"paused": "1"})
        settings = AutopilotSettings.objects.get(business=self.business)
        self.assertTrue(settings.paused)
        self.client.post(url, {"paused": "0"})
        settings.refresh_from_db()
        self.assertFalse(settings.paused)
        self.assertEqual(UserActivity.objects.filter(
            business=self.business,
            model_name="AutopilotSettings",
        ).count(), 2)

    def test_ai_insights_shows_autopilot_controls_without_a_sidebar_route(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("ai_engine:home"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Retail Autopilot")
        self.assertContains(response, "Business-level autonomy")

    def test_intelligence_command_routes_enabled_actions_through_registry_service(self):
        activity = type("Activity", (), {
            "status": "SHADOW",
            "get_status_display": lambda self: "Shadow",
            "result": {},
        })()
        with (
            patch(
                "ai_engine.management.commands.run_intelligence.run_intelligence_pipeline",
                return_value=[],
            ),
            patch(
                "ai_engine.management.commands.run_intelligence.action_catalog",
                return_value=[self.action],
            ),
            patch(
                "ai_engine.management.commands.run_intelligence.request_action",
                return_value={"activity": activity},
            ) as request,
        ):
            call_command(
                "run_intelligence",
                "--business",
                str(self.business.id),
                stdout=StringIO(),
            )
        request.assert_called_once()
        self.assertEqual(request.call_args.args[1], self.action.key)

