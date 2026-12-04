import hashlib
import json
import random
import secrets
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import transaction
from django.test import RequestFactory
from django.utils import timezone
from django.utils.text import slugify
from django.urls import resolve, reverse
from django.test.utils import override_settings

from accounts.models import User
from ai_engine.models import AIInsight
from ai_engine.services import run_intelligence_pipeline
from customers.models import Customer
from expenses.models import Expense, ExpenseCategory, RecurringExpense
from inventory.models import (
    InventoryAlert,
    InventoryTransaction,
    StockCount,
    StockCountItem,
)
from inventory.services import generate_stock_alerts
from products.models import Category, Product
from sales.models import Payment, Return, Sale, SaleItem

from .demo_data import snapshot_business_records, track_new_business_records
from .models import (
    CashDrawerPayout,
    CashDrawerSession,
    RetailCreditDue,
    RetailPurchaseOrder,
    RetailPurchaseOrderItem,
    RetailSupplier,
)


PRODUCT_ROWS = [
    ("Food & Staples", "FS-001", "Jogoo Maize Flour 2kg", "PCS", 138, 155, 48, 20, "Mwangi General Distributors", 2, 24),
    ("Food & Staples", "FS-002", "Kabras Sugar 1kg", "PCS", 172, 195, 6, 20, "Mwangi General Distributors", 2, 60),
    ("Food & Staples", "FS-003", "Pishori Rice 1kg", "PCS", 165, 190, 34, 15, "Mwangi General Distributors", 2, 20),
    ("Food & Staples", "FS-004", "Fresh Fri Cooking Oil 1L", "PCS", 300, 335, 0, 15, "Mwangi General Distributors", 2, 30),
    ("Food & Staples", "FS-005", "Exe Wheat Flour 2kg", "PCS", 188, 215, 27, 12, "Mwangi General Distributors", 2, 18),
    ("Beverages", "BV-001", "Coca-Cola 500ml", "PCS", 52, 70, 72, 36, "Sunrise Beverages Agency", 1, 72),
    ("Beverages", "BV-002", "Brookside Fresh Milk 500ml", "PCS", 58, 70, 9, 24, "Sunrise Beverages Agency", 1, 36),
    ("Beverages", "BV-003", "Keringet Drinking Water 500ml", "PCS", 30, 45, 58, 24, "Sunrise Beverages Agency", 1, 24),
    ("Beverages", "BV-004", "Ketepa Pride Tea Bags 50s", "PCS", 118, 145, 31, 10, "Sunrise Beverages Agency", 1, 18),
    ("Beverages", "BV-005", "Nescafe Classic 50g", "PCS", 235, 275, 14, 8, "Sunrise Beverages Agency", 1, 12),
    ("Household & Cleaning", "HC-001", "Omo Washing Powder 500g", "PCS", 140, 165, 40, 12, "Kijiji Distributors", 3, 18),
    ("Household & Cleaning", "HC-002", "Menengai Bar Soap 800g", "PCS", 190, 220, 22, 10, "Kijiji Distributors", 3, 15),
    ("Household & Cleaning", "HC-003", "Harpic Toilet Cleaner 500ml", "PCS", 270, 320, 12, 6, "Kijiji Distributors", 3, 12),
    ("Household & Cleaning", "HC-004", "Jik Bleach 750ml", "PCS", 140, 175, 25, 10, "Kijiji Distributors", 3, 15),
    ("Household & Cleaning", "HC-005", "Toilet Paper Roll (single)", "PCS", 38, 50, 80, 30, "Kijiji Distributors", 3, 36),
    ("Personal Care", "PC-001", "Colgate Toothpaste 100g", "PCS", 125, 155, 36, 12, "Kijiji Distributors", 3, 18),
    ("Personal Care", "PC-002", "Geisha Soap 175g", "PCS", 82, 100, 41, 18, "Kijiji Distributors", 3, 24),
    ("Personal Care", "PC-003", "Vaseline Petroleum Jelly 100ml", "PCS", 140, 180, 19, 8, "Kijiji Distributors", 3, 12),
    ("Personal Care", "PC-004", "Dettol Soap 175g", "PCS", 105, 130, 28, 10, "Kijiji Distributors", 3, 15),
    ("Personal Care", "PC-005", "Always Ultra Pads 8s", "PCS", 95, 120, 17, 8, "Kijiji Distributors", 3, 12),
    ("Snacks & Confectionery", "SC-001", "Cadbury Dairy Milk 80g", "PCS", 135, 160, 30, 12, "Mwangi General Distributors", 2, 15),
    ("Snacks & Confectionery", "SC-002", "Glucose Biscuits 200g", "PCS", 45, 60, 45, 20, "Mwangi General Distributors", 2, 24),
    ("Snacks & Confectionery", "SC-003", "Roasted Groundnuts 100g", "PCS", 35, 50, 38, 15, "Mwangi General Distributors", 2, 18),
    ("Snacks & Confectionery", "SC-004", "Potato Crisps 50g", "PCS", 38, 50, 52, 20, "Mwangi General Distributors", 2, 24),
    ("Snacks & Confectionery", "SC-005", "Assorted Sweets (bag of 50)", "BAG", 150, 200, 11, 6, "Mwangi General Distributors", 2, 10),
]

CATEGORY_NAMES = [
    "Food & Staples",
    "Beverages",
    "Household & Cleaning",
    "Personal Care",
    "Snacks & Confectionery",
]

SUPPLIER_ROWS = [
    ("Mwangi General Distributors", "0700100001", 2),
    ("Kijiji Distributors", "0700100002", 3),
    ("Sunrise Beverages Agency", "0700100003", 1),
]

CUSTOMER_ROWS = [
    ("Wanjiru Kamau", "0700000001", Decimal("0"), "Regular"),
    ("Otieno Odhiambo", "0700000002", Decimal("10000"), ""),
    ("Amina Hassan", "0700000003", Decimal("8000"), ""),
    ("Mercy Wambui", "0700000004", Decimal("10000"), ""),
    ("Kiprono Cheruiyot", "0700000005", Decimal("0"), ""),
]

TARGET_STOCK = {row[1]: row[6] for row in PRODUCT_ROWS}
SELL_PRICE = {row[1]: Decimal(str(row[5])) for row in PRODUCT_ROWS}
BUY_PRICE = {row[1]: Decimal(str(row[4])) for row in PRODUCT_ROWS}
PRODUCT_BY_SKU = {row[1]: row for row in PRODUCT_ROWS}
RECEIVED_COKE_QUANTITY = 72

TOP_SELLER_WEIGHTS = {
    "FS-002": 30,
    "FS-001": 26,
    "BV-002": 22,
    "BV-001": 18,
    "FS-004": 14,
}


def _ean13_check_digit(first_twelve):
    weighted_sum = sum(
        int(digit) * (1 if index % 2 == 0 else 3)
        for index, digit in enumerate(first_twelve)
    )
    return str((-weighted_sum) % 10)


def _barcode_for_sku(sku, reserved):
    digest = hashlib.sha256(sku.encode("ascii")).hexdigest()
    payload = int(digest[:12], 16) % 100_000_000
    for offset in range(100_000_000):
        first_twelve = f"2000{(payload + offset) % 100_000_000:08d}"
        code = first_twelve + _ean13_check_digit(first_twelve)
        if code not in reserved:
            reserved.add(code)
            return code
    raise CommandError("Could not allocate a unique in-store EAN-13 barcode.")


def _aware_at(day, hour, minute=0):
    value = datetime.combine(day, time(hour, minute))
    return timezone.make_aware(value, timezone.get_current_timezone())


def _invoke_view(view, path, user, data, *args):
    factory = RequestFactory()
    request = factory.post(path, data)
    request.user = user
    request.session = {}
    from django.contrib.messages.storage.fallback import FallbackStorage

    request._messages = FallbackStorage(request)
    return view(request, *args)


def _require_redirect(response, operation):
    if response.status_code not in {301, 302, 303, 307, 308}:
        raise CommandError(
            f"The existing {operation} workflow rejected demo data "
            f"(HTTP {response.status_code}). Check its form and permissions."
        )


def _resolve_business(identifier):
    from businesses.models import Business

    try:
        business = Business.objects.filter(pk=identifier).first()
    except (ValidationError, ValueError, TypeError):
        business = None
    if business:
        return business

    candidates = [
        row for row in Business.objects.all()
        if slugify(row.name).casefold() == identifier.casefold()
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise CommandError(
            f"Business slug '{identifier}' is ambiguous. Use its UUID instead."
        )
    raise CommandError(
        f"No business matches '{identifier}' as an id or slugified business name."
    )


def _check_seed_conflicts(business):
    category_conflict = Category.objects.filter(
        business=business, name__in=CATEGORY_NAMES
    ).exists()
    sku_conflict = Product.objects.filter(
        business=business, sku__in=[row[1] for row in PRODUCT_ROWS]
    ).exists()
    supplier_conflict = RetailSupplier.objects.filter(
        business=business,
        name__in=[row[0] for row in SUPPLIER_ROWS],
    ).exists()
    phone_conflict = Customer.objects.filter(
        business=business,
        phone__in=[row[1] for row in CUSTOMER_ROWS],
    ).exists()
    if category_conflict or sku_conflict or supplier_conflict or phone_conflict:
        raise CommandError(
            "Demo category, SKU, supplier, or customer-phone records already exist "
            "without demo tracking. They were not changed. Resolve the name conflict "
            "or use another business."
        )

    if CashDrawerSession.objects.filter(
        business=business, closed_at__isnull=True
    ).exists():
        raise CommandError(
            "This business already has an open cash drawer. Close it before seeding "
            "the demo drawer."
        )


def _seed_users(business):
    users = [
        user for user in User.objects.filter(business=business, is_active=True)
        if user.has_permission("record_sales")
    ]
    if not users:
        user = User.objects.create_user(
            email=f"demo-cashier-{business.pk}@example.invalid",
            password=secrets.token_urlsafe(32),
            first_name="Demo",
            last_name="Cashier",
            role="OWNER",
            business=business,
            is_active=True,
        )
        users = [user]

    if not User.objects.filter(
        business=business,
        is_active=True,
        role__in=["OWNER", "MANAGER", "ADMIN"],
    ).exists():
        User.objects.create_user(
            email=f"demo-approver-{business.pk}@example.invalid",
            password=secrets.token_urlsafe(32),
            first_name="Demo",
            last_name="Approver",
            role="OWNER",
            business=business,
            is_active=True,
        )
    return users


def _create_catalog(business, user):
    categories = {
        name: Category.objects.create(
            business=business,
            name=name,
            description=f"Demo category: {name}",
            icon="fa-box",
        )
        for name in CATEGORY_NAMES
    }
    suppliers = {
        name: RetailSupplier.objects.create(
            business=business,
            name=name,
            phone=phone,
            lead_time_days=lead_time,
            notes="Fictional supplier for demonstration only.",
        )
        for name, phone, lead_time in SUPPLIER_ROWS
    }
    customers = {
        name: Customer.objects.create(
            business=business,
            name=name,
            phone=phone,
            credit_limit=credit_limit,
            customer_tier=tier,
            notes="Fictional demo customer.",
        )
        for name, phone, credit_limit, tier in CUSTOMER_ROWS
    }
    walk_in = Customer.objects.filter(
        business=business,
        name__iexact="Walk-in customer",
    ).first()
    if walk_in is None:
        walk_in = Customer.objects.create(
            business=business,
            name="Walk-in customer",
            notes="Demo fallback walk-in customer.",
        )
    products = {}
    reserved_barcodes = set(
        Product.objects.exclude(barcode="")
        .values_list("barcode", flat=True)
    )
    for category_name, sku, name, unit, buy, sell, stock, reorder, supplier_name, _, reorder_qty in PRODUCT_ROWS:
        barcode = _barcode_for_sku(sku, reserved_barcodes)
        products[sku] = Product.objects.create(
            business=business,
            name=name,
            sku=sku,
            barcode=barcode,
            category=categories[category_name],
            purchase_price=Decimal(str(buy)),
            selling_price=Decimal(str(sell)),
            unit=unit,
            current_stock=0,
            minimum_stock=reorder,
            reorder_level=reorder,
            reorder_quantity=reorder_qty,
            supplier_name=supplier_name,
            supplier_contact=suppliers[supplier_name].phone,
            supplier_notes="Demo supplier assignment.",
            is_active=True,
            is_taxable=False,
            created_by=user,
        )
    return categories, suppliers, customers, walk_in, products


def _build_sale_plans(today, days, rng, products):
    plans = []
    for days_ago in range(days - 1, -1, -1):
        sale_day = today - timedelta(days=days_ago)
        weekday = sale_day.weekday()
        count = rng.randint(12, 14) if weekday in {4, 5} else (
            rng.randint(8, 9) if weekday == 6 else rng.randint(9, 11)
        )
        for index in range(count):
            hours = rng.choices(
                population=[(7, 9), (12, 14), (17, 20)],
                weights=[25, 30, 45],
                k=1,
            )[0]
            plans.append({
                "day": sale_day,
                "days_ago": days_ago,
                "hour": rng.randint(hours[0], hours[1]),
                "minute": rng.randrange(60),
                "slot": index,
            })

    required_offsets = [
        (0, "Otieno Odhiambo", [("FS-002", 10), ("BV-001", 5)], Decimal("0"), "TARGET_OTI"),
        (12, "Amina Hassan", [("FS-002", 10), ("FS-001", 10), ("FS-003", 5), ("BV-002", 4), ("BV-001", 2)], Decimal("20"), "TARGET_AMINA"),
        (35, "Mercy Wambui", [("FS-003", 10), ("FS-002", 10), ("FS-001", 10), ("BV-002", 10), ("SC-005", 1)], Decimal("100"), "TARGET_MERCY"),
    ]
    target_plans = {}
    for offset, customer_name, lines, discount, label in required_offsets:
        sale_day = today - timedelta(days=offset)
        plan = next((row for row in plans if row["day"] == sale_day), None)
        if plan is None:
            plan = {
                "day": sale_day,
                "days_ago": offset,
                "hour": 12,
                "minute": 30,
                "slot": 100 + len(plans),
            }
            plans.append(plan)
        plan.update({
            "special_customer": customer_name,
            "special_lines": lines,
            "special_discount": discount,
            "label": label,
        })
        target_plans[label] = plan

    kiprono_day = today - timedelta(days=40)
    kiprono_plan = next((row for row in plans if row["day"] == kiprono_day), None)
    if kiprono_plan is None:
        kiprono_plan = {
            "day": kiprono_day,
            "days_ago": 40,
            "hour": 11,
            "minute": 15,
            "slot": 200,
        }
        plans.append(kiprono_plan)
    kiprono_plan["special_customer"] = "Kiprono Cheruiyot"
    kiprono_plan["label"] = "KIPRONO_LAST_PURCHASE"

    plans.sort(key=lambda row: (row["day"], row["hour"], row["minute"], row["slot"]))
    special_ids = {id(plan) for plan in target_plans.values()}
    credit_count = max(3, round(len(plans) * 0.10))
    methods = ["CREDIT"] * credit_count
    cash_count = round(len(plans) * 0.55)
    cash_count = min(cash_count, len(plans) - credit_count)
    methods.extend(["CASH"] * cash_count)
    methods.extend(["M-PESA"] * (len(plans) - len(methods)))
    rng.shuffle(methods)
    for plan, method in zip(plans, methods):
        plan["payment_method"] = method

    for target in target_plans.values():
        if target["payment_method"] == "CREDIT":
            continue
        swap = next(
            (
                plan for plan in plans
                if plan is not target
                and id(plan) not in special_ids
                and plan["payment_method"] == "CREDIT"
            ),
            None,
        )
        if swap is None:
            raise CommandError("Unable to allocate the three required demo credit sales.")
        target["payment_method"], swap["payment_method"] = "CREDIT", target["payment_method"]

    top_skus = list(TOP_SELLER_WEIGHTS)
    weights = [TOP_SELLER_WEIGHTS[sku] for sku in top_skus]
    other_skus = [
        row[1] for row in PRODUCT_ROWS
        if row[1] not in top_skus and row[1] != "HC-003"
    ]
    for plan in plans:
        if "special_lines" in plan:
            plan["lines"] = plan["special_lines"]
            plan["discount"] = plan["special_discount"]
            continue
        selected = []
        while len(selected) < 3:
            sku = rng.choices(top_skus, weights=weights, k=1)[0]
            if sku not in selected:
                selected.append(sku)
        if rng.random() < 0.12:
            extra = rng.choice(other_skus)
            if extra not in selected:
                selected.append(extra)
        plan["lines"] = [(sku, rng.randint(3, 5)) for sku in selected]
        subtotal = sum(SELL_PRICE[sku] * quantity for sku, quantity in plan["lines"])
        plan["discount"] = (
            Decimal(str(rng.choice([20, 30, 50, 75])))
            if rng.random() < 0.06 and subtotal > 100
            else Decimal("0")
        )

    occupied_slots = {
        (plan["day"], plan["slot"])
        for plan in plans
        if plan.get("special_customer")
    }
    wanjiru_days = set()
    for days_ago in range(0, days, 3):
        sale_day = today - timedelta(days=days_ago)
        candidate = next(
            (
                plan for plan in plans
                if plan["day"] == sale_day
                and (plan["day"], plan["slot"]) not in occupied_slots
            ),
            None,
        )
        if candidate:
            candidate["regular_customer"] = "Wanjiru Kamau"
            wanjiru_days.add(sale_day)

    for plan in plans:
        if plan.get("special_customer"):
            plan["customer_name"] = plan["special_customer"]
        elif plan.get("regular_customer"):
            plan["customer_name"] = "Wanjiru Kamau"
        elif plan["payment_method"] == "CREDIT":
            plan["customer_name"] = "Otieno Odhiambo"
        else:
            plan["customer_name"] = "Walk-in customer"
    return plans


def _create_purchase_orders(business, user, products, suppliers, today):
    from .views import supplier_list_view

    sunrise = suppliers["Sunrise Beverages Agency"]
    before_ids = set(
        RetailPurchaseOrder.objects.filter(business=business).values_list("pk", flat=True)
    )
    create_response = _invoke_view(
        supplier_list_view,
        reverse("retail:suppliers"),
        user,
        {
            "form_type": "order",
            "order-supplier": str(sunrise.pk),
            "order-expected_date": (today - timedelta(days=10)).isoformat(),
            "order-notes": "Received and paid demo order.",
            "items-TOTAL_FORMS": "1",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "20",
            "items-0-product": str(products["BV-001"].pk),
            "items-0-quantity": "72",
            "items-0-unit_cost": "52.00",
        },
    )
    _require_redirect(create_response, "purchase-order creation")
    received_order = RetailPurchaseOrder.objects.filter(
        business=business, supplier=sunrise
    ).exclude(pk__in=before_ids).first()
    if received_order is None:
        raise CommandError("The purchase-order workflow did not create its Sunrise order.")

    mwangi = suppliers["Mwangi General Distributors"]
    before_sent = set(
        RetailPurchaseOrder.objects.filter(business=business).values_list("pk", flat=True)
    )
    sent_response = _invoke_view(
        supplier_list_view,
        reverse("retail:suppliers"),
        user,
        {
            "form_type": "order",
            "order-supplier": str(mwangi.pk),
            "order-expected_date": (today + timedelta(days=1)).isoformat(),
            "order-notes": "Sent demo order; not yet received or paid.",
            "items-TOTAL_FORMS": "2",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "20",
            "items-0-product": str(products["FS-002"].pk),
            "items-0-quantity": "60",
            "items-0-unit_cost": "170.00",
            "items-1-product": str(products["FS-004"].pk),
            "items-1-quantity": "30",
            "items-1-unit_cost": "298.00",
        },
    )
    _require_redirect(sent_response, "sent purchase-order creation")
    sent_order = RetailPurchaseOrder.objects.filter(
        business=business, supplier=mwangi
    ).exclude(pk__in=before_sent).first()
    if sent_order is None:
        raise CommandError("The purchase-order workflow did not create the Mwangi order.")
    sent_order.status = "SENT"
    sent_order.save(update_fields=["status"])
    return received_order, sent_order


def _receive_purchase_order(received_order, user, products, today):
    from .views import purchase_order_receive_view

    line = received_order.items.get(product=products["BV-001"])
    response = _invoke_view(
        purchase_order_receive_view,
        reverse("retail:purchase_order_receive", args=[received_order.pk]),
        user,
        {f"received_{line.pk}": str(RECEIVED_COKE_QUANTITY)},
        received_order.pk,
    )
    _require_redirect(response, "purchase-order receiving")
    RetailPurchaseOrder.objects.filter(pk=received_order.pk).update(payment_status="PAID")
    received_at = _aware_at(today - timedelta(days=10), 12)
    RetailPurchaseOrder.objects.filter(pk=received_order.pk).update(
        created_at=received_at,
        expected_date=today - timedelta(days=10),
        notes="Received 10 days ago; paid from demo cash drawer.",
    )
    return received_at


def _create_checkout_sale(plan, business, user, customers, walk_in, products, sale_index):
    from sales.views import sale_create_view

    customer = (
        customers.get(plan["customer_name"])
        if plan["customer_name"] != "Walk-in customer"
        else walk_in
    )
    lines = plan["lines"]
    data = {
        "customer": str(customer.pk) if customer else "",
        "customer_name": customer.name if customer else "Walk-in customer",
        "customer_phone": customer.phone if customer else "",
        "customer_email": "",
        "payment_method": plan["payment_method"],
        "discount": str(plan["discount"]),
        "transaction_code": (
            f"SAMPLE{sale_index:06d}AB" if plan["payment_method"] == "M-PESA" else ""
        ),
        "served_by": str(user.pk),
        "notes": "Demo sale generated through the POS checkout workflow.",
        "sale_items-TOTAL_FORMS": str(len(lines)),
        "sale_items-INITIAL_FORMS": "0",
        "sale_items-MIN_NUM_FORMS": "1",
        "sale_items-MAX_NUM_FORMS": "1000",
    }
    for index, (sku, quantity) in enumerate(lines):
        product = products[sku]
        data[f"sale_items-{index}-product"] = product.name
        data[f"sale_items-{index}-quantity"] = str(quantity)
        data[f"sale_items-{index}-unit_price"] = str(product.selling_price)

    response = _invoke_view(
        sale_create_view,
        reverse("sales:create"),
        user,
        data,
    )
    _require_redirect(response, "POS checkout")
    sale_id = resolve(response["Location"]).kwargs.get("sale_id")
    if not sale_id:
        raise CommandError("The POS checkout response did not identify its created sale.")
    sale = Sale.objects.get(pk=sale_id, business=business)
    sale.sale_number = (
        f"DEMO-{business.pk.hex[:8].upper()}-"
        f"{timezone.localdate():%Y%m%d}-{sale_index:04d}"
    )
    sale.save(update_fields=["sale_number"])
    for payment_index, payment in enumerate(
        Payment.objects.filter(sale=sale, business=business).order_by("created_at", "pk"),
        start=1,
    ):
        payment.payment_number = _demo_payment_number(sale, payment_index)
        payment.receipt_number = sale.sale_number
        payment.save(update_fields=["payment_number", "receipt_number"])
    sale_time = _aware_at(plan["day"], plan["hour"], plan["minute"])
    Sale.objects.filter(pk=sale.pk).update(sale_date=sale_time)
    InventoryTransaction.objects.filter(
        business=business,
        reference_type="SALE",
        reference_id=str(sale.pk),
    ).update(transaction_date=sale_time)
    return Sale.objects.get(pk=sale.pk)


def _demo_payment_number(sale, sequence=None):
    sequence = sequence or sale.payments.count() + 1
    return (
        f"DP-{sale.business_id.hex[:8].upper()}-"
        f"{sale.sale_number[-4:]}-{sequence:02d}"
    )


def _record_payments(sales, plans, users, business):
    for sale, plan, user in zip(sales, plans, users):
        if plan["payment_method"] == "CASH":
            if not Payment.objects.filter(
                sale=sale,
                business=business,
                payment_method="CASH",
                payment_status="COMPLETED",
            ).exists():
                raise CommandError(
                    "The POS checkout did not record its completed cash payment."
                )
        elif plan["payment_method"] == "M-PESA":
            from sales.views import mpesa_approve_manual_sale_view

            approver = User.objects.filter(
                business=business,
                is_active=True,
                role__in=["OWNER", "MANAGER", "ADMIN"],
            ).first()
            if approver is None:
                raise CommandError(
                    "An active business owner or manager is required to approve "
                    "demo M-Pesa receipts."
                )
            response = _invoke_view(
                mpesa_approve_manual_sale_view,
                reverse("sales:mpesa_approve_manual_sale", args=[sale.pk]),
                approver,
                {},
                sale.pk,
            )
            if response.status_code != 200:
                raise CommandError(
                    "The existing M-Pesa approval workflow rejected a demo receipt."
                )
        elif plan.get("label") in {"TARGET_OTI", "TARGET_AMINA", "TARGET_MERCY"}:
            due_offsets = {"TARGET_OTI": 3, "TARGET_AMINA": -12, "TARGET_MERCY": -35}
            due_date = timezone.localdate() + timedelta(days=due_offsets[plan["label"]])
            RetailCreditDue.objects.update_or_create(
                business=business,
                sale=sale,
                defaults={
                    "due_date": due_date,
                    "notes": "Demo customer credit due date.",
                },
            )
        elif plan["payment_method"] == "CREDIT":
            from .views import credit_view

            response = _invoke_view(
                credit_view,
                reverse("retail:credit"),
                user,
                {
                    "action": "payment",
                    "sale_id": str(sale.pk),
                    "amount": str(sale.balance_due),
                    "payment_method": "CASH",
                    "reference_number": f"DEMO-CREDIT-SETTLE-{sale.sale_number}",
                    "notes": "Demo credit sale settled in full.",
                },
            )
            _require_redirect(response, "credit payment")

    for sale in sales:
        Payment.objects.filter(sale=sale, business=business).update(
            payment_date=sale.sale_date
        )


def _apply_refunds_and_cancellation(plans, sales, users, business):
    from sales.views import return_create_view

    cash_candidates = [
        (index, sale, plan, users[index])
        for index, (sale, plan) in enumerate(zip(sales, plans))
        if plan["payment_method"] == "CASH" and not plan.get("label")
    ]
    if len(cash_candidates) < 3:
        raise CommandError("Not enough cash demo sales to create the requested refunds.")

    cancelled_index, cancelled_sale, cancelled_plan, cancelled_user = cash_candidates[0]
    cancelled_sale.order_status = "CANCELLED"
    cancelled_sale.amount_paid = Decimal("0")
    cancelled_sale.notes = "Demo sale cancelled; cash tender reversed."
    cancelled_sale.save(update_fields=[
        "order_status", "amount_paid", "payment_status", "balance_due", "notes", "updated_at",
    ])
    Payment.objects.filter(sale=cancelled_sale, payment_method="CASH").update(
        payment_status="REFUNDED",
        notes="Refunded after demo sale cancellation.",
    )
    for line in cancelled_sale.sale_items.select_related("product"):
        InventoryTransaction.objects.create(
            business=business,
            product=line.product,
            transaction_type="RETURN",
            quantity=line.quantity,
            unit_cost=line.cost_price,
            reference_type="DEMO_CANCEL",
            reference_id=str(cancelled_sale.pk),
            reference_number=cancelled_sale.sale_number,
            notes="Demo cancellation stock restoration.",
            status="COMPLETED",
            created_by=cancelled_user,
            transaction_date=cancelled_sale.sale_date,
        )

    for return_index, (sale_index, sale, plan, user) in enumerate(cash_candidates[1:3], start=1):
        line = sale.sale_items.select_related("product").first()
        if line is None:
            raise CommandError("A selected demo refund sale has no sale lines.")
        refund_amount = min(line.unit_price, sale.total)
        data = {
            "items": json.dumps({str(line.product_id): 1}),
            "refund_amount": str(refund_amount),
            "restocking_fee": "0",
            "reason": "Demo customer return",
            "notes": "Demo refund generated through the return workflow.",
        }
        response = _invoke_view(
            return_create_view,
            reverse("sales:return", args=[sale.pk]),
            user,
            data,
            sale.pk,
        )
        _require_redirect(response, "sale return")
        return_obj = Return.objects.filter(
            business=business, sale=sale
        ).order_by("-created_at").first()
        if return_obj is None:
            raise CommandError("The return workflow did not create a demo return.")
        Return.objects.filter(pk=return_obj.pk).update(
            status="PROCESSED",
            approved_by_id=user.pk,
            approved_at=timezone.now(),
        )
        Payment.objects.create(
            sale=sale,
            business=business,
            payment_number=_demo_payment_number(sale),
            amount=refund_amount,
            payment_method="CASH",
            payment_status="REFUNDED",
            is_verified=True,
            verification_source="CASHIER",
            reference_number=f"DEMO-REFUND-{return_index}-{sale.sale_number}",
            receipt_number=sale.sale_number,
            notes="Demo cash refund corresponding to the processed return.",
            created_by=user,
            payment_date=sale.sale_date,
        )

    return {
        "cancelled_sale": cancelled_sale,
        "cancelled_plan": cancelled_plan,
        "cancelled_user": cancelled_user,
        "refund_count": 2,
    }


def _create_expenses(business, user, today):
    categories = {
        name: ExpenseCategory.objects.get_or_create(
            business=business,
            name=name,
            defaults={"description": f"Demo {name.lower()} costs."},
        )
        for name in ("Utilities", "Transport", "Operations", "Licences", "Rent", "Salary")
    }
    categories = {name: category for name, (category, _) in categories.items()}
    recurring = [
        RecurringExpense.objects.create(
            business=business,
            category=categories["Rent"],
            title="Rent",
            amount=Decimal("15000"),
            frequency="MONTHLY",
            next_due_date=today + timedelta(days=4),
            anchor_day=(today + timedelta(days=4)).day,
            vendor="Demo property owner",
            notes="Demo recurring rent schedule.",
            created_by=user,
        ),
        RecurringExpense.objects.create(
            business=business,
            category=categories["Salary"],
            title="Salary",
            amount=Decimal("12000"),
            frequency="MONTHLY",
            next_due_date=today + timedelta(days=30),
            anchor_day=(today + timedelta(days=30)).day,
            vendor="Demo staff payroll",
            notes="Demo recurring salary schedule.",
            created_by=user,
        ),
    ]
    rows = [
        ("Electricity bill - previous period", Decimal("2600"), today - timedelta(days=35), "Utilities"),
        ("Electricity bill - current period", Decimal("3500"), today - timedelta(days=1), "Utilities"),
        ("Shop rent", Decimal("15000"), today, "Rent"),
        ("Staff salary", Decimal("12000"), today, "Salary"),
        ("Transport", Decimal("400"), today - timedelta(days=40), "Transport"),
        ("Transport", Decimal("500"), today - timedelta(days=32), "Transport"),
        ("Transport", Decimal("600"), today - timedelta(days=20), "Transport"),
        ("Transport", Decimal("700"), today - timedelta(days=12), "Transport"),
        ("Transport", Decimal("550"), today - timedelta(days=5), "Transport"),
        ("Packaging bags", Decimal("800"), today - timedelta(days=3), "Operations"),
        ("Airtime", Decimal("500"), today - timedelta(days=4), "Operations"),
        ("Business licence", Decimal("5000"), today - timedelta(days=20), "Licences"),
    ]
    expenses = [
        Expense.objects.create(
            business=business,
            category=categories[category],
            title=title,
            amount=amount,
            expense_date=expense_date,
            payment_method="CASH",
            vendor="Demo vendor",
            notes="Fictional expense for demonstration.",
            created_by=user,
        )
        for title, amount, expense_date, category in rows
    ]
    return categories, recurring, expenses


def _create_drawers(business, user, today, received_at, received_order):
    from .views import _drawer_totals

    variances = [0, 0, -50, 20, 0, -600]
    offsets = [2, 6, 10, 18, 28, 38]
    sessions = {}
    for offset, variance in zip(offsets, variances):
        session_day = today - timedelta(days=offset)
        opened_at = _aware_at(session_day, 6)
        closed_at = _aware_at(session_day, 22)
        sessions[offset] = CashDrawerSession.objects.create(
            business=business,
            opened_by=user,
            closed_by=user,
            opened_at=opened_at,
            closed_at=closed_at,
            opening_balance=Decimal("3000"),
            expected_balance=Decimal("3000"),
            counted_balance=Decimal("3000") + Decimal(str(variance)),
            variance=Decimal(str(variance)),
            variance_reason="Demo drawer variance." if variance else "",
            notes="Closed demo drawer session.",
        )

    receiving_session = sessions[10]
    CashDrawerPayout.objects.create(
        session=receiving_session,
        payout_type="SUPPLIER",
        description=f"Paid received demo order {received_order.order_number}",
        recipient=received_order.supplier.name,
        amount=Decimal(RECEIVED_COKE_QUANTITY) * Decimal("52"),
        created_by=user,
    )
    CashDrawerPayout.objects.filter(session=receiving_session).update(
        created_at=received_at
    )

    for offset, session in sessions.items():
        cash_sales, cash_out, expected = _drawer_totals(session, as_of=session.closed_at)
        variance = Decimal(str(variances[offsets.index(offset)]))
        session.expected_balance = expected
        session.counted_balance = expected + variance
        session.variance = variance
        session.save(update_fields=[
            "expected_balance", "counted_balance", "variance",
        ])

    open_session = CashDrawerSession.objects.create(
        business=business,
        opened_by=user,
        opened_at=timezone.now(),
        opening_balance=Decimal("3000"),
        expected_balance=Decimal("3000"),
        notes="Open demo drawer for today; opening float KES 3,000.",
    )
    return list(sessions.values()) + [open_session]


def _verify_expected_insights(business):
    titles = list(
        AIInsight.objects.filter(business=business, status="active")
        .values_list("title", flat=True)
    )
    expected = [
        ("low stock: Kabras Sugar", lambda title: "sugar" in title.casefold() and ("stock" in title.casefold() or "reorder" in title.casefold())),
        ("low stock: Brookside Fresh Milk", lambda title: "milk" in title.casefold() and ("stock" in title.casefold() or "reorder" in title.casefold())),
        ("out of stock: Fresh Fri Cooking Oil", lambda title: "cooking oil" in title.casefold() and ("stock" in title.casefold() or "out" in title.casefold())),
        ("slow-moving: Harpic Toilet Cleaner", lambda title: "harpic" in title.casefold() and "slow" in title.casefold()),
        ("electricity expense increase", lambda title: "electricity" in title.casefold() and "increased" in title.casefold()),
        ("overdue credit: Amina Hassan", lambda title: "amina hassan" in title.casefold() and "overdue" in title.casefold()),
        ("overdue credit: Mercy Wambui", lambda title: "mercy wambui" in title.casefold() and "overdue" in title.casefold()),
    ]
    found = []
    missing = []
    for label, predicate in expected:
        if any(predicate(title) for title in titles):
            found.append(label)
        else:
            missing.append(label)
    return found, missing


def seed_retail_demo(identifier, days=45, force=False):
    business = _resolve_business(identifier)
    if business.business_type != "RETAIL":
        raise CommandError("seed_retail_demo only supports RETAIL businesses.")
    if not 1 <= days <= 365:
        raise CommandError("--days must be between 1 and 365.")

    from .models import DemoRecord

    if DemoRecord.objects.filter(business=business).exists():
        raise CommandError(
            "This business already has tracked demo data. Run with --clear first."
        )
    if business.sales.exists() and not force:
        raise CommandError(
            "This business already has sales. Refusing to mix demo and real sales; "
            "use --force only if this is an intentional demo environment."
        )

    _check_seed_conflicts(business)
    today = timezone.localdate()
    rng = random.Random(
        int.from_bytes(hashlib.sha256(str(business.pk).encode()).digest()[:8], "big")
    )
    with transaction.atomic(), override_settings(
        AI_ENGINE_EVENT_PIPELINE=False,
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    ):
        before = snapshot_business_records(business)
        users = _seed_users(business)
        category_map, suppliers, customers, walk_in, products = _create_catalog(
            business, users[0]
        )
        plans = _build_sale_plans(today, days, rng, products)
        received_order, sent_order = _create_purchase_orders(
            business, users[0], products, suppliers, today
        )

        sold_quantities = {sku: 0 for sku in products}
        for plan in plans:
            for sku, quantity in plan["lines"]:
                sold_quantities[sku] += quantity
        for sku, product in products.items():
            opening_stock = (
                TARGET_STOCK[sku]
                + sold_quantities[sku]
                - (RECEIVED_COKE_QUANTITY if sku == "BV-001" else 0)
                + 2
            )
            if opening_stock < 1:
                raise CommandError(f"Opening stock calculation was invalid for {sku}.")
            InventoryTransaction.objects.create(
                business=business,
                product=product,
                transaction_type="INITIAL",
                quantity=opening_stock,
                unit_cost=product.purchase_price,
                reference_type="DEMO_OPENING",
                reference_number=f"DEMO-OPENING-{sku}",
                notes="Documented demo opening stock before generated sales.",
                status="COMPLETED",
                created_by=users[0],
            )
        received_at = _receive_purchase_order(
            received_order, users[0], products, today
        )

        sale_rows = []
        assigned_users = []
        for index, plan in enumerate(plans, start=1):
            user = users[(index - 1) % len(users)]
            sale = _create_checkout_sale(
                plan, business, user, customers, walk_in, products, index
            )
            sale_rows.append(sale)
            assigned_users.append(user)
        _record_payments(sale_rows, plans, assigned_users, business)

        cancellation = _apply_refunds_and_cancellation(
            plans, sale_rows, assigned_users, business
        )

        # Reconcile final on-hand balances with the requested stock-count figures.
        count = StockCount.objects.create(
            business=business,
            count_date=today,
            location="Demo shop floor",
            status="IN_PROGRESS",
            created_by=users[0],
            notes="Demo count after opening stock, sales, purchase receiving, refunds and cancellation.",
        )
        for sku, product in products.items():
            product.refresh_from_db()
            counted = TARGET_STOCK[sku]
            StockCountItem.objects.create(
                stock_count=count,
                product=product,
                expected_quantity=product.current_stock,
                counted_quantity=counted,
                unit_cost=product.purchase_price,
                notes="Documented demo stock-count correction.",
            )
            delta = counted - product.current_stock
            if delta:
                InventoryTransaction.objects.create(
                    business=business,
                    product=product,
                    transaction_type="ADJUSTMENT",
                    quantity=delta,
                    unit_cost=product.purchase_price,
                    reference_type="STOCK_COUNT",
                    reference_id=str(count.pk),
                    reference_number=count.count_number,
                    notes=(
                        f"Demo stock-count correction: expected {product.current_stock}, "
                        f"counted {counted}."
                    ),
                    status="COMPLETED",
                    created_by=users[0],
                )
        count.expected_total = sum(item.expected_value for item in count.items.all())
        count.actual_total = sum(item.counted_value for item in count.items.all())
        count.difference_total = count.actual_total - count.expected_total
        count.status = "COMPLETED"
        count.approved_by = users[0]
        count.approved_at = timezone.now()
        count.save()

        _create_expenses(business, users[0], today)
        drawers = _create_drawers(
            business, users[0], today, received_at, received_order
        )
        insights = run_intelligence_pipeline(business, as_of=today)
        alert_counts = generate_stock_alerts(business)
        track_new_business_records(business, before)

    expected_found, expected_missing = _verify_expected_insights(business)
    return {
        "business": business,
        "categories": len(category_map),
        "products": len(products),
        "customers": len(customers) + 1,
        "suppliers": len(suppliers),
        "sales": len(sale_rows),
        "payments": _demo_record_count(business, Payment),
        "returns": _demo_record_count(business, Return),
        "expenses": _demo_record_count(business, Expense),
        "recurring_expenses": _demo_record_count(business, RecurringExpense),
        "purchase_orders": _demo_record_count(business, RetailPurchaseOrder),
        "drawers": len(drawers),
        "insights_created": len(insights),
        "alerts_created": alert_counts["alerts_created"],
        "expected_insights": expected_found,
        "missing_insights": expected_missing,
    }


def _demo_record_count(business, model):
    from django.contrib.contenttypes.models import ContentType
    from .models import DemoRecord

    return DemoRecord.objects.filter(
        business=business,
        content_type=ContentType.objects.get_for_model(model),
    ).count()
