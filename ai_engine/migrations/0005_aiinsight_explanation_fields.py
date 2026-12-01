from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ai_engine", "0004_delete_aiquery"),
    ]

    operations = [
        migrations.AddField(
            model_name="aiinsight",
            name="recommendation",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="aiinsight",
            name="period_start",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="aiinsight",
            name="period_end",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="aiinsight",
            name="transaction_count",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="aiinsight",
            name="data_as_of",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="aiinsight",
            name="limitations",
            field=models.TextField(blank=True),
        ),
    ]
