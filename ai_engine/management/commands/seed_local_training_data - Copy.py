from django.core.management.base import BaseCommand

from ai_engine.local_training import get_or_create_local_business, seed_local_training_data


class Command(BaseCommand):
    help = "Seed a business with local AI training data for isolated development and testing."

    def add_arguments(self, parser):
        parser.add_argument("--business-id", type=str, default=None, help="UUID of the business to seed.")
        parser.add_argument("--business-name", type=str, default="SmartBiz Local AI", help="Name to use when creating a local dev business.")
        parser.add_argument("--currency", type=str, default="KES", help="Currency code used for local training data.")
        parser.add_argument("--days", type=int, default=30, help="Number of recent days to generate synthetic sales for.")
        parser.add_argument("--products", type=int, default=3, help="Number of products to seed into the local training dataset.")

    def handle(self, *args, **options):
        business = get_or_create_local_business(
            business_id=options["business_id"],
            business_name=options["business_name"],
            currency=options["currency"],
        )
        summary = seed_local_training_data(
            business=business,
            days=options["days"],
            products=options["products"],
        )
        self.stdout.write(self.style.SUCCESS(
            f"Seeded local AI data for {summary['business_name']} ({summary['sales_created']} sales over {summary['days']} days)."
        ))
