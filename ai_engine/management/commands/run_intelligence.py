from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
import hashlib
import json

from businesses.models import Business
from ai_engine.action_registry import action_catalog
from ai_engine.autopilot import request_action
from ai_engine.models import ActionAutonomy, AutopilotSettings
from ai_engine.profit_optimizer import measure_recommendation_outcomes
from ai_engine.services import run_intelligence_pipeline, run_sales_forecast


class Command(BaseCommand):
    help = "Run SmartBiz AI feature engineering, insight scoring, recommendations, and optional forecasts."

    def add_arguments(self, parser):
        parser.add_argument("--business", type=str, help="Business UUID. Defaults to every active business.")
        parser.add_argument("--forecast", action="store_true", help="Also generate the daily sales forecast.")
        parser.add_argument("--horizon", type=int, default=7, help="Forecast horizon in days.")
        parser.add_argument(
            "--draft-purchase-orders",
            action="store_true",
            help="Evaluate reorder-draft actions through the registered Autopilot policy.",
        )

    def handle(self, *args, **options):
        businesses = Business.objects.filter(is_active=True)
        if options["business"]:
            businesses = businesses.filter(id=options["business"])
            if not businesses.exists():
                raise CommandError("No active business matches the supplied UUID.")

        total_insights = 0
        total_forecasts = 0
        total_purchase_orders = 0
        total_autopilot_actions = 0
        for business in businesses.iterator():
            created = run_intelligence_pipeline(business)
            measure_recommendation_outcomes(business)
            total_insights += len(created)
            if options["forecast"]:
                run_sales_forecast(business, horizon_days=options["horizon"])
                total_forecasts += 1
            settings = AutopilotSettings.objects.filter(business=business).first()
            actions_to_run = []
            if settings and not settings.paused and settings.autonomy != "OFF":
                configured_modes = dict(
                    ActionAutonomy.objects.filter(business=business).values_list("action_key", "autonomy")
                )
                actions_to_run = [
                    action for action in action_catalog()
                    if configured_modes.get(action.key, action.default_autonomy) != "OFF"
                ]
            if options["draft_purchase_orders"] and not any(
                action.key == "retail.reorder_drafts" for action in actions_to_run
            ):
                actions_to_run.append(next(
                    action for action in action_catalog()
                    if action.key == "retail.reorder_drafts"
                ))
            action_statuses = []
            for action in actions_to_run:
                candidates = action.detector(business) if action.detector else [{}]
                for params in candidates[:action.limits.max_per_day]:
                    params_hash = hashlib.sha256(
                        json.dumps(params, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest()[:20]
                    outcome = request_action(
                        business,
                        action.key,
                        params,
                        actor=None,
                        trigger="INTELLIGENCE",
                        idempotency_key=(
                            f"intelligence-{business.id}-{action.key}-"
                            f"{timezone.localdate()}-{params_hash}"
                        ),
                    )
                    activity = outcome["activity"]
                    action_statuses.append(
                        f"{action.key}: {activity.get_status_display().lower()}"
                    )
                    total_autopilot_actions += 1
                    if action.key == "retail.reorder_drafts" and activity.status == "EXECUTED":
                        total_purchase_orders += activity.result.get("order_count", 0)
            self.stdout.write(self.style.SUCCESS(
                f"{business.name}: {len(created)} ranked insights generated"
                + (" and forecast updated" if options["forecast"] else "")
                + (f"; Autopilot actions: {', '.join(action_statuses)}" if action_statuses else "")
            ))

        self.stdout.write(self.style.SUCCESS(
            f"Completed AI engine run: {total_insights} insights, {total_forecasts} forecasts, "
            f"{total_purchase_orders} purchase-order drafts, "
            f"{total_autopilot_actions} Autopilot action(s) evaluated."
        ))
