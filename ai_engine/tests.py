from datetime import datetime, time, timedelta
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from businesses.models import Business
from expenses.models import Expense
from products.models import Product
from retail.models import RetailPurchaseOrder, RetailPurchaseOrderItem, RetailSupplier
from sales.models import Sale, SaleItem

from .models import AIInsight, AIInsightFeedback, AIRecommendation, FeatureSnapshot
from .services import answer_question, run_intelligence_pipeline


@override_settings(AI_ENGINE_EVENT_PIPELINE=False)
class IntelligencePipelineTests(TestCase):
	def setUp(self):
		self.business = Business.objects.create(
			name="Pipeline Test Shop",
			email="pipeline@example.com",
			phone_number="0700000000",
		)
		self.product = Product.objects.create(
			business=self.business,
			name="Test Sugar",
			sku="TEST-SUGAR",
			purchase_price=Decimal("80.00"),
			selling_price=Decimal("100.00"),
			current_stock=2,
			reorder_level=5,
		)

	def add_sale(self, sale_date, quantity=3):
		sale = Sale.objects.create(
			business=self.business,
			sale_number=f"TEST-{Sale.objects.count() + 1}",
			sale_date=sale_date,
			subtotal=Decimal("0"),
			total=Decimal("0"),
		)
		SaleItem.objects.create(
			sale=sale,
			product=self.product,
			quantity=quantity,
			unit_price=Decimal("100.00"),
			cost_price=Decimal("80.00"),
			tax_rate=Decimal("0.00"),
			discount=Decimal("0.00"),
		)
		sale.recalculate()

	def test_pipeline_creates_features_ranked_insights_and_recommendations(self):
		today = timezone.now()
		self.add_sale(today - timedelta(days=2), quantity=5)
		self.add_sale(today - timedelta(days=40), quantity=1)

		created = run_intelligence_pipeline(self.business, as_of=today.date())

		self.assertTrue(created)
		self.assertTrue(FeatureSnapshot.objects.filter(business=self.business).exists())
		self.assertTrue(AIRecommendation.objects.filter(business=self.business).exists())
		self.assertTrue(all(0 <= insight.score <= 1 for insight in created))
		self.assertTrue(all(insight.source_model == "rules.v1" for insight in created))
		self.assertTrue(all(insight.observation and insight.interpretation and insight.recommendation for insight in created))
		self.assertTrue(all(insight.period_start and insight.period_end and insight.data_as_of for insight in created))
		self.assertTrue(all(insight.transaction_count >= 0 for insight in created))
		self.assertTrue(all(insight.confidence <= 0.6 for insight in created))

	def test_pipeline_deduplicates_active_insights_for_seven_days(self):
		today = timezone.now()
		self.add_sale(today - timedelta(days=2), quantity=5)

		first = run_intelligence_pipeline(self.business, as_of=today.date())
		second = run_intelligence_pipeline(self.business, as_of=today.date())

		self.assertTrue(first)
		self.assertEqual(second, [])
		self.assertEqual(AIInsight.objects.filter(business=self.business).count(), len(first))


class ReorderDraftAutomationTests(TestCase):
	def setUp(self):
		self.business = Business.objects.create(
			name="Reorder Draft Shop",
			email="reorder@example.com",
			phone_number="0700000002",
			business_type="RETAIL",
		)
		self.supplier = RetailSupplier.objects.create(
			business=self.business,
			name="Local Supplier",
			lead_time_days=4,
		)
		self.product = Product.objects.create(
			business=self.business,
			name="Low stock item",
			sku="REORDER-001",
			purchase_price=Decimal("25.00"),
			selling_price=Decimal("40.00"),
			current_stock=1,
			reorder_level=5,
			reorder_quantity=8,
			supplier_name=" local supplier ",
		)

	def test_creates_reviewable_draft_and_skips_duplicate_open_order(self):
		from .automation import create_reorder_purchase_order_drafts

		created = create_reorder_purchase_order_drafts(self.business)

		self.assertEqual(len(created), 1)
		order = created[0]
		line = order.items.get()
		self.assertEqual(order.status, "DRAFT")
		self.assertEqual(order.supplier, self.supplier)
		self.assertEqual(order.total, Decimal("200.00"))
		self.assertEqual(line.quantity, 8)
		self.assertEqual(line.unit_cost, Decimal("25.00"))
		self.assertIn("Review", order.notes)
		self.assertEqual(create_reorder_purchase_order_drafts(self.business), [])
		self.assertEqual(RetailPurchaseOrder.objects.filter(business=self.business).count(), 1)

	def test_skips_product_without_configured_active_supplier_or_purchase_cost(self):
		from .automation import create_reorder_purchase_order_drafts

		self.supplier.is_active = False
		self.supplier.save(update_fields=["is_active"])
		self.product.supplier_name = self.supplier.name
		self.product.save(update_fields=["supplier_name"])

		self.assertEqual(create_reorder_purchase_order_drafts(self.business), [])
		self.assertEqual(RetailPurchaseOrderItem.objects.count(), 0)


class PrivateAssistantTests(TestCase):
	def setUp(self):
		self.business = Business.objects.create(
			name="Private Assistant Shop",
			email="assistant@example.com",
			phone_number="0700000000",
			currency="KES",
		)
		self.other_business = Business.objects.create(
			name="Other Shop",
			email="other@example.com",
			phone_number="0700000001",
		)
		self.owner = User.objects.create_user(
			email="assistant-owner@example.com",
			password="StrongPass1@",
			role="OWNER",
			business=self.business,
		)
		self.client.force_login(self.owner)

	def test_assistant_answers_only_from_signed_in_business_records(self):
		Expense.objects.create(
			business=self.business,
			title="Local expense",
			amount=Decimal("125.00"),
		)
		Expense.objects.create(
			business=self.other_business,
			title="Private other expense",
			amount=Decimal("900000.00"),
		)

		response = self.client.post(
			"/ai/assistant/ask/",
			{"question": "What are my expenses this month?"},
		)

		self.assertEqual(response.status_code, 200)
		self.assertIn("KES 125.00", response.json()["answer"])
		self.assertNotIn("900,000", response.json()["answer"])
		self.assertNotIn("scope", response.json())

	def test_assistant_accepts_long_questions_up_to_the_limit(self):
		empty = self.client.post("/ai/assistant/ask/", {"question": "   "})
		maximum_length = self.client.post("/ai/assistant/ask/", {"question": "a" * 1000})
		oversized = self.client.post("/ai/assistant/ask/", {"question": "a" * 1001})

		self.assertEqual(empty.status_code, 400)
		self.assertEqual(maximum_length.status_code, 200)
		self.assertEqual(oversized.status_code, 400)

	def test_assistant_page_uses_external_chat_with_aggregate_read_only_bridge(self):
		response = self.client.get("/ai/assistant/")

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "data-smartbiz-assistant-frame")
		self.assertContains(response, "heartful-design-ai.lovable.app")
		self.assertContains(response, "smartbiz-assistant-bridge.js")
		self.assertContains(response, "smartbiz-ai-embed-card")
		self.assertNotContains(response, "data-ai-composer")
		self.assertNotContains(response, "data-ai-approval-url-template")
		self.assertNotContains(response, "SmartBiz AI assistant</h2>")

	def test_full_business_report_combines_business_scoped_platform_records(self):
		Product.objects.create(
			business=self.business,
			name="Nearly sold out",
			sku="REPORT-001",
			current_stock=2,
			reorder_level=5,
		)
		Expense.objects.create(
			business=self.business,
			title="Shop supplies",
			amount=Decimal("125.00"),
		)
		Sale.objects.create(
			business=self.business,
			sale_number="REPORT-001",
			sale_date=timezone.now(),
			subtotal=Decimal("250.00"),
			total=Decimal("250.00"),
			order_status="COMPLETED",
		)
		Sale.objects.create(
			business=self.other_business,
			sale_number="PRIVATE-REPORT-001",
			sale_date=timezone.now(),
			subtotal=Decimal("900000.00"),
			total=Decimal("900000.00"),
			order_status="COMPLETED",
		)

		response = self.client.post(
			"/ai/assistant/ask/",
			{"question": "Please give me a full business report"},
		)

		self.assertEqual(response.status_code, 200)
		report = response.json()["answer"]
		self.assertIn("Sales & profitability", report)
		self.assertIn("KES 250.00", report)
		self.assertIn("KES 125.00", report)
		self.assertIn("Products & stock", report)
		self.assertIn("Nearly sold out", report)
		self.assertIn("Business priorities", report)
		self.assertNotIn("900,000", report)

	def test_sales_question_uses_the_requested_period(self):
		last_month = timezone.localdate().replace(day=1) - timedelta(days=1)
		last_month_sale = timezone.make_aware(
			datetime.combine(last_month, time(hour=12)),
		)
		Sale.objects.create(
			business=self.business,
			sale_number="LAST-MONTH-001",
			sale_date=last_month_sale,
			subtotal=Decimal("80.00"),
			total=Decimal("80.00"),
			order_status="COMPLETED",
		)
		Sale.objects.create(
			business=self.business,
			sale_number="THIS-MONTH-001",
			sale_date=timezone.now(),
			subtotal=Decimal("250.00"),
			total=Decimal("250.00"),
			order_status="COMPLETED",
		)

		response = self.client.post(
			"/ai/assistant/ask/",
			{"question": "How much did I sell last month?"},
		)

		self.assertEqual(response.status_code, 200)
		self.assertIn("KES 80.00", response.json()["answer"])
		self.assertNotIn("250.00", response.json()["answer"])

	def test_answer_uses_business_currency_and_completed_sales_only(self):
		today = timezone.now()
		completed = Sale.objects.create(
			business=self.business,
			sale_number="PRIVATE-001",
			sale_date=today,
			subtotal=Decimal("250.00"),
			total=Decimal("250.00"),
			order_status="COMPLETED",
		)
		Sale.objects.create(
			business=self.business,
			sale_number="PRIVATE-002",
			sale_date=today,
			subtotal=Decimal("800.00"),
			total=Decimal("800.00"),
			order_status="CANCELLED",
		)

		answer = answer_question(self.business, "Show this month's sales")

		self.assertIn("KES 250.00", answer)
		self.assertIn("1 transactions", answer)
		self.assertNotIn("800.00", answer)

	def test_assistant_explains_report_scope_and_links_to_tenant_report(self):
		Sale.objects.create(
			business=self.business,
			sale_number="SCOPE-001",
			sale_date=timezone.now(),
			subtotal=Decimal("125.00"),
			total=Decimal("125.00"),
			order_status="COMPLETED",
		)
		Sale.objects.create(
			business=self.other_business,
			sale_number="SCOPE-002",
			sale_date=timezone.now(),
			subtotal=Decimal("900.00"),
			total=Decimal("900.00"),
			order_status="COMPLETED",
		)

		response = self.client.post(
			"/ai/assistant/ask/",
			{"question": "How much did I sell this month?"},
		)
		report_response = self.client.get(response.json()["based_on"]["report_url"])

		self.assertEqual(response.status_code, 200)
		self.assertIn("period", response.json()["based_on"])
		self.assertIn("completed sales", response.json()["based_on"]["data"])
		self.assertEqual(report_response.json()["completed_sales_total"], "KES 125.00")
		self.assertEqual(report_response.json()["transaction_count"], 1)

	def test_profit_answer_refuses_to_estimate_when_sale_cost_is_missing(self):
		product = Product.objects.create(
			business=self.business,
			name="No cost item",
			sku="NO-COST-001",
			purchase_price=Decimal("0"),
			selling_price=Decimal("100"),
		)
		sale = Sale.objects.create(
			business=self.business,
			sale_number="NO-COST-SALE",
			total=Decimal("100"),
			order_status="COMPLETED",
		)
		SaleItem.objects.create(
			sale=sale,
			product=product,
			product_name=product.name,
			product_sku=product.sku,
			unit_price=Decimal("100"),
			cost_price=Decimal("0"),
			quantity=1,
		)

		response = self.client.post(
			"/ai/assistant/ask/",
			{"question": "What is my gross profit this month?"},
		)

		self.assertIn("cannot calculate gross profit reliably", response.json()["answer"])

	def test_assistant_report_endpoint_rejects_foreign_tenant_data(self):
		response = self.client.get(
			"/ai/assistant/data/",
			{"start": timezone.localdate().replace(day=1).isoformat(), "end": timezone.localdate().isoformat()},
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.json()["transaction_count"], 0)

	def test_insight_data_view_hides_foreign_business_records(self):
		foreign_insight = AIInsight.objects.create(
			business=self.other_business,
			insight_type="SALES",
			title="Private insight",
			observation="Private figures",
		)

		response = self.client.get(f"/ai/insights/{foreign_insight.id}/data/")

		self.assertEqual(response.status_code, 404)

	def test_insight_card_explains_method_data_confidence_and_feedback_reason(self):
		insight = AIInsight.objects.create(
			business=self.business,
			insight_type="SALES",
			source="STAT",
			title="Sales moved",
			observation="KES 1,000 across two transactions.",
			interpretation="Recorded sales changed.",
			recommendation="Review the sales report.",
			transaction_count=2,
			period_start=timezone.localdate() - timedelta(days=30),
			period_end=timezone.localdate(),
			data_as_of=timezone.now(),
			confidence=0.4,
			metadata={"current_revenue": 1000, "change_pct": 12.5},
		)
		AIRecommendation.objects.create(
			business=self.business,
			category="Sales",
			title="Review",
			suggestion="Review the sales report.",
			related_insight=insight,
		)

		response = self.client.get("/ai/")

		self.assertContains(response, "Why am I seeing this?")
		self.assertContains(response, "Statistics")
		self.assertContains(response, "Data observed")
		self.assertContains(response, "Low: only 2 transactions were used.")
		self.assertContains(response, "View the data")
		self.assertContains(response, "name=\"reason\"")
		data_response = self.client.get(f"/ai/insights/{insight.id}/data/")
		self.assertEqual(data_response.json()["observation"], insight.observation)
		self.assertEqual(data_response.json()["transaction_count"], 2)
		self.assertEqual(data_response.json()["metadata"]["current_revenue"], 1000)

		invalid = self.client.post(f"/ai/insights/{insight.id}/feedback/DISMISSED/", {})
		self.assertEqual(invalid.status_code, 302)
		self.assertFalse(AIInsightFeedback.objects.filter(insight=insight).exists())
		valid = self.client.post(
			f"/ai/insights/{insight.id}/feedback/DISMISSED/",
			{"reason": "incorrect"},
		)
		self.assertEqual(valid.status_code, 302)
		self.assertEqual(
			AIInsightFeedback.objects.get(insight=insight).note,
			"incorrect",
		)


	def test_accept_creates_due_action_and_dismiss_supports_undo(self):
		insight = AIInsight.objects.create(
			business=self.business,
			insight_type="INVENTORY",
			source="RULE",
			title="Fresh Fri Oil is out",
			observation="Fresh Fri Oil has zero units on hand.",
			recommendation="Create a supplier order.",
			severity_score=0.95,
			confidence=0.9,
		)

		response = self.client.post(
			f"/ai/insights/{insight.id}/feedback/ACCEPTED/",
		)
		self.assertEqual(response.status_code, 302)
		insight.refresh_from_db()
		self.assertEqual(insight.status, "actioned")
		action = AIRecommendation.objects.get(
			business=self.business,
			related_insight=insight,
		)
		self.assertEqual(action.status, "ACCEPTED")
		self.assertEqual(action.due_date, timezone.localdate() + timedelta(days=3))
		self.assertEqual(action.owner, self.owner)

		response = self.client.post(
			f"/ai/insights/{insight.id}/feedback/DISMISSED/",
			{"reason": "wrong_data", "note": "Stock was already counted"},
		)
		insight.refresh_from_db()
		self.assertEqual(insight.status, "dismissed")
		self.assertEqual(insight.dismissed_reason, "wrong_data")

		response = self.client.post(
			f"/ai/insights/{insight.id}/undo-dismiss/",
		)
		insight.refresh_from_db()
		self.assertEqual(insight.status, "active")
		self.assertTrue(AIInsightFeedback.objects.filter(insight=insight, action="DISMISSED").exists())
		self.assertTrue(AIInsightFeedback.objects.filter(insight=insight, action="UNDONE").exists())

		self.client.post(f"/ai/recommendations/{action.id}/DONE/")
		action.refresh_from_db()
		self.assertEqual(action.status, "DONE")
		self.client.post(
			f"/ai/recommendations/{action.id}/outcome/",
			{"outcome": "YES"},
		)
		action.refresh_from_db()
		self.assertEqual(action.outcome, "YES")

		self.client.post(f"/ai/insights/{insight.id}/status/READ/")
		insight.refresh_from_db()
		self.assertEqual(insight.status, "read")
		self.client.post(f"/ai/insights/{insight.id}/status/NEW/")
		insight.refresh_from_db()
		self.assertEqual(insight.status, "active")

		self.client.post(f"/ai/insights/{insight.id}/remind/")
		insight.refresh_from_db()
		self.assertGreater(insight.remind_at, timezone.now())

	def test_role_permissions_and_tenant_isolation(self):
		accountant = User.objects.create_user(
			email="insight-accountant@example.com",
			password="StrongPass1@",
			role="ACCOUNTANT",
			business=self.business,
		)
		manager = User.objects.create_user(
			email="insight-manager@example.com",
			password="StrongPass1@",
			role="MANAGER",
			business=self.business,
		)
		staff = User.objects.create_user(
			email="insight-staff@example.com",
			password="StrongPass1@",
			role="STAFF",
			business=self.business,
		)
		AIInsight.objects.create(
			business=self.business,
			insight_type="EXPENSE",
			title="Electricity is higher",
			observation="Expenses rose 35 percent.",
		)
		AIInsight.objects.create(
			business=self.business,
			insight_type="INVENTORY",
			title="Oil is out",
			observation="Oil has no stock.",
		)
		AIInsight.objects.create(
			business=self.other_business,
			insight_type="EXPENSE",
			title="Private electricity",
			observation="Private expense data.",
		)

		self.client.force_login(accountant)
		response = self.client.get("/ai/")
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Electricity is higher")
		self.assertNotContains(response, "Oil is out")
		self.assertNotContains(response, "Private electricity")

		self.client.force_login(manager)
		response = self.client.get("/ai/")
		self.assertContains(response, "Oil is out")

		self.client.force_login(staff)
		response = self.client.get("/ai/")
		self.assertEqual(response.status_code, 302)


class LocalAiTrainingWorkflowTests(TestCase):
	def setUp(self):
		self.business = Business.objects.create(
			name="Local AI Dev Shop",
			email="local-ai@example.com",
			phone_number="0700000100",
			currency="KES",
		)
		self.product = Product.objects.create(
			business=self.business,
			name="Local Seed Product",
			sku="LOCAL-SEED-001",
			purchase_price=Decimal("80.00"),
			selling_price=Decimal("120.00"),
			current_stock=100,
			reorder_level=10,
		)

	def test_seed_local_training_data_and_train_local_model(self):
		call_command("seed_local_training_data", business_id=str(self.business.id), days=14, products=1)
		call_command("train_local_model", business_id=str(self.business.id), horizon=7)

		self.assertTrue(Sale.objects.filter(business=self.business).exists())
		self.assertTrue(Product.objects.filter(business=self.business).exists())
		self.assertTrue(self.business.forecast_results.exists())


class TrustedDemandForecastIntegrationTests(TestCase):
	def test_dashboard_forecast_uses_trusted_model_and_reports_units(self):
		import json
		import tempfile

		import joblib
		import numpy as np
		from sklearn.dummy import DummyRegressor

		from ai_engine.services import run_sales_forecast

		business = Business.objects.create(
			name="Model Forecast Shop",
			email="model-forecast@example.com",
			phone_number="0700000200",
			business_type="RETAIL",
		)
		product = Product.objects.create(
			business=business,
			name="Forecast Product",
			sku="FORECAST-001",
			purchase_price=Decimal("80.00"),
			selling_price=Decimal("100.00"),
			current_stock=50,
			reorder_level=5,
		)
		for day_offset in range(1, 15):
			sale = Sale.objects.create(
				business=business,
				sale_number=f"MODEL-FORECAST-{day_offset}",
				sale_date=timezone.now() - timedelta(days=day_offset),
				subtotal=Decimal("0.00"),
				total=Decimal("0.00"),
				order_status="COMPLETED",
			)
			SaleItem.objects.create(
				sale=sale,
				product=product,
				quantity=1,
				unit_price=Decimal("100.00"),
				cost_price=Decimal("80.00"),
				tax_rate=Decimal("0.00"),
			)
			sale.recalculate()

		features = [
			"roll7", "lag1", "units_sold", "same_day_last_week", "tom_dow",
			"tom_payday", "tom_holiday", "tom_promo", "t_retail",
		]
		model = DummyRegressor(strategy="constant", constant=1.0)
		model.fit(np.zeros((1, len(features))), [1.0])
		with tempfile.TemporaryDirectory() as model_dir:
			joblib.dump({"model": model, "features": features}, f"{model_dir}/demand_forecast.joblib")
			with open(f"{model_dir}/report.json", "w", encoding="utf-8") as report_file:
				json.dump({"demand_forecast": {"trusted": True}}, report_file)
			with override_settings(AI_ENGINE_MODEL_DIR=model_dir):
				forecast = run_sales_forecast(business, horizon_days=3)

		self.assertEqual(forecast.metric, "units")
		self.assertEqual(forecast.model_name, "SmartBizDemandModel")
		self.assertEqual(forecast.predicted_value, Decimal("3.00"))
		owner = User.objects.create_user(
			email="model-forecast-owner@example.com",
			password="StrongPass1@",
			role="OWNER",
			business=business,
		)
		self.client.force_login(owner)
		response = self.client.get("/ai/")
		self.assertContains(response, "3.0 units")
		self.assertContains(response, "SmartBizDemandModel")

	def test_untrusted_artifact_is_not_loaded(self):
		import json
		import tempfile

		import joblib
		from sklearn.dummy import DummyRegressor

		from ai_engine.services import _load_trusted_predictor

		model = DummyRegressor()
		with tempfile.TemporaryDirectory() as model_dir:
			joblib.dump({"model": model, "features": []}, f"{model_dir}/demand_forecast.joblib")
			with open(f"{model_dir}/report.json", "w", encoding="utf-8") as report_file:
				json.dump({"demand_forecast": {"trusted": False}}, report_file)

		self.assertIsNone(_load_trusted_predictor(model_dir, "demand_forecast"))
