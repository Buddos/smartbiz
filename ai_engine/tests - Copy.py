from datetime import datetime, time, timedelta
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from businesses.models import Business
from expenses.models import Expense
from products.models import Product
from sales.models import Sale, SaleItem

from .models import AIInsight, AIRecommendation, FeatureSnapshot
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

	def test_pipeline_deduplicates_active_insights_for_seven_days(self):
		today = timezone.now()
		self.add_sale(today - timedelta(days=2), quantity=5)

		first = run_intelligence_pipeline(self.business, as_of=today.date())
		second = run_intelligence_pipeline(self.business, as_of=today.date())

		self.assertTrue(first)
		self.assertEqual(second, [])
		self.assertEqual(AIInsight.objects.filter(business=self.business).count(), len(first))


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

	def test_assistant_page_renders_natural_language_report_composer(self):
		response = self.client.get("/ai/assistant/")

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Your business analyst")
		self.assertContains(response, "Give me a full business report")
		self.assertContains(response, 'maxlength="1000"')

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
