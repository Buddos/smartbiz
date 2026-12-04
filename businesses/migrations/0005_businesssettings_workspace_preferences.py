from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("businesses", "0004_retail_business_type"),
    ]

    operations = [
        migrations.AddField(
            model_name="businesssettings",
            name="receipt_header",
            field=models.CharField(blank=True, max_length=200),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="receipt_show_logo",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="receipt_paper_size",
            field=models.CharField(choices=[("58mm", "58mm"), ("80mm", "80mm"), ("A4", "A4")], default="80mm", max_length=4),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="vat_registered",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="discount_approval_limit",
            field=models.DecimalField(decimal_places=2, default=20, max_digits=7),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="allow_out_of_stock_sales",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="accepted_payment_methods",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="default_credit_period_days",
            field=models.PositiveSmallIntegerField(default=7),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="default_credit_limit",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=12),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="in_app_notifications",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="low_stock_days_threshold",
            field=models.PositiveSmallIntegerField(default=3),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="expense_increase_threshold",
            field=models.DecimalField(decimal_places=2, default=35, max_digits=5),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="quiet_hours_start",
            field=models.TimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="businesssettings",
            name="quiet_hours_end",
            field=models.TimeField(blank=True, null=True),
        ),
    ]
