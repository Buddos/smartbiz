import csv
from calendar import monthrange
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from datetime import date, timedelta
from django.views.decorators.http import require_POST

from accounts.decorators import business_required, permission_required
from accounts.models import UserActivity
from .forms import ExpenseCategoryForm, ExpenseForm, RecurringExpenseForm
from .models import Expense, ExpenseCategory, RecurringExpense


DEFAULT_CATEGORIES = [
    "Rent",
    "Utilities",
    "Transport",
    "Salaries",
    "Purchases",
    "Marketing",
    "Other",
]
EXPENSE_PERIODS = {
    "this_month": "This month",
    "last_month": "Last month",
    "last_30_days": "Last 30 days",
    "this_week": "This week",
    "all": "All time",
    "custom": "Custom dates",
}


def ensure_default_categories(business):
    for name in DEFAULT_CATEGORIES:
        ExpenseCategory.objects.get_or_create(business=business, name=name)


def _can_manage_expenses(user):
    return user.is_superuser or user.role in {"OWNER", "MANAGER", "ACCOUNTANT", "ADMIN"}


def _expense_period_bounds(period, today):
    if period == "this_month":
        start = today.replace(day=1)
        previous_start = (start - timedelta(days=1)).replace(day=1)
        previous_end = min(
            start - timedelta(days=1),
            previous_start + timedelta(days=today.day - 1),
        )
        return start, today, previous_start, previous_end
    if period == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
        previous_end = start - timedelta(days=1)
        return start, end, previous_end.replace(day=1), previous_end
    if period == "last_30_days":
        start = today - timedelta(days=29)
        return start, today, start - timedelta(days=30), start - timedelta(days=1)
    if period == "this_week":
        start = today - timedelta(days=today.weekday())
        previous_start = start - timedelta(days=7)
        return start, today, previous_start, previous_start + timedelta(days=today.weekday())
    return None, None, None, None


def _expense_edit_access(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.user.role == "STAFF" or (
            not _can_manage_expenses(request.user)
            and not request.user.has_permission("submit_expenses")
        ):
            messages.error(request, "You do not have permission to manage expenses.")
            return redirect("dashboard")
        return view(request, *args, **kwargs)
    return wrapped


def _expense_approval_access(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.user.role == "STAFF" or (
            not _can_manage_expenses(request.user)
            and not request.user.has_permission("approve_expenses")
        ):
            messages.error(request, "You do not have permission to approve expenses.")
            return redirect("dashboard")
        return view(request, *args, **kwargs)
    return wrapped


@login_required
@business_required
@permission_required('review_expenses')
def expense_list_view(request):
    business = request.user.business
    ensure_default_categories(business)
    today = timezone.localdate()
    month_start = today.replace(day=1)
    previous_month_end = month_start - timedelta(days=1)
    previous_month_start = previous_month_end.replace(day=1)
    all_expenses = Expense.objects.filter(business=business)
    expense_form = ExpenseForm(business=business, initial={"expense_date": today})
    recurring_form = RecurringExpenseForm(business=business)
    if request.method == "POST" and request.POST.get("form_type") == "expense":
        if not (_can_manage_expenses(request.user) or request.user.has_permission("submit_expenses")):
            messages.error(request, "You do not have permission to record expenses.")
            return redirect("dashboard")
        expense_form = ExpenseForm(
            request.POST,
            request.FILES,
            business=business,
        )
        if expense_form.is_valid():
            expense = expense_form.save(commit=False)
            expense.business = business
            expense.created_by = request.user
            expense.save()
            UserActivity.objects.create(
                user=request.user,
                business=business,
                action="CREATE",
                model_name="Expense",
                object_id=str(expense.pk),
                changes={"amount": str(expense.amount), "title": expense.title},
                ip_address=request.META.get("REMOTE_ADDR"),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )
            messages.success(request, "Expense recorded.")
            if request.POST.get("save_and_add_another") == "1":
                return redirect(f"{request.path}?tab=all&add=1")
            return redirect("expenses:list")
    elif request.method == "POST" and request.POST.get("form_type") == "recurring":
        if not (_can_manage_expenses(request.user) or request.user.has_permission("submit_expenses")):
            messages.error(request, "You do not have permission to create recurring expense schedules.")
            return redirect("dashboard")
        recurring_form = RecurringExpenseForm(request.POST, business=business)
        if recurring_form.is_valid():
            schedule = recurring_form.save(commit=False)
            schedule.business = business
            schedule.created_by = request.user
            schedule.save()
            UserActivity.objects.create(
                user=request.user,
                business=business,
                action="CREATE",
                model_name="RecurringExpense",
                object_id=str(schedule.pk),
                changes={"title": schedule.title, "amount": str(schedule.amount)},
            )
            messages.success(request, f"Recurring schedule for {schedule.title} was saved.")
            return redirect(f"{request.path}?tab=recurring")

    tab = (
        "recurring"
        if request.method == "POST" and request.POST.get("form_type") == "recurring"
        else request.GET.get("tab", "all")
    )
    if tab not in {"all", "recurring", "category"}:
        tab = "all"
    period = request.GET.get("period", "this_month")
    if period not in EXPENSE_PERIODS:
        period = "this_month"
    period_start, period_end, previous_start, previous_end = _expense_period_bounds(period, today)
    expenses = all_expenses
    search = request.GET.get("search", "")
    if search:
        expenses = expenses.filter(Q(title__icontains=search) | Q(vendor__icontains=search))
    category = request.GET.get("category")
    if category == "uncategorized":
        expenses = expenses.filter(category__isnull=True)
    elif category and ExpenseCategory.objects.filter(pk=category, business=business).exists():
        expenses = expenses.filter(category_id=category)
    else:
        category = ""
    payment_method = request.GET.get("payment_method", "")
    if payment_method in dict(Expense.PAYMENT_METHODS):
        expenses = expenses.filter(payment_method=payment_method)
    else:
        payment_method = ""
    custom_start = custom_end = None
    if period_start and period_end:
        expenses = expenses.filter(expense_date__gte=period_start, expense_date__lte=period_end)
    elif period == "custom":
        for param, field in (("date_from", "expense_date__gte"), ("date_to", "expense_date__lte")):
            raw_date = request.GET.get(param, "")
            if raw_date:
                try:
                    parsed_date = date.fromisoformat(raw_date)
                    expenses = expenses.filter(**{field: parsed_date})
                    if param == "date_from":
                        custom_start = parsed_date
                    else:
                        custom_end = parsed_date
                except ValueError:
                    messages.error(request, f"Invalid {param.replace('_', ' ')} filter.")
        if custom_start and custom_end and custom_end < custom_start:
            messages.error(request, "End date cannot be before start date.")
            custom_start = custom_end = None
    page_obj = Paginator(expenses.select_related("category", "created_by"), 20).get_page(request.GET.get("page"))
    total = expenses.aggregate(total=Sum("amount"))["total"] or 0
    if period == "all":
        first_expense_date = all_expenses.order_by("expense_date").values_list(
            "expense_date", flat=True
        ).first()
        summary_start = first_expense_date or today
        summary_end = today
        comparison_start = None
        comparison_end = None
    elif period == "custom":
        summary_start = custom_start or month_start
        summary_end = custom_end or today
        comparison_end = summary_start - timedelta(days=1)
        comparison_start = comparison_end - timedelta(days=(summary_end - summary_start).days)
    else:
        summary_start = period_start or month_start
        summary_end = period_end or today
        comparison_start = previous_start or previous_month_start
        comparison_end = previous_end or min(
            previous_month_end,
            comparison_start + timedelta(days=(summary_end - summary_start).days),
        )
    month_expenses = all_expenses.filter(expense_date__gte=summary_start, expense_date__lte=summary_end)
    previous_expenses = (
        all_expenses.filter(
            expense_date__gte=comparison_start,
            expense_date__lte=comparison_end,
        )
        if comparison_start and comparison_end
        else all_expenses.none()
    )
    month_total = month_expenses.aggregate(total=Sum("amount"))["total"] or 0
    previous_month_total = previous_expenses.aggregate(total=Sum("amount"))["total"] or 0
    biggest_category = all_expenses.filter(
        expense_date__gte=summary_start, expense_date__lte=summary_end
    ).values("category__name").annotate(amount=Sum("amount")).order_by("-amount").first()
    expense_breakdown = list(
        all_expenses.filter(
            expense_date__gte=month_start, expense_date__lte=today
        ).values("category_id", "category__name").annotate(amount=Sum("amount")).order_by("-amount")
    )
    previous_category_amounts = {
        row["category_id"]: row["amount"]
        for row in all_expenses.filter(
            expense_date__gte=previous_month_start,
            expense_date__lte=previous_month_end,
        ).values("category_id").annotate(amount=Sum("amount"))
    }
    breakdown_total = sum((row["amount"] for row in expense_breakdown), 0)
    chart_colors = ["#1b7a4d", "#4a7fc1", "#f0a13b", "#e35d34", "#8064a2", "#92a0ad"]
    for index, row in enumerate(expense_breakdown):
        row["category__name"] = row["category__name"] or "Uncategorized"
        row["color"] = chart_colors[index % len(chart_colors)]
        row["share"] = (row["amount"] / breakdown_total * 100) if breakdown_total else 0
        prior = previous_category_amounts.get(row["category_id"], 0) or 0
        row["previous_amount"] = prior
        row["change_percent"] = ((row["amount"] - prior) / prior * 100) if prior else None
        row["category_filter"] = row["category_id"] or ""
    if biggest_category:
        biggest_category["category__name"] = biggest_category["category__name"] or "Uncategorized"
    recurring_schedules = list(
        RecurringExpense.objects.filter(business=business)
        .select_related("category")
        .order_by("-is_active", "next_due_date")
    )
    due_soon = [
        schedule for schedule in recurring_schedules
        if schedule.is_active and schedule.next_due_date <= today + timedelta(days=7)
    ]
    for schedule in recurring_schedules:
        schedule.days_until_due = (schedule.next_due_date - today).days
        schedule.is_confirmed = Expense.objects.filter(
            recurring_schedule=schedule,
            recurring_due_date=schedule.next_due_date,
        ).exists()
    recent_period_start = today - timedelta(days=29)
    previous_recent_end = recent_period_start - timedelta(days=1)
    previous_recent_start = previous_recent_end - timedelta(days=29)
    electricity_current = all_expenses.filter(
        expense_date__gte=recent_period_start,
        expense_date__lte=today,
        title__icontains="electricity",
    ).aggregate(total=Sum("amount"))["total"] or 0
    electricity_previous = all_expenses.filter(
        expense_date__gte=previous_recent_start,
        expense_date__lte=previous_recent_end,
        title__icontains="electricity",
    ).aggregate(total=Sum("amount"))["total"] or 0
    expense_insights = []
    if electricity_previous and electricity_current > electricity_previous:
        electricity_change = (electricity_current - electricity_previous) / electricity_previous * 100
        expense_insights.append({
            "text": f"Electricity is {electricity_change:.0f}% higher than last month.",
            "change": electricity_change,
        })
    used_categories = ExpenseCategory.objects.filter(
        business=business,
        is_active=True,
    ).annotate(expense_usage=Count("expenses")).order_by("-expense_usage", "name")
    date_presets = [
        ("this_month", "This month"),
        ("last_month", "Last month"),
        ("last_30_days", "Last 30 days"),
        ("this_week", "This week"),
        ("all", "All time"),
        ("custom", "Custom dates"),
    ]
    return render(request, "expenses/list.html", {
        "page_obj": page_obj,
        "search": search,
        "total": total,
        "categories": used_categories,
        "payment_methods": Expense.PAYMENT_METHODS,
        "payment_method_filter": payment_method,
        "period": period,
        "period_label": EXPENSE_PERIODS[period],
        "date_presets": date_presets,
        "tab": tab,
        "category_filter": category,
        "today": today,
        "date_from": request.GET.get("date_from", ""),
        "date_to": request.GET.get("date_to", ""),
        "month_total": month_total,
        "month_difference": month_total - previous_month_total,
        "breakdown_total": breakdown_total,
        "month_count": all_expenses.filter(
            expense_date__gte=month_start, expense_date__lte=today
        ).count(),
        "previous_month_total": previous_month_total,
        "month_change": (
            (month_total - previous_month_total) / previous_month_total * 100
            if previous_month_total and comparison_start else None
        ),
        "biggest_category": biggest_category,
        "expense_breakdown": expense_breakdown,
        "expense_count": expenses.count(),
        "expense_form": expense_form,
        "recurring_form": recurring_form,
        "open_recurring_dialog": bool(recurring_form.errors),
        "recurring_schedules": recurring_schedules,
        "due_soon": due_soon,
        "expense_insights": expense_insights,
        "can_manage_recurring": _can_manage_expenses(request.user) or request.user.has_permission("submit_expenses"),
        "can_approve_recurring": _can_manage_expenses(request.user) or request.user.has_permission("approve_expenses"),
        "can_manage_expenses": _can_manage_expenses(request.user) or request.user.has_permission("submit_expenses"),
        "can_delete_expenses": _can_manage_expenses(request.user) or request.user.has_permission("approve_expenses"),
        "title": "Expenses",
    })


@login_required
@business_required
@permission_required("review_expenses")
def expense_export_view(request):
    business = request.user.business
    expenses = Expense.objects.filter(business=business).select_related("category")
    search = request.GET.get("search", "").strip()
    if search:
        expenses = expenses.filter(Q(title__icontains=search) | Q(vendor__icontains=search))
    category = request.GET.get("category", "")
    if category == "uncategorized":
        expenses = expenses.filter(category__isnull=True)
    elif category and ExpenseCategory.objects.filter(pk=category, business=business).exists():
        expenses = expenses.filter(category_id=category)
    payment_method = request.GET.get("payment_method", "")
    if payment_method in dict(Expense.PAYMENT_METHODS):
        expenses = expenses.filter(payment_method=payment_method)
    period = request.GET.get("period", "all")
    today = timezone.localdate()
    if period not in EXPENSE_PERIODS:
        period = "all"
    period_start, period_end, _, _ = _expense_period_bounds(period, today)
    if period_start and period_end:
        expenses = expenses.filter(expense_date__gte=period_start, expense_date__lte=period_end)
    elif period == "custom":
        for param, field in (("date_from", "expense_date__gte"), ("date_to", "expense_date__lte")):
            raw_date = request.GET.get(param, "")
            if raw_date:
                try:
                    expenses = expenses.filter(**{field: date.fromisoformat(raw_date)})
                except ValueError:
                    messages.error(request, f"Invalid {param.replace('_', ' ')} filter.")
                    return redirect("expenses:list")
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="expenses.csv"'
    writer = csv.writer(response)
    writer.writerow(["Date", "Category", "Description", "Vendor", "Amount", "Payment method", "Receipt"])
    for expense in expenses.order_by("-expense_date", "-created_at"):
        writer.writerow([
            expense.expense_date.isoformat(),
            expense.category.name if expense.category else "Uncategorized",
            expense.title,
            expense.vendor,
            expense.amount,
            expense.get_payment_method_display(),
            expense.receipt.name if expense.receipt else "",
        ])
    return response


def _next_recurring_date(schedule, due_date):
    if schedule.frequency == "WEEKLY":
        return due_date + timedelta(days=7)
    months = 3 if schedule.frequency == "QUARTERLY" else 1
    month_index = due_date.month - 1 + months
    year = due_date.year + month_index // 12
    month = month_index % 12 + 1
    day = min(schedule.anchor_day or due_date.day, monthrange(year, month)[1])
    return date(year, month, day)


@login_required
@business_required
@require_POST
@_expense_approval_access
def recurring_expense_confirm_view(request, schedule_id):
    business = request.user.business
    today = timezone.localdate()
    with transaction.atomic():
        schedule = get_object_or_404(
            RecurringExpense.objects.select_for_update(),
            id=schedule_id,
            business=business,
            is_active=True,
        )
        due_date = schedule.next_due_date
        if Expense.objects.filter(
            recurring_schedule=schedule,
            recurring_due_date=due_date,
        ).exists():
            messages.error(request, "This due occurrence has already been recorded.")
            return redirect(f"{reverse('expenses:list')}?tab=recurring")
        expense = Expense.objects.create(
            business=business,
            category=schedule.category,
            title=schedule.title,
            amount=schedule.amount,
            expense_date=today,
            payment_method=schedule.payment_method,
            vendor=schedule.vendor,
            notes=schedule.notes,
            recurring_schedule=schedule,
            recurring_due_date=due_date,
            created_by=request.user,
        )
        schedule.next_due_date = _next_recurring_date(schedule, due_date)
        schedule.save(update_fields=["next_due_date"])
        UserActivity.objects.create(
            user=request.user,
            business=business,
            action="CREATE",
            model_name="Expense",
            object_id=str(expense.pk),
            changes={
                "recurring_schedule": str(schedule.pk),
                "due_date": due_date.isoformat(),
                "amount": str(schedule.amount),
            },
        )
    messages.success(request, f"Expense for {schedule.title} was confirmed and recorded.")
    return redirect(f"{reverse('expenses:list')}?tab=recurring")


@login_required
@business_required
@require_POST
@_expense_approval_access
def recurring_expense_toggle_view(request, schedule_id):
    schedule = get_object_or_404(
        RecurringExpense,
        id=schedule_id,
        business=request.user.business,
    )
    schedule.is_active = not schedule.is_active
    schedule.save(update_fields=["is_active"])
    UserActivity.objects.create(
        user=request.user,
        business=request.user.business,
        action="UPDATE",
        model_name="RecurringExpense",
        object_id=str(schedule.pk),
        changes={"is_active": schedule.is_active},
    )
    messages.success(
        request,
        f"Recurring schedule for {schedule.title} "
        f"{'resumed' if schedule.is_active else 'paused'}.",
    )
    return redirect(f"{reverse('expenses:list')}?tab=recurring")


@login_required
@business_required
@_expense_edit_access
def expense_create_view(request):
    ensure_default_categories(request.user.business)
    if request.method == "POST":
        form = ExpenseForm(request.POST, request.FILES, business=request.user.business)
        if form.is_valid():
            expense = form.save(commit=False)
            expense.business = request.user.business
            expense.created_by = request.user
            expense.save()
            UserActivity.objects.create(
                user=request.user,
                action="CREATE",
                model_name="Expense",
                object_id=str(expense.id),
                changes={"amount": str(expense.amount), "title": expense.title},
                business=request.user.business,
            )
            messages.success(request, "Expense recorded.")
            return redirect("expenses:list")
    else:
        form = ExpenseForm(business=request.user.business)
    return render(request, "expenses/form.html", {"form": form, "title": "Add Expense"})


@login_required
@business_required
@_expense_edit_access
def expense_update_view(request, expense_id):
    expense = get_object_or_404(Expense, id=expense_id, business=request.user.business)
    if request.method == "POST":
        form = ExpenseForm(
            request.POST, request.FILES, instance=expense, business=request.user.business
        )
        if form.is_valid():
            expense = form.save()
            UserActivity.objects.create(
                user=request.user,
                business=request.user.business,
                action="UPDATE",
                model_name="Expense",
                object_id=str(expense.pk),
                changes={"amount": str(expense.amount), "title": expense.title},
            )
            messages.success(request, "Expense updated.")
            return redirect("expenses:list")
    else:
        form = ExpenseForm(instance=expense, business=request.user.business)
    return render(request, "expenses/form.html", {"form": form, "expense": expense, "title": "Edit Expense"})


@login_required
@business_required
@require_POST
@_expense_approval_access
def expense_delete_view(request, expense_id):
    expense = get_object_or_404(Expense, id=expense_id, business=request.user.business)
    reason = request.POST.get("reason", "").strip()
    if len(reason) < 3:
        messages.error(request, "Enter a reason of at least 3 characters before deleting this expense.")
        return redirect("expenses:list")
    UserActivity.objects.create(
        user=request.user,
        business=request.user.business,
        action="DELETE",
        model_name="Expense",
        object_id=str(expense.pk),
        changes={
            "title": expense.title,
            "amount": str(expense.amount),
            "reason": reason,
        },
        ip_address=request.META.get("REMOTE_ADDR"),
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
    )
    expense.delete()
    messages.success(request, "Expense deleted.")
    return redirect("expenses:list")


@login_required
@business_required
@_expense_approval_access
def category_create_view(request):
    if request.method == "POST":
        form = ExpenseCategoryForm(request.POST)
        if form.is_valid():
            category = form.save(commit=False)
            category.business = request.user.business
            category.save()
            messages.success(request, "Category added.")
            return redirect("expenses:list")
    else:
        form = ExpenseCategoryForm()
    return render(request, "expenses/category_form.html", {"form": form, "title": "Expense Category"})
