from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from ai_engine.models import AIRecommendation, EngineActivity
from businesses.models import Business

from .autopilot_value import build_autopilot_value_report


class AutopilotValueReportTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Value Report Shop",
            business_type="RETAIL",
            email="value-report@example.com",
            phone_number="0700000093",
        )
        self.owner = User.objects.create_user(
            email="value-report-owner@example.com",
            password="test",
            role="OWNER",
            business=self.business,
        )
        self.today = timezone.localdate()
        self.start = self.today - timedelta(days=29)

    def test_report_sums_ledger_minutes_matches_and_expected_vs_measured_price(self):
        EngineActivity.objects.create(
            business=self.business,
            action_key="payments.match_unmatched_mpesa",
            mode="auto",
            status="EXECUTED",
            idempotency_key="matched-value-report",
            minutes_saved=4,
            measured_impact={"matched_amount": "370.00"},
        )
        EngineActivity.objects.create(
            business=self.business,
            action_key="expenses.categorize",
            mode="auto",
            status="EXECUTED",
            idempotency_key="categorized-value-report",
            minutes_saved=2,
        )
        AIRecommendation.objects.create(
            business=self.business,
            action_key="profit.pricing_guidance",
            category="Profit",
            title="Accept price change",
            suggestion="Review the price.",
            status="ACCEPTED",
            accepted_at=timezone.now(),
            impact_estimate={"monthly_profit_kes": {"low": "100", "high": "200"}},
            outcome_measurements={
                "30": {
                    "actual_metrics": {
                        "gross_profit_before": "500",
                        "gross_profit_after": "560",
                    },
                },
            },
        )
        report = build_autopilot_value_report(self.business, self.start, self.today)
        self.assertEqual(report["minutes_saved"], 6)
        by_metric = {row["metric"]: row for row in report["rows"]}
        self.assertEqual(by_metric["M-Pesa payments matched"]["measured"], "1 match(es), KES 370.00 recorded")
        self.assertIn("KES 100–200", by_metric["Accepted price changes"]["expected"])
        self.assertIn("KES 60.00", by_metric["Accepted price changes"]["measured"])
        self.assertIn("Not yet measurable", by_metric["Stockout days avoided"]["measured"])

    def test_report_is_tenant_scoped_and_pdf_export_is_role_limited_and_audited(self):
        other = Business.objects.create(
            name="Other Value Shop",
            business_type="RETAIL",
            email="other-value@example.com",
            phone_number="0700000094",
        )
        EngineActivity.objects.create(
            business=other,
            action_key="payments.match_unmatched_mpesa",
            mode="auto",
            status="EXECUTED",
            idempotency_key="other-match",
            measured_impact={"matched_amount": "999"},
        )
        report = build_autopilot_value_report(self.business, self.start, self.today)
        matched = next(row for row in report["rows"] if row["metric"] == "M-Pesa payments matched")
        self.assertEqual(matched["expected"], "0 completed match(es)")
        self.client.force_login(self.owner)
        response = self.client.get(reverse("reports:autopilot_value_pdf"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertEqual(
            self.business.exports.filter(parameters__report="autopilot-monthly-value").count(),
            1,
        )
        manager = User.objects.create_user(
            email="value-report-manager@example.com",
            password="test",
            role="MANAGER",
            business=self.business,
        )
        self.client.force_login(manager)
        self.assertEqual(self.client.get(reverse("reports:autopilot_value")).status_code, 200)
        staff = User.objects.create_user(
            email="value-report-staff@example.com",
            password="test",
            role="STAFF",
            business=self.business,
        )
        self.client.force_login(staff)
        denied = self.client.get(reverse("reports:autopilot_value"))
        self.assertEqual(denied.status_code, 302)
