import csv

from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Max, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from datetime import timedelta
from django.views.decorators.http import require_POST
from django.db import transaction
from django.db.models import Count, Max, Q, Sum, F
from decimal import Decimal

from accounts.decorators import business_required
from accounts.models import UserActivity
from .forms import CustomerFeedbackForm, CustomerForm
from .models import Customer
from sales.models import Sale, Payment
from sales.mpesa import normalize_phone
from retail.models import RetailCreditDue


def _customer_whatsapp_phone(customer):
    if not customer.message_consent or not customer.phone:
        return ""
    try:
        return normalize_phone(customer.phone)
    except ValueError:
        return ""


@login_required
@business_required
def customer_list_view(request):
    business = request.user.business
    all_customers = Customer.objects.filter(business=business, is_active=True)
    customers = Customer.objects.filter(business=business)
    search = request.GET.get("search", "").strip()
    if search:
        customers = customers.filter(
            Q(name__icontains=search) | Q(phone__icontains=search) | Q(email__icontains=search)
        )
    customers = customers.annotate(
        order_count=Count("sales", distinct=True),
        total_spent=Sum("sales__total"),
        last_purchase=Max("sales__sale_date"),
        outstanding_credit=Sum(
            "sales__balance_due",
            filter=Q(sales__payment_method="CREDIT", sales__balance_due__gt=0),
        ),
        overdue_credit=Sum(
            "sales__balance_due",
            filter=Q(
                sales__payment_method="CREDIT",
                sales__balance_due__gt=0,
                sales__retail_credit_due__due_date__lt=timezone.localdate(),
            ),
        ),
    )
    segment = request.GET.get("segment", "all")
    if segment == "owe":
        customers = customers.filter(outstanding_credit__gt=0)
    elif segment == "overdue":
        customers = customers.filter(overdue_credit__gt=0)
    elif segment == "top":
        customers = customers.filter(order_count__gt=0).order_by("-total_spent", "name")
    elif segment == "inactive":
        customers = customers.filter(
            Q(last_purchase__isnull=True)
            | Q(last_purchase__lt=timezone.now() - timedelta(days=30))
        )
    credit_filter = request.GET.get("credit", "")
    if credit_filter == "yes":
        customers = customers.filter(outstanding_credit__gt=0)
    elif credit_filter == "no":
        customers = customers.filter(Q(outstanding_credit__isnull=True) | Q(outstanding_credit=0))
    activity_filter = request.GET.get("activity", "")
    if activity_filter == "new":
        customers = customers.filter(created_at__date__gte=timezone.localdate().replace(day=1))
    elif activity_filter == "repeat":
        customers = customers.filter(order_count__gte=2)
    elif activity_filter == "inactive":
        customers = customers.filter(
            Q(last_purchase__isnull=True)
            | Q(last_purchase__lt=timezone.now() - timedelta(days=90))
        )

    page_obj = Paginator(customers.order_by("name"), 20).get_page(request.GET.get("page"))
    for customer in page_obj:
        customer.whatsapp_phone = _customer_whatsapp_phone(customer)
    month_start = timezone.localdate().replace(day=1)
    purchased_customers = all_customers.annotate(order_count=Count("sales", distinct=True)).filter(
        order_count__gt=0
    )
    repeated_customers = purchased_customers.filter(order_count__gte=2).count()
    inactive_customers = all_customers.annotate(last_purchase=Max("sales__sale_date")).filter(
        Q(last_purchase__isnull=True)
        | Q(last_purchase__lt=timezone.now() - timedelta(days=90))
    ).count()
    outstanding_credit = Sale.objects.filter(
        business=business, payment_method="CREDIT", balance_due__gt=0
    )
    overdue_credit = outstanding_credit.filter(
        retail_credit_due__due_date__lt=timezone.localdate()
    )
    inactive_count = all_customers.annotate(
        last_purchase=Max("sales__sale_date")
    ).filter(
        Q(last_purchase__isnull=True)
        | Q(last_purchase__lt=timezone.now() - timedelta(days=30))
    ).count()
    can_manage_credit = request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "ADMIN"}
    can_record_credit_sale = (
        request.user.is_superuser
        or request.user.has_permission("record_sales")
        or request.user.role in {"OWNER", "MANAGER", "ADMIN"}
    )
    return render(request, "customers/list.html", {
        "page_obj": page_obj,
        "search": search,
        "customer_count": all_customers.count(),
        "new_this_month": all_customers.filter(created_at__date__gte=month_start).count(),
        "repeat_rate": round(
            repeated_customers / purchased_customers.count() * 100
        ) if purchased_customers.exists() else 0,
        "repeat_customers": repeated_customers,
        "inactive_customers": inactive_customers,
        "credit_total": outstanding_credit.aggregate(total=Sum("balance_due"))["total"] or 0,
        "credit_customers": outstanding_credit.values("customer_id").distinct().count(),
        "overdue_amount": overdue_credit.aggregate(total=Sum("balance_due"))["total"] or Decimal("0"),
        "inactive_count": inactive_count,
        "segment": segment,
        "can_manage_credit": can_manage_credit,
        "can_record_credit_sale": can_record_credit_sale,
        "credit_filter": credit_filter,
        "activity_filter": activity_filter,
        "current_month": timezone.localdate().strftime("%Y-%m"),
        "title": "Customers",
    })


@login_required
@business_required
def customer_export_view(request):
    customers = Customer.objects.filter(
        business=request.user.business, is_active=True
    ).annotate(
        order_count=Count("sales", distinct=True),
        total_spent=Sum("sales__total"),
        last_purchase=Max("sales__sale_date"),
        outstanding_credit=Sum(
            "sales__balance_due",
            filter=Q(sales__payment_method="CREDIT", sales__balance_due__gt=0),
        ),
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="customers.csv"'
    writer = csv.writer(response)
    writer.writerow([
        "Name", "Phone", "Email", "Last purchase", "Purchases",
        "Lifetime spend", "Outstanding credit",
    ])
    for customer in customers:
        writer.writerow([
            customer.name,
            customer.phone,
            customer.email,
            customer.last_purchase.isoformat() if customer.last_purchase else "",
            customer.order_count,
            customer.total_spent or 0,
            customer.outstanding_credit or 0,
        ])
    return response


@login_required
@business_required
def customer_create_view(request):
    if request.method == "POST":
        form = CustomerForm(request.POST)
        if request.user.role == "STAFF" and "credit_limit" in form.fields:
            form.fields.pop("credit_limit")
        if form.is_valid():
            customer = form.save(commit=False)
            customer.business = request.user.business
            customer.save()
            UserActivity.objects.create(
                user=request.user,
                action="CREATE",
                model_name="Customer",
                object_id=str(customer.id),
                business=request.user.business,
            )
            messages.success(request, f'Customer "{customer.name}" added.')
            return redirect("customers:detail", customer_id=customer.id)
    else:
        form = CustomerForm()
    return render(request, "customers/form.html", {"form": form, "title": "Add Customer"})


@login_required
@business_required
def customer_detail_view(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id, business=request.user.business)
    sales = customer.sales.all().order_by("-sale_date")[:20]
    all_sales = customer.sales.all().order_by("sale_date")
    feedback = customer.feedback.all()[:10]
    sales_summary = customer.sales.aggregate(
        purchases=Count("id"),
        spent=Sum("total"),
        balance=Sum("balance_due", filter=Q(payment_method="CREDIT", balance_due__gt=0)),
    )
    payments = Payment.objects.filter(
        business=request.user.business,
        sale__customer=customer,
    ).exclude(payment_status="REFUNDED").order_by("-payment_date")
    credit_sales = customer.sales.filter(
        payment_method="CREDIT",
        balance_due__gt=0,
    ).select_related("retail_credit_due").order_by("sale_date")
    overdue_sales = customer.sales.filter(
        payment_method="CREDIT",
        balance_due__gt=0,
        retail_credit_due__due_date__lt=timezone.localdate(),
    )
    overdue_amount = overdue_sales.aggregate(total=Sum("balance_due"))["total"] or Decimal("0")
    credit_usage = (
        float(sales_summary["balance"] or 0) / float(customer.credit_limit) * 100
        if customer.credit_limit else 0
    )
    credit_usage = max(0, min(100, credit_usage))
    can_manage_credit = request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "ADMIN"}
    on_time_credit_sales = 0
    for credit_sale in customer.sales.filter(
        payment_method="CREDIT",
        balance_due=0,
    ).select_related("retail_credit_due").prefetch_related("payments"):
        due_record = getattr(credit_sale, "retail_credit_due", None)
        promised_date = (
            (due_record.promised_to_pay_date or due_record.due_date)
            if due_record else None
        )
        completed_payments = [
            payment for payment in credit_sale.payments.all()
            if payment.payment_status == "COMPLETED"
        ]
        if promised_date and completed_payments:
            last_payment_date = max(
                timezone.localtime(payment.payment_date).date()
                for payment in completed_payments
            )
            if last_payment_date <= promised_date:
                on_time_credit_sales += 1
    last_purchase = customer.sales.order_by("-sale_date").first()
    insight = None
    if last_purchase:
        sale_dates = list(
            all_sales.values_list("sale_date", flat=True)
        )
        gaps = [
            (right.date() - left.date()).days
            for left, right in zip(sale_dates, sale_dates[1:])
            if right > left
        ]
        avg_days = sum(gaps) / len(gaps) if gaps else None
        days_since = (timezone.localdate() - timezone.localtime(last_purchase.sale_date).date()).days
        if avg_days:
            insight = f"Usually buys every {round(avg_days)} days; last purchase {days_since} days ago."
        else:
            insight = f"Last purchase {days_since} days ago."
    if request.method == "POST":
        fb_form = CustomerFeedbackForm(request.POST)
        if fb_form.is_valid():
            item = fb_form.save(commit=False)
            item.customer = customer
            item.business = request.user.business
            item.save()
            messages.success(request, "Feedback saved.")
            return redirect("customers:detail", customer_id=customer.id)
    else:
        fb_form = CustomerFeedbackForm()
    customer_whatsapp_phone = _customer_whatsapp_phone(customer)
    return render(request, "customers/detail.html", {
        "customer": customer,
        "customer_whatsapp_phone": customer_whatsapp_phone,
        "sales": sales,
        "feedback": feedback,
        "fb_form": fb_form,
        "sales_summary": sales_summary,
        "payments": payments,
        "credit_sales": credit_sales,
        "overdue_amount": overdue_amount,
        "credit_usage": credit_usage,
        "insight": insight,
        "can_manage_credit": can_manage_credit,
        "can_record_credit_sale": (
            request.user.is_superuser
            or request.user.has_permission("record_sales")
            or request.user.role in {"OWNER", "MANAGER", "ADMIN"}
        ),
        "on_time_credit_sales": on_time_credit_sales,
        "can_record_payment": request.user.is_superuser or request.user.has_permission("record_sales") or request.user.role in {"ACCOUNTANT"},
        "title": customer.name,
    })


@login_required
@business_required
def customer_update_view(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id, business=request.user.business)
    can_manage_credit = request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "ADMIN"}
    if not can_manage_credit and request.user.role not in {"STAFF"}:
        return redirect("customers:detail", customer_id=customer.id)
    if request.method == "POST" and request.user.role == "STAFF":
        return redirect("customers:detail", customer_id=customer.id)
    if request.method == "POST":
        form = CustomerForm(request.POST, instance=customer)
        if not can_manage_credit and "credit_limit" in form.fields:
            form.fields.pop("credit_limit")
        if form.is_valid():
            form.save()
            messages.success(request, "Customer updated.")
            return redirect("customers:detail", customer_id=customer.id)
    else:
        form = CustomerForm(instance=customer)
    return render(request, "customers/form.html", {"form": form, "customer": customer, "title": "Edit Customer"})


@login_required
@business_required
@require_POST
def customer_delete_view(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id, business=request.user.business)
    customer.delete()
    messages.success(request, "Customer deleted.")
    return redirect("customers:list")


@login_required
@business_required
@require_POST
@transaction.atomic
def customer_record_payment_view(request, customer_id):
    customer = get_object_or_404(
        Customer.objects.select_for_update(),
        id=customer_id,
        business=request.user.business,
    )
    if not (
        request.user.is_superuser
        or request.user.has_permission("record_sales")
        or request.user.role in {"ACCOUNTANT"}
    ):
        return JsonResponse(
            {"error": "You do not have permission to record customer payments."},
            status=403,
        )
    try:
        amount = Decimal(request.POST.get("amount", "0"))
    except Exception:
        amount = Decimal("0")
    if amount <= 0:
        return JsonResponse({"error": "Enter an amount greater than zero."}, status=400)
    method = request.POST.get("method", "CASH").upper()
    if method not in {"CASH", "M-PESA", "CARD", "BANK", "OTHER"}:
        method = "OTHER"
    reference = request.POST.get("reference", "").strip()
    date_value = request.POST.get("date", "")

    outstanding_sales = list(
        Sale.objects.select_for_update().filter(
            business=request.user.business,
            customer=customer,
            payment_method="CREDIT",
            balance_due__gt=0,
        ).exclude(payment_status="REFUNDED").order_by("sale_date", "created_at")
    )
    outstanding_before = sum((sale.balance_due for sale in outstanding_sales), Decimal("0"))
    if amount > outstanding_before:
        return JsonResponse(
            {
                "error": f"Payment exceeds the current outstanding balance of KES {outstanding_before:,.2f}.",
                "balance": str(outstanding_before),
            },
            status=400,
        )

    remaining = amount
    allocated_to = []
    for sale in outstanding_sales:
        if remaining <= 0:
            break
        allocation = min(remaining, sale.balance_due)
        payment = Payment.objects.create(
            sale=sale,
            business=request.user.business,
            amount=allocation,
            payment_method=method,
            payment_status="COMPLETED",
            mpesa_receipt=reference if method == "M-PESA" else "",
            reference_number=reference,
            receipt_number=sale.sale_number,
            notes="Customer account payment.",
            created_by=request.user,
        )
        sale.amount_paid = sale.amount_paid + allocation
        sale.save(update_fields=["amount_paid", "payment_status", "balance_due", "updated_at"])
        remaining -= allocation
        allocated_to.append(str(sale.pk))

    outstanding_after = sum(
        (sale.balance_due for sale in outstanding_sales),
        Decimal("0"),
    )
    UserActivity.objects.create(
        user=request.user,
        action="CREATE",
        model_name="CustomerPayment",
        object_id=str(customer.id),
        changes={
            "amount": str(amount),
            "method": method,
            "reference": reference,
            "outstanding_before": str(outstanding_before),
            "outstanding_after": str(outstanding_after),
            "sales": allocated_to,
        },
        business=request.user.business,
        ip_address=request.META.get("REMOTE_ADDR"),
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
    )
    return JsonResponse({
        "success": True,
        "amount": str(amount),
        "previous_balance": str(outstanding_before),
        "new_balance": str(outstanding_after),
    })
