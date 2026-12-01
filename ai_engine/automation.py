from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from products.models import Product
from retail.models import RetailPurchaseOrder, RetailPurchaseOrderItem, RetailSupplier


@transaction.atomic
def create_reorder_purchase_order_drafts(business):
    if business.business_type != "RETAIL":
        return []

    products = list(
        Product.objects.select_for_update().filter(
            business=business,
            is_active=True,
            current_stock__lte=F("reorder_level"),
        ).order_by("id")
    )
    if not products:
        return []

    open_product_ids = set(
        RetailPurchaseOrderItem.objects.filter(
            order__business=business,
            order__status__in=["DRAFT", "SENT", "PARTIAL"],
            quantity__gt=F("received_quantity"),
        ).values_list("product_id", flat=True)
    )
    suppliers = {
        supplier.name.strip().casefold(): supplier
        for supplier in RetailSupplier.objects.select_for_update().filter(
            business=business,
            is_active=True,
        )
    }

    grouped = defaultdict(list)
    for product in products:
        supplier_name = product.supplier_name.strip().casefold()
        supplier = suppliers.get(supplier_name)
        if (
            supplier is None
            or product.id in open_product_ids
            or product.reorder_quantity < 1
            or product.purchase_price <= Decimal("0")
        ):
            continue
        grouped[supplier].append(product)

    created_orders = []
    for supplier, supplier_products in grouped.items():
        order = RetailPurchaseOrder.objects.create(
            business=business,
            supplier=supplier,
            status="DRAFT",
            expected_date=timezone.localdate() + timedelta(days=supplier.lead_time_days),
            notes=(
                "AI-generated reorder draft. Review products, quantities, costs, "
                "and supplier before sending."
            ),
        )
        lines = [
            RetailPurchaseOrderItem(
                order=order,
                product=product,
                quantity=product.reorder_quantity,
                unit_cost=product.purchase_price,
            )
            for product in supplier_products
        ]
        RetailPurchaseOrderItem.objects.bulk_create(lines)
        order.total = sum((line.quantity * line.unit_cost for line in lines), Decimal("0"))
        order.save(update_fields=["total"])
        created_orders.append(order)
    return created_orders
