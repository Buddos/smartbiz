import django.db.models.deletion
import uuid
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("businesses", "0003_business_barber_type"),
        ("sales", "0003_hardwarequotation_hardwarequotationitem_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="sale",
            name="branch",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="sales",
                to="businesses.businessbranch",
            ),
        ),
        migrations.AddField(
            model_name="sale",
            name="client_sale_id",
            field=models.UUIDField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="sale",
            name="sync_status",
            field=models.CharField(
                choices=[("PENDING", "Pending"), ("SYNCED", "Synced"), ("FAILED", "Failed")],
                db_index=True,
                default="SYNCED",
                max_length=10,
            ),
        ),
        migrations.AddConstraint(
            model_name="sale",
            constraint=models.UniqueConstraint(
                condition=models.Q(client_sale_id__isnull=False),
                fields=("business", "client_sale_id"),
                name="uniq_sale_client_id_per_business",
            ),
        ),
    ]
