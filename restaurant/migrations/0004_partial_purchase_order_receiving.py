from django.db import migrations, models
from django.db.models import F


def mark_legacy_received_lines(apps, schema_editor):
    PurchaseOrderLine = apps.get_model("restaurant", "RestaurantPurchaseOrderLine")
    PurchaseOrderLine.objects.filter(
        purchase_order__status="RECEIVED",
    ).update(received_quantity=F("quantity"))


class Migration(migrations.Migration):

    dependencies = [
        ("restaurant", "0003_restaurantpurchaseorder_restaurantpurchaseorderline_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="restaurantpurchaseorderline",
            name="received_quantity",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AlterField(
            model_name="restaurantpurchaseorder",
            name="status",
            field=models.CharField(
                choices=[
                    ("ORDERED", "Ordered"),
                    ("PARTIAL", "Partially received"),
                    ("RECEIVED", "Received"),
                    ("CANCELLED", "Cancelled"),
                ],
                default="ORDERED",
                max_length=12,
            ),
        ),
        migrations.RunPython(mark_legacy_received_lines, migrations.RunPython.noop),
    ]
