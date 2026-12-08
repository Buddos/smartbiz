from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from businesses.models import Business

from .autopilot import evaluate_policy
from .models import (
    AIRecommendation,
    ActionAutonomy,
    AutopilotSettings,
    EngineActivity,
)


class AutopilotControlsTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Controls Shop",
            business_type="RETAIL",
            email="controls@example.com",
            phone_number="0700000091",
        )
        self.owner = User.objects.create_user(
            email="controls-owner@example.com",
            password="test",
            role="OWNER",
            business=self.business,
        )

    def test_action_settings_are_saved_per_business(self):
        other_business = Business.objects.create(
            name="Other Controls Shop",
            business_type="RETAIL",
            email="other-controls@example.com",
            phone_number="0700000092",
        )
        ActionAutonomy.objects.create(
            business=other_business,
            action_key="payments.match_unmatched_mpesa",
            autonomy="SUGGEST",
        )
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("ai_engine:autopilot_autonomy", args=["payments.match_unmatched_mpesa"]),
            {"autonomy": "OFF", "next": "smart-automation"},
        )
        self.assertRedirects(
            response,
            reverse("businesses:settings") + "?section=smart-automation",
        )
        self.assertEqual(
            ActionAutonomy.objects.get(
                business=self.business,
                action_key="payments.match_unmatched_mpesa",
            ).autonomy,
            "OFF",
        )
        self.assertEqual(
            ActionAutonomy.objects.get(
                business=other_business,
                action_key="payments.match_unmatched_mpesa",
            ).autonomy,
            "SUGGEST",
        )

    def test_settings_show_accurate_fourteen_day_shadow_summary(self):
        action_key = "payments.match_unmatched_mpesa"
        EngineActivity.objects.create(
            business=self.business,
            action_key=action_key,
            mode="shadow",
            status="SHADOW",
            idempotency_key="shadow-current",
            result={"summary": "Would match one exact payment."},
        )
        EngineActivity.objects.create(
            business=self.business,
            action_key=action_key,
            mode="shadow",
            status="SHADOW",
            idempotency_key="shadow-old",
            result={"summary": "Would match an old payment."},
        )
        EngineActivity.objects.filter(idempotency_key="shadow-old").update(
            created_at=timezone.now() - timedelta(days=15),
        )
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("businesses:settings"),
            {"section": "smart-automation"},
        )
        self.assertEqual(response.status_code, 200)
        entry = next(
            row
            for row in response.context["automation_groups"]["Money"]
            if row["definition"].key == action_key
        )
        self.assertEqual(entry["shadow_count"], 1)
        self.assertEqual(entry["shadow_summary"], "Would match one exact payment.")

    def test_trust_ladder_requires_twenty_proposals_and_offers_owner_confirmation(self):
        for index in range(28):
            AIRecommendation.objects.create(
                business=self.business,
                action_key="payments.match_unmatched_mpesa",
                category="Money",
                title=f"Match {index}",
                suggestion="An exact payment match.",
                status="ACCEPTED",
                accepted_at=timezone.now(),
            )
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("businesses:settings"),
            {"section": "smart-automation"},
        )
        entry = next(
            row
            for row in response.context["automation_groups"]["Money"]
            if row["definition"].key == "payments.match_unmatched_mpesa"
        )
        self.assertTrue(entry["trust"]["eligible_for_auto"])
        self.assertEqual(entry["trust"]["accepted"], 28)
        self.assertEqual(entry["trust"]["proposals"], 28)
        self.assertContains(response, "right 28 of 28 times")

    def test_manager_can_configure_but_staff_cannot_view_controls(self):
        manager = User.objects.create_user(
            email="controls-manager@example.com",
            password="test",
            role="MANAGER",
            business=self.business,
        )
        self.client.force_login(manager)
        response = self.client.get(
            reverse("businesses:settings"),
            {"section": "smart-automation"},
        )
        self.assertEqual(response.status_code, 200)
        staff = User.objects.create_user(
            email="controls-staff@example.com",
            password="test",
            role="STAFF",
            business=self.business,
        )
        self.client.force_login(staff)
        denied = self.client.get(reverse("businesses:settings"), {"section": "smart-automation"})
        self.assertEqual(denied.status_code, 302)

    def test_pause_switch_blocks_policy_execution(self):
        settings, _ = AutopilotSettings.objects.get_or_create(business=self.business)
        settings.paused = False
        settings.save(update_fields=["paused"])
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("ai_engine:autopilot_pause"),
            {"paused": "1", "next": "smart-automation"},
        )
        self.assertEqual(response.status_code, 302)
        settings.refresh_from_db()
        self.assertTrue(settings.paused)
        result = evaluate_policy(
            "payments.match_unmatched_mpesa",
            {"transaction_id": "d6cd2a98-84bc-4f4a-a7e4-f9727471c7d4"},
            self.business,
        )
        self.assertEqual(result.decision, "DENY")
        self.assertIn("paused", result.reasons[0].lower())

    def test_actions_tab_always_shows_approval_and_completed_sections(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("ai_engine:home"), {"tab": "actions"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Waiting for your approval")
        self.assertContains(response, "No approval requests are waiting right now.")
        self.assertContains(response, "Done by SmartBiz")
        self.assertContains(response, "No completed Autopilot actions are recorded yet.")
        self.assertNotContains(response, "Your top 5 priorities today")
