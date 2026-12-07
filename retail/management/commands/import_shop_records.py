import csv
import io
import zipfile
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.test.utils import override_settings
from django.utils import timezone

from accounts.models import User
from businesses.models import Business
from customers.models import Customer
from expenses.models import Expense, ExpenseCategory, RecurringExpense
from inventory.models import InventoryTransaction
from inventory.services import generate_stock_alerts
from products.models import Category, Product
from sales.models import MpesaTransaction, Payment, Return, Sale, SaleItem

from retail.models import (
    CashDrawerSession,
    RetailCreditDue,
    RetailPurchaseOrder,
    RetailPurchaseOrderItem,
    RetailPurchaseOrderReceipt,
    RetailPurchaseOrderReceiptItem,
    RetailSupplier,
)


CSV_HEADERS = {
    "categories": ("name", "sort_order"),
    "customers": ("name", "phone", "credit_limit", "communication_consent", "notes"),
    "sales": (
        "sale_ref", "scenario_ref", "days_ago", "time", "customer",
        "recorded_by_role", "payment_method", "mpesa_reference", "status",
        "discount", "subtotal", "total", "credit_due_days_ago", "note",
    ),
    "sale_lines": ("sale_ref", "sku", "quantity", "unit_price", "unit_cost"),
    "suppliers": ("name", "phone", "contact_person", "lead_time_days", "payment_terms", "notes"),
    "products": (
        "sku", "name", "category", "unit", "barcode", "buying_price",
        "selling_price", "reorder_level", "reorder_quantity", "min_stock",
        "max_stock", "supplier", "expected_final_stock",
    ),
    "purchase_orders": (
        "po_number", "supplier", "order_days_ago", "received_days_ago",
        "expected_in_days", "status", "paid", "total", "note",
    ),
    "purchase_order_lines": ("po_number", "sku", "quantity", "unit_cost"),
    "expenses": (
        "days_ago", "category", "description", "amount", "payment_method",
        "vendor", "is_recurring_instance",
    ),
    "recurring_expenses": (
        "category", "description", "amount", "frequency", "last_paid_days_ago",
        "next_due_in_days", "payment_method",
    ),
    "credit_payments": ("customer", "days_ago", "time", "amount", "method", "reference", "note"),
    "cash_drawer_sessions": (
        "days_ago", "opened_by", "opening_float", "status", "variance_to_apply", "note",
    ),
    "unmatched_mpesa": (
        "days_ago", "time", "transaction_code", "sender_name", "sender_phone",
        "amount", "status", "note",
    ),
}

PAYMENT_METHODS = {
    "cash": "CASH",
    "mpesa": "M-PESA",
    "bank": "BANK",
    "card": "CARD",
    "credit": "CREDIT",
    "other": "OTHER",
}

UNIT_CODES = {
    "pcs": "PCS",
    "kg": "KG",
    "g": "G",
    "litre": "L",
    "l": "L",
    "ml": "ML",
    "bag": "BAG",
    "roll": "ROLL",
    "box": "BOX",
    "bottle": "BOTTLE",
    "pack": "PACK",
}


def _read_rows(archive, name):
    filename = f"baraka_seed/{name}.csv"
    try:
        with archive.open(filename) as source:
            reader = csv.DictReader(io.TextIOWrapper(source, encoding="utf-8-sig", newline=""))
            if tuple(reader.fieldnames or ()) != CSV_HEADERS[name]:
                raise CommandError(f"{filename} has an unexpected CSV header.")
            return list(reader)
    except KeyError as exc:
        raise CommandError(f"The archive is missing {filename}.") from exc


def _money(value):
    return Decimal(value or "0").quantize(Decimal("0.01"))


def _day(today, days_ago):
    return today - timedelta(days=int(days_ago or 0))


def _at(day, value="00:00"):
    return timezone.make_aware(
        datetime.combine(day, time.fromisoformat(value or "00:00")),
        timezone.get_current_timezone(),
    )


def _payment_method(value):
    try:
        return PAYMENT_METHODS[value.strip().lower()]
    except KeyError as exc:
        raise CommandError(f"Unsupported payment method in supplied records: {value!r}.") from exc


class Command(BaseCommand):
    help = "Import shop records from a ZIP archive of CSV files into one business."

    def add_arguments(self, parser):
        parser.add_argument("--business", required=True, help="Business UUID or exact name.")
        parser.add_argument("--archive", required=True, help="Path to the supplied ZIP archive.")
        parser.add_argument(
            "--today",
            type=lambda value: datetime.strptime(value, "%Y-%m-%d").date(),
            default=timezone.localdate(),
            help="Reference date for relative record dates (YYYY-MM-DD).",
        )
        parser.add_argument(
            "--allow-sqlite",
            action="store_true",
            help="Allow importing into SQLite. Use only for isolated tests or local development.",
        )

    def handle(self, *args, **options):
        connection.ensure_connection()
        if connection.vendor != "postgresql" and not options["allow_sqlite"]:
            raise CommandError(
                "This import requires PostgreSQL. Re-run with the intended live database "
                "connection; SQLite is allowed only with --allow-sqlite."
            )

        business = self._get_business(options["business"])
        archive_path = Path(options["archive"]).expanduser()
        if not archive_path.is_file():
            raise CommandError("The supplied archive path is not a file.")

        try:
            archive = zipfile.ZipFile(archive_path)
        except (OSError, zipfile.BadZipFile) as exc:
            raise CommandError("The supplied file is not a readable ZIP archive.") from exc

        with archive:
            rows = {name: _read_rows(archive, name) for name in CSV_HEADERS}

        actors = list(User.objects.filter(business=business, is_active=True))
        priority = {"OWNER": 0, "MANAGER": 1, "STAFF": 2, "ADMIN": 3}
        actors.sort(key=lambda user: priority.get(user.role, 4))
        if not actors:
            raise CommandError("The target business needs an active user to own imported records.")
        actor = actors[0]

        self._require_empty_business(business)
        with transaction.atomic():
            imported = self._import_records(business, actor, rows, options["today"])
            from ai_engine.services import run_intelligence_pipeline

            with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
                imported["insights"] = len(
                    run_intelligence_pipeline(business, as_of=options["today"])
                )
            imported["alerts_created"] = generate_stock_alerts(business).get("alerts_created", 0)

        self.stdout.write(self.style.SUCCESS(f"Shop records imported for {business.name}:"))
        for label, count in imported.items():
            self.stdout.write(f"  {label.replace('_', ' ').title()}: {count}")

    def _get_business(self, identifier):
        try:
            return Business.objects.get(pk=UUID(identifier))
        except (ValueError, TypeError, Business.DoesNotExist):
            matches = list(Business.objects.filter(name__iexact=identifier))
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise CommandError("The business name is not unique; use its UUID.")
            raise CommandError("No business matches the supplied UUID or exact name.")

    def _require_empty_business(self, business):
        existing = (
            Product.objects.filter(business=business).exists()
            or Customer.objects.filter(business=business).exists()
            or Sale.objects.filter(business=business).exists()
            or Payment.objects.filter(business=business).exists()
            or Expense.objects.filter(business=business).exists()
            or RecurringExpense.objects.filter(business=business).exists()
            or RetailPurchaseOrder.objects.filter(business=business).exists()
            or CashDrawerSession.objects.filter(business=business).exists()
            or MpesaTransaction.objects.filter(business=business).exists()
            or Return.objects.filter(business=business).exists()
            or RetailCreditDue.objects.filter(business=business).exists()
            or InventoryTransaction.objects.filter(business=business).exists()
        )
        if existing:
            raise CommandError(
                "The target business already has shop records. Nothing was imported."
            )

    def _import_records(self, business, actor, rows, today):
        category_names = {row["name"] for row in rows["categories"]}
        categories = {
            category.name: category
            for category in Category.objects.filter(
                business=business,
                name__in=category_names,
            )
        }
        new_categories = []
        for row in rows["categories"]:
            if row["name"] in categories:
                continue
            category = Category(
                business=business,
                name=row["name"],
                display_order=int(row["sort_order"] or 0),
                is_active=True,
            )
            categories[row["name"]] = category
            new_categories.append(category)
        Category.objects.bulk_create(new_categories, batch_size=500)

        suppliers = {}
        supplier_names = {row["name"] for row in rows["suppliers"]}
        suppliers.update({
            supplier.name: supplier
            for supplier in RetailSupplier.objects.filter(
                business=business,
                name__in=supplier_names,
            )
        })
        new_suppliers = []
        for row in rows["suppliers"]:
            if row["name"] in suppliers:
                continue
            supplier = RetailSupplier(
                business=business,
                name=row["name"],
                phone=row["phone"],
                lead_time_days=int(row["lead_time_days"] or 5),
                notes="; ".join(filter(None, (row["contact_person"], row["payment_terms"], row["notes"]))),
            )
            suppliers[row["name"]] = supplier
            new_suppliers.append(supplier)
        RetailSupplier.objects.bulk_create(new_suppliers, batch_size=500)

        customers = {}
        for row in rows["customers"]:
            customers[row["name"]] = Customer(
                business=business,
                name=row["name"],
                phone=row["phone"],
                credit_limit=_money(row["credit_limit"]),
                notes=row["notes"],
                message_consent=row["communication_consent"].strip().lower() == "yes",
                is_active=True,
            )
        Customer.objects.bulk_create(customers.values(), batch_size=500)

        products = {}
        for row in rows["products"]:
            unit = UNIT_CODES.get(row["unit"].strip().lower())
            if not unit:
                raise CommandError(f"Unsupported product unit for SKU {row['sku']}.")
            stock = int(row["expected_final_stock"])
            category = categories.get(row["category"])
            if category is None:
                raise CommandError(f"Product SKU {row['sku']} has no matching category.")
            supplier = suppliers.get(row["supplier"])
            products[row["sku"]] = Product(
                business=business,
                name=row["name"],
                sku=row["sku"],
                barcode=row["barcode"],
                category=category,
                purchase_price=_money(row["buying_price"]),
                selling_price=_money(row["selling_price"]),
                unit=unit,
                current_stock=stock,
                minimum_stock=int(row["min_stock"] or 0),
                maximum_stock=int(row["max_stock"]) if row["max_stock"] else None,
                reorder_level=int(row["reorder_level"] or 0),
                reorder_quantity=max(1, int(row["reorder_quantity"] or 1)),
                supplier_name=row["supplier"],
                supplier_contact=supplier.phone if supplier else "",
                is_active=True,
                is_taxable=False,
                status="OUT_OF_STOCK" if stock == 0 else "ACTIVE",
                created_by=actor,
            )
        Product.objects.bulk_create(products.values(), batch_size=500)

        imported_orders, order_items, receipts, receipt_items = self._import_purchase_orders(
            business, actor, rows, products, suppliers, today
        )
        sale_import = self._import_sales(business, actor, rows, products, customers, today)
        expenses, recurring = self._import_expenses(business, actor, rows, today)
        drawers = self._import_drawers(business, actor, rows, today)
        unmatched = self._import_unmatched_payments(business, rows, today)

        return {
            "categories": len(categories),
            "customers": len(customers),
            "products": len(products),
            "suppliers": len(suppliers),
            "sales": len(sale_import["sales"]),
            "sale_items": sale_import["sale_items"],
            "payments": sale_import["payments"],
            "returns": sale_import["returns"],
            "credit_due_records": sale_import["credit_dues"],
            "purchase_orders": imported_orders,
            "purchase_order_items": order_items,
            "purchase_receipts": receipts,
            "purchase_receipt_items": receipt_items,
            "expenses": expenses,
            "recurring_expenses": recurring,
            "cash_drawer_sessions": drawers,
            "unmatched_mpesa": unmatched,
        }

    def _import_purchase_orders(self, business, actor, rows, products, suppliers, today):
        lines_by_order = defaultdict(list)
        for row in rows["purchase_order_lines"]:
            if row["sku"] not in products:
                raise CommandError(f"Purchase order line references unknown SKU {row['sku']}.")
            lines_by_order[row["po_number"]].append(row)

        status_map = {
            "draft": "DRAFT",
            "sent": "SENT",
            "partial": "PARTIAL",
            "received": "RECEIVED",
            "cancelled": "CANCELLED",
        }
        order_map = {}
        order_dates = {}
        for row in rows["purchase_orders"]:
            supplier = suppliers.get(row["supplier"])
            if supplier is None:
                raise CommandError(f"Purchase order {row['po_number']} has no matching supplier.")
            status = status_map.get(row["status"].strip().lower())
            if status is None:
                raise CommandError(f"Unsupported status for purchase order {row['po_number']}.")
            order_day = _day(today, row["order_days_ago"])
            received_day = _day(today, row["received_days_ago"]) if row["received_days_ago"] else None
            if status == "RECEIVED" and not received_day:
                raise CommandError(f"Received purchase order {row['po_number']} has no received date.")
            expected_day = (
                today + timedelta(days=int(row["expected_in_days"]))
                if row["expected_in_days"]
                else None
            )
            order = RetailPurchaseOrder(
                business=business,
                supplier=supplier,
                order_number=row["po_number"],
                status=status,
                payment_status="PAID" if row["paid"].strip().lower() == "yes" else "UNPAID",
                expected_date=expected_day,
                total=_money(row["total"]),
                notes=row["note"],
                created_by=actor,
                created_at=_at(order_day),
            )
            order_map[row["po_number"]] = order
            order_dates[row["po_number"]] = received_day
        RetailPurchaseOrder.objects.bulk_create(order_map.values(), batch_size=500)
        RetailPurchaseOrder.objects.bulk_update(order_map.values(), ["created_at"], batch_size=500)

        item_map = {}
        for order_number, order in order_map.items():
            for index, row in enumerate(lines_by_order[order_number]):
                received_quantity = (
                    int(row["quantity"]) if order.status == "RECEIVED" else 0
                )
                item_map[(order_number, index)] = RetailPurchaseOrderItem(
                    order=order,
                    product=products[row["sku"]],
                    quantity=int(row["quantity"]),
                    received_quantity=received_quantity,
                    unit_cost=_money(row["unit_cost"]),
                )
        RetailPurchaseOrderItem.objects.bulk_create(item_map.values(), batch_size=500)

        receipt_objects = []
        receipt_item_objects = []
        for order_number, order in order_map.items():
            received_day = order_dates[order_number]
            if order.status != "RECEIVED" or not received_day:
                continue
            receipt = RetailPurchaseOrderReceipt(
                order=order,
                received_by=actor,
                received_at=_at(received_day),
            )
            receipt_objects.append((receipt, order_number))
        RetailPurchaseOrderReceipt.objects.bulk_create(
            [receipt for receipt, _ in receipt_objects], batch_size=500
        )
        receipt_by_order = {
            order_number: receipt for receipt, order_number in receipt_objects
        }
        for (order_number, index), order_item in item_map.items():
            receipt = receipt_by_order.get(order_number)
            if receipt and order_item.received_quantity:
                receipt_item_objects.append(
                    RetailPurchaseOrderReceiptItem(
                        receipt=receipt,
                        order_item=order_item,
                        quantity=order_item.received_quantity,
                        actual_unit_cost=order_item.unit_cost,
                    )
                )
        RetailPurchaseOrderReceiptItem.objects.bulk_create(
            receipt_item_objects, batch_size=500
        )
        return (
            len(order_map),
            len(item_map),
            len(receipt_objects),
            len(receipt_item_objects),
        )

    def _import_sales(self, business, actor, rows, products, customers, today):
        lines_by_sale = defaultdict(list)
        for row in rows["sale_lines"]:
            if row["sku"] not in products:
                raise CommandError(f"Sale line references unknown SKU {row['sku']}.")
            lines_by_sale[row["sale_ref"]].append(row)

        sale_map = {}
        sale_rows = {}
        credit_due_dates = {}
        for row in rows["sales"]:
            reference = row["sale_ref"]
            if reference in sale_map:
                raise CommandError(f"Duplicate sale reference {reference}.")
            status = row["status"].strip().lower()
            if status not in {"completed", "refunded", "cancelled"}:
                raise CommandError(f"Unsupported status for sale {reference}.")
            payment_method = _payment_method(row["payment_method"])
            customer_name = row["customer"].strip()
            customer = customers.get(customer_name)
            if customer_name and customer is None and customer_name.lower() != "walk-in customer":
                raise CommandError(f"Sale {reference} references an unknown customer.")
            sale_date = _at(_day(today, row["days_ago"]), row["time"])
            subtotal = _money(row["subtotal"])
            discount = _money(row["discount"])
            total = _money(row["total"])
            if abs((subtotal - discount) - total) > Decimal("0.01"):
                raise CommandError(f"Sale {reference} total does not match subtotal and discount.")
            order_status = {
                "completed": "COMPLETED",
                "refunded": "RETURNED",
                "cancelled": "CANCELLED",
            }[status]
            amount_paid = total if status == "completed" and payment_method != "CREDIT" else Decimal("0")
            payment_status = (
                "REFUNDED" if status == "refunded"
                else "PAID" if amount_paid >= total and status == "completed"
                else "PENDING"
            )
            sale = Sale(
                business=business,
                sale_number=reference,
                sale_date=sale_date,
                customer=customer,
                customer_name=customer_name or "Walk-in Customer",
                customer_phone=customer.phone if customer else "",
                subtotal=subtotal,
                tax=Decimal("0"),
                discount=discount,
                total=total,
                payment_method=payment_method,
                payment_status=payment_status,
                amount_paid=amount_paid,
                balance_due=(
                    total - amount_paid
                    if status == "completed" and payment_method == "CREDIT"
                    else Decimal("0")
                ),
                order_status=order_status,
                notes=row["note"],
                created_by=actor,
                metadata={"transaction_code": row["mpesa_reference"]} if row["mpesa_reference"] else {},
                is_synced=True,
                sync_status="SYNCED",
            )
            sale_map[reference] = sale
            sale_rows[reference] = row
            if payment_method == "CREDIT" and row["credit_due_days_ago"]:
                credit_due_dates[reference] = _day(today, row["credit_due_days_ago"])
            if reference not in lines_by_sale and status != "cancelled":
                raise CommandError(f"Sale {reference} has no sale lines.")
        if set(lines_by_sale) - set(sale_map):
            raise CommandError("Sale lines contain a reference absent from sales.csv.")
        Sale.objects.bulk_create(sale_map.values(), batch_size=500)

        sale_items = []
        returned_items = defaultdict(lambda: defaultdict(int))
        for reference, line_rows in lines_by_sale.items():
            sale = sale_map[reference]
            for row in line_rows:
                product = products[row["sku"]]
                quantity = int(row["quantity"])
                if quantity < 1:
                    raise CommandError(f"Sale {reference} contains a non-positive quantity.")
                unit_price = _money(row["unit_price"])
                cost = _money(row["unit_cost"])
                line_total = unit_price * quantity
                sale_items.append(
                    SaleItem(
                        sale=sale,
                        product=product,
                        product_name=product.name,
                        product_sku=product.sku,
                        unit=product.unit,
                        unit_price=unit_price,
                        cost_price=cost,
                        quantity=quantity,
                        subtotal=line_total,
                        total=line_total,
                    )
                )
                if sale.order_status == "RETURNED":
                    returned_items[reference][str(product.pk)] += quantity
        SaleItem.objects.bulk_create(sale_items, batch_size=500)

        payments = []
        for reference, sale in sale_map.items():
            row = sale_rows[reference]
            status = row["status"].strip().lower()
            if status == "cancelled" or (
                status == "completed" and sale.payment_method == "CREDIT"
            ):
                continue
            payment_status = "REFUNDED" if status == "refunded" else "COMPLETED"
            payments.append(
                Payment(
                    sale=sale,
                    business=business,
                    payment_number=f"PAY-{reference}",
                    amount=sale.total,
                    payment_method=sale.payment_method,
                    payment_status=payment_status,
                    mpesa_receipt=row["mpesa_reference"] if sale.payment_method == "M-PESA" else "",
                    reference_number=row["mpesa_reference"] or reference,
                    receipt_number=reference,
                    payment_date=sale.sale_date,
                    created_by=actor,
                )
            )

        credit_sales = defaultdict(list)
        for reference, sale in sale_map.items():
            if sale.payment_method == "CREDIT" and sale.order_status == "COMPLETED" and sale.customer_id:
                credit_sales[sale.customer_id].append(sale)
        for sale_list in credit_sales.values():
            sale_list.sort(key=lambda sale: sale.sale_date)

        for index, row in enumerate(rows["credit_payments"], start=1):
            customer = customers.get(row["customer"])
            if customer is None:
                raise CommandError(f"Credit payment {index} references an unknown customer.")
            remaining = _money(row["amount"])
            payment_date = _at(_day(today, row["days_ago"]), row["time"])
            allocations = []
            for sale in credit_sales[customer.pk]:
                if sale.sale_date > payment_date or sale.balance_due <= 0:
                    continue
                applied = min(remaining, sale.balance_due)
                allocations.append((sale, applied))
                sale.amount_paid += applied
                sale.balance_due -= applied
                remaining -= applied
                if remaining <= 0:
                    break
            if remaining > 0:
                raise CommandError(f"Credit payment {index} exceeds the customer's recorded balance.")
            method = _payment_method(row["method"])
            for allocation_index, (sale, amount) in enumerate(allocations):
                payments.append(
                    Payment(
                        sale=sale,
                        business=business,
                        payment_number=f"PAY-CP-{index:04d}-{allocation_index + 1:02d}",
                        amount=amount,
                        payment_method=method,
                        payment_status="COMPLETED",
                        mpesa_receipt=(
                            row["reference"] if method == "M-PESA" and allocation_index == 0 else ""
                        ),
                        reference_number=row["reference"],
                        notes=row["note"],
                        payment_date=payment_date,
                        created_by=actor,
                    )
                )
        for sale in sale_map.values():
            if sale.order_status != "COMPLETED" or sale.payment_method != "CREDIT":
                continue
            if sale.balance_due <= 0:
                sale.payment_status = "PAID"
            elif sale.sale_number in credit_due_dates and credit_due_dates[sale.sale_number] < today:
                sale.payment_status = "OVERDUE"
            elif sale.amount_paid > 0:
                sale.payment_status = "PARTIAL"
        Sale.objects.bulk_update(
            [sale for sale in sale_map.values() if sale.payment_method == "CREDIT"],
            ["amount_paid", "balance_due", "payment_status"],
            batch_size=500,
        )
        Payment.objects.bulk_create(payments, batch_size=500)

        credit_due_objects = [
            RetailCreditDue(
                business=business,
                sale=sale,
                due_date=credit_due_dates.get(reference),
                notes="",
            )
            for reference, sale in sale_map.items()
            if sale.payment_method == "CREDIT"
        ]
        RetailCreditDue.objects.bulk_create(credit_due_objects, batch_size=500)

        returns = []
        for reference, sale in sale_map.items():
            if sale.order_status != "RETURNED":
                continue
            returns.append(
                Return(
                    sale=sale,
                    business=business,
                    return_number=f"RET-{reference}",
                    return_date=sale.sale_date,
                    items=dict(returned_items[reference]),
                    refund_amount=sale.total,
                    status="PROCESSED",
                    reason=sale_rows[reference]["note"] or "Refund recorded.",
                    created_by=actor,
                    approved_by=actor,
                    approved_at=sale.sale_date,
                )
            )
        Return.objects.bulk_create(returns, batch_size=500)
        return {
            "sales": sale_map,
            "sale_items": len(sale_items),
            "payments": len(payments),
            "returns": len(returns),
            "credit_dues": len(credit_due_objects),
        }

    def _import_expenses(self, business, actor, rows, today):
        category_names = {
            row["category"] for row in rows["expenses"]
        } | {row["category"] for row in rows["recurring_expenses"]}
        categories = {}
        for name in category_names:
            category, _ = ExpenseCategory.objects.get_or_create(
                business=business,
                name=name,
                defaults={"is_active": True},
            )
            categories[name] = category

        recurring = {}
        for row in rows["recurring_expenses"]:
            frequency = row["frequency"].strip().upper()
            if frequency not in {"WEEKLY", "MONTHLY", "QUARTERLY"}:
                raise CommandError(f"Unsupported recurring expense frequency {frequency}.")
            due_date = today + timedelta(days=int(row["next_due_in_days"] or 0))
            schedule = RecurringExpense(
                business=business,
                category=categories[row["category"]],
                title=row["description"],
                amount=_money(row["amount"]),
                payment_method=_payment_method(row["payment_method"]),
                frequency=frequency,
                next_due_date=due_date,
                anchor_day=due_date.day,
                created_by=actor,
            )
            recurring[(row["category"], row["description"])] = schedule
        RecurringExpense.objects.bulk_create(recurring.values(), batch_size=500)

        expenses = []
        for row in rows["expenses"]:
            expense_date = _day(today, row["days_ago"])
            is_recurring = row["is_recurring_instance"].strip().lower() in {"yes", "true", "1"}
            schedule = next(
                (
                    item for (category_name, _), item in recurring.items()
                    if category_name == row["category"] and is_recurring
                    and item.title.lower() in row["description"].lower()
                ),
                None,
            )
            expenses.append(
                Expense(
                    business=business,
                    category=categories[row["category"]],
                    recurring_schedule=schedule,
                    recurring_due_date=expense_date if schedule else None,
                    title=row["description"],
                    amount=_money(row["amount"]),
                    expense_date=expense_date,
                    payment_method=_payment_method(row["payment_method"]),
                    vendor=row["vendor"],
                    created_by=actor,
                )
            )
        Expense.objects.bulk_create(expenses, batch_size=500)
        return len(expenses), len(recurring)

    def _import_drawers(self, business, actor, rows, today):
        drawers = []
        for row in rows["cash_drawer_sessions"]:
            opened_at = _at(_day(today, row["days_ago"]), "08:00")
            is_open = row["status"].strip().lower() == "open"
            if not is_open and row["status"].strip().lower() != "closed":
                raise CommandError("Unsupported cash-drawer session status.")
            variance = _money(row["variance_to_apply"])
            opening = _money(row["opening_float"])
            drawers.append(
                CashDrawerSession(
                    business=business,
                    opened_by=actor,
                    closed_by=None if is_open else actor,
                    opened_at=opened_at,
                    closed_at=None if is_open else _at(_day(today, row["days_ago"]), "18:00"),
                    opening_balance=opening,
                    expected_balance=opening,
                    counted_balance=None if is_open else opening + variance,
                    variance=None if is_open else variance,
                    variance_reason=row["note"],
                    notes=row["note"],
                )
            )
        CashDrawerSession.objects.bulk_create(drawers, batch_size=500)
        return len(drawers)

    def _import_unmatched_payments(self, business, rows, today):
        transactions = []
        for row in rows["unmatched_mpesa"]:
            if row["status"].strip().lower() != "unmatched":
                raise CommandError("Unsupported unmatched M-Pesa transaction status.")
            code = row["transaction_code"].strip().upper()
            transactions.append(
                MpesaTransaction(
                    business=business,
                    transaction_type="C2B",
                    phone=row["sender_phone"][-12:],
                    amount=_money(row["amount"]),
                    status="success",
                    mpesa_receipt=code,
                    result_code="0",
                    result_description=row["note"],
                    raw_callback={
                        "TransID": code,
                        "TransTime": _at(_day(today, row["days_ago"]), row["time"]).isoformat(),
                        "TransAmount": row["amount"],
                        "MSISDN": row["sender_phone"],
                        "FirstName": row["sender_name"],
                        "reconciliation_note": row["note"],
                    },
                    created_at=_at(_day(today, row["days_ago"]), row["time"]),
                )
            )
        MpesaTransaction.objects.bulk_create(transactions, batch_size=500)
        MpesaTransaction.objects.bulk_update(transactions, ["created_at"], batch_size=500)
        return len(transactions)
