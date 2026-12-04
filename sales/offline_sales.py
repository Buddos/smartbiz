import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from businesses.models import BusinessBranch, BusinessSettings
from customers.models import Customer
from inventory.models import InventoryAlert
from products.models import Product
from .models import Payment, Sale, SaleItem


CENT = Decimal("0.01")
DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,80}$")
RECEIPT_PATTERN = re.compile(r"^OFF-[A-Z0-9-]{6,45}$")


class OfflineSaleError(ValueError):
    pass


def _decimal(value, label, *, minimum=Decimal("0")):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise OfflineSaleError(f"{label} must be a valid amount.")
    if not amount.is_finite() or amount < minimum:
        raise OfflineSaleError(f"{label} must be at least {minimum}.")
    if amount > Decimal("9999999999.99"):
        raise OfflineSaleError(f"{label} is too large to record.")
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def _timestamp(value):
    if not isinstance(value, str):
        raise OfflineSaleError("Sale timestamp is missing or invalid.")
    value = value.strip()
    parsed = parse_datetime(value)
    if parsed is None or timezone.is_naive(parsed):
        raise OfflineSaleError("Sale timestamp must include its timezone.")
    if parsed > timezone.now() + timezone.timedelta(minutes=5):
        raise OfflineSaleError("Sale timestamp cannot be in the future.")
    return parsed


def _uuid(value, label):
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise OfflineSaleError(f"{label} is invalid.")


def _tax_configuration(settings):
    if not settings:
        return {"enabled": False, "rate": Decimal("0"), "inclusive": False}
    return {
        "enabled": settings.vat_registered,
        "rate": settings.tax_rate,
        "inclusive": settings.tax_inclusive,
    }


def _outstanding_credit(customer):
    return (
        Sale.objects.filter(
            business=customer.business,
            customer=customer,
            payment_method="CREDIT",
            balance_due__gt=0,
        ).aggregate(total=Sum("balance_due"))["total"]
        or Decimal("0")
    )


def sync_one_offline_sale(*, user, business, payload):
    if not isinstance(payload, dict):
        raise OfflineSaleError("Sale data must be an object.")

    client_sale_id = _uuid(payload.get("client_sale_id"), "Offline sale ID")
    existing = Sale.objects.filter(
        business=business,
        client_sale_id=client_sale_id,
    ).first()
    if existing:
        if existing.created_by_id != user.pk:
            raise OfflineSaleError("This offline sale ID is already in use.")
        offline_metadata = existing.metadata.get("offline_sync", {})
        return {
            "status": "duplicate",
            "sale_id": str(existing.pk),
            "sale_number": existing.sale_number,
            "total": str(existing.total),
            "total_mismatch": bool(offline_metadata.get("total_mismatch")),
            "price_mismatches": offline_metadata.get("price_mismatches", []),
        }

    business_settings, _ = BusinessSettings.objects.get_or_create(
        business=business,
        defaults={"accepted_payment_methods": ["CASH", "M-PESA", "CARD", "BANK", "CREDIT"]},
    )
    if str(payload.get("cashier_id", "")) != str(user.pk):
        raise OfflineSaleError("This sale was recorded by a different cashier. Sign in as that cashier to sync it.")
    device_id = str(payload.get("device_id", ""))
    if not DEVICE_ID_PATTERN.fullmatch(device_id):
        raise OfflineSaleError("Device ID is invalid.")
    receipt_number = str(payload.get("receipt_number", "")).strip()
    if not RECEIPT_PATTERN.fullmatch(receipt_number):
        raise OfflineSaleError("Offline receipt number is invalid.")
    sale_date = _timestamp(payload.get("created_at"))

    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines or len(raw_lines) > 100:
        raise OfflineSaleError("A sale must include between 1 and 100 product lines.")

    line_inputs = []
    product_ids = set()
    for raw_line in raw_lines:
        if not isinstance(raw_line, dict):
            raise OfflineSaleError("A product line is invalid.")
        product_id = _uuid(raw_line.get("product_id"), "Product")
        quantity = raw_line.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1 or quantity > 100000:
            raise OfflineSaleError("Product quantities must be whole numbers greater than zero.")
        unit_price = _decimal(raw_line.get("unit_price"), "Unit price")
        line_inputs.append((product_id, quantity, unit_price))
        product_ids.add(product_id)

    customer_id_value = payload.get("customer_id")
    customer = None
    if customer_id_value:
        customer_id = _uuid(customer_id_value, "Customer")
        customer = Customer.objects.select_for_update().filter(
            business=business, pk=customer_id, is_active=True
        ).first()
        if customer is None:
            raise OfflineSaleError("Customer is no longer available for this business.")

    branch_id_value = payload.get("branch_id")
    branch = None
    if branch_id_value:
        branch_id = _uuid(branch_id_value, "Branch")
        branch = BusinessBranch.objects.select_for_update().filter(
            business=business, pk=branch_id, is_active=True
        ).first()
        if branch is None:
            raise OfflineSaleError("Selected branch is not active in this business.")
    elif BusinessBranch.objects.filter(business=business, is_active=True).exists():
        raise OfflineSaleError("Select an active branch before syncing this sale.")

    payment_method = str(payload.get("payment_method", "")).upper()
    if payment_method not in {"CASH", "M-PESA", "CREDIT"}:
        raise OfflineSaleError("Offline sales can only use cash, manual M-Pesa reference, or credit.")
    accepted_methods = business_settings.accepted_payment_methods or [
        "CASH", "M-PESA", "CARD", "BANK", "CREDIT",
    ]
    if payment_method not in accepted_methods:
        raise OfflineSaleError("This payment method is not enabled in Business Settings.")
    reference = str(payload.get("payment_reference", "")).strip()
    if len(reference) > 100:
        raise OfflineSaleError("M-Pesa reference cannot be longer than 100 characters.")
    if payment_method == "M-PESA" and not reference:
        raise OfflineSaleError("Enter the M-Pesa reference before syncing this sale.")
    if payment_method == "CREDIT" and customer is None:
        raise OfflineSaleError("A saved customer is required for an offline credit sale.")

    tax = _tax_configuration(business_settings)
    products = {
        product.pk: product
        for product in Product.objects.select_for_update().filter(
            business=business, is_active=True, pk__in=product_ids
        )
    }
    if len(products) != len(product_ids):
        raise OfflineSaleError("One or more products are no longer active in this business.")

    line_values = []
    subtotal = Decimal("0")
    tax_total = Decimal("0")
    price_mismatches = []
    stock_quantities = {}
    for product_id, quantity, unit_price in line_inputs:
        product = products[product_id]
        line_subtotal = (unit_price * quantity).quantize(CENT, rounding=ROUND_HALF_UP)
        if line_subtotal > Decimal("9999999999.99"):
            raise OfflineSaleError("A product line total is too large to record.")
        line_tax_rate = tax["rate"] if tax["enabled"] and product.is_taxable else Decimal("0")
        if tax["enabled"] and product.is_taxable and tax["inclusive"] and line_tax_rate:
            line_tax = (
                line_subtotal * line_tax_rate / (Decimal("100") + line_tax_rate)
            ).quantize(CENT, rounding=ROUND_HALF_UP)
        else:
            line_tax = (line_subtotal * line_tax_rate / Decimal("100")).quantize(
                CENT, rounding=ROUND_HALF_UP
            )
        subtotal += line_subtotal
        tax_total += line_tax
        stock_quantities[product_id] = stock_quantities.get(product_id, 0) + quantity
        if unit_price != product.selling_price:
            price_mismatches.append({
                "product_id": str(product.pk),
                "product_name": product.name,
                "charged_price": str(unit_price),
                "current_price": str(product.selling_price),
            })
        line_values.append({
            "product": product,
            "quantity": quantity,
            "unit_price": unit_price,
            "tax_rate": line_tax_rate,
            "tax_amount": line_tax,
            "subtotal": line_subtotal,
        })

    if not business_settings.allow_out_of_stock_sales:
        for product_id, quantity in stock_quantities.items():
            if quantity > products[product_id].current_stock:
                raise OfflineSaleError(
                    f"Only {products[product_id].current_stock} unit(s) of "
                    f"{products[product_id].name} are in stock."
                )

    discount = _decimal(payload.get("discount", "0"), "Discount")
    if discount > subtotal:
        raise OfflineSaleError("Discount cannot exceed the sale subtotal.")
    if (
        user.role == "STAFF"
        and subtotal
        and discount / subtotal * Decimal("100") > business_settings.discount_approval_limit
    ):
        raise OfflineSaleError(
            f"This discount exceeds the {business_settings.discount_approval_limit}% "
            "approval limit. Ask an owner or manager to complete the sale."
        )
    inclusive_tax = tax["enabled"] and tax["inclusive"]
    total = (
        subtotal + (Decimal("0") if inclusive_tax else tax_total) - discount
    ).quantize(CENT, rounding=ROUND_HALF_UP)
    if total > Decimal("9999999999.99"):
        raise OfflineSaleError("Sale total is too large to record.")
    expected_total = _decimal(payload.get("expected_total"), "Expected total")
    total_mismatch = abs(expected_total - total) > CENT

    if payment_method == "CREDIT":
        if discount < 0:
            raise OfflineSaleError("Credit sale discount is invalid.")
        outstanding = _outstanding_credit(customer)
        if outstanding + total > customer.credit_limit:
            raise OfflineSaleError(
                f"Credit limit exceeded. Current balance is {outstanding:.2f} "
                f"and the limit is {customer.credit_limit:.2f}."
            )
        amount_paid = Decimal("0")
    else:
        amount_paid = total

    sale = Sale(
        business=business,
        branch=branch,
        sale_number=receipt_number,
        sale_date=sale_date,
        customer=customer,
        customer_name=customer.name if customer else str(payload.get("customer_name", ""))[:200],
        customer_phone=customer.phone if customer else str(payload.get("customer_phone", ""))[:15],
        customer_email=customer.email if customer else str(payload.get("customer_email", ""))[:254],
        subtotal=subtotal,
        tax=tax_total,
        discount=discount,
        payment_method=payment_method,
        amount_paid=amount_paid,
        created_by=user,
        client_sale_id=client_sale_id,
        sync_status="SYNCED",
        is_synced=True,
        synced_at=timezone.now(),
        metadata={
            "offline_sync": {
                "device_id": device_id,
                "cashier_id": str(user.pk),
                "client_created_at": sale_date.isoformat(),
                "receipt_label": "Offline receipt",
                "total_mismatch": total_mismatch,
                "client_total": str(expected_total),
                "server_total": str(total),
                "price_mismatches": price_mismatches,
            },
            "tax": {
                "enabled": tax["enabled"],
                "rate": str(tax["rate"]),
                "inclusive": tax["inclusive"],
            },
            **({"transaction_code": reference} if reference else {}),
        },
    )

    try:
        with transaction.atomic():
            sale.save(force_insert=True)
            for value in line_values:
                product = value["product"]
                SaleItem.objects.create(
                    sale=sale,
                    product=product,
                    product_name=product.name,
                    product_sku=product.sku,
                    unit=product.unit,
                    unit_price=value["unit_price"],
                    cost_price=product.purchase_price,
                    quantity=value["quantity"],
                    tax_rate=value["tax_rate"],
                    tax_amount=value["tax_amount"],
                )
            sale.recalculate()
            if payment_method in {"CASH", "M-PESA"} and total > 0:
                Payment.objects.create(
                    sale=sale,
                    business=business,
                    amount=total,
                    payment_method=payment_method,
                    payment_status="COMPLETED",
                    reference_number=reference,
                    receipt_number=receipt_number,
                    notes="Recorded offline; synchronized when connectivity returned.",
                    created_by=user,
                    payment_date=sale_date,
                )

            for product_id, quantity in stock_quantities.items():
                product = products[product_id]
                product.current_stock -= quantity
                product.save(update_fields=["current_stock", "status", "updated_at"])
                if product.current_stock < 0:
                    InventoryAlert.objects.create(
                        business=business,
                        product=product,
                        alert_type="OUT_OF_STOCK",
                        severity="CRITICAL",
                        message=(
                            "Stock discrepancy after offline sync: "
                            f"sale {receipt_number} reduced stock below zero "
                            f"({product.current_stock} units). Please review this count."
                        ),
                        current_value=product.current_stock,
                        threshold_value=0,
                    )
    except IntegrityError as error:
        duplicate = Sale.objects.filter(
            business=business, client_sale_id=client_sale_id
        ).first()
        if duplicate and duplicate.created_by_id == user.pk:
            offline_metadata = duplicate.metadata.get("offline_sync", {})
            return {
                "status": "duplicate",
                "sale_id": str(duplicate.pk),
                "sale_number": duplicate.sale_number,
                "total": str(duplicate.total),
                "total_mismatch": bool(offline_metadata.get("total_mismatch")),
                "price_mismatches": offline_metadata.get("price_mismatches", []),
            }
        if Sale.objects.filter(sale_number=receipt_number).exists():
            raise OfflineSaleError("Offline receipt number is already in use. Change it and retry.")
        raise OfflineSaleError("Sale could not be saved safely. Keep it in the outbox and retry.") from error

    return {
        "status": "created",
        "sale_id": str(sale.pk),
        "sale_number": sale.sale_number,
        "total": str(sale.total),
        "total_mismatch": total_mismatch,
        "price_mismatches": price_mismatches,
        "stock_discrepancies": [
            {
                "product_id": str(product.pk),
                "product_name": product.name,
                "stock": product.current_stock,
            }
            for product in products.values()
            if product.current_stock < 0
        ],
    }
