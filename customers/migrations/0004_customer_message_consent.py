from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("customers", "0003_customer_credit_limit"),
    ]

    operations = [
        migrations.AddField(
            model_name="customer",
            name="message_consent",
            field=models.BooleanField(
                default=False,
                help_text="Customer agrees to receive messages.",
            ),
        ),
    ]
