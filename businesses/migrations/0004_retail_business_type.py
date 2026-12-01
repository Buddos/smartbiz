from django.db import migrations, models


def convert_businesses_to_retail(apps, schema_editor):
    Business = apps.get_model("businesses", "Business")
    Business.objects.exclude(business_type="RETAIL").update(
        business_type="RETAIL",
        enabled_capabilities=["inventory", "customer_credit"],
    )


class Migration(migrations.Migration):
    dependencies = [
        ("businesses", "0003_business_barber_type"),
    ]

    operations = [
        migrations.RunPython(convert_businesses_to_retail, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="business",
            name="business_type",
            field=models.CharField(
                choices=[("RETAIL", "Retail Shop")],
                default="RETAIL",
                max_length=20,
            ),
        ),
    ]
