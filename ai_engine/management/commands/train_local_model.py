from django.core.management.base import BaseCommand

from ai_engine.local_training import get_or_create_local_business, train_local_model


class Command(BaseCommand):
    help = "Run the local SmartBiz AI model training pipeline against a business and save a local artifact."

    def add_arguments(self, parser):
        parser.add_argument("--business-id", type=str, default=None, help="UUID of the business to train on.")
        parser.add_argument("--business-name", type=str, default="SmartBiz Local AI", help="Business name to use when creating a local dev business.")
        parser.add_argument("--currency", type=str, default="KES", help="Currency code used when creating a local dev business.")
        parser.add_argument("--horizon", type=int, default=7, help="Forecast horizon in days.")
        parser.add_argument("--seed-if-missing", action="store_true", help="Generate local training data if the business has no sales yet.")

    def handle(self, *args, **options):
        business = get_or_create_local_business(
            business_id=options["business_id"],
            business_name=options["business_name"],
            currency=options["currency"],
        )
        summary = train_local_model(
            business=business,
            horizon_days=options["horizon"],
            seed_if_missing=options["seed_if_missing"],
        )
        self.stdout.write(self.style.SUCCESS(
            f"Local AI training completed for {summary['business_name']} | {summary['insight_count']} insights | forecast {summary['forecast_predicted_value']}"
        ))
