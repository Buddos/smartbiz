from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from accounts.models import UserActivity
from products.models import Product

from .models import InventoryAlert, InventoryTransaction, StockCount, StockCountItem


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


@transaction.atomic
def complete_stock_count(*, business, stock_count_id, actor):
    if actor is None or actor.role not in {"OWNER", "MANAGER"}:
        raise PermissionError("A manager or owner must approve stock-count adjustments.")
    try:
        count = StockCount.objects.select_for_update().get(
            business=business,
            pk=stock_count_id,
        )
    except StockCount.DoesNotExist as error:
        raise ValueError("Stock count not found in this shop.") from error
    if count.status not in {"DRAFT", "IN_PROGRESS"}:
        raise ValueError("This stock count is already completed.")

    total_expected = Decimal("0")
    total_actual = Decimal("0")
    for item in count.items.select_for_update().select_related("product").order_by("product_id"):
        product = Product.objects.select_for_update().get(
            business=business,
            pk=item.product_id,
        )
        total_expected += item.expected_value
        total_actual += item.counted_value
        if item.difference:
            InventoryTransaction.objects.create(
                business=business,
                product=product,
                transaction_type="ADJUSTMENT",
                quantity=item.difference,
                unit_cost=item.unit_cost,
                reference_number=count.count_number,
                notes=(
                    f"Stock count adjustment - Expected: {item.expected_quantity}, "
                    f"Counted: {item.counted_quantity}"
                ),
                created_by=actor,
                approved_by=actor,
                approved_at=timezone.now(),
                status="COMPLETED",
            )
    count.expected_total = total_expected
    count.actual_total = total_actual
    count.difference_total = total_actual - total_expected
    count.status = "COMPLETED"
    count.approved_by = actor
    count.approved_at = timezone.now()
    count.save()
    UserActivity.objects.create(
        user=actor,
        business=business,
        action="UPDATE",
        model_name="StockCount",
        object_id=str(count.pk),
        changes={
            "status": count.status,
            "difference_total": str(count.difference_total),
            "approved_by": actor.email,
        },
    )
    return count


@transaction.atomic
def undo_stock_count_completion(*, business, stock_count_id, adjustment_ids, preview):
    try:
        count = StockCount.objects.select_for_update().get(
            business=business,
            pk=stock_count_id,
            status="COMPLETED",
        )
    except StockCount.DoesNotExist as error:
        raise ValueError("Completed stock count not found in this shop.") from error
    adjustments = list(
        InventoryTransaction.objects.select_for_update()
        .filter(
            business=business,
            pk__in=adjustment_ids,
            reference_number=count.count_number,
            transaction_type="ADJUSTMENT",
            status="COMPLETED",
        )
        .select_related("product")
        .order_by("product_id")
    )
    if len(adjustments) != len(adjustment_ids):
        raise ValueError("One or more stock adjustments no longer match this count.")
    for adjustment in adjustments:
        product = Product.objects.select_for_update().get(
            business=business,
            pk=adjustment.product_id,
        )
        if product.current_stock != adjustment.new_stock:
            raise ValueError(
                f"{product.name} stock changed after the count adjustment; undo is unsafe."
            )
    for adjustment in adjustments:
        product = Product.objects.select_for_update().get(
            business=business,
            pk=adjustment.product_id,
        )
        product.current_stock = adjustment.previous_stock
        product.save(update_fields=["current_stock", "updated_at"])
        adjustment.delete()
    count.status = "IN_PROGRESS"
    count.approved_by = None
    count.approved_at = None
    count.expected_total = 0
    count.actual_total = 0
    count.difference_total = 0
    count.save(update_fields=[
        "status", "approved_by", "approved_at", "expected_total",
        "actual_total", "difference_total", "updated_at",
    ])
    return {
        "stock_count_id": str(count.pk),
        "restored_product_count": len(adjustments),
    }
