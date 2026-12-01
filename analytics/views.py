from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse, HttpResponse
from django.db import models, transaction
from django.db.models import Q, Sum, Count, Avg, F, Max, Min
from django.db.models.functions import TruncDate
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from datetime import datetime, timedelta, date
import json
import calendar

from businesses.models import Business
from sales.models import Sale, SaleItem, Payment
from products.models import Product, Category
from customers.models import Customer
from expenses.models import Expense
from inventory.models import InventoryTransaction, InventoryAlert
from .models import DashboardWidget, BusinessMetric, BusinessInsight, ExportLog

from accounts.decorators import business_required, role_required
from accounts.models import UserActivity
from ai_engine.services import run_intelligence_pipeline
from businesses.capabilities import (
    capabilities_for_business,
    dashboard_capabilities_for_business,
    dashboard_profile_for_business,
    navigation_for_business,
    sale_template_for_business,
)
from salon.models import SalonAppointment

# === Main Dashboard ===

@login_required
@business_required
def dashboard_view(request):
    """Main business dashboard."""
    business = request.user.business
    allowed_roles = {"OWNER", "MANAGER", "BARBER", "ADMIN", "SUPER_ADMIN"}
    salon_staff = request.user.role == "STAFF" and business.business_type == "SALON"
    if (
        request.user.role not in allowed_roles
        and not salon_staff
        and not request.user.is_superuser
    ):
        messages.error(request, "You do not have permission to access this page.")
        return redirect("accounts:profile")

    if business.business_type == "RESTAURANT":
        return render(request, "analytics/restaurant_dashboard.html", {
            "title": "Restaurant Live Service",
            "today": timezone.localdate(),
            "restaurant_dashboard": get_restaurant_dashboard_data(business),
        })

    if business.business_type == "WHOLESALE":
        wholesale_dashboard = get_wholesale_dashboard_data(business)
        return render(request, "analytics/wholesale_dashboard.html", {
            "title": "Wholesale Dashboard",
            "wholesale_dashboard": wholesale_dashboard,
        })
    
    # Date range (last 30 days)
    end_date = timezone.now().date()
    start_date = end_date - timedelta(days=30)
    
    # Get dashboard data
    context = get_dashboard_data(business, start_date, end_date)
    context['today'] = timezone.localdate()
    context['title'] = 'Dashboard'
    context['generated_navigation'] = navigation_for_business(business)
    context['selected_capabilities'] = dashboard_capabilities_for_business(business)
    context['sale_template'] = sale_template_for_business(business)
    context['business_type_label'] = business.get_business_type_display()
    context['dashboard_profile'] = dashboard_profile_for_business(business)
    context["page"] = "dashboard"

    if business.business_type == "ELECTRONICS":
        from electronics.views import electronics_dashboard_view

        return electronics_dashboard_view(request, context)

    if business.business_type == "HARDWARE":
        hardware_today_sales = Sale.objects.filter(
            business=business,
            sale_date__date=timezone.localdate(),
            order_status="COMPLETED",
        )
        open_credit = Sale.objects.filter(
            business=business,
            payment_method="CREDIT",
            balance_due__gt=0,
        )
        context["hardware_dashboard"] = {
            "today_revenue": hardware_today_sales.aggregate(total=Sum("total"))["total"] or 0,
            "today_transactions": hardware_today_sales.count(),
            "open_orders": Sale.objects.filter(
                business=business,
                order_status__in=["PENDING", "PROCESSING"],
            ).count(),
            "receivables": open_credit.aggregate(total=Sum("balance_due"))["total"] or 0,
            "credit_customers": open_credit.exclude(
                customer__isnull=True
            ).values("customer_id").distinct().count(),
            "low_stock_products": Product.objects.filter(
                business=business,
                is_active=True,
                current_stock__lte=models.F("reorder_level"),
            ).select_related("category").order_by("current_stock", "name")[:6],
        }
        return render(request, "hardware/dashboard.html", context)

    if business.business_type == "RETAIL":
        from retail.views import retail_dashboard_view

        return retail_dashboard_view(request)

    if business.business_type == "BARBER":
        return render(request, "barber/dashboard.html", context)

    if business.business_type == "SALON":
        today = timezone.localdate()
        active_appointments = SalonAppointment.objects.filter(
            business=business,
            starts_at__date=today,
        ).exclude(status__in=["CANCELLED", "NO_SHOW"])
        context["appointments_today"] = active_appointments.count()
        context["completed_appointments_today"] = active_appointments.filter(
            status="COMPLETED"
        ).count()
        context["today_appointments"] = active_appointments.select_related(
            "customer", "stylist"
        ).prefetch_related("services").order_by("starts_at")[:8]
        return render(request, "salon/dashboard.html", context)
    
    return render(request, 'analytics/dashboard.html', context)


def get_restaurant_dashboard_data(business):
    """Build a restaurant overview exclusively from this business's saved records."""
    today = timezone.localdate()
    today_orders = Sale.objects.filter(
        business=business,
        sale_date__date=today,
    ).exclude(order_status="CANCELLED")
    completed_orders = today_orders.filter(order_status="COMPLETED")
    completed_summary = completed_orders.aggregate(
        revenue=Sum("total"),
        count=Count("id"),
    )
    revenue = completed_summary["revenue"] or 0
    completed_count = completed_summary["count"] or 0

    low_stock_items = list(
        Product.objects.filter(
            business=business,
            is_active=True,
            current_stock__lte=F("reorder_level"),
        ).order_by("current_stock", "name").values(
            "name", "current_stock", "reorder_level",
        )[:6]
    )
    top_items = list(
        SaleItem.objects.filter(
            sale__business=business,
            sale__sale_date__date=today,
            sale__order_status="COMPLETED",
            product__business=business,
        ).values("product_name").annotate(
            units=Sum("quantity"),
            revenue=Sum("total"),
        ).order_by("-units", "-revenue")[:5]
    )
    recent_orders = []
    for sale in today_orders.select_related("customer").order_by("-sale_date")[:8]:
        metadata = sale.metadata if isinstance(sale.metadata, dict) else {}
        recent_orders.append({
            "number": sale.sale_number,
            "table_reference": metadata.get("table_reference", ""),
            "customer": sale.customer_name or (
                sale.customer.name if sale.customer_id else "Walk-in"
            ),
            "time": timezone.localtime(sale.sale_date).strftime("%H:%M"),
            "total": sale.total,
            "status": sale.get_order_status_display(),
            "url": reverse("sales:detail", args=[sale.id]),
        })

    return {
        "currency": business.currency,
        "today_revenue": revenue,
        "completed_orders": completed_count,
        "open_orders": today_orders.filter(
            order_status__in=["PENDING", "PROCESSING"],
        ).count(),
        "average_order": revenue / completed_count if completed_count else 0,
        "menu_item_count": Product.objects.filter(
            business=business, is_active=True,
        ).count(),
        "low_stock_count": Product.objects.filter(
            business=business,
            is_active=True,
            current_stock__lte=F("reorder_level"),
        ).count(),
        "top_items": top_items,
        "low_stock_items": low_stock_items,
        "recent_orders": recent_orders,
        "last_updated": timezone.localtime(),
    }


@login_required
@business_required
@never_cache
def restaurant_dashboard_data_api(request):
    """Return current restaurant dashboard data for the live refresh."""
    business = request.user.business
    if business.business_type != "RESTAURANT":
        return JsonResponse({"error": "Restaurant dashboard data is unavailable."}, status=404)
    return JsonResponse(get_restaurant_dashboard_data(business))


def get_wholesale_dashboard_data(business):
    """Build the wholesale overview from this business's live sales and stock records."""
    today = timezone.localdate()
    week_start = today - timedelta(days=6)
    trend_start = today - timedelta(days=29)
    active_sales = Sale.objects.filter(business=business).exclude(
        order_status__in=["CANCELLED", "RETURNED"],
    )
    today_sales = active_sales.filter(sale_date__date=today)
    today_summary = today_sales.aggregate(
        revenue=Sum("total"),
        orders=Count("id"),
    )
    outstanding_sales = active_sales.filter(balance_due__gt=0)
    aged_sales = outstanding_sales.filter(sale_date__date__lt=today - timedelta(days=30))
    products = Product.objects.filter(business=business, is_active=True)

    daily_totals = {
        row["day"]: row["total"]
        for row in active_sales.filter(
            sale_date__date__gte=trend_start,
            sale_date__date__lte=today,
        ).annotate(day=TruncDate("sale_date")).values("day").annotate(
            total=Sum("total"),
        )
    }
    sales_trend = [
        {
            "date": (trend_start + timedelta(days=offset)).isoformat(),
            "label": (trend_start + timedelta(days=offset)).strftime("%d %b"),
            "revenue": daily_totals.get(trend_start + timedelta(days=offset), 0),
        }
        for offset in range(30)
    ]

    top_customers = list(
        active_sales.filter(
            sale_date__date__gte=week_start,
            sale_date__date__lte=today,
            customer__isnull=False,
        ).values("customer_id", "customer__name").annotate(
            revenue=Sum("total"),
            orders=Count("id"),
        ).order_by("-revenue")[:5]
    )
    recent_orders = [
        {
            "number": sale.sale_number,
            "customer": sale.customer_name or (
                sale.customer.name if sale.customer_id else "Walk-in"
            ),
            "status": sale.get_order_status_display(),
            "status_code": sale.order_status.lower(),
            "total": sale.total,
            "url": reverse("sales:detail", args=[sale.id]),
        }
        for sale in active_sales.select_related("customer").order_by("-sale_date")[:6]
    ]
    low_stock_items = list(
        products.filter(current_stock__lte=F("reorder_level")).order_by(
            "current_stock", "name",
        ).values("name", "current_stock", "reorder_level")[:5]
    )
    stock_value = products.aggregate(
        total=Sum(F("current_stock") * F("purchase_price")),
    )["total"] or 0

    aging_ranges = (
        ("0–30 days", 0, 30),
        ("31–60 days", 31, 60),
        ("61–90 days", 61, 90),
        ("90+ days", 91, None),
    )
    ar_aging = []
    for label, min_days, max_days in aging_ranges:
        age_query = outstanding_sales.filter(
            sale_date__date__lte=today - timedelta(days=min_days),
        )
        if max_days is not None:
            age_query = age_query.filter(
                sale_date__date__gte=today - timedelta(days=max_days),
            )
        elif min_days == 0:
            age_query = outstanding_sales.filter(
                sale_date__date__gte=today - timedelta(days=30),
            )
        summary = age_query.aggregate(
            amount=Sum("balance_due"),
            customers=Count("customer", distinct=True),
        )
        ar_aging.append({
            "label": label,
            "amount": summary["amount"] or 0,
            "customers": summary["customers"],
        })

    overdue_total = sum((row["amount"] for row in ar_aging[1:]), 0)
    return {
        "currency": business.currency,
        "today_sales": today_summary["revenue"] or 0,
        "orders_today": today_summary["orders"] or 0,
        "outstanding_ar": outstanding_sales.aggregate(
            total=Sum("balance_due"),
        )["total"] or 0,
        "overdue_ar": overdue_total,
        "overdue_customers": aged_sales.filter(
            customer__isnull=False,
        ).values("customer_id").distinct().count(),
        "pending_orders": active_sales.filter(
            order_status__in=["PENDING", "PROCESSING"],
        ).count(),
        "out_for_delivery": active_sales.filter(order_status="SHIPPED").count(),
        "delivered_today": active_sales.filter(
            order_status="DELIVERED",
            sale_date__date=today,
        ).count(),
        "low_stock_skus": products.filter(
            current_stock__lte=F("reorder_level"),
        ).count(),
        "stock_value": stock_value,
        "sales_trend": sales_trend,
        "top_customers": top_customers,
        "recent_orders": recent_orders,
        "ar_aging": ar_aging,
        "low_stock_items": low_stock_items,
        "last_updated": timezone.localtime(),
    }


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
@never_cache
def wholesale_dashboard_data_api(request):
    """Return current wholesale dashboard data for live refreshes."""
    business = request.user.business
    if business.business_type != "WHOLESALE":
        return JsonResponse({"error": "Wholesale dashboard data is unavailable."}, status=404)
    return JsonResponse(get_wholesale_dashboard_data(business))


@login_required
@business_required
@never_cache
def business_admin_dashboard_view(request):
    """Standalone business control center for the business owner only."""
    if request.user.role != "OWNER":
        return HttpResponse("Only the business owner can access this page.", status=403)

    business = request.user.business
    period_start = timezone.localdate() - timedelta(days=30)
    financial_sales = Sale.objects.filter(business=business, sale_date__date__gte=period_start)
    revenue = financial_sales.aggregate(total=Sum("total"))["total"] or 0
    expenses_total = Expense.objects.filter(
        business=business, expense_date__gte=period_start
    ).aggregate(total=Sum("amount"))["total"] or 0
    activity = UserActivity.objects.filter(user__business=business).select_related("user")
    return render(request, "analytics/business_admin.html", {
        "business": business,
        "today": timezone.localdate(),
        "team_count": business.users.filter(is_active=True).count(),
        "product_count": Product.objects.filter(business=business, is_active=True).count(),
        "customer_count": Customer.objects.filter(business=business, is_active=True).count(),
        "sales_count": Sale.objects.filter(business=business).count(),
        "revenue_30_days": revenue,
        "expenses_30_days": expenses_total,
        "profit_30_days": revenue - expenses_total,
        "open_alert_count": InventoryAlert.objects.filter(business=business, status="ACTIVE").count(),
        "open_insight_count": BusinessInsight.objects.filter(
            business=business, is_dismissed=False, is_read=False
        ).count(),
        "team_members": business.users.order_by("first_name", "last_name")[:8],
        "recent_activity": activity.order_by("-timestamp")[:8],
        "recent_sales": Sale.objects.filter(business=business).order_by("-sale_date")[:6],
    })

def get_dashboard_data(business, start_date, end_date):
    """Get all dashboard data."""

    today = timezone.localdate()
    today_sales = Sale.objects.filter(business=business, sale_date__date=today)
    recent_sales = Sale.objects.filter(business=business).select_related("customer").order_by("-sale_date")[:6]
    
    # Sales Data
    sales = Sale.objects.filter(
        business=business,
        sale_date__date__range=[start_date, end_date]
    )
    
    total_revenue = sales.aggregate(total=Sum('total'))['total'] or 0
    total_sales = sales.count()
    average_order_value = total_revenue / total_sales if total_sales > 0 else 0
    
    # Previous period comparison
    prev_start = start_date - timedelta(days=30)
    prev_end = start_date - timedelta(days=1)
    prev_sales = Sale.objects.filter(
        business=business,
        sale_date__date__range=[prev_start, prev_end]
    )
    prev_revenue = prev_sales.aggregate(total=Sum('total'))['total'] or 0
    
    revenue_growth = ((total_revenue - prev_revenue) / prev_revenue * 100) if prev_revenue > 0 else 0
    
    # Products Data
    total_products = Product.objects.filter(business=business, is_active=True).count()
    low_stock_count = Product.objects.filter(
        business=business,
        current_stock__lte=models.F('reorder_level'),
        current_stock__gt=0,
        is_active=True
    ).count()
    out_of_stock_count = Product.objects.filter(
        business=business,
        current_stock=0,
        is_active=True
    ).count()
    
    # Customers Data
    total_customers = Customer.objects.filter(business=business, is_active=True).count()
    new_customers = Customer.objects.filter(
        business=business,
        created_at__date__range=[start_date, end_date]
    ).count()
    
    # Expenses Data
    expenses = Expense.objects.filter(
        business=business,
        expense_date__range=[start_date, end_date]
    )
    total_expenses = expenses.aggregate(total=Sum('amount'))['total'] or 0
    
    # Profit
    total_profit = total_revenue - total_expenses
    
    # Sales by day (for chart)
    daily_sales = sales.extra(
        select={'date': "date(sale_date)"}
    ).values('date').annotate(
        total=Sum('total'),
        count=Count('id')
    ).order_by('date')
    
    # Sales by category
    sales_by_category = SaleItem.objects.filter(
        sale__business=business,
        sale__sale_date__date__range=[start_date, end_date]
    ).values('product__category__name').annotate(
        total_sales=Sum('total'),
        total_quantity=Sum('quantity')
    ).order_by('-total_sales')
    
    # Top products
    top_products = SaleItem.objects.filter(
        sale__business=business,
        sale__sale_date__date__range=[start_date, end_date]
    ).values('product__name', 'product__sku').annotate(
        total_sold=Sum('quantity'),
        total_revenue=Sum('total')
    ).order_by('-total_revenue')[:10]
    
    # Recent insights
    recent_insights = BusinessInsight.objects.filter(
        business=business,
        is_dismissed=False
    ).order_by('-generated_at')[:5]
    
    # Unread insights count
    unread_insights = BusinessInsight.objects.filter(
        business=business,
        is_read=False,
        is_dismissed=False
    ).count()
    
    # Payment method breakdown
    payment_methods = sales.values('payment_method').annotate(
        total=Sum('total'),
        count=Count('id')
    ).order_by('-total')
    
    context = {
        'total_revenue': total_revenue,
        'total_sales': total_sales,
        'average_order_value': average_order_value,
        'revenue_growth': revenue_growth,
        'total_products': total_products,
        'low_stock_count': low_stock_count,
        'out_of_stock_count': out_of_stock_count,
        'total_customers': total_customers,
        'new_customers': new_customers,
        'total_expenses': total_expenses,
        'total_profit': total_profit,
        'daily_sales': daily_sales,
        'sales_by_category': sales_by_category,
        'top_products': top_products,
        'recent_insights': recent_insights,
        'unread_insights': unread_insights,
        'payment_methods': payment_methods,
        'today_revenue': today_sales.aggregate(total=Sum('total'))['total'] or 0,
        'today_sales_count': today_sales.count(),
        'recent_sales': recent_sales,
        'start_date': start_date,
        'end_date': end_date,
    }
    
    return context

# === Sales Analytics ===

@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
def sales_analytics_view(request):
    """Sales analytics page."""
    business = request.user.business
    
    # Get date range
    period = request.GET.get('period', '30d')
    end_date = timezone.now().date()
    
    if period == '7d':
        start_date = end_date - timedelta(days=7)
    elif period == '30d':
        start_date = end_date - timedelta(days=30)
    elif period == '90d':
        start_date = end_date - timedelta(days=90)
    elif period == '365d':
        start_date = end_date - timedelta(days=365)
    else:
        start_date = end_date - timedelta(days=30)
    
    # Sales data
    sales = Sale.objects.filter(
        business=business,
        sale_date__date__range=[start_date, end_date]
    )
    
    # Daily sales trend
    daily_trend = sales.extra(
        select={'date': "date(sale_date)"}
    ).values('date').annotate(
        total=Sum('total'),
        count=Count('id')
    ).order_by('date')
    
    # Weekly sales trend
    weekly_trend = sales.extra(
        select={'week': "strftime('%Y-%W', sale_date)"}
    ).values('week').annotate(
        total=Sum('total'),
        count=Count('id')
    ).order_by('week')
    
    # Monthly sales trend
    monthly_trend = sales.extra(
        select={'month': "strftime('%Y-%m', sale_date)"}
    ).values('month').annotate(
        total=Sum('total'),
        count=Count('id')
    ).order_by('month')
    
    # Sales by category
    category_sales = SaleItem.objects.filter(
        sale__business=business,
        sale__sale_date__date__range=[start_date, end_date]
    ).values('product__category__name').annotate(
        total_sales=Sum('total'),
        total_quantity=Sum('quantity')
    ).order_by('-total_sales')
    
    # Top products
    top_products = SaleItem.objects.filter(
        sale__business=business,
        sale__sale_date__date__range=[start_date, end_date]
    ).values('product__name', 'product__sku').annotate(
        total_sold=Sum('quantity'),
        total_revenue=Sum('total')
    ).order_by('-total_revenue')[:20]
    
    # Payment methods
    payment_methods = sales.values('payment_method').annotate(
        total=Sum('total'),
        count=Count('id')
    ).order_by('-total')
    
    # Hourly sales (for POS insights)
    hourly_sales = sales.extra(
        select={'hour': "strftime('%H', sale_date)"}
    ).values('hour').annotate(
        total=Sum('total'),
        count=Count('id')
    ).order_by('hour')
    
    # Summary stats
    stats = {
        'total_revenue': sales.aggregate(total=Sum('total'))['total'] or 0,
        'total_sales': sales.count(),
        'average_order': sales.aggregate(avg=Avg('total'))['avg'] or 0,
        'max_order': sales.aggregate(max=Max('total'))['max'] or 0,
        'min_order': sales.aggregate(min=Min('total'))['min'] or 0,
        'unique_customers': sales.values('customer').distinct().count(),
        'total_items_sold': SaleItem.objects.filter(
            sale__business=business,
            sale__sale_date__date__range=[start_date, end_date]
        ).aggregate(total=Sum('quantity'))['total'] or 0,
    }
    
    context = {
        'stats': stats,
        'period': period,
        'start_date': start_date,
        'end_date': end_date,
        'daily_trend': daily_trend,
        'daily_trend_labels_json': json.dumps([
            item['date'] for item in daily_trend[:20]
        ]),
        'daily_trend_totals_json': json.dumps([
            float(item['total']) for item in daily_trend[:20]
        ]),
        'weekly_trend': weekly_trend,
        'monthly_trend': monthly_trend,
        'category_sales': category_sales,
        'category_sales_labels_json': json.dumps([
            item['product__category__name'] or 'Uncategorized'
            for item in category_sales[:8]
        ]),
        'category_sales_totals_json': json.dumps([
            float(item['total_sales']) for item in category_sales[:8]
        ]),
        'top_products': top_products,
        'payment_methods': payment_methods,
        'hourly_sales': hourly_sales,
        'title': 'Sales Analytics'
    }
    
    return render(request, 'analytics/sales.html', context)

# === Product Analytics ===

@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
def product_analytics_view(request):
    """Product performance analytics."""
    business = request.user.business
    
    # Get top products by revenue
    top_by_revenue = SaleItem.objects.filter(
        sale__business=business
    ).values('product__name', 'product__sku', 'product__id').annotate(
        total_revenue=Sum('total'),
        total_sold=Sum('quantity'),
        total_orders=Count('sale')
    ).order_by('-total_revenue')[:20]
    
    # Get top products by quantity
    top_by_quantity = SaleItem.objects.filter(
        sale__business=business
    ).values('product__name', 'product__sku', 'product__id').annotate(
        total_sold=Sum('quantity'),
        total_revenue=Sum('total')
    ).order_by('-total_sold')[:20]
    
    # Slow moving products (sold less than 5 times in 90 days)
    ninety_days_ago = timezone.now() - timedelta(days=90)
    active_products = Product.objects.filter(
        business=business,
        is_active=True
    )
    
    slow_moving = []
    for product in active_products:
        sales_count = SaleItem.objects.filter(
            product=product,
            sale__sale_date__gte=ninety_days_ago
        ).aggregate(total=Sum('quantity'))['total'] or 0
        
        if sales_count < 5 and product.current_stock > 0:
            slow_moving.append({
                'name': product.name,
                'sku': product.sku,
                'current_stock': product.current_stock,
                'total_sold_90d': sales_count
            })
    
    # Category performance
    category_performance = Category.objects.filter(
        business=business
    ).annotate(
        total_revenue=Sum('products__sale_items__total'),
        total_sold=Sum('products__sale_items__quantity'),
        product_count=Count('products')
    ).order_by('-total_revenue')
    
    # Inventory turnover (last 30 days)
    month_ago = timezone.now() - timedelta(days=30)
    inventory_turnover = SaleItem.objects.filter(
        sale__business=business,
        sale__sale_date__gte=month_ago
    ).values('product__name').annotate(
        sold=Sum('quantity'),
        current_stock=F('product__current_stock')
    ).order_by('-sold')[:20]
    
    context = {
        'top_by_revenue': top_by_revenue,
        'top_by_quantity': top_by_quantity,
        'slow_moving': slow_moving[:20],
        'category_performance': category_performance,
        'inventory_turnover': inventory_turnover,
        'title': 'Product Analytics'
    }
    
    return render(request, 'analytics/products.html', context)

# === Customer Analytics ===

@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
def customer_analytics_view(request):
    """Customer analytics page."""
    business = request.user.business
    
    # Customer stats
    total_customers = Customer.objects.filter(business=business, is_active=True).count()
    
    # Customer lifetime value (top customers)
    top_customers = Customer.objects.filter(
        business=business,
        sales__isnull=False
    ).annotate(
        total_spent=Sum('sales__total'),
        total_orders=Count('sales'),
        avg_order=Avg('sales__total'),
        last_order=Max('sales__sale_date')
    ).order_by('-total_spent')[:20]
    
    # Customer segments (by spending)
    segments = {
        'VIP': top_customers.filter(total_spent__gte=50000),
        'Regular': top_customers.filter(total_spent__gte=10000, total_spent__lt=50000),
        'Occasional': top_customers.filter(total_spent__gte=1000, total_spent__lt=10000),
    }
    
    # New vs returning customers
    month_ago = timezone.now() - timedelta(days=30)
    new_customers = Customer.objects.filter(
        business=business,
        created_at__gte=month_ago
    ).count()
    
    returning_customers = Sale.objects.filter(
        business=business,
        sale_date__gte=month_ago
    ).values('customer').distinct().count() - new_customers
    
    # Customer retention (90 days)
    ninety_days_ago = timezone.now() - timedelta(days=90)
    customers_90d = Customer.objects.filter(
        business=business,
        created_at__lte=ninety_days_ago
    )
    
    active_customers = Sale.objects.filter(
        business=business,
        customer__in=customers_90d,
        sale_date__gte=ninety_days_ago
    ).values('customer').distinct().count()
    
    retention_rate = (active_customers / customers_90d.count() * 100) if customers_90d.count() > 0 else 0
    
    # Customer growth trend (last 6 months)
    six_months_ago = timezone.now() - timedelta(days=180)
    growth_trend = Customer.objects.filter(
        business=business,
        created_at__gte=six_months_ago
    ).extra(
        select={'month': "strftime('%Y-%m', created_at)"}
    ).values('month').annotate(
        count=Count('id')
    ).order_by('month')
    
    context = {
        'total_customers': total_customers,
        'top_customers': top_customers,
        'segments': segments,
        'new_customers': new_customers,
        'returning_customers': returning_customers,
        'retention_rate': retention_rate,
        'growth_trend': growth_trend,
        'title': 'Customer Analytics'
    }
    
    return render(request, 'analytics/customers.html', context)

# === Financial Analytics ===

@login_required
@business_required
@role_required(["OWNER", "ACCOUNTANT", "ADMIN", "SUPER_ADMIN"])
def financial_analytics_view(request):
    """Financial analytics page."""
    business = request.user.business
    
    # Get date range
    period = request.GET.get('period', '30d')
    end_date = timezone.now().date()
    
    if period == '7d':
        start_date = end_date - timedelta(days=7)
    elif period == '30d':
        start_date = end_date - timedelta(days=30)
    elif period == '90d':
        start_date = end_date - timedelta(days=90)
    elif period == '365d':
        start_date = end_date - timedelta(days=365)
    else:
        start_date = end_date - timedelta(days=30)
    
    # Revenue data
    sales = Sale.objects.filter(
        business=business,
        sale_date__date__range=[start_date, end_date]
    )
    total_revenue = sales.aggregate(total=Sum('total'))['total'] or 0
    
    # Expense data
    expenses = Expense.objects.filter(
        business=business,
        expense_date__range=[start_date, end_date]
    )
    total_expenses = expenses.aggregate(total=Sum('amount'))['total'] or 0
    
    # Profit
    total_profit = total_revenue - total_expenses
    profit_margin = (total_profit / total_revenue * 100) if total_revenue > 0 else 0
    
    # Revenue vs expenses trend
    daily_financial = []
    current_date = start_date
    while current_date <= end_date:
        day_revenue = sales.filter(sale_date__date=current_date).aggregate(
            total=Sum('total')
        )['total'] or 0
        
        day_expenses = expenses.filter(expense_date=current_date).aggregate(
            total=Sum('amount')
        )['total'] or 0
        
        daily_financial.append({
            'date': current_date,
            'revenue': float(day_revenue),
            'expenses': float(day_expenses),
            'profit': float(day_revenue - day_expenses)
        })
        current_date += timedelta(days=1)
    
    # Expense breakdown by category
    expense_by_category = expenses.values('category__name').annotate(
        total=Sum('amount'),
        count=Count('id')
    ).order_by('-total')
    
    # Monthly summary
    monthly_summary = []
    current = start_date.replace(day=1)
    while current <= end_date:
        month_end = (current.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        
        month_revenue = sales.filter(sale_date__date__range=[current, month_end]).aggregate(
            total=Sum('total')
        )['total'] or 0
        
        month_expenses = expenses.filter(expense_date__range=[current, month_end]).aggregate(
            total=Sum('amount')
        )['total'] or 0
        
        monthly_summary.append({
            'month': current.strftime('%B %Y'),
            'revenue': float(month_revenue),
            'expenses': float(month_expenses),
            'profit': float(month_revenue - month_expenses)
        })
        
        current = month_end + timedelta(days=1)
    
    # Key financial metrics
    metrics = {
        'total_revenue': total_revenue,
        'total_expenses': total_expenses,
        'total_profit': total_profit,
        'profit_margin': profit_margin,
        'average_daily_revenue': total_revenue / ((end_date - start_date).days + 1) if (end_date - start_date).days > 0 else 0,
        'average_daily_expense': total_expenses / ((end_date - start_date).days + 1) if (end_date - start_date).days > 0 else 0,
        'revenue_growth': calculate_growth(business, start_date, end_date, 'revenue'),
        'expense_growth': calculate_growth(business, start_date, end_date, 'expense'),
    }
    
    context = {
        'metrics': metrics,
        'daily_financial': daily_financial,
        'daily_financial_labels_json': json.dumps([
            item['date'].isoformat() for item in daily_financial
        ]),
        'daily_revenue_json': json.dumps([
            item['revenue'] for item in daily_financial
        ]),
        'daily_expenses_json': json.dumps([
            item['expenses'] for item in daily_financial
        ]),
        'daily_profit_json': json.dumps([
            item['profit'] for item in daily_financial
        ]),
        'expense_by_category': expense_by_category,
        'expense_category_labels_json': json.dumps([
            item['category__name'] or 'Uncategorized'
            for item in expense_by_category[:8]
        ]),
        'expense_category_totals_json': json.dumps([
            float(item['total']) for item in expense_by_category[:8]
        ]),
        'monthly_summary': monthly_summary,
        'period': period,
        'title': 'Financial Analytics'
    }
    
    return render(request, 'analytics/financial.html', context)

def calculate_growth(business, start_date, end_date, metric_type):
    """Calculate growth percentage."""
    days_diff = (end_date - start_date).days + 1
    mid_point = start_date + timedelta(days=days_diff // 2)
    
    if metric_type == 'revenue':
        first_half = Sale.objects.filter(
            business=business,
            sale_date__date__range=[start_date, mid_point]
        ).aggregate(total=Sum('total'))['total'] or 0
        
        second_half = Sale.objects.filter(
            business=business,
            sale_date__date__range=[mid_point + timedelta(days=1), end_date]
        ).aggregate(total=Sum('total'))['total'] or 0
    else:
        first_half = Expense.objects.filter(
            business=business,
            expense_date__range=[start_date, mid_point]
        ).aggregate(total=Sum('amount'))['total'] or 0
        
        second_half = Expense.objects.filter(
            business=business,
            expense_date__range=[mid_point + timedelta(days=1), end_date]
        ).aggregate(total=Sum('amount'))['total'] or 0
    
    if first_half > 0:
        return ((second_half - first_half) / first_half) * 100
    return 0

# === Insights Generation ===

@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
def generate_insights_view(request):
    """Generate current business insights through the SmartBiz AI engine."""
    business = request.user.business
    insights_generated = run_intelligence_pipeline(business)
    if insights_generated:
        messages.success(
            request,
            f'Generated {len(insights_generated)} new data-based business insights.',
        )
    else:
        messages.info(
            request,
            'Your business insights are up to date. New insights appear when business data changes.',
        )
    return redirect('analytics:dashboard')

def generate_sales_insights(business):
    """Generate sales-related insights."""
    insights = []
    thirty_days_ago = timezone.now() - timedelta(days=30)
    
    # Check sales trend
    sales = Sale.objects.filter(
        business=business,
        sale_date__gte=thirty_days_ago
    )
    
    if sales.count() > 0:
        total_revenue = sales.aggregate(total=Sum('total'))['total'] or 0
        
        # Compare with previous period
        prev_start = thirty_days_ago - timedelta(days=30)
        prev_sales = Sale.objects.filter(
            business=business,
            sale_date__range=[prev_start, thirty_days_ago - timedelta(days=1)]
        )
        prev_revenue = prev_sales.aggregate(total=Sum('total'))['total'] or 0
        
        if prev_revenue > 0:
            growth = ((total_revenue - prev_revenue) / prev_revenue) * 100
            
            if growth > 20:
                insight = BusinessInsight.objects.create(
                    business=business,
                    insight_type='TREND',
                    severity='SUCCESS',
                    title='Sales are growing strongly!',
                    description=f'Your sales have increased by {growth:.1f}% compared to the previous period.',
                    recommendation='Continue with your current strategies and consider expanding your product range.',
                    metric='Revenue Growth',
                    current_value=total_revenue,
                    previous_value=prev_revenue,
                    change_percentage=growth,
                    time_period='Last 30 days'
                )
                insights.append(insight)
            elif growth < -20:
                insight = BusinessInsight.objects.create(
                    business=business,
                    insight_type='TREND',
                    severity='WARNING',
                    title='Sales are declining',
                    description=f'Your sales have decreased by {abs(growth):.1f}% compared to the previous period.',
                    recommendation='Review your pricing, promotions, and marketing strategies. Consider running a promotion to boost sales.',
                    metric='Revenue Growth',
                    current_value=total_revenue,
                    previous_value=prev_revenue,
                    change_percentage=growth,
                    time_period='Last 30 days'
                )
                insights.append(insight)
    
    return len(insights)

def generate_product_insights(business):
    """Generate product-related insights."""
    insights = []
    
    # Top selling products
    top_product = SaleItem.objects.filter(
        sale__business=business
    ).values('product__name').annotate(
        total_sold=Sum('quantity')
    ).order_by('-total_sold').first()
    
    if top_product:
        insight = BusinessInsight.objects.create(
            business=business,
            insight_type='OPPORTUNITY',
            severity='SUCCESS',
            title=f'Best Selling Product: {top_product["product__name"]}',
            description=f'This product is your top seller with {top_product["total_sold"]} units sold.',
            recommendation='Consider promoting this product more and ensuring you have adequate stock.',
            metric='Top Product',
            time_period='All time'
        )
        insights.append(insight)
    
    # Slow moving products
    ninety_days_ago = timezone.now() - timedelta(days=90)
    slow_products = Product.objects.filter(
        business=business,
        is_active=True,
        current_stock__gt=0
    ).exclude(
        sale_items__sale__sale_date__gte=ninety_days_ago
    )
    
    if slow_products.count() > 0:
        insight = BusinessInsight.objects.create(
            business=business,
            insight_type='WARNING',
            severity='WARNING',
            title=f'{slow_products.count()} products are slow moving',
            description=f'{slow_products.count()} products have not been sold in the last 90 days.',
            recommendation='Review these products and consider running promotions, bundling, or marking them down to clear stock.',
            metric='Slow Moving Products',
            time_period='Last 90 days'
        )
        insights.append(insight)
    
    return len(insights)

def generate_financial_insights(business):
    """Generate financial insights."""
    insights = []
    thirty_days_ago = timezone.now() - timedelta(days=30)
    
    # Revenue vs expenses
    revenue = Sale.objects.filter(
        business=business,
        sale_date__gte=thirty_days_ago
    ).aggregate(total=Sum('total'))['total'] or 0
    
    expenses = Expense.objects.filter(
        business=business,
        expense_date__gte=thirty_days_ago
    ).aggregate(total=Sum('amount'))['total'] or 0
    
    if revenue > 0:
        profit_margin = ((revenue - expenses) / revenue) * 100
        
        if profit_margin < 10:
            insight = BusinessInsight.objects.create(
                business=business,
                insight_type='RISK',
                severity='CRITICAL',
                title='Low profit margin detected',
                description=f'Your profit margin is {profit_margin:.1f}% which is below the recommended threshold.',
                recommendation='Review your pricing strategy, reduce costs, or look for ways to increase sales volume.',
                metric='Profit Margin',
                current_value=profit_margin,
                time_period='Last 30 days'
            )
            insights.append(insight)
        elif profit_margin > 40:
            insight = BusinessInsight.objects.create(
                business=business,
                insight_type='OPPORTUNITY',
                severity='SUCCESS',
                title='Excellent profit margin!',
                description=f'Your profit margin of {profit_margin:.1f}% is very healthy.',
                recommendation='This is a good position to reinvest in your business or expand operations.',
                metric='Profit Margin',
                current_value=profit_margin,
                time_period='Last 30 days'
            )
            insights.append(insight)
    
    return len(insights)

def generate_customer_insights(business):
    """Generate customer insights."""
    insights = []
    thirty_days_ago = timezone.now() - timedelta(days=30)
    
    # New customers
    new_customers = Customer.objects.filter(
        business=business,
        created_at__gte=thirty_days_ago
    ).count()
    
    if new_customers > 0:
        insight = BusinessInsight.objects.create(
            business=business,
            insight_type='TREND',
            severity='SUCCESS',
            title=f'{new_customers} new customers in the last 30 days',
            description='Your business is attracting new customers.',
            recommendation='Focus on retaining these new customers with follow-up communications and loyalty programs.',
            metric='New Customers',
            time_period='Last 30 days'
        )
        insights.append(insight)
    
    # Customer retention
    ninety_days_ago = timezone.now() - timedelta(days=90)
    returning_customers = Sale.objects.filter(
        business=business,
        sale_date__gte=ninety_days_ago
    ).values('customer').distinct()
    
    if returning_customers.count() > 0:
        insight = BusinessInsight.objects.create(
            business=business,
            insight_type='TREND',
            severity='INFO',
            title=f'{returning_customers.count()} returning customers',
            description='You have a loyal customer base that keeps coming back.',
            recommendation='Consider implementing a customer loyalty program to encourage repeat business.',
            metric='Returning Customers',
            time_period='Last 90 days'
        )
        insights.append(insight)
    
    return len(insights)

def generate_inventory_insights(business):
    """Generate inventory insights."""
    insights = []
    
    # Low stock items
    low_stock = Product.objects.filter(
        business=business,
        current_stock__lte=models.F('reorder_level'),
        current_stock__gt=0,
        is_active=True
    )
    
    if low_stock.count() > 0:
        insight = BusinessInsight.objects.create(
            business=business,
            insight_type='RISK',
            severity='CRITICAL',
            title=f'{low_stock.count()} products are running low',
            description=f'{low_stock.count()} products have stock below their reorder level.',
            recommendation='Review your inventory and reorder these products before they run out.',
            metric='Low Stock Items',
            time_period='Current'
        )
        insights.append(insight)
    
    # Out of stock
    out_of_stock = Product.objects.filter(
        business=business,
        current_stock=0,
        is_active=True
    )
    
    if out_of_stock.count() > 0:
        insight = BusinessInsight.objects.create(
            business=business,
            insight_type='RISK',
            severity='CRITICAL',
            title=f'{out_of_stock.count()} products are out of stock',
            description=f'{out_of_stock.count()} products are currently out of stock.',
            recommendation='Urgently reorder these products to avoid losing sales.',
            metric='Out of Stock Items',
            time_period='Current'
        )
        insights.append(insight)
    
    return len(insights)

# === API Endpoints ===

@login_required
@business_required
def get_dashboard_data_api(request):
    """Get dashboard data as JSON."""
    business = request.user.business
    end_date = timezone.now().date()
    start_date = end_date - timedelta(days=30)
    
    data = get_dashboard_data(business, start_date, end_date)
    
    # Convert Decimal to float for JSON
    for key in ['total_revenue', 'average_order_value', 'revenue_growth', 
                'total_expenses', 'total_profit']:
        if key in data:
            data[key] = float(data[key])
    
    # Convert querysets to lists
    data['daily_sales'] = list(data['daily_sales'])
    data['sales_by_category'] = list(data['sales_by_category'])
    data['top_products'] = list(data['top_products'])
    data['payment_methods'] = list(data['payment_methods'])
    
    return JsonResponse(data)

@login_required
@business_required
def mark_insight_read(request, insight_id):
    """Mark an insight as read."""
    insight = get_object_or_404(
        BusinessInsight,
        id=insight_id,
        business=request.user.business
    )
    insight.is_read = True
    insight.read_at = timezone.now()
    insight.save()
    
    return JsonResponse({'success': True})

@login_required
@business_required
@require_POST
def dismiss_insight(request, insight_id):
    """Dismiss an insight."""
    insight = get_object_or_404(
        BusinessInsight,
        id=insight_id,
        business=request.user.business
    )
    insight.is_dismissed = True
    insight.save()
    
    return JsonResponse({'success': True})

@login_required
@business_required
@require_POST
def action_insight(request, insight_id):
    """Mark an insight as actioned."""
    insight = get_object_or_404(
        BusinessInsight,
        id=insight_id,
        business=request.user.business
    )
    insight.is_actioned = True
    insight.actioned_at = timezone.now()
    insight.save()
    
    return JsonResponse({'success': True})
