from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from urllib.parse import urlencode
from django.core.cache import cache

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, F, Max, Q, Sum
from django.http import JsonResponse
from django.db.models.functions import TruncDate, TruncHour
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from accounts.decorators import business_required
from accounts.models import UserActivity
from analytics.models import BusinessInsight
from businesses.models import Business
from customers.models import Customer
from expenses.models import Expense
from inventory.models import InventoryTransaction, InventoryAlert
from products.models import Product
from sales.mpesa import normalize_phone
from sales.models import Payment, Sale, SaleItem
from ai_engine.models import (
    AIInsight,
    AIRecommendation,
    ApprovalRequest,
    EngineActivity,
)

from .forms import (
    CashDrawerAdditionForm,
    CashDrawerPayoutForm,
    DrawerCloseForm,
    DrawerOpenForm,
    RetailPurchaseOrderForm,
    RetailPurchaseOrderItemFormSet,
    RetailSupplierForm,
)
from .models import (
    CashDrawerSession,
    RetailCreditDue,
    RetailPurchaseOrder,
    RetailPurchaseOrderItem,
    RetailPurchaseOrderReceipt,
    RetailPurchaseOrderReceiptItem,
    RetailSupplier,
)
from .demo_data import DemoDataInUse, clear_demo_data


@login_required
@business_required
@require_POST
def clear_demo_data_view(request):
    if request.user.role != "OWNER":
        messages.error(request, "Only a business owner can clear demo data.")
        return redirect("dashboard")
    try:
        deleted = clear_demo_data(request.user.business)
    except DemoDataInUse as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Cleared {deleted} demo records.")
    return redirect("dashboard")


def _redirect_without_business(request):
    if request.user.is_superuser or request.user.role in {"ADMIN", "SUPER_ADMIN"}:
        return redirect("platform_admin_dashboard")
    messages.error(request, "Set up a retail business first.")
    return redirect("businesses:setup")


def retail_workspace_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        business = request.user.business
        if business is None:
            return _redirect_without_business(request)
        return view(request, *args, **kwargs)
    return wrapped


def _drawer_breakdown(session, as_of=None):
    as_of = as_of or timezone.now()
    sales = Sale.objects.filter(
        business=session.business,
        order_status="COMPLETED",
        sale_date__gte=session.opened_at,
        sale_date__lte=as_of,
    ).exclude(payment_status="REFUNDED")
    if session.opened_by_id:
        sales = sales.filter(created_by_id=session.opened_by_id)
    if session.branch_id:
        sales = sales.filter(Q(branch_id=session.branch_id) | Q(branch__isnull=True))

    payments = Payment.objects.filter(
        business=session.business,
        payment_status="COMPLETED",
        payment_date__gte=session.opened_at,
        payment_date__lte=as_of,
    )
    payments = payments.filter(
        Q(sale__in=sales)
        | Q(sale__payment_method="CREDIT", sale__order_status="COMPLETED")
    ).exclude(sale__payment_status="REFUNDED")
    if session.opened_by_id:
        payments = payments.filter(
            Q(created_by_id=session.opened_by_id)
            | Q(created_by__isnull=True, sale__created_by_id=session.opened_by_id)
        )
    if session.branch_id:
        payments = payments.filter(
            Q(sale__branch_id=session.branch_id) | Q(sale__branch__isnull=True)
        )

    # Older sales may not have a Payment row; include their recorded payment only
    # when no completed payment record exists to avoid counting split tenders twice.
    payment_methods = ("CASH", "M-PESA", "CARD", "BANK")
    direct_sales = sales.filter(payment_method__in=payment_methods).exclude(
        payments__payment_status="COMPLETED"
    )
    direct_by_method = {
        row["payment_method"]: row["total"] or Decimal("0")
        for row in direct_sales.values("payment_method").annotate(total=Sum("amount_paid"))
    }
    payment_totals = {
        row["payment_method"]: row["total"] or Decimal("0")
        for row in payments.filter(payment_method__in=payment_methods)
        .values("payment_method").annotate(total=Sum("amount"))
    }
    cash_sales = direct_by_method.get("CASH", Decimal("0")) + payment_totals.get("CASH", Decimal("0"))
    mpesa_sales = direct_by_method.get("M-PESA", Decimal("0")) + payment_totals.get("M-PESA", Decimal("0"))
    card_sales = (
        direct_by_method.get("CARD", Decimal("0"))
        + direct_by_method.get("BANK", Decimal("0"))
        + payment_totals.get("CARD", Decimal("0"))
        + payment_totals.get("BANK", Decimal("0"))
    )
    cash_out = session.payouts.filter(created_at__gte=session.opened_at, created_at__lte=as_of).aggregate(
        total=Sum("amount")
    )["total"] or Decimal("0")
    cash_added = session.cash_additions.filter(
        created_at__gte=session.opened_at, created_at__lte=as_of
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
    expected = session.opening_balance + cash_sales + cash_added - cash_out
    return {
        "cash_sales": cash_sales,
        "mpesa_sales": mpesa_sales,
        "card_sales": card_sales,
        "cash_added": cash_added,
        "cash_out": cash_out,
        "expected": expected,
    }


def _drawer_totals(session, as_of=None):
    totals = _drawer_breakdown(session, as_of)
    return totals["cash_sales"], totals["cash_out"], totals["expected"]


def _log_drawer_activity(request, action, session, changes):
    UserActivity.objects.create(
        user=request.user,
        business=session.business,
        action=action,
        model_name="CashDrawerSession",
        object_id=str(session.pk),
        changes=changes,
        ip_address=request.META.get("REMOTE_ADDR"),
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
    )


def stock_workflow_workspace_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        business = request.user.business
        if business is None:
            return _redirect_without_business(request)
        return view(request, *args, **kwargs)
    return wrapped


@login_required
@business_required
@retail_workspace_required
def retail_dashboard_view(request):
    business = request.user.business
    today = timezone.localdate()
    period = request.GET.get("period", "today").lower()
    if period not in {"today", "week", "month"}:
        period = "today"
    if period == "today":
        start = today
        prev_start, prev_end = today - timedelta(days=1), today - timedelta(days=1)
    elif period == "week":
        start = today - timedelta(days=6)
        prev_start, prev_end = start - timedelta(days=7), start - timedelta(days=1)
    else:
        start = today.replace(day=1)
        previous_month = (start - timedelta(days=1)).replace(day=1)
        prev_start = previous_month
        prev_end = start - timedelta(days=1)
    end = today

    cache_key = f"retail-dashboard-v2:{business.pk}:{request.user.pk}:{period}"
    context = cache.get(cache_key)
    if context is None:
        role = request.user.role
        staff_user = request.user if role == "STAFF" else None
        sales = Sale.objects.filter(
            business=business,
            sale_date__date__gte=start,
            sale_date__date__lte=end,
            order_status="COMPLETED",
        ).exclude(payment_status="REFUNDED")
        previous_sales = Sale.objects.filter(
            business=business,
            sale_date__date__gte=prev_start,
            sale_date__date__lte=prev_end,
            order_status="COMPLETED",
        ).exclude(payment_status="REFUNDED")
        if staff_user:
            sales = sales.filter(created_by=staff_user)
            previous_sales = previous_sales.filter(created_by=staff_user)

        revenue = sales.aggregate(total=Sum("total"))["total"] or Decimal("0")
        previous_revenue = previous_sales.aggregate(total=Sum("total"))["total"] or Decimal("0")
        revenue_change = (
            (revenue - previous_revenue) * Decimal("100") / previous_revenue
            if previous_revenue else (Decimal("100") if revenue else Decimal("0"))
        )

        cogs = SaleItem.objects.filter(
            sale__in=sales
        ).aggregate(total=Sum(F("quantity") * F("cost_price")))["total"] or Decimal("0")
        missing_costs = (
            Product.objects.filter(business=business, is_active=True, purchase_price__lte=0).exists()
            or SaleItem.objects.filter(sale__in=sales, cost_price__lte=0).exists()
        )
        gross_profit = revenue - cogs if not missing_costs else None

        expenses = Expense.objects.filter(
            business=business,
            expense_date__gte=start,
            expense_date__lte=end,
        )
        previous_expenses = Expense.objects.filter(
            business=business,
            expense_date__gte=prev_start,
            expense_date__lte=prev_end,
        )
        expense_total = expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0")
        previous_expense_total = previous_expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0")
        expense_change = (
            (expense_total - previous_expense_total) * Decimal("100") / previous_expense_total
            if previous_expense_total else (Decimal("100") if expense_total else Decimal("0"))
        )
        net = revenue - expense_total - (cogs if gross_profit is not None else Decimal("0"))
        if missing_costs:
            net = None

        total_products = Product.objects.filter(business=business, is_active=True)
        stock_value = total_products.aggregate(
            total=Sum(F("current_stock") * F("purchase_price"))
        )["total"] or Decimal("0")
        open_credit = Sale.objects.filter(
            business=business,
            payment_method="CREDIT",
            balance_due__gt=0,
            order_status="COMPLETED",
        )
        owed = open_credit.aggregate(total=Sum("balance_due"))["total"] or Decimal("0")

        breakdown_sales = Sale.objects.filter(
            business=business,
            sale_date__date__gte=start,
            sale_date__date__lte=end,
        )
        if staff_user:
            breakdown_sales = breakdown_sales.filter(created_by=staff_user)
        completed_count = breakdown_sales.filter(order_status="COMPLETED").exclude(payment_status="REFUNDED").count()
        credit_count = breakdown_sales.filter(order_status="COMPLETED", payment_method="CREDIT").exclude(payment_status="REFUNDED").count()
        refund_count = breakdown_sales.filter(Q(payment_status="REFUNDED") | Q(order_status="RETURNED")).count()
        cancelled_count = breakdown_sales.filter(order_status="CANCELLED").count()

        payment_split = {
            "cash": breakdown_sales.filter(order_status="COMPLETED", payment_method="CASH").exclude(payment_status="REFUNDED").aggregate(total=Sum("total"))["total"] or Decimal("0"),
            "mpesa": breakdown_sales.filter(order_status="COMPLETED", payment_method="M-PESA").exclude(payment_status="REFUNDED").aggregate(total=Sum("total"))["total"] or Decimal("0"),
            "card_bank": breakdown_sales.filter(order_status="COMPLETED", payment_method__in=["CARD", "BANK"]).exclude(payment_status="REFUNDED").aggregate(total=Sum("total"))["total"] or Decimal("0"),
            "credit": breakdown_sales.filter(order_status="COMPLETED", payment_method="CREDIT").exclude(payment_status="REFUNDED").aggregate(total=Sum("total"))["total"] or Decimal("0"),
        }

        chart = []
        if period == "today":
            hourly = {
                row["hour"]: row["total"]
                for row in sales.annotate(hour=TruncHour("sale_date")).values("hour").annotate(total=Sum("total"))
            }
            for hour in range(24):
                chart.append({
                    "label": f"{hour:02d}:00",
                    "value": sum((value for key, value in hourly.items() if key and timezone.localtime(key).hour == hour), Decimal("0")),
                    "date": str(today),
                })
        else:
            period_start = start
            days = (end - period_start).days + 1
            daily = {
                row["day"]: row["total"]
                for row in sales.annotate(day=TruncDate("sale_date")).values("day").annotate(total=Sum("total"))
            }
            for offset in range(days):
                day = period_start + timedelta(days=offset)
                chart.append({
                    "label": day.strftime("%d %b"),
                    "value": daily.get(day, Decimal("0")),
                    "date": str(day),
                })

        top_sellers = list(
            SaleItem.objects.filter(
                sale__business=business,
                sale__sale_date__date__gte=start,
                sale__sale_date__date__lte=end,
                sale__order_status="COMPLETED",
            ).exclude(sale__payment_status="REFUNDED")
            .values("product_id", "product__name")
            .annotate(units=Sum("quantity"), revenue=Sum("total"))
            .order_by("-units", "-revenue")[:5]
        )

        needs_restock = list(
            total_products.filter(
                Q(current_stock=0) | Q(current_stock__gt=0, current_stock__lte=F("reorder_level"))
            ).order_by("current_stock", "name")[:10]
        )
        last_30_start = today - timedelta(days=29)
        restock_rows = []
        for product in needs_restock:
            sold = SaleItem.objects.filter(
                sale__business=business,
                sale__order_status="COMPLETED",
                sale__sale_date__date__gte=last_30_start,
                sale__sale_date__date__lte=today,
                product=product,
            ).exclude(sale__payment_status="REFUNDED").aggregate(total=Sum("quantity"))["total"] or 0
            daily_rate = Decimal(str(sold)) / Decimal("30")
            days_left = int((Decimal(product.current_stock) / daily_rate).to_integral_value(rounding="ROUND_CEILING")) if daily_rate > 0 else None
            restock_rows.append({"product": product, "days_left": days_left})

        overdue_credit = Sale.objects.filter(
            business=business,
            payment_method="CREDIT",
            balance_due__gt=0,
            retail_credit_due__due_date__lt=today,
        ).select_related("customer").order_by("retail_credit_due__due_date")[:5]

        ai_insights = AIInsight.objects.filter(
            business=business,
            status="active",
        ).order_by("-score", "-severity_score", "-created_at")[:10]
        priorities = []
        out_of_stock = total_products.filter(current_stock=0).order_by("name")
        low_stock = total_products.filter(current_stock__gt=0, current_stock__lte=F("reorder_level")).order_by("name")
        for product in out_of_stock[:2]:
            priorities.append({"score": 0.98, "icon": "stock", "sentence": f"{product.name} is out of stock and needs restocking.", "action": "Reorder", "url": reverse("retail:suppliers")})
        for product in low_stock[:3]:
            sold = SaleItem.objects.filter(sale__business=business, sale__order_status="COMPLETED", sale__sale_date__date__gte=last_30_start, product=product).aggregate(total=Sum("quantity"))["total"] or 0
            daily_rate = sold / 30
            days_left = max(1, int((product.current_stock / daily_rate) + 0.999)) if daily_rate else None
            sentence = f"{product.name} may run out in about {days_left} days." if days_left else f"{product.name} is low on stock."
            priorities.append({"score": 0.94, "icon": "stock", "sentence": sentence, "action": "Reorder", "url": reverse("retail:suppliers")})
        for sale in overdue_credit:
            name = sale.customer.name if sale.customer else sale.customer_name
            priorities.append({"score": 0.91, "icon": "customer", "sentence": f"{name} has an overdue credit balance of KES {sale.balance_due:,.2f}.", "action": "Remind customer", "url": reverse("retail:credit")})
        electricity_expenses = expenses.filter(category__name__icontains="electric")
        if electricity_expenses.exists():
            electricity_total = electricity_expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0")
            priorities.append({"score": 0.82, "icon": "expense", "sentence": f"Electricity expense is KES {electricity_total:,.2f} in this period.", "action": "View expense", "url": reverse("expenses:list")})
        for insight in ai_insights:
            sentence = insight.observation or insight.title
            action = "View expense" if insight.insight_type == "EXPENSE" else ("Remind customer" if insight.insight_type == "CUSTOMER" else "Reorder")
            url = reverse("expenses:list") if insight.insight_type == "EXPENSE" else (reverse("retail:credit") if insight.insight_type == "CUSTOMER" else reverse("retail:suppliers"))
            icon = {"INVENTORY":"stock","PRODUCT":"stock","CUSTOMER":"customer","EXPENSE":"expense","SALES":"money"}.get(insight.insight_type, "money")
            priorities.append({"score": float(insight.score), "icon": icon, "sentence": sentence, "action": action, "url": url})
        unique_priorities = []
        seen = set()
        for item in sorted(priorities, key=lambda row: row["score"], reverse=True):
            key = item["sentence"].lower()
            if key not in seen:
                seen.add(key)
                unique_priorities.append(item)
            if len(unique_priorities) == 5:
                break

        drawer = CashDrawerSession.objects.filter(business=business, closed_at__isnull=True).first()
        drawer_expected = _drawer_totals(drawer)[2] if drawer else None
        context = {
            "title": "Retail Overview",
            "today": today,
            "period": period,
            "start": start,
            "end": end,
            "updated_at": timezone.localtime(),
            "revenue": revenue,
            "today_revenue": revenue,
            "today_transactions": completed_count,
            "average_ticket": revenue / completed_count if completed_count else Decimal("0"),
            "customers_served": sales.exclude(Q(customer__isnull=True) & Q(customer_name="")).count(),
            "new_customers": Customer.objects.filter(business=business, is_active=True, created_at__date__gte=start, created_at__date__lte=end).count(),
            "revenue_change": revenue_change,
            "gross_profit": gross_profit,
            "gross_margin": gross_profit * Decimal("100") / revenue if gross_profit is not None and revenue else Decimal("0"),
            "missing_costs": missing_costs,
            "expenses": expense_total,
            "month_expenses": Expense.objects.filter(business=business, expense_date__year=today.year, expense_date__month=today.month).aggregate(total=Sum("amount"))["total"] or Decimal("0"),
            "expense_change": expense_change,
            "net": net,
            "stock_value": stock_value,
            "low_stock_count": total_products.filter(current_stock__gt=0, current_stock__lte=F("reorder_level")).count(),
            "out_of_stock_count": total_products.filter(current_stock=0).count(),
            "total_products": total_products.count(),
            "owed": owed,
            "open_credit_total": owed,
            "customers_with_credit": open_credit.values("customer").distinct().count(),
            "completed_count": completed_count,
            "credit_count": credit_count,
            "refund_count": refund_count,
            "cancelled_count": cancelled_count,
            "payment_split": payment_split,
            "chart": chart,
            "top_sellers": top_sellers,
            "needs_restock": restock_rows,
            "priorities": unique_priorities,
            "drawer": drawer,
            "drawer_expected": drawer_expected,
            "empty_shop": total_products.count() == 0,
            "show_financial_cards": role in {"OWNER", "MANAGER", "ACCOUNTANT", "ADMIN", "SUPER_ADMIN"},
            "show_stock_cards": role in {"OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"},
            "staff_scope": staff_user is not None,
            "insights": list(
                BusinessInsight.objects.filter(
                    business=business,
                    is_dismissed=False,
                ).order_by("-generated_at")[:5]
            ),
            "inventory_alerts": list(
                InventoryAlert.objects.filter(
                    business=business,
                    status="ACTIVE",
                ).select_related("product").order_by("-created_at")[:5]
            ),
            "ai_insight_titles": list(
                AIInsight.objects.filter(
                    business=business,
                    status="active",
                ).order_by("-score", "-created_at").values_list("title", flat=True)[:5]
            ),
        }
        cache.set(cache_key, context, 60)
    autopilot_week = {}
    if request.user.role in {"OWNER", "MANAGER"}:
        week_start = today - timedelta(days=today.weekday())
        activities = EngineActivity.objects.filter(
            business=business,
            status="EXECUTED",
            created_at__date__gte=week_start,
            created_at__date__lte=today,
        )
        activity_totals = activities.aggregate(
            actions=Count("id"),
            minutes=Sum("minutes_saved"),
        )
        impact_low = Decimal("0")
        impact_high = Decimal("0")
        impact_count = 0
        recommendations = AIRecommendation.objects.filter(
            business=business,
            status__in=["ACCEPTED", "DONE"],
            accepted_at__date__gte=week_start,
            accepted_at__date__lte=today,
        ).only("impact_estimate")
        for recommendation in recommendations:
            monthly_range = (recommendation.impact_estimate or {}).get("monthly_profit_kes", {})
            try:
                low = Decimal(str(monthly_range["low"]))
                high = Decimal(str(monthly_range["high"]))
            except (KeyError, ArithmeticError, TypeError, ValueError):
                continue
            if low <= high:
                impact_low += low
                impact_high += high
                impact_count += 1
        pending_approvals = ApprovalRequest.objects.filter(
            business=business,
            status="PENDING",
            expires_at__gt=timezone.now(),
        ).select_related("plan_item").order_by("created_at")
        pending_approval = next(
            (
                approval for approval in pending_approvals
                if request.user.role in approval.approver_roles
            ),
            None,
        )
        autopilot_week = {
            "actions": activity_totals["actions"] or 0,
            "minutes": activity_totals["minutes"] or 0,
            "impact_low": impact_low,
            "impact_high": impact_high,
            "impact_count": impact_count,
            "pending_approval": pending_approval,
        }
    return render(request, "retail/dashboard.html", {
        **context,
        "autopilot_week": autopilot_week,
    })


def _can_manage_purchasing(user):
    return user.is_superuser or user.role in {"OWNER", "MANAGER", "ADMIN"}


def purchasing_workspace_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.user.role == "STAFF":
            messages.error(request, "Staff do not have access to suppliers or purchase orders.")
            return redirect("dashboard")
        if request.user.role not in {"OWNER", "MANAGER", "ACCOUNTANT", "ADMIN", "SUPER_ADMIN"}:
            messages.error(request, "Your role does not have access to purchasing.")
            return redirect("dashboard")
        if request.user.role == "ACCOUNTANT" and request.method != "GET":
            messages.error(request, "Accountants have view-only access to purchasing.")
            return redirect("retail:suppliers")
        return view(request, *args, **kwargs)
    return wrapped


def _supplier_price_map(business, exclude_order_id=None):
    prices = {}
    received_lines = RetailPurchaseOrderReceiptItem.objects.filter(
        receipt__order__business=business
    ).select_related("receipt__order", "order_item__product").order_by("-receipt__received_at")
    ordered_lines = RetailPurchaseOrderItem.objects.filter(
        order__business=business
    ).select_related("order", "product").order_by("-order__created_at")
    if exclude_order_id:
        received_lines = received_lines.exclude(receipt__order_id=exclude_order_id)
        ordered_lines = ordered_lines.exclude(order_id=exclude_order_id)
    for line in received_lines:
        key = f"{line.receipt.order.supplier_id}:{line.order_item.product_id}"
        prices.setdefault(key, str(line.actual_unit_cost))
    for line in ordered_lines:
        key = f"{line.order.supplier_id}:{line.product_id}"
        prices.setdefault(key, str(line.unit_cost))
    return prices


def _save_purchase_order_lines(order, item_formset):
    rows = [
        line for line in item_formset.cleaned_data
        if line and line.get("product") and not line.get("DELETE")
    ]
    order.items.all().delete()
    RetailPurchaseOrderItem.objects.bulk_create([
        RetailPurchaseOrderItem(
            order=order,
            product=line["product"],
            quantity=line["quantity"],
            unit_cost=line["unit_cost"],
        )
        for line in rows
    ])
    order.total = sum(
        (line["quantity"] * line["unit_cost"] for line in rows),
        Decimal("0"),
    )
    order.save(update_fields=["total"])


@login_required
@business_required
@purchasing_workspace_required
def supplier_list_view(request):
    business = request.user.business
    supplier_form = RetailSupplierForm(prefix="supplier")
    if request.method == "POST" and request.POST.get("form_type") == "supplier":
        if not _can_manage_purchasing(request.user):
            messages.error(request, "Only an owner or manager can add suppliers.")
            return redirect(f"{reverse('retail:suppliers')}?tab=suppliers")
        supplier_form = RetailSupplierForm(request.POST, prefix="supplier")
        if supplier_form.is_valid():
            supplier = supplier_form.save(commit=False)
            supplier.business = business
            supplier.save()
            UserActivity.objects.create(
                user=request.user,
                business=business,
                action="CREATE",
                model_name="RetailSupplier",
                object_id=str(supplier.pk),
                changes={"name": supplier.name},
                ip_address=request.META.get("REMOTE_ADDR"),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )
            messages.success(request, f"Supplier {supplier.name} added.")
            return redirect(f"{reverse('retail:suppliers')}?tab=suppliers")
    elif request.method == "POST" and request.POST.get("form_type") == "order":
        # Keep the original form endpoint usable for existing integrations and demo seeding.
        if not _can_manage_purchasing(request.user):
            messages.error(request, "Only an owner or manager can create purchase orders.")
            return redirect("retail:suppliers")
        order_form = RetailPurchaseOrderForm(request.POST, prefix="order", business=business)
        item_formset = RetailPurchaseOrderItemFormSet(
            request.POST, prefix="items", form_kwargs={"business": business}
        )
        if order_form.is_valid() and item_formset.is_valid():
            with transaction.atomic():
                order = order_form.save(commit=False)
                order.business = business
                order.created_by = request.user
                order.status = request.POST.get("submit_status") if request.POST.get("submit_status") in {"DRAFT", "SENT"} else "DRAFT"
                order.save()
                _save_purchase_order_lines(order, item_formset)
            messages.success(request, f"Purchase order {order.order_number} created.")
            return redirect("retail:suppliers")

    tab = "suppliers" if request.method == "POST" and request.POST.get("form_type") == "supplier" else request.GET.get("tab", "orders")
    if tab not in {"orders", "suppliers"}:
        tab = "orders"
    status_filter = request.GET.get("status", "")
    valid_statuses = {value for value, _ in RetailPurchaseOrder.STATUS_CHOICES}
    orders = RetailPurchaseOrder.objects.filter(business=business)
    if status_filter in valid_statuses:
        orders = orders.filter(status=status_filter)
    else:
        status_filter = ""
    orders = orders.select_related("supplier").prefetch_related("items__product")[:100]
    suppliers = RetailSupplier.objects.filter(
        business=business,
        is_active=True,
    ).annotate(
        last_order_at=Max("purchase_orders__created_at"),
        amount_outstanding=Sum(
            "purchase_orders__total",
            filter=Q(purchase_orders__payment_status="UNPAID")
            & ~Q(purchase_orders__status__in=["DRAFT", "CANCELLED"]),
        ),
    )
    return render(request, "retail/suppliers.html", {
        "title": "Suppliers & Orders",
        "supplier_form": supplier_form,
        "suppliers": suppliers,
        "orders": orders,
        "tab": tab,
        "status_filter": status_filter,
        "can_manage": _can_manage_purchasing(request.user),
    })


@login_required
@business_required
@purchasing_workspace_required
def purchase_order_create_view(request, order_id=None):
    business = request.user.business
    if not _can_manage_purchasing(request.user):
        messages.error(request, "Only an owner or manager can create or edit purchase orders.")
        return redirect("retail:suppliers")
    order = None
    initial_lines = []
    if order_id:
        order = get_object_or_404(
            RetailPurchaseOrder.objects.filter(business=business),
            pk=order_id,
        )
        if order.status != "DRAFT" or order.items.filter(received_quantity__gt=0).exists():
            messages.error(request, "Only an unreceived draft purchase order can be edited.")
            return redirect("retail:purchase_order_detail", order_id=order.pk)
        initial_lines = list(order.items.values("product_id", "quantity", "unit_cost"))
        for line in initial_lines:
            line["product"] = line.pop("product_id")
    initial = {}
    if not order and request.method == "GET" and request.GET.get("supplier"):
        initial_supplier = RetailSupplier.objects.filter(
            pk=request.GET.get("supplier"),
            business=business,
            is_active=True,
        ).first()
        if initial_supplier:
            initial["supplier"] = initial_supplier
    order_form = RetailPurchaseOrderForm(
        request.POST or None,
        prefix="order",
        business=business,
        instance=order,
        initial=initial,
    )
    item_formset = RetailPurchaseOrderItemFormSet(
        request.POST or None,
        prefix="items",
        initial=initial_lines if request.method == "GET" else None,
        form_kwargs={"business": business},
    )
    if request.method == "POST":
        if order_form.is_valid() and item_formset.is_valid():
            with transaction.atomic():
                saved_order = order_form.save(commit=False)
                saved_order.business = business
                saved_order.created_by = saved_order.created_by or request.user
                if saved_order.pk is None:
                    saved_order.status = (
                        "SENT" if request.POST.get("submit_status") == "SENT" else "DRAFT"
                    )
                saved_order.save()
                _save_purchase_order_lines(saved_order, item_formset)
                UserActivity.objects.create(
                    user=request.user,
                    business=business,
                    action="UPDATE" if order else "CREATE",
                    model_name="RetailPurchaseOrder",
                    object_id=str(saved_order.pk),
                    changes={"status": saved_order.status, "total": str(saved_order.total)},
                    ip_address=request.META.get("REMOTE_ADDR"),
                    user_agent=request.META.get("HTTP_USER_AGENT", ""),
                )
            messages.success(request, f"Purchase order {saved_order.order_number} saved.")
            return redirect("retail:purchase_order_detail", order_id=saved_order.pk)
    products = list(Product.objects.filter(business=business, is_active=True).order_by("name"))
    default_prices = {str(product.pk): str(product.purchase_price) for product in products}
    return render(request, "retail/purchase_order_form.html", {
        "title": "Edit purchase order" if order else "New purchase order",
        "order": order,
        "order_form": order_form,
        "item_formset": item_formset,
        "products": products,
        "suppliers": RetailSupplier.objects.filter(business=business, is_active=True),
        "supplier_prices": _supplier_price_map(business),
        "default_prices": default_prices,
        "can_manage": True,
    })


@login_required
@business_required
@purchasing_workspace_required
@require_GET
def purchase_order_suggestions_view(request):
    business = request.user.business
    if not _can_manage_purchasing(request.user):
        return JsonResponse({"error": "Only an owner or manager can request reorder suggestions."}, status=403)
    supplier = get_object_or_404(
        RetailSupplier,
        pk=request.GET.get("supplier"),
        business=business,
        is_active=True,
    )
    products = Product.objects.filter(
        business=business,
        is_active=True,
        supplier_name__iexact=supplier.name,
        current_stock__lte=F("reorder_level"),
    ).order_by("name")
    price_map = _supplier_price_map(business)
    return JsonResponse({
        "items": [
            {
                "product_id": str(product.pk),
                "quantity": max(1, product.reorder_quantity - product.current_stock),
                "unit_cost": price_map.get(
                    f"{supplier.pk}:{product.pk}",
                    str(product.purchase_price),
                ),
            }
            for product in products
        ]
    })


@login_required
@business_required
@purchasing_workspace_required
def purchase_order_detail_view(request, order_id):
    business = request.user.business
    order = get_object_or_404(
        RetailPurchaseOrder.objects.filter(business=business)
        .select_related("supplier", "created_by")
        .prefetch_related(
            "items__product",
            "receipts__received_by",
            "receipts__items__order_item__product",
        ),
        pk=order_id,
    )
    if request.method == "POST":
        if not _can_manage_purchasing(request.user):
            messages.error(request, "Accountants have view-only access to purchase orders.")
            return redirect("retail:purchase_order_detail", order_id=order.pk)
        action = request.POST.get("action")
        if action == "mark_paid":
            if order.status == "CANCELLED":
                messages.error(request, "A cancelled purchase order cannot be marked paid.")
            elif order.payment_status != "PAID":
                order.payment_status = "PAID"
                order.save(update_fields=["payment_status"])
                UserActivity.objects.create(
                    user=request.user,
                    business=business,
                    action="UPDATE",
                    model_name="RetailPurchaseOrder",
                    object_id=str(order.pk),
                    changes={"payment_status": "PAID"},
                )
                messages.success(request, f"{order.order_number} marked as paid.")
            return redirect("retail:purchase_order_detail", order_id=order.pk)
        if action == "cancel":
            if order.status in {"RECEIVED", "CANCELLED"}:
                messages.error(request, "Only an open purchase order can be cancelled.")
            else:
                order.status = "CANCELLED"
                order.save(update_fields=["status"])
                UserActivity.objects.create(
                    user=request.user,
                    business=business,
                    action="UPDATE",
                    model_name="RetailPurchaseOrder",
                    object_id=str(order.pk),
                    changes={"status": "CANCELLED"},
                )
                messages.success(request, f"{order.order_number} cancelled. Received stock remains in inventory.")
            return redirect("retail:purchase_order_detail", order_id=order.pk)
        messages.error(request, "Choose a valid purchase-order action.")
    share_text = (
        f"Purchase order {order.order_number} from {business.name} for "
        f"{order.supplier.name}, total {business.currency} {order.total:.2f}. "
        f"{request.build_absolute_uri(reverse('retail:purchase_order_detail', args=[order.pk]))}"
    )
    return render(request, "retail/purchase_order_detail.html", {
        "title": order.order_number,
        "order": order,
        "can_manage": _can_manage_purchasing(request.user),
        "share_url": f"https://wa.me/?text={urlencode({'text': share_text})}",
    })


@login_required
@business_required
@purchasing_workspace_required
def supplier_detail_view(request, supplier_id):
    business = request.user.business
    supplier = get_object_or_404(
        RetailSupplier,
        pk=supplier_id,
        business=business,
    )
    orders = supplier.purchase_orders.select_related("supplier").prefetch_related(
        "items__product", "receipts__items__order_item__product"
    )
    grouped = {}
    for item in RetailPurchaseOrderItem.objects.filter(
        order__business=business,
        order__supplier=supplier,
    ).select_related("product", "order").order_by("product__name", "-order__created_at"):
        grouped.setdefault(item.product_id, {
            "product": item.product,
            "orders": [],
            "receipts": [],
        })["orders"].append(item)
    for receipt_item in RetailPurchaseOrderReceiptItem.objects.filter(
        receipt__order__business=business,
        receipt__order__supplier=supplier,
    ).select_related("receipt__order", "order_item__product").order_by(
        "order_item__product__name", "-receipt__received_at"
    ):
        grouped.setdefault(receipt_item.order_item.product_id, {
            "product": receipt_item.order_item.product,
            "orders": [],
            "receipts": [],
        })["receipts"].append(receipt_item)
    return render(request, "retail/supplier_detail.html", {
        "title": supplier.name,
        "supplier": supplier,
        "orders": orders,
        "product_history": sorted(grouped.values(), key=lambda row: row["product"].name.casefold()),
        "order_statuses": RetailPurchaseOrder.STATUS_CHOICES,
        "can_manage": _can_manage_purchasing(request.user),
    })


@login_required
@business_required
@purchasing_workspace_required
def purchase_order_receive_view(request, order_id):
    business = request.user.business
    order = get_object_or_404(
        RetailPurchaseOrder.objects.filter(business=business).select_related("supplier"),
        pk=order_id,
    )
    if not _can_manage_purchasing(request.user):
        messages.error(request, "Only an owner or manager can receive purchase orders.")
        return redirect("retail:purchase_order_detail", order_id=order.pk)
    if order.status in {"RECEIVED", "CANCELLED"}:
        messages.error(request, "This purchase order cannot receive more stock.")
        return redirect("retail:purchase_order_detail", order_id=order.pk)
    items = list(order.items.select_related("product").order_by("product__name"))
    price_map = _supplier_price_map(business, exclude_order_id=order.pk)
    for item in items:
        item.last_supplier_cost = Decimal(price_map.get(
            f"{order.supplier_id}:{item.product_id}",
            str(item.product.purchase_price),
        ))
        item.cost_warning_text = ""
        item.cost_warning_is_up = False
        if item.last_supplier_cost > 0 and item.unit_cost != item.last_supplier_cost:
            percentage = (
                (item.unit_cost - item.last_supplier_cost)
                / item.last_supplier_cost
                * Decimal("100")
            ).quantize(Decimal("0.1"))
            direction = "up" if percentage > 0 else "down"
            item.cost_warning_is_up = percentage > 0
            item.cost_warning_text = (
                f"Price {direction} {abs(percentage):.1f}% since last order."
            )
    if request.method == "POST":
        with transaction.atomic():
            order = get_object_or_404(
                RetailPurchaseOrder.objects.select_for_update(),
                pk=order.pk,
                business=business,
            )
            items = list(order.items.select_related("product").select_for_update())
            received_quantities = {}
            actual_costs = {}
            for item in items:
                try:
                    quantity = int(request.POST.get(f"received_{item.pk}", "0") or "0")
                    cost = Decimal(
                        request.POST.get(f"cost_{item.pk}") or str(item.unit_cost)
                    )
                except (TypeError, ValueError, InvalidOperation):
                    messages.error(request, "Enter valid quantities and unit costs for received items.")
                    return redirect("retail:purchase_order_receive", order_id=order.pk)
                if quantity < 0 or quantity > item.remaining_quantity:
                    messages.error(
                        request,
                        f"Quantity for {item.product.name} must be between 0 and {item.remaining_quantity}.",
                    )
                    return redirect("retail:purchase_order_receive", order_id=order.pk)
                if not cost.is_finite() or cost < 0 or cost >= Decimal("10000000000"):
                    messages.error(request, f"Enter a valid actual cost for {item.product.name}.")
                    return redirect("retail:purchase_order_receive", order_id=order.pk)
                quantized_cost = cost.quantize(Decimal("0.01"))
                if quantized_cost != cost or quantized_cost >= Decimal("10000000000"):
                    messages.error(request, f"Enter a cost with up to two decimal places for {item.product.name}.")
                    return redirect("retail:purchase_order_receive", order_id=order.pk)
                received_quantities[item.pk] = quantity
                actual_costs[item.pk] = quantized_cost
            if not any(received_quantities.values()):
                messages.error(request, "Enter at least one received quantity.")
                return redirect("retail:purchase_order_receive", order_id=order.pk)
            receipt = RetailPurchaseOrderReceipt.objects.create(
                order=order,
                received_by=request.user,
            )
            for item in items:
                quantity = received_quantities[item.pk]
                if not quantity:
                    continue
                product = Product.objects.select_for_update().get(
                    pk=item.product_id,
                    business=business,
                )
                actual_cost = actual_costs[item.pk]
                RetailPurchaseOrderReceiptItem.objects.create(
                    receipt=receipt,
                    order_item=item,
                    quantity=quantity,
                    actual_unit_cost=actual_cost,
                )
                InventoryTransaction.objects.create(
                    business=business,
                    product=product,
                    transaction_type="RECEIVED",
                    quantity=quantity,
                    unit_cost=actual_cost,
                    reference_type="PURCHASE_ORDER",
                    reference_id=str(order.id),
                    reference_number=order.order_number,
                    notes=f"Received from {order.supplier.name} on receipt {receipt.pk}",
                    status="COMPLETED",
                    created_by=request.user,
                )
                product.purchase_price = actual_cost
                product.save(update_fields=["purchase_price", "updated_at"])
                item.received_quantity += quantity
                item.save(update_fields=["received_quantity"])
                if product.current_stock > product.reorder_level:
                    InventoryAlert.objects.filter(
                        business=business,
                        product=product,
                        alert_type__in=["LOW_STOCK", "OUT_OF_STOCK"],
                        status="ACTIVE",
                    ).update(
                        status="RESOLVED",
                        resolved_at=timezone.now(),
                        resolved_by=request.user,
                        resolution_notes=f"Stock received on {order.order_number}.",
                    )
            order.status = (
                "PARTIAL"
                if order.items.filter(received_quantity__lt=F("quantity")).exists()
                else "RECEIVED"
            )
            order.save(update_fields=["status"])
            UserActivity.objects.create(
                user=request.user,
                business=business,
                action="UPDATE",
                model_name="RetailPurchaseOrder",
                object_id=str(order.pk),
                changes={
                    "receipt": str(receipt.pk),
                    "status": order.status,
                    "quantities": {
                        str(item_id): quantity for item_id, quantity in received_quantities.items()
                    },
                },
                ip_address=request.META.get("REMOTE_ADDR"),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )
        messages.success(request, f"Received stock for {order.order_number}. Inventory and costs are updated.")
        return redirect("retail:purchase_order_detail", order_id=order.pk)

    return render(request, "retail/purchase_order_receive.html", {
        "title": f"Receive {order.order_number}",
        "order": order,
        "items": items,
    })


@login_required
@business_required
@retail_workspace_required
def cash_drawer_view(request):
    business = request.user.business
    role = request.user.role
    can_manage = request.user.is_superuser or role in {"OWNER", "MANAGER", "ADMIN"}
    read_only = role == "ACCOUNTANT" or role in {"ADMIN", "SUPER_ADMIN"} and not request.user.is_superuser
    sessions = CashDrawerSession.objects.filter(business=business).select_related(
        "opened_by", "closed_by", "branch"
    )
    visible_sessions = sessions if can_manage or read_only else sessions.filter(opened_by=request.user)
    open_sessions = visible_sessions.filter(closed_at__isnull=True)
    active_session = None
    selected_id = request.GET.get("session") or request.POST.get("session_id")
    if selected_id:
        if can_manage or read_only:
            active_session = open_sessions.filter(pk=selected_id).first()
        else:
            active_session = open_sessions.filter(opened_by=request.user).first()
    else:
        active_session = open_sessions.filter(opened_by=request.user).first() or open_sessions.first()
    open_form = DrawerOpenForm()
    close_form = DrawerCloseForm()
    payout_form = CashDrawerPayoutForm()
    addition_form = CashDrawerAdditionForm()
    branch = business.branches.filter(is_active=True, is_main=True).first()
    if request.method == "POST":
        if read_only:
            messages.error(request, "Your role has view-only access to cash drawers.")
            return redirect("retail:cash_drawer")
        action = request.POST.get("action")
        if action == "open":
            open_form = DrawerOpenForm(request.POST)
            if open_form.is_valid():
                with transaction.atomic():
                    Business.objects.select_for_update().get(pk=business.pk)
                    active = CashDrawerSession.objects.filter(
                        business=business, opened_by=request.user, closed_at__isnull=True
                    ).exists()
                    if active:
                        messages.error(request, "You already have an open cash drawer.")
                    else:
                        session = CashDrawerSession.objects.create(
                            business=business,
                            opened_by=request.user,
                            branch=branch,
                            opening_balance=open_form.cleaned_data["opening_balance"],
                            expected_balance=open_form.cleaned_data["opening_balance"],
                        )
                        _log_drawer_activity(request, "CREATE", session, {
                            "opened": True,
                            "opening_float": str(session.opening_balance),
                        })
                        messages.success(request, "Cash drawer opened.")
                return redirect("retail:cash_drawer")
        elif action == "close" and active_session:
            close_form = DrawerCloseForm(request.POST)
            if close_form.is_valid():
                totals = _drawer_breakdown(active_session)
                expected = totals["expected"]
                counted = close_form.cleaned_data["counted_balance"]
                variance = counted - expected
                reason = close_form.cleaned_data["variance_reason"].strip()
                variance_limit = business.preferences.get("cash_drawer_variance_limit", 500)
                try:
                    variance_limit = Decimal(str(variance_limit))
                except (InvalidOperation, TypeError):
                    variance_limit = Decimal("500")
                if abs(variance) > variance_limit and not reason:
                    close_form.add_error(
                        "variance_reason",
                        f"Add a note when the variance is over {business.currency} {variance_limit:.2f}.",
                    )
                else:
                    active_session.closed_by = request.user
                    active_session.closed_at = timezone.now()
                    active_session.expected_balance = expected
                    active_session.counted_balance = counted
                    active_session.variance = variance
                    active_session.variance_reason = reason
                    active_session.save(update_fields=[
                        "closed_by", "closed_at", "expected_balance",
                        "counted_balance", "variance", "variance_reason",
                    ])
                    _log_drawer_activity(request, "UPDATE", active_session, {
                        "closed": True,
                        "expected": str(expected),
                        "counted": str(counted),
                        "variance": str(variance),
                        "variance_reason": reason,
                    })
                    messages.success(request, "Cash drawer closed and reconciled.")
                    return redirect("retail:cash_drawer_detail", session_id=active_session.pk)
        elif action == "payout" and active_session:
            payout_form = CashDrawerPayoutForm(request.POST)
            if payout_form.is_valid():
                expected = _drawer_breakdown(active_session)["expected"]
                if payout_form.cleaned_data["amount"] > expected:
                    payout_form.add_error("amount", "Payout cannot exceed the expected drawer balance.")
                else:
                    payout = payout_form.save(commit=False)
                    payout.session = active_session
                    payout.created_by = request.user
                    payout.save()
                    _log_drawer_activity(request, "CREATE", active_session, {
                        "payout": str(payout.amount),
                        "reason": payout.get_payout_type_display(),
                        "note": payout.description,
                    })
                    messages.success(request, "Cash payout recorded.")
                    return redirect(f"{reverse('retail:cash_drawer')}?session={active_session.pk}")
        elif action == "addition" and active_session:
            addition_form = CashDrawerAdditionForm(request.POST)
            if addition_form.is_valid():
                addition = addition_form.save(commit=False)
                addition.session = active_session
                addition.created_by = request.user
                addition.save()
                _log_drawer_activity(request, "CREATE", active_session, {
                    "cash_added": str(addition.amount),
                    "note": addition.note,
                })
                messages.success(request, "Cash added to the drawer.")
                return redirect(f"{reverse('retail:cash_drawer')}?session={active_session.pk}")
        else:
            messages.error(request, "Open a drawer before recording payouts or closing it.")
    totals = None
    payouts = []
    additions = []
    if active_session:
        totals = _drawer_breakdown(active_session)
        payouts = active_session.payouts.all()
        additions = active_session.cash_additions.all()
    variance_limit = business.preferences.get("cash_drawer_variance_limit", 500)
    try:
        variance_limit = Decimal(str(variance_limit))
    except (InvalidOperation, TypeError):
        variance_limit = Decimal("500")
    history = list(visible_sessions[:30])
    for session in history:
        session.display_expected_balance = (
            session.expected_balance
            if session.closed_at
            else _drawer_breakdown(session)["expected"]
        )
        if session.variance is None or session.variance == 0:
            session.variance_class = "is-ok"
        elif abs(session.variance) > variance_limit:
            session.variance_class = "is-alert"
        else:
            session.variance_class = "is-warning"
    can_operate = not read_only and active_session is not None
    return render(request, "retail/cash_drawer.html", {
        "title": "Cash Drawer",
        "active_session": active_session,
        "open_sessions": open_sessions,
        "open_form": open_form,
        "close_form": close_form,
        "payout_form": payout_form,
        "addition_form": addition_form,
        "totals": totals,
        "payouts": payouts,
        "additions": additions,
        "history": history,
        "can_manage": can_manage,
        "can_operate": can_operate,
        "read_only": read_only,
        "variance_limit": variance_limit,
    })


@login_required
@business_required
@retail_workspace_required
def cash_drawer_detail_view(request, session_id):
    business = request.user.business
    session = get_object_or_404(
        CashDrawerSession.objects.select_related("opened_by", "closed_by", "branch"),
        pk=session_id,
        business=business,
    )
    if request.user.role == "STAFF" and session.opened_by_id != request.user.pk:
        return redirect("retail:cash_drawer")
    as_of = session.closed_at or timezone.now()
    totals = _drawer_breakdown(session, as_of=as_of)
    variance_limit = business.preferences.get("cash_drawer_variance_limit", 500)
    try:
        variance_limit = Decimal(str(variance_limit))
    except (InvalidOperation, TypeError):
        variance_limit = Decimal("500")
    if session.variance is None or session.variance == 0:
        variance_class = "is-ok"
    elif abs(session.variance) > variance_limit:
        variance_class = "is-alert"
    else:
        variance_class = "is-warning"
    return render(request, "retail/cash_drawer_detail.html", {
        "title": "Drawer session",
        "session": session,
        "totals": totals,
        "payouts": session.payouts.all(),
        "additions": session.cash_additions.all(),
        "variance_limit": variance_limit,
        "variance_class": variance_class,
        "read_only": request.user.role == "ACCOUNTANT",
    })


@login_required
@business_required
@stock_workflow_workspace_required
def credit_view(request):
    business = request.user.business
    if request.method == "POST":
        action = request.POST.get("action")
        sale_id = request.POST.get("sale_id")
        if action == "due_date":
            sale = get_object_or_404(
                Sale, id=sale_id, business=business, payment_method="CREDIT", balance_due__gt=0
            )
            due_date = request.POST.get("due_date") or None
            promised_to_pay_date = request.POST.get("promised_to_pay_date") or None
            try:
                due_date = datetime.strptime(due_date, "%Y-%m-%d").date() if due_date else None
                promised_to_pay_date = (
                    datetime.strptime(promised_to_pay_date, "%Y-%m-%d").date()
                    if promised_to_pay_date else None
                )
            except ValueError:
                messages.error(request, "Enter valid due and promised-to-pay dates.")
            else:
                RetailCreditDue.objects.update_or_create(
                    business=business,
                    sale=sale,
                    defaults={
                        "due_date": due_date,
                        "promised_to_pay_date": promised_to_pay_date,
                    },
                )
                messages.success(request, f"Credit dates updated for {sale.sale_number}.")
            return redirect("retail:credit")
        if action == "payment":
            try:
                amount = Decimal(request.POST.get("amount", "0"))
            except InvalidOperation:
                amount = Decimal("0")
            method = request.POST.get("payment_method", "")
            if method not in {"CASH", "M-PESA", "BANK", "CARD", "OTHER"} or amount <= 0:
                messages.error(request, "Enter a valid payment amount and payment method.")
                return redirect("retail:credit")
            with transaction.atomic():
                sale = get_object_or_404(
                    Sale.objects.select_for_update(),
                    id=sale_id,
                    business=business,
                    payment_method="CREDIT",
                    balance_due__gt=0,
                )
                if amount > sale.balance_due:
                    messages.error(request, "Payment cannot exceed the outstanding balance.")
                    return redirect("retail:credit")
                Payment.objects.create(
                    sale=sale,
                    business=business,
                    amount=amount,
                    payment_method=method,
                    payment_status="COMPLETED",
                    reference_number=request.POST.get("reference_number", "").strip(),
                    notes=request.POST.get("notes", "").strip(),
                    created_by=request.user,
                )
                sale.amount_paid += amount
                sale.save(update_fields=["amount_paid", "balance_due", "payment_status", "updated_at"])
            messages.success(request, f"Payment recorded for {sale.sale_number}.")
            return redirect("retail:credit")
        messages.error(request, "Choose a valid credit action.")
        return redirect("retail:credit")

    today = timezone.localdate()
    sales = list(
        Sale.objects.filter(
            business=business,
            payment_method="CREDIT",
            balance_due__gt=0,
        ).select_related("customer").prefetch_related("payments").order_by("sale_date")
    )
    due_dates = {
        due.sale_id: due
        for due in RetailCreditDue.objects.filter(business=business, sale__in=sales)
    }
    rows = []
    for sale in sales:
        due = due_dates.get(sale.id)
        customer = sale.customer
        wa_link = ""
        whatsapp_status = ""
        if customer:
            if not customer.message_consent:
                whatsapp_status = "WhatsApp consent not recorded"
            elif not customer.phone:
                whatsapp_status = "Add a customer phone number"
            else:
                try:
                    phone = normalize_phone(customer.phone)
                except ValueError:
                    whatsapp_status = "Update the phone number to a valid mobile number"
                else:
                    promised_date = (due.promised_to_pay_date or due.due_date) if due else None
                    date_text = promised_date.strftime("%d %b %Y").lstrip("0") if promised_date else "your agreed date"
                    if customer.preferred_language == "sw":
                        message = (
                            f"Habari {customer.name}, huu ni ukumbusho wa malipo kutoka "
                            f"{business.name}. Salio la {business.currency or 'KES'} "
                            f"{sale.balance_due:,.2f} kwa ankara {sale.sale_number} linatarajiwa "
                            f"{date_text}. Ikiwa tayari umelipa, tafadhali puuza ujumbe huu. Asante."
                        )
                    else:
                        message = (
                            f"Hello {customer.name}, this is a friendly payment reminder from "
                            f"{business.name}. The outstanding balance of {business.currency or 'KES'} "
                            f"{sale.balance_due:,.2f} for invoice {sale.sale_number} is due "
                            f"{date_text}. If you have already paid, please disregard this message. Thank you."
                        )
                    wa_link = f"https://wa.me/{phone}?{urlencode({'text': message})}"
        rows.append({
            "sale": sale,
            "due": due,
            "overdue": bool(due and due.due_date and due.due_date < today),
            "wa_link": wa_link,
            "whatsapp_status": whatsapp_status,
        })
    balances = [sale.balance_due for sale in sales]
    return render(request, "retail/credit.html", {
        "title": "Debts & Credit",
        "rows": rows,
        "today": today,
        "outstanding_total": sum(balances, Decimal("0")),
        "overdue_total": sum(
            (row["sale"].balance_due for row in rows if row["overdue"]), Decimal("0")
        ),
        "customer_count": len({sale.customer_id for sale in sales if sale.customer_id}),
        "average_balance": sum(balances, Decimal("0")) / len(sales) if sales else Decimal("0"),
    })
