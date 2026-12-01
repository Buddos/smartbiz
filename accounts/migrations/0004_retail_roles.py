from django.db import migrations, models


def convert_barber_users(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    User.objects.filter(role="BARBER").update(role="STAFF")


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0003_user_barber_role"),
    ]

    operations = [
        migrations.RunPython(convert_barber_users, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="user",
            name="role",
            field=models.CharField(
                choices=[
                    ("SUPER_ADMIN", "Super Admin"),
                    ("ADMIN", "Platform Admin"),
                    ("OWNER", "Business Owner"),
                    ("MANAGER", "Business Manager"),
                    ("STAFF", "Staff Member"),
                    ("ACCOUNTANT", "Accountant / Bookkeeper"),
                ],
                default="STAFF",
                max_length=20,
            ),
        ),
    ]
