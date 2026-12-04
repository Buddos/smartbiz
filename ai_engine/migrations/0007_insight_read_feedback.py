from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ai_engine", "0006_insight_actions_and_outcomes"),
    ]

    operations = [
        migrations.AlterField(
            model_name="aiinsightfeedback",
            name="action",
            field=models.CharField(
                choices=[
                    ("READ", "Read"),
                    ("ACCEPTED", "Accepted"),
                    ("DISMISSED", "Dismissed"),
                    ("UNDONE", "Dismissal undone"),
                    ("EDITED", "Edited"),
                ],
                max_length=12,
            ),
        ),
    ]
