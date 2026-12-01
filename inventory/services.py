from django.db.models import F

from products.models import Product

from .models import InventoryAlert


def generate_stock_alerts(business):
    low_stock_products = Product.objects.filter(
        business=business,
        current_stock__lte=F("reorder_level"),
        current_stock__gt=0,
        is_active=True,
    )
    out_of_stock_products = Product.objects.filter(
        business=business,
        current_stock=0,
        is_active=True,
    )

    alerts_created = 0
    for product in low_stock_products:
        _, created = InventoryAlert.objects.get_or_create(
            business=business,
            product=product,
            alert_type="LOW_STOCK",
            status="ACTIVE",
            defaults={
                "severity": "WARNING",
                "message": (
                    f'Product "{product.name}" is running low. Current stock: '
                    f"{product.current_stock}, Reorder level: {product.reorder_level}"
                ),
                "current_value": product.current_stock,
                "threshold_value": product.reorder_level,
            },
        )
        alerts_created += int(created)

    for product in out_of_stock_products:
        _, created = InventoryAlert.objects.get_or_create(
            business=business,
            product=product,
            alert_type="OUT_OF_STOCK",
            status="ACTIVE",
            defaults={
                "severity": "CRITICAL",
                "message": f'Product "{product.name}" is out of stock!',
                "current_value": 0,
                "threshold_value": product.reorder_level,
            },
        )
        alerts_created += int(created)

    return {
        "alerts_created": alerts_created,
        "low_stock_count": low_stock_products.count(),
        "out_of_stock_count": out_of_stock_products.count(),
    }
