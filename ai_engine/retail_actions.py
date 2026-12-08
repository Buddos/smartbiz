import math
import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from urllib.parse import urlencode
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings as django_settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.utils import timezone

from businesses.models import BusinessSettings
from customers.models import Customer
from expenses.models import Expense, ExpenseCategory, RecurringExpense
from inventory.models import InventoryTransaction, StockCount, StockCountItem
from products.models import Product
from retail.models import (
    CashDrawerSession,
    RetailCreditDue,
    RetailPurchaseOrder,
    RetailPurchaseOrderItem,
    RetailSupplier,
)
from sales.models import (
    CustomerMpesaCredit,
    MpesaTransaction,
    Payment,
    Return,
    Sale,
    SaleItem,
)

from .action_registry import ActionDefinition, ActionLimits
from .automation import (
    create_reorder_purchase_order_drafts,
    preview_reorder_purchase_order_drafts,
    serialize_reorder_purchase_order,
    undo_refreshed_reorder_drafts,
    undo_reorder_purchase_order_drafts,
)
from .models import AIInsight, HeldIntakeItem, InsightDelivery


_OWNER_MANAGER = ("OWNER", "MANAGER")
_APPROVERS = ("OWNER", "MANAGER", "ACCOUNTANT")


def _uuid(value, field):
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as error:
        raise ValueError(f"{field} must be a valid UUID.") from error


def _id_validator(field):
    def validate(params):
        if not isinstance(params, dict) or set(params) != {field}:
            raise ValueError(f"This action requires only a {field} UUID.")
        return {field: _uuid(params[field], field)}

    return validate


def _record_expense_params(params):
    if not isinstance(params, dict) or set(params) != {
        "title", "amount", "expense_date", "payment_method", "vendor", "notes",
    }:
        raise ValueError("This action requires an expense title, amount, date, and payment method.")
    title = str(params["title"]).strip()
    vendor = str(params["vendor"]).strip()
    notes = str(params["notes"]).strip()
    method = str(params["payment_method"])
    try:
        amount = Decimal(str(params["amount"]))
        expense_date = date.fromisoformat(str(params["expense_date"]))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValueError("The expense amount or date is invalid.") from error
    if not title or len(title) > 200:
        raise ValueError("The expense title must be between 1 and 200 characters.")
    if not amount.is_finite() or amount <= 0:
        raise ValueError("The expense amount must be greater than zero.")
    if len(vendor) > 200 or len(notes) > 2000:
        raise ValueError("The expense vendor or notes are too long.")
    if method not in {"CASH", "M-PESA", "BANK", "CARD", "OTHER"}:
        raise ValueError("Choose a supported expense payment method.")
    return {
        "title": title,
        "amount": str(amount.quantize(Decimal("0.01"))),
        "expense_date": expense_date.isoformat(),
        "payment_method": method,
        "vendor": vendor,
        "notes": notes,
    }


def preview_record_assistant_expense(business, params):
    del business
    amount = _as_decimal(params["amount"])
    return {
        "title": params["title"],
        "amount": str(amount),
        "expense_date": params["expense_date"],
        "payment_method": params["payment_method"],
        "vendor": params["vendor"],
        "notes": params["notes"],
        "estimated_value": str(amount),
        "item_count": 1,
        "summary": (
            f"Record {params['title']} as a KES {amount:,.2f} expense entry. "
            "SmartBiz will not move cash or mark an external payment as made."
        ),
    }


def execute_record_assistant_expense(business, params, context):
    from expenses.services import record_expense

    expense = record_expense(
        business=business,
        actor=context.get("approved_by") or context.get("actor"),
        title=params["title"],
        amount=params["amount"],
        expense_date=date.fromisoformat(params["expense_date"]),
        payment_method=params["payment_method"],
        vendor=params["vendor"],
        notes=params["notes"],
    )
    expected = {
        "title": expense.title,
        "amount": str(expense.amount),
        "expense_date": expense.expense_date.isoformat(),
        "payment_method": expense.payment_method,
        "vendor": expense.vendor,
        "notes": expense.notes,
        "updated_at": expense.updated_at.isoformat(),
    }
    return {
        "expense_id": str(expense.pk),
        **expected,
        "measured_impact": {"expenses_recorded": 1},
    }


def undo_record_assistant_expense(business, before, after, params):
    del before, params
    from expenses.services import undo_recorded_expense

    return undo_recorded_expense(
        business=business,
        expense_id=after["expense_id"],
        expected={
            key: after[key]
            for key in (
                "title", "amount", "expense_date", "payment_method",
                "vendor", "notes", "updated_at",
            )
        },
    )


def _get_scoped(model, business, field, value, *related):
    try:
        return model.objects.select_for_update().select_related(*related).get(
            business=business,
            pk=value,
        )
    except model.DoesNotExist as error:
        raise ValueError("The record is no longer available in this shop.") from error


def _as_decimal(value):
    return Decimal(str(value or "0"))


def _value(preview):
    return _as_decimal(preview.get("estimated_value", preview.get("total_value", "0")))


def _within_day(dt, business):
    try:
        return timezone.localtime(dt, ZoneInfo(business.timezone)).date()
    except (ValueError, TypeError, KeyError):
        return timezone.localtime(dt).date()


def _local_now(business, now=None):
    now = now or timezone.now()
    try:
        return timezone.localtime(now, ZoneInfo(business.timezone))
    except (ValueError, TypeError, KeyError):
        return timezone.localtime(now)


def _phone_key(phone):
    digits = re.sub(r"\D", "", phone or "")
    return digits[-9:] if len(digits) >= 9 else digits


def _mpesa_reference(transaction):
    raw = transaction.raw_callback if isinstance(transaction.raw_callback, dict) else {}
    candidates = [
        raw.get("BillRefNumber"),
        raw.get("AccountReference"),
        raw.get("Reference"),
    ]
    return next((str(value).strip() for value in candidates if value and str(value).strip()), "")


def _mpesa_event_time(business, mpesa_transaction):
    raw = mpesa_transaction.raw_callback if isinstance(mpesa_transaction.raw_callback, dict) else {}
    value = raw.get("TransTime")
    if not value:
        return mpesa_transaction.created_at
    try:
        try:
            event_time = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            event_time = datetime.strptime(str(value), "%Y%m%d%H%M%S")
    except (TypeError, ValueError):
        return None
    if timezone.is_naive(event_time):
        try:
            event_time = timezone.make_aware(event_time, ZoneInfo(business.timezone))
        except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            return None
    return event_time


def _mpesa_candidates(business, mpesa_transaction):
    if (
        mpesa_transaction.sale_id
        or hasattr(mpesa_transaction, "customer_credit")
        or mpesa_transaction.status != "success"
    ):
        return [], []
    reference = _mpesa_reference(mpesa_transaction)
    if reference:
        return [], []
    event_time = _mpesa_event_time(business, mpesa_transaction)
    if event_time is None:
        return [], []
    start = event_time - timedelta(minutes=30)
    sales = list(
        Sale.objects.filter(
            business=business,
            payment_method="M-PESA",
            payment_status__in=["PENDING", "PARTIAL"],
            order_status="COMPLETED",
            sale_date__gte=start,
            sale_date__lte=event_time,
        ).order_by("sale_date", "id")
    )
    exact_sales = [
        sale for sale in sales
        if sale.total - sale.amount_paid == mpesa_transaction.amount
        and not any(
            (sale.metadata if isinstance(sale.metadata, dict) else {}).get(key)
            for key in ("transaction_code", "reference_number", "mpesa_reference")
        )
    ]
    phone_key = _phone_key(mpesa_transaction.phone)
    customers = list(
        Customer.objects.filter(business=business, is_active=True).exclude(phone="")
    )
    phone_customers = [
        customer for customer in customers
        if phone_key and _phone_key(customer.phone) == phone_key
    ]
    if len(exact_sales) == 1 and len(phone_customers) == 1:
        sale_customer_id = exact_sales[0].customer_id
        if sale_customer_id and sale_customer_id != phone_customers[0].pk:
            phone_customers = phone_customers + [None]
    return exact_sales, phone_customers


def detect_unmatched_mpesa(business, now=None):
    transactions = MpesaTransaction.objects.filter(
        business=business,
        status="success",
        sale__isnull=True,
        transaction_type__in=["C2B", "STK"],
    ).exclude(customer_credit__isnull=False).order_by("created_at")
    return [{"transaction_id": str(row.pk)} for row in transactions[:20]]


def preview_match_mpesa(business, params):
    transaction = MpesaTransaction.objects.filter(
        business=business,
        pk=params["transaction_id"],
        status="success",
        sale__isnull=True,
    ).first()
    if not transaction or hasattr(transaction, "customer_credit"):
        raise ValueError("This M-Pesa payment is no longer unmatched.")
    exact_sales, phone_customers = _mpesa_candidates(business, transaction)
    customer_name = (
        phone_customers[0].name if len(phone_customers) == 1
        else transaction.customer.name if transaction.customer_id
        else exact_sales[0].customer.name
        if len(exact_sales) == 1 and exact_sales[0].customer_id else ""
    )
    auto_safe = len(exact_sales) == 1 and len(phone_customers) <= 1
    sale = exact_sales[0] if len(exact_sales) == 1 else None
    preview = {
        "title": f"Match M-Pesa payment {transaction.mpesa_receipt}",
        "recommendation_category": "Money",
        "transaction_id": str(transaction.pk),
        "amount": str(transaction.amount),
        "payer_phone": transaction.phone,
        "customer": customer_name,
        "sale_id": str(sale.pk) if sale else None,
        "sale_number": sale.sale_number if sale else None,
        "sale_customer": sale.customer.name if sale and sale.customer_id else "",
        "exact_match_count": len(exact_sales),
        "matched_customer_count": len(phone_customers),
        "item_count": 1,
        "estimated_value": str(transaction.amount),
        "auto_safe": auto_safe,
        "summary": (
            f"Match KES {transaction.amount} to sale {sale.sale_number}."
            if auto_safe and sale else (
                f"Review KES {transaction.amount} from {customer_name or transaction.phone or 'an unknown payer'}; "
                "no unique exact sale match is available."
            )
        ),
    }
    if not auto_safe:
        preview["force_suggest"] = True
        preview["autonomy_reason"] = (
            "Automatic matching requires exactly one open M-Pesa sale for the exact amount "
            "within 30 minutes and no ambiguous payer-phone match."
        )
    if len(phone_customers) == 1:
        open_balance = Sale.objects.filter(
            business=business,
            customer=phone_customers[0],
            payment_method="CREDIT",
            balance_due__gt=0,
        ).exclude(payment_status="REFUNDED").aggregate(total=Sum("balance_due"))["total"] or Decimal("0")
        preview["customer_credit_option"] = {
            "customer_id": str(phone_customers[0].pk),
            "customer_name": phone_customers[0].name,
            "open_credit_balance": str(open_balance),
        }
    return preview


@transaction.atomic
def execute_match_mpesa(business, params, context):
    transaction = _get_scoped(
        MpesaTransaction, business, "transaction_id", params["transaction_id"]
    )
    preview = preview_match_mpesa(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("M-Pesa data changed after its preview; refresh and review it.")
    if not preview["auto_safe"] or not preview["sale_id"]:
        raise ValueError("Only a unique exact M-Pesa match can be applied automatically.")
    sale = Sale.objects.select_for_update().get(
        business=business,
        pk=preview["sale_id"],
        payment_status__in=["PENDING", "PARTIAL"],
    )
    if transaction.sale_id or hasattr(transaction, "customer_credit"):
        raise ValueError("This M-Pesa payment was already allocated.")
    customer = None
    if preview["matched_customer_count"] == 1:
        customer = Customer.objects.select_for_update().get(
            business=business,
            pk=preview["customer_credit_option"]["customer_id"],
        )
    payment = Payment.objects.create(
        sale=sale,
        business=business,
        amount=transaction.amount,
        payment_method="M-PESA",
        payment_status="COMPLETED",
        mpesa_phone=transaction.phone,
        mpesa_receipt=transaction.mpesa_receipt,
        reference_number=transaction.mpesa_receipt,
        receipt_number=sale.sale_number,
        notes="Exact C2B payment match by SmartBiz Autopilot.",
        created_by=context.get("actor") or context.get("approved_by"),
        is_verified=True,
        verification_source="DARAJA_C2B",
        metadata={"mpesa_transaction_id": str(transaction.pk)},
    )
    sale.amount_paid += payment.amount
    sale.save()
    transaction.sale = sale
    transaction.customer = customer or sale.customer
    transaction.save(update_fields=["sale", "customer", "updated_at"])
    return {
        "payment_id": str(payment.pk),
        "sale_id": str(sale.pk),
        "sale_amount_paid": str(sale.amount_paid),
        "transaction_id": str(transaction.pk),
        "measured_impact": {"matched_amount": str(payment.amount), "matched_sale": sale.sale_number},
    }


@transaction.atomic
def undo_match_mpesa(business, before, after, params):
    payment = _get_scoped(Payment, business, "payment_id", after["payment_id"], "sale")
    mpesa = _get_scoped(MpesaTransaction, business, "transaction_id", params["transaction_id"])
    sale = Sale.objects.select_for_update().get(business=business, pk=after["sale_id"])
    if sale.amount_paid != _as_decimal(after["sale_amount_paid"]):
        raise ValueError("The sale changed after this payment match; it cannot be safely undone.")
    sale.amount_paid -= payment.amount
    sale.save()
    payment.delete()
    mpesa.sale = None
    mpesa.customer = None
    mpesa.save(update_fields=["sale", "customer", "updated_at"])
    return {"removed_payment_id": after["payment_id"], "restored_sale_id": after["sale_id"]}


def detect_customer_credits(business, now=None):
    credits = CustomerMpesaCredit.objects.filter(
        business=business,
        amount__gt=0,
        customer__sales__business=business,
        customer__sales__payment_method="CREDIT",
        customer__sales__balance_due__gt=0,
    ).distinct().order_by("created_at")
    return [{"credit_id": str(credit.pk)} for credit in credits[:20]]


def preview_allocate_customer_credit(business, params):
    credit = CustomerMpesaCredit.objects.filter(
        business=business,
        pk=params["credit_id"],
    ).select_related("customer").first()
    if not credit:
        raise ValueError("Customer credit is no longer available.")
    sales = list(
        Sale.objects.filter(
            business=business,
            customer=credit.customer,
            payment_method="CREDIT",
            balance_due__gt=0,
        ).exclude(payment_status="REFUNDED").order_by("sale_date", "created_at")
    )
    remaining = credit.amount
    allocations = []
    for sale in sales:
        if remaining <= 0:
            break
        amount = min(remaining, sale.balance_due)
        allocations.append({
            "sale_id": str(sale.pk),
            "sale_number": sale.sale_number,
            "balance_before": str(sale.balance_due),
            "amount": str(amount),
            "balance_after": str(sale.balance_due - amount),
        })
        remaining -= amount
    return {
        "title": f"Apply {credit.customer.name}'s M-Pesa credit",
        "recommendation_category": "Money",
        "credit_id": str(credit.pk),
        "customer_id": str(credit.customer_id),
        "customer": credit.customer.name,
        "credit_before": str(credit.amount),
        "credit_after": str(remaining),
        "allocations": allocations,
        "item_count": len(allocations),
        "estimated_value": str(credit.amount - remaining),
        "summary": (
            f"Apply KES {credit.amount - remaining} to the oldest open credit sale(s) "
            f"for {credit.customer.name}."
        ),
    }


@transaction.atomic
def execute_allocate_customer_credit(business, params, context):
    credit = _get_scoped(CustomerMpesaCredit, business, "credit_id", params["credit_id"], "customer")
    preview = preview_allocate_customer_credit(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Customer credit changed after its preview; refresh and review it.")
    if not preview["allocations"]:
        raise ValueError("There are no open credit sales to allocate this payment to.")
    before_credit = credit.amount
    created = []
    for allocation in preview["allocations"]:
        sale = Sale.objects.select_for_update().get(
            business=business,
            pk=allocation["sale_id"],
        )
        if sale.balance_due != _as_decimal(allocation["balance_before"]):
            raise ValueError("A credit sale changed after its preview.")
        payment = Payment.objects.create(
            sale=sale,
            business=business,
            amount=_as_decimal(allocation["amount"]),
            payment_method="CREDIT",
            payment_status="COMPLETED",
            receipt_number=sale.sale_number,
            notes=f"Allocated from M-Pesa customer credit {credit.transaction.mpesa_receipt}.",
            created_by=context.get("actor") or context.get("approved_by"),
            metadata={"customer_mpesa_credit_id": str(credit.pk)},
        )
        sale.amount_paid += payment.amount
        sale.save()
        created.append({
            "payment_id": str(payment.pk),
            "sale_id": str(sale.pk),
            "sale_amount_paid": str(sale.amount_paid),
        })
    credit.amount = _as_decimal(preview["credit_after"])
    credit.save(update_fields=["amount"])
    return {
        "credit_before": str(before_credit),
        "credit_after": str(credit.amount),
        "payments": created,
        "measured_impact": {
            "allocated_amount": str(before_credit - credit.amount),
            "sale_count": len(created),
        },
    }


@transaction.atomic
def undo_allocate_customer_credit(business, before, after, params):
    credit = _get_scoped(CustomerMpesaCredit, business, "credit_id", params["credit_id"])
    if credit.amount != _as_decimal(after["credit_after"]):
        raise ValueError("Customer credit changed after allocation; it cannot be safely undone.")
    for entry in after["payments"]:
        sale = Sale.objects.select_for_update().get(business=business, pk=entry["sale_id"])
        if sale.amount_paid != _as_decimal(entry["sale_amount_paid"]):
            raise ValueError("A credit sale changed after allocation; it cannot be safely undone.")
    for entry in after["payments"]:
        sale = Sale.objects.select_for_update().get(business=business, pk=entry["sale_id"])
        payment = Payment.objects.get(business=business, pk=entry["payment_id"])
        sale.amount_paid -= payment.amount
        sale.save()
        payment.delete()
    credit.amount = _as_decimal(after["credit_before"])
    credit.save(update_fields=["amount"])
    return {"restored_credit": str(credit.amount), "removed_payment_count": len(after["payments"])}


def detect_uncategorized_expenses(business, now=None):
    expenses = Expense.objects.filter(
        business=business,
        category__isnull=True,
    ).order_by("expense_date", "created_at")
    return [{"expense_id": str(expense.pk)} for expense in expenses[:20]]


def _expense_category_evidence(business, expense):
    vendor = expense.vendor.strip().casefold()
    title = expense.title.strip().casefold()
    history = Expense.objects.filter(
        business=business,
        category__isnull=False,
    ).exclude(pk=expense.pk)
    if vendor:
        matches = list(
            history.filter(vendor__iexact=expense.vendor.strip())
            .values("category_id", "category__name")
        )
    else:
        matches = list(
            history.filter(title__iexact=expense.title.strip())
            .values("category_id", "category__name")
        )
    if not matches and title:
        matches = list(
            history.filter(title__iexact=expense.title.strip())
            .values("category_id", "category__name")
        )
    counts = Counter(row["category_id"] for row in matches)
    if not counts:
        return None, 0, 0
    category_id, count = counts.most_common(1)[0]
    return next(row["category__name"] for row in matches if row["category_id"] == category_id), len(matches), count


def preview_categorize_expense(business, params):
    expense = Expense.objects.filter(business=business, pk=params["expense_id"]).first()
    if not expense or expense.category_id:
        raise ValueError("This expense is no longer uncategorized.")
    category_name, history_count, top_count = _expense_category_evidence(business, expense)
    category = ExpenseCategory.objects.filter(
        business=business,
        name=category_name,
        is_active=True,
    ).first() if category_name else None
    confidence = top_count / history_count if history_count else 0
    high_confidence = bool(category and history_count >= 3 and confidence >= 0.9)
    preview = {
        "title": f"Categorize {expense.title}",
        "recommendation_category": "Expense",
        "expense_id": str(expense.pk),
        "vendor": expense.vendor,
        "amount": str(expense.amount),
        "category_id": str(category.pk) if category else None,
        "category": category.name if category else None,
        "history_count": history_count,
        "confidence": round(confidence, 3),
        "high_confidence": high_confidence,
        "item_count": 1,
        "estimated_value": "0",
        "summary": (
            f"Assign {expense.vendor} to {category.name} based on {history_count} matching expenses."
            if category else f"Review a category for {expense.vendor} ({expense.title})."
        ),
    }
    if not high_confidence:
        preview["force_suggest"] = True
        preview["autonomy_reason"] = (
            "Automatic expense categorization requires at least three repeated vendor records "
            "and at least 90% agreement on one category."
        )
    return preview


@transaction.atomic
def execute_categorize_expense(business, params, context):
    expense = _get_scoped(Expense, business, "expense_id", params["expense_id"])
    preview = preview_categorize_expense(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Expense history changed after its preview; refresh and review it.")
    if not preview["high_confidence"] or not preview["category_id"]:
        raise ValueError("The expense category is not supported by enough shop history.")
    expense.category = ExpenseCategory.objects.get(
        business=business,
        pk=preview["category_id"],
        is_active=True,
    )
    expense.save(update_fields=["category", "updated_at"])
    return {
        "expense_id": str(expense.pk),
        "category_id": str(expense.category_id),
        "category": expense.category.name,
        "measured_impact": {"categorized_expense_count": 1},
    }


@transaction.atomic
def undo_categorize_expense(business, before, after, params):
    expense = _get_scoped(Expense, business, "expense_id", params["expense_id"])
    if str(expense.category_id) != after["category_id"]:
        raise ValueError("The expense category changed after Autopilot assigned it.")
    expense.category = None
    expense.save(update_fields=["category", "updated_at"])
    return {"restored_expense_id": str(expense.pk), "category_id": None}


def detect_due_recurring_expenses(business, now=None):
    today = _local_now(business, now).date()
    schedules = RecurringExpense.objects.filter(
        business=business,
        is_active=True,
        next_due_date__lte=today,
    ).exclude(
        entries__recurring_due_date=F("next_due_date"),
    )
    return [{"schedule_id": str(schedule.pk)} for schedule in schedules[:20]]


def preview_recurring_expense(business, params):
    schedule = RecurringExpense.objects.filter(
        business=business,
        pk=params["schedule_id"],
        is_active=True,
    ).select_related("category").first()
    if not schedule:
        raise ValueError("This recurring expense is no longer active.")
    if Expense.objects.filter(
        business=business,
        recurring_schedule=schedule,
        recurring_due_date=schedule.next_due_date,
    ).exists():
        raise ValueError("This recurring expense occurrence has already been recorded.")
    return {
        "title": f"Recurring expense due: {schedule.title}",
        "recommendation_category": "Expense",
        "schedule_id": str(schedule.pk),
        "due_date": str(schedule.next_due_date),
        "category": schedule.category.name if schedule.category_id else None,
        "amount": str(schedule.amount),
        "vendor": schedule.vendor,
        "payment_method": schedule.payment_method,
        "item_count": 1,
        "estimated_value": str(schedule.amount),
        "summary": (
            f"Prepare {schedule.title} for KES {schedule.amount}; owner confirmation records "
            "the expense, but SmartBiz will not move money or mark it paid."
        ),
    }


def execute_recurring_expense(business, params, context):
    from expenses.services import confirm_recurring_expense

    preview = preview_recurring_expense(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Recurring expense data changed after its preview.")
    expense = confirm_recurring_expense(
        business=business,
        schedule_id=params["schedule_id"],
        actor=context.get("actor") or context.get("approved_by"),
        due_date=date.fromisoformat(preview["due_date"]),
    )
    return {
        "expense_id": str(expense.pk),
        "schedule_id": str(expense.recurring_schedule_id),
        "recurring_due_date": str(expense.recurring_due_date),
        "measured_impact": {"prepared_expense_count": 1},
    }


@transaction.atomic
def undo_recurring_expense(business, before, after, params):
    from expenses.services import undo_recurring_expense_confirmation

    return undo_recurring_expense_confirmation(
        business=business,
        schedule_id=params["schedule_id"],
        expense_id=after["expense_id"],
        previous_due_date=date.fromisoformat(before["due_date"]),
    )


def detect_reorder_parameter_products(business, now=None):
    local_date = _local_now(business, now).date()
    demand_product_ids = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=local_date - timedelta(days=27),
        sale__sale_date__date__lte=local_date,
    ).values_list("product_id", flat=True).distinct()
    products = Product.objects.filter(business=business, is_active=True).filter(
        Q(reorder_level=0)
        | Q(minimum_stock=0)
        | Q(maximum_stock__isnull=True)
    ).filter(pk__in=demand_product_ids)
    if local_date.day == 1:
        products = Product.objects.filter(
            business=business,
            is_active=True,
            pk__in=demand_product_ids,
        )
    return [{"product_id": str(product_id)} for product_id in products.values_list("id", flat=True)[:100]]


def _demand_parameters(business, product, as_of=None):
    as_of = as_of or timezone.localdate()
    start = as_of - timedelta(days=27)
    units = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=start,
        sale__sale_date__date__lte=as_of,
        product=product,
    ).aggregate(total=Sum("quantity"))["total"] or 0
    daily = Decimal(str(units)) / Decimal("28")
    supplier = RetailSupplier.objects.filter(
        business=business,
        is_active=True,
        name__iexact=product.supplier_name.strip(),
    ).first() if product.supplier_name else None
    lead = supplier.lead_time_days if supplier else 7
    lead_demand = int(
        (daily * Decimal(str(max(lead, 1)))).to_integral_value(rounding=ROUND_CEILING)
    )
    cover_demand = int(
        (daily * Decimal(str(max(lead, 1) + 14))).to_integral_value(rounding=ROUND_CEILING)
    )
    return {
        "daily_demand": str(daily),
        "lead_time_days": lead,
        "supplier_id": str(supplier.pk) if supplier else None,
        "suggested_reorder_level": max(1, lead_demand),
        "suggested_minimum_stock": lead_demand,
        "suggested_maximum_stock": max(lead_demand + 1, cover_demand),
        "history_units": int(units),
    }


def preview_reorder_parameters(business, params):
    product = Product.objects.filter(
        business=business,
        pk=params["product_id"],
        is_active=True,
    ).first()
    if not product:
        raise ValueError("Product is no longer active in this shop.")
    demand = _demand_parameters(business, product)
    proposed = {
        "reorder_level": demand["suggested_reorder_level"],
        "minimum_stock": demand["suggested_minimum_stock"],
        "maximum_stock": demand["suggested_maximum_stock"],
    }
    existing = {
        "reorder_level": product.reorder_level,
        "minimum_stock": product.minimum_stock,
        "maximum_stock": product.maximum_stock,
    }
    blanks = {
        "reorder_level": product.reorder_level == 0,
        "minimum_stock": product.minimum_stock == 0,
        "maximum_stock": product.maximum_stock is None,
    }
    changes = {
        key: {"before": existing[key], "after": proposed[key]}
        for key in existing
        if existing[key] != proposed[key] and (blanks[key] or demand["history_units"])
    }
    blank_only = bool(changes) and all(blanks[key] for key in changes)
    if not demand["history_units"]:
        changes = {}
        blank_only = False
    preview = {
        "title": f"Review stock levels for {product.name}",
        "recommendation_category": "Inventory",
        "product_id": str(product.pk),
        "product": product.name,
        "current": existing,
        "proposed": proposed,
        "changes": changes,
        "demand": demand,
        "autofill_only": blank_only,
        "item_count": len(changes),
        "estimated_value": "0",
        "summary": (
            f"Fill {len(changes)} blank stock-level value(s) for {product.name} from 28-day demand "
            "and supplier lead time."
            if blank_only else (
                f"Review monthly stock-level changes for {product.name}."
                if changes else f"No supported stock-level change is available for {product.name}."
            )
        ),
    }
    if changes and not blank_only:
        preview["force_suggest"] = True
        preview["autonomy_reason"] = "Changes to existing stock-level values require monthly human review."
    if not changes:
        preview["force_suggest"] = True
        preview["autonomy_reason"] = "Insufficient sales history or no stock-level changes are supported."
    return preview


@transaction.atomic
def execute_reorder_parameters(business, params, context):
    product = _get_scoped(Product, business, "product_id", params["product_id"])
    preview = preview_reorder_parameters(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Demand or stock-level data changed after its preview.")
    if not preview["autofill_only"]:
        raise ValueError("Only blank stock-level values can be filled automatically.")
    for field, change in preview["changes"].items():
        setattr(product, field, change["after"])
    product.save(update_fields=[*preview["changes"].keys(), "updated_at"])
    return {
        "product_id": str(product.pk),
        "updated": preview["changes"],
        "measured_impact": {"stock_parameters_filled": len(preview["changes"])},
    }


@transaction.atomic
def undo_reorder_parameters(business, before, after, params):
    product = _get_scoped(Product, business, "product_id", params["product_id"])
    changes = after["updated"]
    for field, change in changes.items():
        if getattr(product, field) != change["after"]:
            raise ValueError(f"{field} changed after Autopilot updated it.")
    for field, change in changes.items():
        setattr(product, field, change["before"])
    product.save(update_fields=[*changes.keys(), "updated_at"])
    return {"product_id": str(product.pk), "restored_fields": list(changes)}


def detect_reorder_drafts(business, now=None):
    preview = preview_reorder_purchase_order_drafts(business)
    changed = bool(preview["blocked_suppliers"])
    for order in preview["orders"]:
        existing = order.get("existing_draft_snapshot")
        if not existing:
            changed = True
            break
        expected_items = sorted(
            (
                item["product_id"],
                item["quantity"],
                item["unit_cost"],
            )
            for item in order["items"]
        )
        current_items = sorted(
            (
                item["product_id"],
                item["quantity"],
                item["unit_cost"],
            )
            for item in existing["items"]
        )
        if (
            expected_items != current_items
            or order["expected_date"] != existing["expected_date"]
            or order["total"] != existing["total"]
        ):
            changed = True
            break
    return [{}] if changed else []


def preview_reorder_drafts(business, params):
    preview = preview_reorder_purchase_order_drafts(
        business,
        product_ids=params.get("product_ids"),
    )
    result = {
        **preview,
        "title": "Draft consolidated supplier purchase orders",
        "recommendation_category": "Inventory",
        "summary": f"Prepare {preview['order_count']} consolidated supplier draft(s). Drafts are not sent or marked as ordered.",
    }
    if preview["blocked_suppliers"] and not preview["orders"]:
        result["force_suggest"] = True
        result["autonomy_reason"] = (
            "Supplier minimums cannot be met without exceeding the products' recent demand or maximum-stock limits."
        )
    return result


def execute_reorder_drafts(business, params, context):
    preview = context.get("expected_preview")
    expected_orders = {
        str(order["supplier_id"]): order.get("existing_draft_snapshot")
        for order in preview.get("orders", [])
        if order.get("existing_draft_snapshot")
    } if preview else {}
    orders = create_reorder_purchase_order_drafts(
        business,
        product_ids=params.get("product_ids"),
        created_by=context.get("actor") or context.get("approved_by"),
        expected_preview={
            key: preview[key]
            for key in ("orders", "blocked_suppliers", "order_count", "item_count", "total_value")
        } if preview is not None else None,
    )
    serialized = [serialize_reorder_purchase_order(order) for order in orders]
    previous_by_id = {
        snapshot["id"]: snapshot
        for snapshot in expected_orders.values()
    }
    created_orders = [
        order for order in serialized
        if order["id"] not in previous_by_id
    ]
    refreshed_orders = [
        {"before": previous_by_id[order["id"]], "after": order}
        for order in serialized
        if order["id"] in previous_by_id
    ]
    return {
        "orders": serialized,
        "created_orders": created_orders,
        "refreshed_orders": refreshed_orders,
        "order_count": len(serialized),
        "item_count": sum(len(order["items"]) for order in serialized),
        "total_value": str(sum((_as_decimal(order["total"]) for order in serialized), Decimal("0"))),
        "measured_impact": {
            "created_order_count": len(serialized),
            "created_item_count": sum(len(order["items"]) for order in serialized),
        },
    }


def undo_reorder_drafts(business, before, after, params):
    del before, params
    deleted = undo_reorder_purchase_order_drafts(
        business,
        after.get("created_orders", []),
    )
    restored = undo_refreshed_reorder_drafts(
        business,
        after.get("refreshed_orders", []),
    )
    return {**deleted, **restored}


def _cycle_count_targets(business):
    products = list(
        Product.objects.filter(business=business, is_active=True, current_stock__gte=0)
        .order_by("id")
    )
    if not products:
        return []
    high_value_count = max(1, math.ceil(len(products) * 0.2))
    high_value_ids = {
        str(product.pk)
        for product in sorted(
            products,
            key=lambda row: row.purchase_price * row.current_stock,
            reverse=True,
        )[:high_value_count]
    }
    recent_variances = (
        StockCountItem.objects.filter(
            stock_count__business=business,
            stock_count__status__in=["COMPLETED", "APPROVED"],
            stock_count__count_date__gte=timezone.localdate() - timedelta(days=90),
        )
        .exclude(difference=0)
        .values("product_id")
        .annotate(variance_count=Count("id"))
        .filter(variance_count__gte=2)
    )
    variance_ids = {str(row["product_id"]) for row in recent_variances}
    targets = [
        (product, "A-class stock value") if str(product.pk) in high_value_ids
        else (product, "Repeated stock-count variance")
        for product in products
        if str(product.pk) in high_value_ids or str(product.pk) in variance_ids
    ]
    return targets[:20]


def detect_cycle_counts(business, now=None):
    local_date = _local_now(business, now).date()
    if local_date.weekday() != 0:
        return []
    exists = StockCount.objects.filter(
        business=business,
        notes__contains="Autopilot weekly cycle count",
        count_date__gte=local_date - timedelta(days=6),
    ).exists()
    return [{}] if not exists and _cycle_count_targets(business) else []


def preview_cycle_count(business, params):
    del params
    targets = _cycle_count_targets(business)
    return {
        "title": "Prepare a focused weekly cycle count",
        "recommendation_category": "Inventory",
        "count_date": str(timezone.localdate()),
        "products": [
            {
                "product_id": str(product.pk),
                "product": product.name,
                "expected_quantity": product.current_stock,
                "reason": reason,
            }
            for product, reason in targets
        ],
        "item_count": len(targets),
        "estimated_value": "0",
        "summary": f"Prepare a count task for {len(targets)} A-class or high-variance product(s).",
    }


@transaction.atomic
def execute_cycle_count(business, params, context):
    del params
    preview = preview_cycle_count(business, {})
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Cycle-count targets changed after preparation.")
    if not preview["products"]:
        raise ValueError("There are no eligible cycle-count products.")
    count = StockCount.objects.create(
        business=business,
        status="DRAFT",
        created_by=context.get("actor") or context.get("approved_by"),
        notes="Autopilot weekly cycle count. Verify each physical quantity before completing.",
    )
    items = []
    for row in preview["products"]:
        product = Product.objects.select_for_update().get(
            business=business,
            pk=row["product_id"],
            is_active=True,
        )
        item = StockCountItem(
            stock_count=count,
            product=product,
            expected_quantity=product.current_stock,
            counted_quantity=product.current_stock,
            unit_cost=product.purchase_price,
            notes=row["reason"],
        )
        item.save()
        items.append(item)
    return {
        "stock_count_id": str(count.pk),
        "count_number": count.count_number,
        "product_ids": [str(item.product_id) for item in items],
        "item_count": len(items),
        "measured_impact": {"cycle_count_tasks_prepared": 1, "products_to_count": len(items)},
    }


@transaction.atomic
def undo_cycle_count(business, before, after, params):
    del before, params
    count = _get_scoped(StockCount, business, "stock_count_id", after["stock_count_id"])
    if count.status != "DRAFT":
        raise ValueError("The cycle-count task was started or completed and can no longer be undone.")
    if set(count.items.values_list("product_id", flat=True)) != {
        UUID(product_id) for product_id in after["product_ids"]
    }:
        raise ValueError("The cycle-count task contents changed after preparation.")
    count.delete()
    return {"deleted_stock_count_id": after["stock_count_id"]}


def detect_count_variances(business, now=None):
    counts = StockCount.objects.filter(
        business=business,
        status="IN_PROGRESS",
        items__difference__gt=0,
    ) | StockCount.objects.filter(
        business=business,
        status="IN_PROGRESS",
        items__difference__lt=0,
    )
    return [{"stock_count_id": str(row.pk)} for row in counts.distinct()[:20]]


def preview_count_variance(business, params):
    count = StockCount.objects.filter(
        business=business,
        pk=params["stock_count_id"],
        status="IN_PROGRESS",
    ).first()
    if not count:
        raise ValueError("This stock count is not awaiting variance review.")
    variances = [
        {
            "product_id": str(item.product_id),
            "product": item.product.name,
            "expected": item.expected_quantity,
            "counted": item.counted_quantity,
            "difference": item.difference,
            "value_difference": str(item.difference_value),
        }
        for item in count.items.select_related("product").exclude(difference=0).order_by("product__name")
    ]
    if not variances:
        raise ValueError("This stock count has no variance adjustments to approve.")
    return {
        "title": f"Review stock-count variances for {count.count_number}",
        "recommendation_category": "Inventory",
        "stock_count_id": str(count.pk),
        "count_number": count.count_number,
        "variances": variances,
        "item_count": len(variances),
        "estimated_value": str(sum((_as_decimal(row["value_difference"]) for row in variances), Decimal("0"))),
        "summary": f"Manager approval is required to apply {len(variances)} stock-count adjustment(s).",
    }


def execute_count_variance(business, params, context):
    from inventory.services import complete_stock_count

    preview = preview_count_variance(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Stock-count variances changed after the approval preview.")
    actor = context.get("approved_by") or context.get("actor")
    if actor is None or (actor.role not in {"OWNER", "MANAGER"} and not actor.is_superuser):
        raise PermissionError("A manager or owner must approve stock-count adjustments.")
    count = complete_stock_count(
        business=business,
        stock_count_id=params["stock_count_id"],
        actor=actor,
    )
    return {
        "stock_count_id": str(count.pk),
        "count_number": count.count_number,
        "adjustment_ids": list(
            InventoryTransaction.objects.filter(
                business=business,
                reference_number=count.count_number,
                transaction_type="ADJUSTMENT",
            ).values_list("id", flat=True)
        ),
        "variances": preview["variances"],
        "measured_impact": {"adjusted_product_count": len(preview["variances"])},
    }


def undo_count_variance(business, before, after, params):
    from inventory.services import undo_stock_count_completion

    return undo_stock_count_completion(
        business=business,
        stock_count_id=params["stock_count_id"],
        adjustment_ids=after["adjustment_ids"],
        preview=before,
    )


def _business_closing_time(business):
    preference_time = (business.preferences or {}).get("closing_time")
    if preference_time:
        try:
            return time.fromisoformat(preference_time)
        except (TypeError, ValueError):
            pass
    branch = business.branches.filter(is_active=True).first()
    if branch and isinstance(branch.operating_hours, dict):
        closing = branch.operating_hours.get("close") or branch.operating_hours.get("closing")
        if closing:
            try:
                return time.fromisoformat(closing)
            except (TypeError, ValueError):
                pass
    return time(20, 0)


def detect_end_of_day_close(business, now=None):
    current = _local_now(business, now)
    if current.time() < _business_closing_time(business):
        return []
    if AIInsight.objects.filter(
        business=business,
        dedupe_key=f"autopilot-eod-close:{current.date().isoformat()}",
    ).exists():
        return []
    return [{"close_date": current.date().isoformat()}]


def preview_end_of_day_close(business, params):
    close_date = date.fromisoformat(params["close_date"])
    sales = Sale.objects.filter(
        business=business,
        order_status="COMPLETED",
        sale_date__date=close_date,
    ).exclude(payment_status="REFUNDED")
    sales_total = sales.aggregate(total=Sum("total"))["total"] or Decimal("0")
    payment_rows = Payment.objects.filter(
        business=business,
        payment_status="COMPLETED",
        payment_date__date=close_date,
    ).values("payment_method").annotate(total=Sum("amount"))
    payments = {row["payment_method"]: row["total"] or Decimal("0") for row in payment_rows}
    legacy_rows = (
        sales.filter(payment_method__in=["CASH", "M-PESA"])
        .exclude(payments__payment_status="COMPLETED")
        .values("payment_method")
        .annotate(total=Sum("amount_paid"))
    )
    for row in legacy_rows:
        payments[row["payment_method"]] = payments.get(
            row["payment_method"], Decimal("0")
        ) + (row["total"] or Decimal("0"))
    refunds = Return.objects.filter(
        business=business,
        status="PROCESSED",
        return_date__date=close_date,
    ).aggregate(total=Sum("refund_amount"))["total"] or Decimal("0")
    expenses = Expense.objects.filter(
        business=business,
        expense_date=close_date,
    ).aggregate(total=Sum("amount"), count=Count("id"))
    credit = sales.filter(payment_method="CREDIT").aggregate(
        outstanding=Sum("balance_due"),
        total=Sum("total"),
    )
    drawer_data = []
    from retail.views import _drawer_breakdown

    for drawer in CashDrawerSession.objects.filter(
        business=business,
        opened_at__date=close_date,
    ).select_related("branch", "opened_by"):
        drawer_data.append({
            "drawer_id": str(drawer.pk),
            "expected": str(_drawer_breakdown(drawer)["expected"]),
            "counted": str(drawer.counted_balance) if drawer.counted_balance is not None else None,
            "variance": str(drawer.variance) if drawer.variance is not None else None,
        })
    expected_cash = sum(
        (_as_decimal(row["expected"]) for row in drawer_data),
        Decimal("0"),
    ) if drawer_data else payments.get("CASH", Decimal("0"))
    return {
        "title": f"End-of-day cash-up · {close_date.isoformat()}",
        "recommendation_category": "Money",
        "close_date": close_date.isoformat(),
        "sale_count": sales.count(),
        "sales_total": str(sales_total),
        "cash_received": str(payments.get("CASH", Decimal("0"))),
        "expected_cash": str(expected_cash),
        "mpesa_received": str(payments.get("M-PESA", Decimal("0"))),
        "other_received": str(sum(
            (amount for method, amount in payments.items() if method not in {"CASH", "M-PESA", "CREDIT"}),
            Decimal("0"),
        )),
        "credit_sales": str(credit["total"] or Decimal("0")),
        "credit_outstanding": str(credit["outstanding"] or Decimal("0")),
        "refunds": str(refunds),
        "expenses": str(expenses["total"] or Decimal("0")),
        "expense_count": expenses["count"] or 0,
        "drawers": drawer_data,
        "estimated_value": "0",
        "item_count": 1,
        "summary": (
            f"{sales.count()} sale(s), KES {sales_total} recorded sales, "
            f"KES {expected_cash} expected cash "
            f"({payments.get('CASH', Decimal('0'))} cash received), "
            f"KES {payments.get('M-PESA', Decimal('0'))} M-Pesa, "
            f"KES {credit['outstanding'] or Decimal('0')} outstanding credit, "
            f"KES {refunds} refunds and KES {expenses['total'] or Decimal('0')} expenses."
        ),
    }


@transaction.atomic
def execute_end_of_day_close(business, params, context):
    preview = preview_end_of_day_close(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Today's sales, payment, or expense data changed after the cash-up preview.")
    existing = AIInsight.objects.filter(
        business=business,
        dedupe_key=f"autopilot-eod-close:{preview['close_date']}",
    ).first()
    if existing:
        raise ValueError("An end-of-day cash-up is already prepared for this date.")
    sale_items = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date=preview["close_date"],
    )
    cogs = sale_items.aggregate(total=Sum(F("quantity") * F("cost_price")))["total"] or Decimal("0")
    has_missing_costs = not sale_items.exists() or sale_items.filter(cost_price__lte=0).exists()
    variance_reasons = []
    for drawer in preview["drawers"]:
        if drawer["variance"] and _as_decimal(drawer["variance"]) != 0:
            variance_reasons.append("Recorded drawer variance needs a cashier note; no cause is assumed.")
    insight = AIInsight.objects.create(
        business=business,
        insight_type="EXPENSE",
        source="RULE",
        title=preview["title"],
        observation=preview["summary"],
        interpretation=(
            f"Recorded gross profit estimate: KES {_as_decimal(preview['sales_total']) - cogs}."
            if not has_missing_costs
            else "Gross profit is not estimated because one or more sale-item costs are missing."
        ),
        recommendation="Compare the cash-up with physical cash and M-Pesa statements before closing.",
        period_start=date.fromisoformat(preview["close_date"]),
        period_end=date.fromisoformat(preview["close_date"]),
        transaction_count=preview["sale_count"],
        data_as_of=timezone.now(),
        limitations="Figures use recorded SmartBiz sales, payments, returns, expenses, and drawer sessions.",
        metadata={
            **preview,
            "likely_variance_reasons": variance_reasons,
            "gross_profit_estimate": None if has_missing_costs else str(_as_decimal(preview["sales_total"]) - cogs),
            "costs_complete": not has_missing_costs,
        },
        insight_kind="autopilot_cashup",
        source_model="autopilot.retail_actions.v1",
        dedupe_key=f"autopilot-eod-close:{preview['close_date']}",
        status="active",
        delivery_band="notable",
    )
    return {
        "insight_id": str(insight.pk),
        "close_date": preview["close_date"],
        "summary": preview["summary"],
        "measured_impact": {"cashup_prepared": 1},
    }


@transaction.atomic
def undo_end_of_day_close(business, before, after, params):
    del before, params
    try:
        insight = AIInsight.objects.get(
            business=business,
            pk=after["insight_id"],
            insight_kind="autopilot_cashup",
        )
    except AIInsight.DoesNotExist as error:
        raise ValueError("The prepared cash-up no longer exists.") from error
    insight.delete()
    return {"deleted_cashup_id": after["insight_id"]}


def detect_payment_reminders(business, now=None):
    from ai_engine.autopilot import _quiet_hours_active

    now = now or timezone.now()
    if _quiet_hours_active(business, now):
        return []
    today = _local_now(business, now).date()
    dues = RetailCreditDue.objects.filter(
        business=business,
        due_date__lt=today,
        sale__balance_due__gt=0,
        sale__customer__message_consent=True,
        sale__customer__is_active=True,
    ).exclude(sale__customer__phone="")
    due_ids = []
    for due in dues.select_related("sale__customer")[:100]:
        if AIInsight.objects.filter(
            business=business,
            dedupe_key=f"autopilot-payment-reminder:{due.pk}",
        ).exists():
            continue
        if due.promised_to_pay_date and due.promised_to_pay_date >= today:
            continue
        due_ids.append({"credit_due_id": str(due.pk)})
    return due_ids[:20]


def _wa_phone(phone):
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("0"):
        digits = "254" + digits[1:]
    elif digits.startswith("7") or digits.startswith("1"):
        digits = "254" + digits
    return digits


def preview_payment_reminder(business, params):
    due = RetailCreditDue.objects.filter(
        business=business,
        pk=params["credit_due_id"],
        sale__business=business,
        sale__customer__message_consent=True,
        sale__customer__is_active=True,
    ).select_related("sale__customer").first()
    if not due or not due.sale.customer.phone:
        raise ValueError("This customer is not eligible for a payment reminder.")
    today = _local_now(business).date()
    if due.promised_to_pay_date and due.promised_to_pay_date >= today:
        raise ValueError("The customer has promised to pay later; wait until that date has passed.")
    if not due.due_date or due.due_date >= today:
        raise ValueError("This credit is not overdue.")
    customer = due.sale.customer
    amount = due.sale.balance_due
    if customer.preferred_language == "sw":
        message = (
            f"Hujambo {customer.name.split()[0]}, kumbusho la kirafiki: "
            f"salio lako la KES {amount} lilikuwa linastahili kulipwa tarehe {due.due_date}. "
            "Tafadhali wasiliana nasi ukihitaji msaada. Asante."
        )
    else:
        message = (
            f"Hello {customer.name.split()[0]}, a friendly reminder that your KES {amount} "
            f"balance was due on {due.due_date}. Please contact us if you need help. Thank you."
        )
    phone = _wa_phone(customer.phone)
    if len(phone) < 10:
        raise ValueError("The customer's phone number is not valid for a WhatsApp link.")
    wa_link = f"https://wa.me/{phone}?{urlencode({'text': message})}"
    return {
        "title": f"Payment reminder for {customer.name}",
        "recommendation_category": "Customers",
        "credit_due_id": str(due.pk),
        "customer_id": str(customer.pk),
        "customer": customer.name,
        "amount": str(amount),
        "due_date": str(due.due_date),
        "language": customer.preferred_language,
        "message": message,
        "wa_link": wa_link,
        "consent_recorded": customer.message_consent,
        "item_count": 1,
        "estimated_value": "0",
        "summary": (
            f"Prepare a {customer.get_preferred_language_display()} reminder for {customer.name}. "
            "After owner approval, open WhatsApp to send it from the owner's own account."
        ),
    }


@transaction.atomic
def execute_payment_reminder(business, params, context):
    preview = preview_payment_reminder(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Reminder details changed after approval; refresh and review it.")
    insight = AIInsight.objects.create(
        business=business,
        insight_type="CUSTOMER",
        source="RULE",
        title=preview["title"],
        observation=preview["summary"],
        recommendation=preview["message"],
        data_as_of=timezone.now(),
        metadata={
            "customer_id": preview["customer_id"],
            "wa_link": preview["wa_link"],
            "consent_recorded": True,
            "delivery": "owner_whatsapp_link",
        },
        insight_kind="customer_payment_reminder",
        source_model="autopilot.retail_actions.v1",
        dedupe_key=f"autopilot-payment-reminder:{preview['credit_due_id']}",
        status="active",
        delivery_band="notable",
    )
    return {
        "insight_id": str(insight.pk),
        "wa_link": preview["wa_link"],
        "message": preview["message"],
        "delivery": "owner_whatsapp_link",
        "measured_impact": {"consented_reminder_prepared": 1},
    }


@transaction.atomic
def undo_payment_reminder(business, before, after, params):
    del before, params
    try:
        insight = AIInsight.objects.get(
            business=business,
            pk=after["insight_id"],
            insight_kind="customer_payment_reminder",
        )
    except AIInsight.DoesNotExist as error:
        raise ValueError("The prepared payment reminder no longer exists.") from error
    insight.delete()
    return {"deleted_reminder_id": after["insight_id"]}


def detect_data_hygiene(business, now=None):
    products = Product.objects.filter(business=business, is_active=True).order_by("name")
    candidates = []
    for product in products.iterator():
        metadata = product.metadata if isinstance(product.metadata, dict) else {}
        brand = str(metadata.get("brand", "")).strip()
        duplicate = Product.objects.filter(
            business=business,
            is_active=True,
            name__iexact=product.name,
            unit=product.unit,
        ).exclude(pk=product.pk).exists()
        issues = (
            not product.barcode
            or product.purchase_price <= 0
            or product.selling_price <= 0
            or product.category_id is None
            or product.current_stock < 0
            or duplicate
        )
        if issues or (brand and product.category_id is None):
            candidates.append({"product_id": str(product.pk)})
        if len(candidates) >= 50:
            break
    return candidates


def _brand_category(business, product):
    metadata = product.metadata if isinstance(product.metadata, dict) else {}
    brand = str(metadata.get("brand", "")).strip()
    if not brand:
        return None, 0
    products = Product.objects.filter(
        business=business,
        is_active=True,
        category__isnull=False,
    ).exclude(pk=product.pk)
    matches = [
        row for row in products.only("category_id", "metadata")
        if isinstance(row.metadata, dict)
        and str(row.metadata.get("brand", "")).strip().casefold() == brand.casefold()
    ]
    category_ids = {row.category_id for row in matches}
    if len(matches) < 3 or len(category_ids) != 1:
        return None, len(matches)
    return matches[0].category_id, len(matches)


def preview_data_hygiene(business, params):
    product = Product.objects.filter(
        business=business,
        pk=params["product_id"],
        is_active=True,
    ).first()
    if not product:
        raise ValueError("Product is no longer active in this shop.")
    category_id, brand_history = _brand_category(business, product) if not product.category_id else (None, 0)
    duplicate = Product.objects.filter(
        business=business,
        is_active=True,
        name__iexact=product.name,
        unit=product.unit,
    ).exclude(pk=product.pk).first()
    issues = []
    if not product.barcode:
        issues.append("Barcode is missing; identify and record the correct product barcode.")
    if product.purchase_price <= 0:
        issues.append("Cost price is missing; confirm it with a supplier record.")
    if product.selling_price <= 0:
        issues.append("Selling price is missing; confirm it with the owner.")
    if product.category_id is None and category_id is None:
        issues.append("Category is missing and brand history is not conclusive.")
    if product.current_stock < 0:
        issues.append("Stock is negative; reconcile recent inventory movements.")
    if duplicate:
        issues.append(f"Possible duplicate of {duplicate.name} ({duplicate.sku}); review before merging.")
    auto_safe = bool(category_id and product.category_id is None)
    return {
        "title": f"Data hygiene: {product.name}",
        "recommendation_category": "Inventory",
        "product_id": str(product.pk),
        "product": product.name,
        "category_before": str(product.category_id) if product.category_id else None,
        "category_after": str(category_id) if category_id else None,
        "brand_history_count": brand_history,
        "issues": issues,
        "item_count": 1,
        "estimated_value": "0",
        "auto_safe": auto_safe,
        "summary": (
            f"Fill the blank category for {product.name} from consistent brand history."
            if auto_safe else ("; ".join(issues) or "No safe catalog correction is available.")
        ),
        **({} if auto_safe else {
            "force_suggest": True,
            "autonomy_reason": "Only a blank category supported by at least three consistent brand records can be filled automatically.",
        }),
    }


@transaction.atomic
def execute_data_hygiene(business, params, context):
    product = _get_scoped(Product, business, "product_id", params["product_id"])
    preview = preview_data_hygiene(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Product data or brand history changed after its preview.")
    if not preview["auto_safe"]:
        raise ValueError("This catalog issue is not safe for automatic correction.")
    product.category_id = preview["category_after"]
    product.save(update_fields=["category", "updated_at"])
    return {
        "product_id": str(product.pk),
        "category_before": preview["category_before"],
        "category_after": preview["category_after"],
        "measured_impact": {"safe_category_fills": 1},
    }


@transaction.atomic
def undo_data_hygiene(business, before, after, params):
    product = _get_scoped(Product, business, "product_id", params["product_id"])
    if str(product.category_id) != after["category_after"]:
        raise ValueError("The product category changed after Autopilot filled it.")
    product.category_id = after["category_before"]
    product.save(update_fields=["category", "updated_at"])
    return {"restored_product_id": str(product.pk), "category_id": after["category_before"]}


def detect_held_intake_nudges(business, now=None):
    now = now or timezone.now()
    cutoff = now - timedelta(hours=24)
    items = HeldIntakeItem.objects.filter(
        business=business,
        status="HELD",
        held_at__lte=cutoff,
        last_notified_at__isnull=True,
    ).order_by("held_at")
    return [{"held_item_id": str(item.pk)} for item in items[:20]]


@transaction.atomic
def record_held_intake_item(*, business, summary, source_key="", held_at=None):
    summary = str(summary).strip()
    if not summary:
        raise ValueError("A held intake summary is required.")
    if len(summary) > 500:
        raise ValueError("Held intake summaries must be 500 characters or fewer.")
    defaults = {"summary": summary, "held_at": held_at or timezone.now(), "status": "HELD"}
    if source_key:
        item, _created = HeldIntakeItem.objects.get_or_create(
            business=business,
            source_key=source_key[:120],
            defaults=defaults,
        )
        return item
    return HeldIntakeItem.objects.create(
        business=business,
        source_key="",
        **defaults,
    )


def preview_held_intake_nudge(business, params):
    item = HeldIntakeItem.objects.filter(
        business=business,
        pk=params["held_item_id"],
        status="HELD",
    ).first()
    if not item or item.held_at > timezone.now() - timedelta(hours=24):
        raise ValueError("This held intake item has not waited for 24 hours.")
    return {
        "title": "WhatsApp intake is waiting",
        "recommendation_category": "Customers",
        "held_item_id": str(item.pk),
        "source_key": item.source_key,
        "summary": item.summary,
        "held_at": item.held_at.isoformat(),
        "item_count": 1,
        "estimated_value": "0",
        "summary_text": f"A held WhatsApp intake item has waited over 24 hours: {item.summary}",
    }


@transaction.atomic
def execute_held_intake_nudge(business, params, context):
    item = _get_scoped(HeldIntakeItem, business, "held_item_id", params["held_item_id"])
    preview = preview_held_intake_nudge(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Held intake item changed after its preview.")
    insight = AIInsight.objects.create(
        business=business,
        insight_type="CUSTOMER",
        source="RULE",
        title=preview["title"],
        observation=preview["summary_text"],
        recommendation="Review and process the item in the connected intake workflow.",
        data_as_of=timezone.now(),
        metadata={"held_item_id": str(item.pk), "source_key": item.source_key},
        insight_kind="held_intake_nudge",
        source_model="autopilot.retail_actions.v1",
        dedupe_key=f"held-intake-nudge:{item.pk}",
        status="active",
        delivery_band="notable",
    )
    previous_notified_at = item.last_notified_at
    item.last_notified_at = timezone.now()
    item.save(update_fields=["last_notified_at"])
    return {
        "insight_id": str(insight.pk),
        "held_item_id": str(item.pk),
        "previous_notified_at": previous_notified_at.isoformat() if previous_notified_at else None,
        "measured_impact": {"owner_nudges_created": 1},
    }


@transaction.atomic
def undo_held_intake_nudge(business, before, after, params):
    item = _get_scoped(HeldIntakeItem, business, "held_item_id", params["held_item_id"])
    insight = AIInsight.objects.get(
        business=business,
        pk=after["insight_id"],
        insight_kind="held_intake_nudge",
    )
    item.last_notified_at = (
        datetime.fromisoformat(after["previous_notified_at"])
        if after["previous_notified_at"] else None
    )
    item.save(update_fields=["last_notified_at"])
    insight.delete()
    return {"restored_held_item_id": str(item.pk)}


def detect_digests(business, now=None):
    current = _local_now(business, now)
    requested = []
    if current.time() >= _business_closing_time(business):
        requested.append({"period": "daily", "period_end": current.date().isoformat()})
    if current.weekday() == 6 and current.time() >= _business_closing_time(business):
        requested.append({"period": "weekly", "period_end": current.date().isoformat()})
    result = []
    for params in requested:
        start = (
            current.date()
            if params["period"] == "daily"
            else current.date() - timedelta(days=6)
        )
        params["period_start"] = start.isoformat()
        dedupe = f"autopilot-digest:{params['period']}:{params['period_end']}"
        if not AIInsight.objects.filter(business=business, dedupe_key=dedupe).exists():
            result.append(params)
    return result


def preview_digest(business, params):
    start = date.fromisoformat(params["period_start"])
    end = date.fromisoformat(params["period_end"])
    sales = Sale.objects.filter(
        business=business,
        order_status="COMPLETED",
        sale_date__date__gte=start,
        sale_date__date__lte=end,
    ).exclude(payment_status="REFUNDED")
    totals = sales.aggregate(revenue=Sum("total"), count=Count("id"))
    top_products = list(
        SaleItem.objects.filter(
            sale__business=business,
            sale__order_status="COMPLETED",
            sale__sale_date__date__gte=start,
            sale__sale_date__date__lte=end,
        )
        .values("product__name")
        .annotate(units=Sum("quantity"), revenue=Sum("total"))
        .order_by("-revenue")[:3]
    )
    expenses = Expense.objects.filter(
        business=business,
        expense_date__gte=start,
        expense_date__lte=end,
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
    low_stock = list(
        Product.objects.filter(
            business=business,
            is_active=True,
            current_stock__lte=F("reorder_level"),
        ).values_list("name", flat=True)[:5]
    )
    label = "Daily" if params["period"] == "daily" else "Weekly"
    return {
        "title": f"{label} shop digest · {end.isoformat()}",
        "recommendation_category": "Sales",
        "period": params["period"],
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "sales_count": totals["count"] or 0,
        "sales_total": str(totals["revenue"] or Decimal("0")),
        "expenses_total": str(expenses),
        "top_products": [
            {"product": row["product__name"], "units": int(row["units"] or 0), "revenue": str(row["revenue"] or 0)}
            for row in top_products
        ],
        "low_stock_products": low_stock,
        "estimated_value": "0",
        "item_count": 1,
        "summary": (
            f"{label} digest: {totals['count'] or 0} completed sales, "
            f"KES {totals['revenue'] or 0} revenue, KES {expenses} expenses."
        ),
    }


@transaction.atomic
def execute_digest(business, params, context):
    preview = preview_digest(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Digest data changed after its preview; refresh and review it.")
    dedupe = f"autopilot-digest:{params['period']}:{params['period_end']}"
    if AIInsight.objects.filter(business=business, dedupe_key=dedupe).exists():
        raise ValueError("This digest was already created.")
    insight = AIInsight.objects.create(
        business=business,
        insight_type="SALES",
        source="RULE",
        title=preview["title"],
        observation=preview["summary"],
        recommendation="Review the linked sales and stock records before changing prices or replenishment.",
        period_start=date.fromisoformat(preview["period_start"]),
        period_end=date.fromisoformat(preview["period_end"]),
        transaction_count=preview["sales_count"],
        data_as_of=timezone.now(),
        limitations="Digest values are calculated from recorded transactions and current stock only.",
        metadata=preview,
        insight_kind="autopilot_digest",
        source_model="autopilot.retail_actions.v1",
        dedupe_key=dedupe,
        status="active",
        delivery_band="background",
    )
    notification_settings = BusinessSettings.objects.filter(business=business).first()
    email_status = "disabled"
    if (
        notification_settings
        and notification_settings.email_notifications
        and notification_settings.alert_weekly_summary
        and params["period"] == "weekly"
    ):
        if business.email:
            delivery = InsightDelivery.objects.create(
                insight=insight,
                business=business,
                channel="EMAIL",
                status="PENDING",
            )
            sent = send_mail(
                insight.title,
                insight.observation,
                getattr(django_settings, "DEFAULT_FROM_EMAIL", None),
                [business.email],
                fail_silently=False,
            )
            delivery.status = "SENT" if sent else "FAILED"
            delivery.sent_at = timezone.now() if sent else None
            delivery.error_message = "" if sent else "The email backend did not accept the digest."
            delivery.save(update_fields=["status", "sent_at", "error_message"])
            email_status = delivery.status.lower()
        else:
            InsightDelivery.objects.create(
                insight=insight,
                business=business,
                channel="EMAIL",
                status="SKIPPED",
                error_message="Business email address is missing.",
            )
            email_status = "skipped"
    return {
        "insight_id": str(insight.pk),
        "period": params["period"],
        "email_status": email_status,
        "summary": preview["summary"],
        "measured_impact": {"digests_created": 1},
    }


@transaction.atomic
def undo_digest(business, before, after, params):
    del before, params
    insight = AIInsight.objects.filter(
        business=business,
        pk=after["insight_id"],
        insight_kind="autopilot_digest",
    ).first()
    if not insight:
        raise ValueError("This in-app digest no longer exists.")
    email_was_sent = insight.deliveries.filter(channel="EMAIL", status="SENT").exists()
    insight.status = "dismissed"
    insight.save(update_fields=["status"])
    return {
        "removed_in_app_digest": True,
        "email_can_be_recalled": False if email_was_sent else None,
    }


def detect_clearance_products(business, now=None):
    now = now or timezone.now()
    cutoff = _local_now(business, now).date() - timedelta(days=90)
    recently_sold_ids = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=cutoff,
    ).values_list("product_id", flat=True).distinct()
    products = Product.objects.filter(
        business=business,
        is_active=True,
        current_stock__gt=0,
        purchase_price__gt=0,
        selling_price__gt=0,
        created_at__date__lte=cutoff,
    ).exclude(pk__in=recently_sold_ids)
    return [{"product_id": str(product.pk)} for product in products.order_by("-current_stock")[:20]]


def preview_clearance_proposal(business, params):
    product = Product.objects.filter(
        business=business,
        pk=params["product_id"],
        is_active=True,
    ).first()
    if not product or product.current_stock <= 0:
        raise ValueError("This product is no longer eligible for a clearance review.")
    cutoff = timezone.localdate() - timedelta(days=90)
    if SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=cutoff,
        product=product,
    ).exists():
        raise ValueError("This product sold in the last 90 days and is not currently dead stock.")
    margin_floor = product.purchase_price * Decimal("1.05")
    proposed = max(margin_floor, product.selling_price * Decimal("0.90"))
    return {
        "title": f"Review clearance for {product.name}",
        "recommendation_category": "Inventory",
        "product_id": str(product.pk),
        "product": product.name,
        "stock": product.current_stock,
        "cost_price": str(product.purchase_price),
        "current_price": str(product.selling_price),
        "suggested_review_price": str(proposed.quantize(Decimal("0.01"))),
        "estimated_value": "0",
        "item_count": 1,
        "summary": (
            f"{product.name} has had no recorded sales in 90 days. Review a possible price of "
            f"KES {proposed.quantize(Decimal('0.01'))}; no price or stock will be changed."
        ),
        "force_suggest": True,
        "autonomy_reason": "Clearance is a high-risk price decision and remains Suggest-only.",
    }


def execute_clearance_proposal(business, params, context):
    preview = preview_clearance_proposal(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("Dead-stock data changed after its preview.")
    insight = AIInsight.objects.create(
        business=business,
        insight_type="PRODUCT",
        source="RULE",
        title=preview["title"],
        observation=preview["summary"],
        recommendation="Compare the suggested floor with current supplier cost and owner-approved margins.",
        data_as_of=timezone.now(),
        related_entity_id=preview["product_id"],
        metadata=preview,
        insight_kind="clearance_proposal",
        source_model="autopilot.retail_actions.v1",
        status="active",
        delivery_band="background",
    )
    return {
        "insight_id": str(insight.pk),
        "product_id": preview["product_id"],
        "measured_impact": {"clearance_proposals_created": 1},
    }


@transaction.atomic
def undo_clearance_proposal(business, before, after, params):
    del before, params
    insight = AIInsight.objects.filter(
        business=business,
        pk=after["insight_id"],
        insight_kind="clearance_proposal",
    ).first()
    if not insight:
        raise ValueError("The clearance proposal no longer exists.")
    insight.delete()
    return {"deleted_proposal_id": after["insight_id"]}


def _limits(count=10, action="50000", day="200000", bulk=1):
    return ActionLimits(
        max_per_day=count,
        max_value_per_action=Decimal(action),
        max_value_per_day=Decimal(day),
        max_items_per_bulk_change=bulk,
    )


def _definition(
    *,
    key,
    description,
    properties,
    risk,
    reversible,
    undo,
    default,
    maximum="AUTO",
    detector,
    dry_run,
    executor,
    validator=None,
    auto_condition=None,
    approvers=_APPROVERS,
    readiness=40,
    history=14,
    limits=None,
    minutes=3,
    financial=False,
    requires_approval=False,
):
    return ActionDefinition(
        key=key,
        description=description,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
        risk=risk,
        reversible=reversible,
        undo_handler=undo,
        allowed_request_roles=_OWNER_MANAGER,
        allowed_approver_roles=approvers,
        minimum_readiness=readiness,
        minimum_history_days=history,
        default_autonomy=default,
        limits=limits or _limits(),
        dry_run=dry_run,
        executor=executor,
        value_from_preview=_value,
        estimated_minutes_saved=minutes,
        financial=financial,
        detector=detector,
        auto_condition=auto_condition,
        maximum_autonomy=maximum,
        requires_explicit_approval=requires_approval,
        param_validator=validator,
    )


def retail_action_definitions():
    uuid_prop = {"type": "string", "format": "uuid"}
    return {
        "payments.match_unmatched_mpesa": _definition(
            key="payments.match_unmatched_mpesa",
            description="Match an unmatched M-Pesa payment only when one exact recent sale is safe.",
            properties={"transaction_id": uuid_prop},
            risk="medium",
            reversible=True,
            undo=undo_match_mpesa,
            default="SUGGEST",
            detector=detect_unmatched_mpesa,
            dry_run=preview_match_mpesa,
            executor=execute_match_mpesa,
            validator=_id_validator("transaction_id"),
            auto_condition=lambda preview: bool(preview.get("auto_safe")),
            readiness=0,
            history=0,
            limits=_limits(20, "50000", "200000"),
            minutes=4,
            financial=True,
        ),
        "payments.allocate_customer_credit": _definition(
            key="payments.allocate_customer_credit",
            description="Apply M-Pesa customer credit to the oldest open credit sales.",
            properties={"credit_id": uuid_prop},
            risk="low",
            reversible=True,
            undo=undo_allocate_customer_credit,
            default="AUTO",
            detector=detect_customer_credits,
            dry_run=preview_allocate_customer_credit,
            executor=execute_allocate_customer_credit,
            validator=_id_validator("credit_id"),
            readiness=40,
            limits=_limits(20, "100000", "250000"),
            minutes=5,
            financial=True,
        ),
        "expenses.categorize": _definition(
            key="expenses.categorize",
            description="Categorize expenses from this shop's repeated vendor history.",
            properties={"expense_id": uuid_prop},
            risk="low",
            reversible=True,
            undo=undo_categorize_expense,
            default="AUTO",
            detector=detect_uncategorized_expenses,
            dry_run=preview_categorize_expense,
            executor=execute_categorize_expense,
            validator=_id_validator("expense_id"),
            auto_condition=lambda preview: bool(preview.get("high_confidence")),
            readiness=30,
            limits=_limits(20, "0", "0"),
            minutes=2,
            financial=True,
        ),
        "expenses.record_assistant_expense": _definition(
            key="expenses.record_assistant_expense",
            description="Record an expense entry after authorized confirmation; never moves money.",
            properties={
                "title": {"type": "string", "maxLength": 200},
                "amount": {"type": "string"},
                "expense_date": {"type": "string", "format": "date"},
                "payment_method": {
                    "type": "string",
                    "enum": ["CASH", "M-PESA", "BANK", "CARD", "OTHER"],
                },
                "vendor": {"type": "string", "maxLength": 200},
                "notes": {"type": "string", "maxLength": 2000},
            },
            risk="low",
            reversible=True,
            undo=undo_record_assistant_expense,
            default="SUGGEST",
            maximum="SUGGEST",
            detector=lambda business, now=None: [],
            dry_run=preview_record_assistant_expense,
            executor=execute_record_assistant_expense,
            validator=_record_expense_params,
            approvers=("ACCOUNTANT", "OWNER", "MANAGER"),
            readiness=0,
            history=0,
            limits=_limits(20, "50000", "200000"),
            minutes=1,
            financial=True,
            requires_approval=True,
        ),
        "expenses.recurring_due": _definition(
            key="expenses.recurring_due",
            description="Prepare due recurring expenses for owner confirmation.",
            properties={"schedule_id": uuid_prop},
            risk="low",
            reversible=True,
            undo=undo_recurring_expense,
            default="PREPARE",
            maximum="PREPARE",
            detector=detect_due_recurring_expenses,
            dry_run=preview_recurring_expense,
            executor=execute_recurring_expense,
            validator=_id_validator("schedule_id"),
            readiness=20,
            history=0,
            limits=_limits(10, "100000", "200000"),
            minutes=3,
            financial=True,
        ),
        "inventory.reorder_parameters": _definition(
            key="inventory.reorder_parameters",
            description="Fill blank stock levels from demand and supplier lead time; suggest changes to existing values.",
            properties={"product_id": uuid_prop},
            risk="low",
            reversible=True,
            undo=undo_reorder_parameters,
            default="AUTO",
            detector=detect_reorder_parameter_products,
            dry_run=preview_reorder_parameters,
            executor=execute_reorder_parameters,
            validator=_id_validator("product_id"),
            auto_condition=lambda preview: bool(preview.get("autofill_only")),
            readiness=50,
            limits=_limits(20, "0", "0", 3),
            minutes=4,
        ),
        "inventory.prepare_cycle_count": _definition(
            key="inventory.prepare_cycle_count",
            description="Prepare a weekly count task for A-class and high-variance products.",
            properties={},
            risk="low",
            reversible=True,
            undo=undo_cycle_count,
            default="PREPARE",
            maximum="PREPARE",
            detector=detect_cycle_counts,
            dry_run=preview_cycle_count,
            executor=execute_cycle_count,
            readiness=45,
            limits=_limits(1, "0", "0", 20),
            minutes=10,
        ),
        "inventory.adjust_count_variance": _definition(
            key="inventory.adjust_count_variance",
            description="Apply reviewed stock-count variances after manager approval.",
            properties={"stock_count_id": uuid_prop},
            risk="high",
            reversible=True,
            undo=undo_count_variance,
            default="SUGGEST",
            maximum="SUGGEST",
            detector=detect_count_variances,
            dry_run=preview_count_variance,
            executor=execute_count_variance,
            validator=_id_validator("stock_count_id"),
            approvers=("OWNER", "MANAGER"),
            readiness=50,
            limits=_limits(5, "100000", "250000", 20),
            minutes=8,
            requires_approval=True,
        ),
        "retail.end_of_day_close": _definition(
            key="retail.end_of_day_close",
            description="Prepare the end-of-day cash-up and sales summary.",
            properties={"close_date": {"type": "string"}},
            risk="low",
            reversible=True,
            undo=undo_end_of_day_close,
            default="PREPARE",
            maximum="PREPARE",
            detector=detect_end_of_day_close,
            dry_run=preview_end_of_day_close,
            executor=execute_end_of_day_close,
            readiness=30,
            limits=_limits(1, "0", "0"),
            minutes=12,
        ),
        "customers.payment_reminder": _definition(
            key="customers.payment_reminder",
            description="Prepare consent-based overdue customer reminders for owner review.",
            properties={"credit_due_id": uuid_prop},
            risk="medium",
            reversible=True,
            undo=undo_payment_reminder,
            default="SUGGEST",
            maximum="PREPARE",
            detector=detect_payment_reminders,
            dry_run=preview_payment_reminder,
            executor=execute_payment_reminder,
            validator=_id_validator("credit_due_id"),
            approvers=("OWNER",),
            readiness=30,
            limits=_limits(10, "0", "0"),
            minutes=4,
        ),
        "catalog.data_hygiene": _definition(
            key="catalog.data_hygiene",
            description="Detect catalog issues and fill only categories supported by repeated brand history.",
            properties={"product_id": uuid_prop},
            risk="low",
            reversible=True,
            undo=undo_data_hygiene,
            default="AUTO",
            detector=detect_data_hygiene,
            dry_run=preview_data_hygiene,
            executor=execute_data_hygiene,
            validator=_id_validator("product_id"),
            auto_condition=lambda preview: bool(preview.get("auto_safe")),
            readiness=20,
            history=0,
            limits=_limits(30, "0", "0"),
            minutes=3,
        ),
        "messaging.held_intake_nudge": _definition(
            key="messaging.held_intake_nudge",
            description="Nudge the owner in-app about held WhatsApp intake items waiting over 24 hours.",
            properties={"held_item_id": uuid_prop},
            risk="low",
            reversible=True,
            undo=undo_held_intake_nudge,
            default="AUTO",
            detector=detect_held_intake_nudges,
            dry_run=preview_held_intake_nudge,
            executor=execute_held_intake_nudge,
            validator=_id_validator("held_item_id"),
            readiness=0,
            history=0,
            limits=_limits(20, "0", "0"),
            minutes=1,
        ),
        "insights.shop_digest": _definition(
            key="insights.shop_digest",
            description="Create daily and weekly in-app business digests and email when enabled.",
            properties={
                "period": {"type": "string", "enum": ["daily", "weekly"]},
                "period_start": {"type": "string"},
                "period_end": {"type": "string"},
            },
            risk="low",
            reversible=True,
            undo=undo_digest,
            default="AUTO",
            detector=detect_digests,
            dry_run=preview_digest,
            executor=execute_digest,
            readiness=30,
            limits=_limits(2, "0", "0"),
            minutes=10,
        ),
        "inventory.clearance_proposal": _definition(
            key="inventory.clearance_proposal",
            description="Suggest cost-aware clearance reviews for dead stock without changing prices.",
            properties={"product_id": uuid_prop},
            risk="high",
            reversible=True,
            undo=undo_clearance_proposal,
            default="SUGGEST",
            maximum="SUGGEST",
            detector=detect_clearance_products,
            dry_run=preview_clearance_proposal,
            executor=execute_clearance_proposal,
            validator=_id_validator("product_id"),
            readiness=60,
            history=28,
            limits=_limits(10, "0", "0"),
            minutes=5,
        ),
    }
