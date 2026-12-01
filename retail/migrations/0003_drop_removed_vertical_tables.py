from django.db import migrations


REMOVED_TABLES = [
    "barber_barbershift",
    "barber_barbergoal",
    "barber_appointment",
    "barber_barberservice",
    "barber_chair",
    "salon_salonpackageredemption",
    "salon_salonclientpackage",
    "salon_salonappointment",
    "restaurant_restaurantcashmovement",
    "restaurant_restaurantcashshift",
    "restaurant_restaurantpurchaseorderline",
    "restaurant_restaurantpurchaseorder",
    "restaurant_restaurantsupplier",
    "restaurant_restaurantrecipeingredient",
    "restaurant_restaurantrecipe",
    "restaurant_kitchenticket",
    "restaurant_restaurantreservation",
    "restaurant_restauranttable",
    "electronics_creditplan",
    "electronics_repairjob",
    "electronics_purchaseorderitem",
    "electronics_purchaseorder",
    "electronics_supplier",
    "wholesale_scheduledsupplierpayment",
    "wholesale_supplierpayment",
    "wholesale_supplierbillline",
    "wholesale_supplierbill",
    "wholesale_wholesalepromotionredemption",
    "wholesale_wholesalepromotion",
]


def drop_removed_tables(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for table_name in REMOVED_TABLES:
            cursor.execute(
                f'DROP TABLE IF EXISTS "{table_name}"'
            )


class Migration(migrations.Migration):
    dependencies = [
        ("retail", "0002_demorecord"),
    ]

    operations = [
        migrations.RunPython(drop_removed_tables, migrations.RunPython.noop),
    ]
