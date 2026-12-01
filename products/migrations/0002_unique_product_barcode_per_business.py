from django.db import migrations, models
from django.db.models import Count, Q


def reject_existing_duplicate_barcodes(apps, schema_editor):
    Product = apps.get_model("products", "Product")
    duplicates = (
        Product.objects.exclude(barcode="")
        .values("business_id", "barcode")
        .annotate(total=Count("id"))
        .filter(total__gt=1)
    )
    if duplicates.exists():
        raise RuntimeError(
            "Resolve duplicate non-empty product barcodes within each business before "
            "applying this migration; no product data was changed."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("products", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(reject_existing_duplicate_barcodes, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="product",
            constraint=models.UniqueConstraint(
                condition=~Q(barcode=""),
                fields=("business", "barcode"),
                name="uniq_product_barcode_per_business",
            ),
        ),
    ]
