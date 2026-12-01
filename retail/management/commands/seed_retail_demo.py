from django.core.management.base import BaseCommand, CommandError

from retail.demo_data import DemoDataInUse, clear_demo_data
from retail.demo_seed import _resolve_business, seed_retail_demo


class Command(BaseCommand):
    help = "Create or clear tracked demo data for one retail business."

    def add_arguments(self, parser):
        parser.add_argument(
            "--business",
            required=True,
            help="Business UUID or unique slugified business name.",
        )
        parser.add_argument(
            "--days",
            type=int,
            default=45,
            help="Number of days of sales history to generate (default: 45).",
        )
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Remove only rows tracked as demo data for this business.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Allow seeding a business that already has sales.",
        )

    def handle(self, *args, **options):
        business = _resolve_business(options["business"])
        if options["clear"]:
            try:
                deleted = clear_demo_data(business)
            except DemoDataInUse as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(
                self.style.SUCCESS(
                    f"Cleared {deleted} tracked demo records for {business.name}."
                )
            )
            return

        result = seed_retail_demo(
            options["business"],
            days=options["days"],
            force=options["force"],
        )
        self.stdout.write(f"Demo data seeded for {result['business'].name}:")
        for label in (
            "categories",
            "products",
            "customers",
            "suppliers",
            "sales",
            "payments",
            "returns",
            "expenses",
            "recurring_expenses",
            "purchase_orders",
            "drawers",
            "insights_created",
            "alerts_created",
        ):
            self.stdout.write(f"  {label.replace('_', ' ').title()}: {result[label]}")
        if result["expected_insights"]:
            self.stdout.write(
                "  Expected insights found: "
                + ", ".join(result["expected_insights"])
            )
        if result["missing_insights"]:
            self.stderr.write(
                self.style.WARNING(
                    "Expected insights missing: "
                    + ", ".join(result["missing_insights"])
                )
            )
