from calendar import monthrange
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone

from accounts.models import UserActivity

from .models import Expense, RecurringExpense


@transaction.atomic
def record_expense(
    *,
    business,
    actor,
    title,
    amount,
    expense_date,
    payment_method,
    category=None,
    vendor="",
    notes="",
    receipt=None,
):
    if actor.business_id != business.id and not actor.is_superuser:
        raise PermissionError("This user cannot record expenses for another business.")
    if category and category.business_id != business.id:
        raise ValueError("Choose an expense category from this business.")
    if payment_method not in dict(Expense.PAYMENT_METHODS):
        raise ValueError("Choose a supported expense payment method.")
    expense = Expense.objects.create(
        business=business,
        category=category,
        title=title,
        amount=amount,
        expense_date=expense_date,
        payment_method=payment_method,
        vendor=vendor,
        notes=notes,
        receipt=receipt,
        created_by=actor,
    )
    UserActivity.objects.create(
        user=actor,
        action="CREATE",
        model_name="Expense",
        object_id=str(expense.id),
        changes={"amount": str(expense.amount), "title": expense.title},
        business=business,
    )
    return expense


@transaction.atomic
def undo_recorded_expense(*, business, expense_id, expected):
    try:
        expense = Expense.objects.select_for_update().get(
            business=business,
            pk=expense_id,
        )
    except Expense.DoesNotExist as error:
        raise ValueError("The recorded expense is no longer available in this shop.") from error
    if expense.receipt:
        raise ValueError("An expense with receipt evidence cannot be safely undone.")
    current = {
        "title": expense.title,
        "amount": str(expense.amount),
        "expense_date": expense.expense_date.isoformat(),
        "payment_method": expense.payment_method,
        "vendor": expense.vendor,
        "notes": expense.notes,
        "updated_at": expense.updated_at.isoformat(),
    }
    if current != expected:
        raise ValueError("The expense changed after it was recorded and cannot be safely undone.")
    expense.delete()
    return {"deleted_expense_id": str(expense_id)}


def _next_recurring_date(schedule, due_date):
    if schedule.frequency == "WEEKLY":
        return due_date + timedelta(days=7)
    months = 3 if schedule.frequency == "QUARTERLY" else 1
    month_index = due_date.month - 1 + months
    year = due_date.year + month_index // 12
    month = month_index % 12 + 1
    day = min(schedule.anchor_day or due_date.day, monthrange(year, month)[1])
    return date(year, month, day)


@transaction.atomic
def confirm_recurring_expense(*, business, schedule_id, actor, due_date=None):
    try:
        schedule = RecurringExpense.objects.select_for_update().get(
            id=schedule_id,
            business=business,
            is_active=True,
        )
    except RecurringExpense.DoesNotExist as error:
        raise ValueError("Recurring expense schedule is not active in this shop.") from error
    expected_due_date = schedule.next_due_date
    if due_date is not None and due_date != expected_due_date:
        raise ValueError("Recurring expense due date changed; refresh its preview.")
    if Expense.objects.filter(
        business=business,
        recurring_schedule=schedule,
        recurring_due_date=expected_due_date,
    ).exists():
        raise ValueError("This recurring expense occurrence has already been recorded.")
    expense = Expense.objects.create(
        business=business,
        category=schedule.category,
        title=schedule.title,
        amount=schedule.amount,
        expense_date=timezone.localdate(),
        payment_method=schedule.payment_method,
        vendor=schedule.vendor,
        notes=schedule.notes,
        recurring_schedule=schedule,
        recurring_due_date=expected_due_date,
        created_by=actor,
    )
    schedule.next_due_date = _next_recurring_date(schedule, expected_due_date)
    schedule.save(update_fields=["next_due_date"])
    UserActivity.objects.create(
        user=actor,
        business=business,
        action="CREATE",
        model_name="Expense",
        object_id=str(expense.pk),
        changes={
            "recurring_schedule": str(schedule.pk),
            "due_date": expected_due_date.isoformat(),
            "amount": str(schedule.amount),
        },
    )
    return expense


@transaction.atomic
def undo_recurring_expense_confirmation(*, business, schedule_id, expense_id, previous_due_date):
    try:
        schedule = RecurringExpense.objects.select_for_update().get(
            business=business,
            pk=schedule_id,
        )
        expense = Expense.objects.select_for_update().get(
            business=business,
            pk=expense_id,
            recurring_schedule=schedule,
            recurring_due_date=previous_due_date,
        )
    except (RecurringExpense.DoesNotExist, Expense.DoesNotExist) as error:
        raise ValueError("Recurring expense record no longer exists in this shop.") from error
    expected_next_due = _next_recurring_date(schedule, previous_due_date)
    if schedule.next_due_date != expected_next_due:
        raise ValueError("The recurring schedule changed after confirmation; it cannot be safely undone.")
    if expense.receipt:
        raise ValueError("The expense has receipt evidence and cannot be safely undone.")
    expense.delete()
    schedule.next_due_date = previous_due_date
    schedule.save(update_fields=["next_due_date"])
    return {
        "deleted_expense_id": str(expense_id),
        "restored_due_date": previous_due_date.isoformat(),
    }
