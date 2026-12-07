from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING
import hashlib
import json

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from products.models import Product
from retail.models import RetailPurchaseOrder, RetailPurchaseOrderItem, RetailSupplier
from sales.models import SaleItem


AUTOPILOT_ORDER_NOTE = (
    "Autopilot reorder draft. Review products, quantities, costs, and supplier before sending."
)


def _order_signature(*, supplier_id, expected_date, total, items, notes):
    note_text = notes.split(" plan_signature=", 1)[0]
    material = {
        "supplier_id": str(supplier_id),
        "expected_date": str(expected_date) if expected_date else None,
        "total": str(total),
        "notes": note_text,
        "items": sorted(
            [
                {
                    "product_id": str(item["product_id"]),
                    "quantity": int(item["quantity"]),
                    "unit_cost": str(item["unit_cost"]),
                    "received_quantity": int(item.get("received_quantity", 0)),
                }
                for item in items
            ],
            key=lambda item: item["product_id"],
        ),
    }
    return hashlib.sha256(
        json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _current_order_signature(order):
    return _order_signature(
        supplier_id=order.supplier_id,
        expected_date=order.expected_date,
        total=order.total,
        notes=order.notes,
        items=[
            {
                "product_id": item.product_id,
                "quantity": item.quantity,
                "unit_cost": item.unit_cost,
                "received_quantity": item.received_quantity,
            }
            for item in order.items.all()
        ],
    )


def _is_untouched_autopilot_draft(order):
    prefix, separator, stored_signature = order.notes.partition(" plan_signature=")
    return bool(
        order.status == "DRAFT"
        and not order.receipts.exists()
        and prefix == AUTOPILOT_ORDER_NOTE
        and separator
        and stored_signature == _current_order_signature(order)
    )


def _reorder_groups(business, product_ids=None, lock=False):
    products = Product.objects.filter(
        business=business,
        is_active=True,
        current_stock__lte=F("reorder_level"),
    ).order_by("id")
    if product_ids is not None:
        selected_ids = set(str(product_id) for product_id in product_ids)
        tenant_ids = set(
            str(product_id)
            for product_id in Product.objects.filter(
                business=business,
                id__in=selected_ids,
                is_active=True,
            ).values_list("id", flat=True)
        )
        if selected_ids != tenant_ids:
            raise ValueError("One or more selected products are not active in this shop.")
        products = products.filter(id__in=selected_ids)
    if lock:
        products = products.select_for_update()
    products = list(products)
    if not products:
        return []

    open_product_ids = set(
        RetailPurchaseOrderItem.objects.filter(
            order__business=business,
            order__status__in=["DRAFT", "SENT", "PARTIAL"],
            quantity__gt=F("received_quantity"),
        ).values_list("product_id", flat=True)
    )
    untouched_drafts = RetailPurchaseOrder.objects.filter(
        business=business,
        status="DRAFT",
        notes__contains=" plan_signature=",
    ).prefetch_related("items")
    if lock:
        untouched_drafts = untouched_drafts.select_for_update()
    for draft in untouched_drafts:
        if _is_untouched_autopilot_draft(draft):
            open_product_ids.difference_update(draft.items.values_list("product_id", flat=True))
    suppliers_queryset = RetailSupplier.objects.filter(
        business=business,
        is_active=True,
    )
    if lock:
        suppliers_queryset = suppliers_queryset.select_for_update()
    suppliers = {
        supplier.name.strip().casefold(): supplier
        for supplier in suppliers_queryset
    }

    grouped = defaultdict(list)
    for product in products:
        supplier = suppliers.get(product.supplier_name.strip().casefold())
        if (
            supplier is None
            or product.id in open_product_ids
            or product.reorder_quantity < 1
            or product.purchase_price <= Decimal("0")
        ):
            continue
        grouped[supplier].append(product)
    return sorted(grouped.items(), key=lambda item: item[0].name.casefold())


def _order_quantities(business, supplier, products):
    quantities = {str(product.pk): product.reorder_quantity for product in products}
    total = sum(
        (product.purchase_price * quantities[str(product.pk)] for product in products),
        Decimal("0"),
    )
    minimum = supplier.minimum_order_value
    if total < minimum:
        start = timezone.localdate() - timedelta(days=27)
        sales = (
            SaleItem.objects.filter(
                sale__business=business,
                sale__order_status="COMPLETED",
                sale__sale_date__date__gte=start,
                product__in=products,
            )
            .values("product_id")
            .annotate(units=Sum("quantity"))
        )
        demand = {str(row["product_id"]): Decimal(str(row["units"] or 0)) / Decimal("28") for row in sales}
        candidates = sorted(products, key=lambda product: demand.get(str(product.pk), 0), reverse=True)
        for product in candidates:
            if total >= minimum:
                break
            daily = demand.get(str(product.pk), Decimal("0"))
            if product.maximum_stock is not None:
                capacity = max(
                    0,
                    product.maximum_stock - product.current_stock - quantities[str(product.pk)],
                )
            else:
                max_stock = int(
                    (daily * Decimal(str(supplier.lead_time_days + 14))).to_integral_value(
                        rounding=ROUND_CEILING
                    )
                )
                capacity = max(
                    0,
                    max_stock - product.current_stock - quantities[str(product.pk)],
                )
            if capacity <= 0 or product.purchase_price <= 0:
                continue
            needed = int(
                ((minimum - total) / product.purchase_price).to_integral_value(
                    rounding=ROUND_CEILING
                )
            )
            extra = min(capacity, needed)
            quantities[str(product.pk)] += extra
            total += product.purchase_price * extra
    return quantities, total, minimum <= total


def _order_preview(business, supplier, products):
    quantities, total, minimum_met = _order_quantities(business, supplier, products)
    lines = [
        {
            "product_id": str(product.id),
            "product": product.name,
            "quantity": quantities[str(product.id)],
            "unit_cost": str(product.purchase_price),
            "line_total": str(product.purchase_price * quantities[str(product.id)]),
        }
        for product in products
    ]
    result = {
        "supplier_id": str(supplier.id),
        "supplier": supplier.name,
        "expected_date": str(timezone.localdate() + timedelta(days=supplier.lead_time_days)),
        "items": lines,
        "total": str(total),
        "minimum_order_value": str(supplier.minimum_order_value),
        "minimum_met": minimum_met,
    }
    existing = RetailPurchaseOrder.objects.filter(
        business=supplier.business,
        supplier=supplier,
        status="DRAFT",
        notes__contains=" plan_signature=",
    ).prefetch_related("items").order_by("created_at")
    for draft in existing:
        if _is_untouched_autopilot_draft(draft):
            result["existing_draft_snapshot"] = serialize_reorder_purchase_order(draft)
            break
    return result


def _preview_groups(groups, business):
    planned = [
        _order_preview(business, supplier, products)
        for supplier, products in groups
    ]
    orders = [order for order in planned if order["minimum_met"]]
    blocked_suppliers = [
        {
            "supplier_id": order["supplier_id"],
            "supplier": order["supplier"],
            "minimum_order_value": order["minimum_order_value"],
            "planned_value": order["total"],
            "reason": "Supplier minimum cannot be met without exceeding demand or maximum-stock limits.",
        }
        for order in planned
        if not order["minimum_met"]
    ]
    return {
        "orders": orders,
        "blocked_suppliers": blocked_suppliers,
        "order_count": len(orders),
        "item_count": sum(len(order["items"]) for order in orders),
        "total_value": str(sum(
            (Decimal(order["total"]) for order in orders),
            Decimal("0"),
        )),
    }


def preview_reorder_purchase_order_drafts(business, product_ids=None):
    return _preview_groups(_reorder_groups(business, product_ids), business)


def serialize_reorder_purchase_order(order):
    return {
        "id": str(order.id),
        "order_number": order.order_number,
        "supplier_id": str(order.supplier_id),
        "supplier": order.supplier.name,
        "expected_date": str(order.expected_date) if order.expected_date else None,
        "status": order.status,
        "total": str(order.total),
        "notes": order.notes,
        "items": [
            {
                "product_id": str(item.product_id),
                "product": item.product.name,
                "quantity": item.quantity,
                "received_quantity": item.received_quantity,
                "unit_cost": str(item.unit_cost),
            }
            for item in order.items.select_related("product").order_by("product_id")
        ],
    }


@transaction.atomic
def create_reorder_purchase_order_drafts(
    business,
    product_ids=None,
    created_by=None,
    expected_preview=None,
):
    groups = _reorder_groups(business, product_ids, lock=True)
    if expected_preview is not None and _preview_groups(groups, business) != expected_preview:
        raise ValueError("Reorder data changed after its preview; refresh and review the updated proposal.")
    created_orders = []
    preview_groups = _preview_groups(groups, business)
    plans_by_supplier = {
        order["supplier_id"]: order
        for order in preview_groups["orders"]
    }
    for supplier, supplier_products in groups:
        plan = plans_by_supplier.get(str(supplier.pk))
        if not plan:
            continue
        existing_snapshot = plan.get("existing_draft_snapshot")
        order = None
        if existing_snapshot:
            order = RetailPurchaseOrder.objects.select_for_update().get(
                business=business,
                supplier=supplier,
                pk=existing_snapshot["id"],
                status="DRAFT",
            )
            if not _is_untouched_autopilot_draft(order):
                raise ValueError(
                    f"Purchase order {order.order_number} was edited after preview; it was not overwritten."
                )
            current_items = sorted(
                (item["product_id"], item["quantity"], item["unit_cost"])
                for item in existing_snapshot["items"]
            )
            planned_items = sorted(
                (item["product_id"], item["quantity"], item["unit_cost"])
                for item in plan["items"]
            )
            if (
                current_items == planned_items
                and existing_snapshot["expected_date"] == plan["expected_date"]
                and existing_snapshot["total"] == plan["total"]
            ):
                continue
            order.items.all().delete()
        else:
            order = RetailPurchaseOrder(
                business=business,
                supplier=supplier,
                status="DRAFT",
                created_by=created_by,
            )
        order.expected_date = date.fromisoformat(plan["expected_date"])
        order.notes = AUTOPILOT_ORDER_NOTE
        order.save()
        lines = [
            RetailPurchaseOrderItem(
                order=order,
                product=next(product for product in supplier_products if str(product.pk) == line["product_id"]),
                quantity=line["quantity"],
                unit_cost=line["unit_cost"],
            )
            for line in plan["items"]
        ]
        RetailPurchaseOrderItem.objects.bulk_create(lines)
        order.total = Decimal(plan["total"])
        order.notes = (
            f"{AUTOPILOT_ORDER_NOTE} plan_signature="
            + _current_order_signature(order)
        )
        order.save(update_fields=["total", "notes"])
        created_orders.append(order)
    return created_orders


def undo_refreshed_reorder_drafts(business, refreshed_snapshots):
    restored = []
    for pair in refreshed_snapshots:
        before = pair["before"]
        after = pair["after"]
        try:
            order = RetailPurchaseOrder.objects.select_for_update().get(
                business=business,
                pk=after["id"],
                status="DRAFT",
            )
        except RetailPurchaseOrder.DoesNotExist as error:
            raise ValueError("A refreshed purchase-order draft no longer exists.") from error
        if serialize_reorder_purchase_order(order) != after or not _is_untouched_autopilot_draft(order):
            raise ValueError(
                f"Purchase order {order.order_number} changed after Autopilot refreshed it."
            )
        order.items.all().delete()
        for line in before["items"]:
            RetailPurchaseOrderItem.objects.create(
                order=order,
                product=Product.objects.get(business=business, pk=line["product_id"]),
                quantity=line["quantity"],
                unit_cost=line["unit_cost"],
            )
        order.expected_date = date.fromisoformat(before["expected_date"]) if before["expected_date"] else None
        order.total = Decimal(before["total"])
        order.notes = before["notes"]
        order.save(update_fields=["expected_date", "total", "notes"])
        restored.append(str(order.pk))
    return {"restored_order_ids": restored}


@transaction.atomic
def undo_reorder_purchase_order_drafts(business, orders_snapshot):
    order_ids = [snapshot["id"] for snapshot in orders_snapshot]
    orders = list(
        RetailPurchaseOrder.objects.select_for_update()
        .filter(business=business, id__in=order_ids)
        .select_related("supplier")
        .order_by("id")
    )
    snapshots_by_id = {snapshot["id"]: snapshot for snapshot in orders_snapshot}
    for order in orders:
        if order.status != "DRAFT" or order.receipts.exists():
            raise ValueError(f"Purchase order {order.order_number} is no longer an untouched draft.")
        current = serialize_reorder_purchase_order(order)
        if current != snapshots_by_id[str(order.id)]:
            raise ValueError(f"Purchase order {order.order_number} changed after Autopilot created it.")

    removed_ids = [str(order.id) for order in orders]
    for order in orders:
        order.delete()
    return {"deleted_order_ids": removed_ids}
