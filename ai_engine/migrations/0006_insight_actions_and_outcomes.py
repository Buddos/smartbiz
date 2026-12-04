from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("ai_engine", "0005_aiinsight_explanation_fields"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="aiinsight",
            name="remind_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="aiinsight",
            name="dismissed_reason",
            field=models.CharField(blank=True, max_length=20),
        ),
        migrations.AddField(
            model_name="aiinsight",
            name="dismissed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="airecommendation",
            name="due_date",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="airecommendation",
            name="owner",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="ai_recommendations", to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name="airecommendation",
            name="outcome",
            field=models.CharField(blank=True, choices=[("YES", "Yes"), ("NO", "No"), ("NOT_SURE", "Not sure")], max_length=10),
        ),
        migrations.AddField(
            model_name="airecommendation",
            name="outcome_note",
            field=models.TextField(blank=True),
        ),
    ]
