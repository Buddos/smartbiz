from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import (
    Avg,
    Count,
    DecimalField,
    ExpressionWrapper,
    F,
    Max,
    Min,
    Q,
    Sum,
)
from django.db.models.functions import ExtractHour, TruncDate, TruncMonth, TruncWeek
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date

from accounts.decorators import business_required
from customers.models import Customer
from expenses.models import Expense
from products.models import Category, Product
from sales.models import Payment, Sale, SaleItem


PERIOD_CHOICES = (
    ("7d", "Last 7 days"),
    ("30d", "Last 30 days"),
    ("90d", "Last 90 days"),
    ("365d", "Last year"),
    ("custom", "Custom"),
)
GROSS_PROFIT = ExpressionWrapper(
    F("subtotal") - F("discount") - F("cost_price") * F("quantity"),
    output_field=DecimalField(max_digits=18, decimal_places=2),
)


def _bucket_expression(start_date, end_date, field="sale_date"):
    days = (end_date - start_date).days + 1
    if days <= 45:
        return TruncDate(field), "day"
    if days <= 180:
        return TruncWeek(field), "week"
    return TruncMonth(field), "month"


def _bucket_start(value, grain):
    if isinstance(value, datetime):
        value = timezone.localtime(value).date() if timezone.is_aware(value) else value.date()
    if grain == "week":
        return value - timedelta(days=value.weekday())
    if grain == "month":
        return value.replace(day=1)
    return value


def _bucket_dates(start_date, end_date, grain):
    if grain == "week":
        current = start_date - timedelta(days=start_date.weekday())
        increment = timedelta(days=7)
    elif grain == "month":
        current = start_date.replace(day=1)
        increment = None
    else:
        current = start_date
        increment = timedelta(days=1)

    buckets = []
    while current <= end_date:
        buckets.append(current)
        if grain == "month":
            current = (current.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            current += increment
    return buckets


def _bucket_bounds(bucket, grain):
    if grain == "week":
        return bucket, bucket + timedelta(days=6)
    if grain == "month":
        next_month = (bucket.replace(day=28) + timedelta(days=4)).replace(day=1)
        return bucket, next_month - timedelta(days=1)
    return bucket, bucket


def _date_url(route, start_date, end_date, **params):
    query = {
        "date_from": start_date.isoformat(),
        "date_to": end_date.isoformat(),
        **params,
    }
    return f"{route}?{urlencode(query)}"


def _sales_list_url(start_date, end_date, **params):
    return _date_url(reverse("sales:list"), start_date, end_date, **params)


def _product_list_url(search=None, category_id=None):
    params = {}
    if search:
        params["search"] = search
    if category_id:
        params["category"] = str(category_id)
    return f"{reverse('products:list')}?{urlencode(params)}" if params else reverse("products:list")


def _customer_list_url(search=None, **params):
    if search:
        params["search"] = search
    return f"{reverse('customers:list')}?{urlencode(params)}" if params else reverse("customers:list")


def _expenses_list_url(start_date, end_date, **params):
    query = {
        "period": "custom",
        "date_from": start_date.isoformat(),
        "date_to": end_date.isoformat(),
        **params,
    }
    return f"{reverse('expenses:list')}?{urlencode(query)}"


def _make_line_chart(values, start_date, end_date, grain, url_factory):
    buckets = _bucket_dates(start_date, end_date, grain)
    totals = {
        _bucket_start(row["bucket"], grain): row["total"] or Decimal("0")
        for row in values
    }
    points = []
    maximum = max((float(totals.get(bucket, 0)) for bucket in buckets), default=0) or 1
    for index, bucket in enumerate(buckets):
        value = totals.get(bucket, Decimal("0"))
        x = 28 + (index * 664 / max(len(buckets) - 1, 1))
        y = 182 - (float(value) / maximum * 150)
        if grain == "week":
            label = f"Week of {bucket:%d %b}"
        elif grain == "month":
            label = bucket.strftime("%b %Y")
        else:
            label = bucket.strftime("%d %b")
        points.append({
            "x": round(x, 1),
            "y": round(y, 1),
            "label": label,
            "value": value,
            "href": url_factory(bucket),
        })
    return {
        "points": points,
        "path": " ".join(f"{point['x']},{point['y']}" for point in points),
        "max": maximum,
    }


def _bar_rows(rows, value_key):
    maximum = max((float(row.get(value_key) or 0) for row in rows), default=0) or 1
    prepared = []
    for row in rows:
        item = dict(row)
        item["bar_width"] = max(
            0,
            min(100, round(float(item.get(value_key) or 0) / maximum * 100, 1)),
        )
        prepared.append(item)
    return prepared


def _sales_base(business, start_date, end_date):
    return Sale.objects.filter(
        business=business,
        order_status__in=["COMPLETED", "DELIVERED"],
        sale_date__date__range=(start_date, end_date),
    ).exclude(payment_status="REFUNDED")


def _sale_items(sales, business):
    return SaleItem.objects.filter(
        sale__in=sales,
        sale__business=business,
        product__business=business,
    )


@login_required
@business_required
def analytics_explorer_view(request, initial_tab="sales"):
    user = request.user
    if user.role not in {"OWNER", "MANAGER", "ACCOUNTANT", "ADMIN", "SUPER_ADMIN"} and not user.is_superuser:
        messages.error(request, "You do not have permission to access analytics.")
        return redirect("dashboard")

    business = user.business
    today = timezone.localdate()
    period = request.GET.get("period", "30d")
    if period == "custom":
        start_date = parse_date(request.GET.get("date_from", ""))
        end_date = parse_date(request.GET.get("date_to", ""))
        if not start_date or not end_date or end_date < start_date:
            messages.warning(request, "Choose a valid start and end date for analytics.")
            period = "30d"
            end_date = today
            start_date = end_date - timedelta(days=29)
    elif period in {"7d", "30d", "90d", "365d"}:
        days = int(period[:-1])
        end_date = today
        start_date = end_date - timedelta(days=days - 1)
    else:
        period = "30d"
        end_date = today
        start_date = end_date - timedelta(days=29)

    tab = request.GET.get("tab", initial_tab)
    if tab not in {"sales", "products", "customers", "financial"}:
        tab = initial_tab if initial_tab in {"sales", "products", "customers", "financial"} else "sales"
    accountant_only = user.role == "ACCOUNTANT" and not user.is_superuser
    if accountant_only:
        tab = "financial"
        available_tabs = [("financial", "Profit and Expenses", reverse("analytics:financial"))]
    else:
        available_tabs = [
            ("sales", "Sales", reverse("analytics:sales")),
            ("products", "Products", reverse("analytics:products")),
            ("customers", "Customers", reverse("analytics:customers")),
            ("financial", "Profit and Expenses", reverse("analytics:financial")),
        ]

    selected_url = next(
        (url for key, _label, url in available_tabs if key == tab),
        reverse("analytics:sales"),
    )
    compare_enabled = request.GET.get("compare", "1") in {"1", "true", "on"}
    duration = (end_date - start_date).days + 1
    previous_end = start_date - timedelta(days=1)
    previous_start = previous_end - timedelta(days=duration - 1)

    sales = _sales_base(business, start_date, end_date)
    previous_sales = _sales_base(business, previous_start, previous_end)
    current_revenue = sales.aggregate(total=Sum("total"))["total"] or Decimal("0")
    previous_revenue = previous_sales.aggregate(total=Sum("total"))["total"] or Decimal("0")
    revenue_change = (
        (current_revenue - previous_revenue) / previous_revenue * 100
        if previous_revenue else None
    )
    sale_items = _sale_items(sales, business)
    item_expression, grain = _bucket_expression(start_date, end_date)

    context = {
        "title": "Analytics",
        "tab": tab,
        "available_tabs": available_tabs,
        "selected_url": selected_url,
        "period": period,
        "period_choices": PERIOD_CHOICES,
        "start_date": start_date,
        "end_date": end_date,
        "date_from": start_date.isoformat() if period == "custom" else "",
        "date_to": end_date.isoformat() if period == "custom" else "",
        "compare_enabled": compare_enabled,
        "data_up_to": today,
        "currency": business.currency,
        "revenue_change": revenue_change,
        "current_revenue": current_revenue,
        "previous_revenue": previous_revenue,
        "sales_url": _sales_list_url(start_date, end_date),
        "new_customers_url": _customer_list_url(activity="new"),
        "returning_customers_url": _customer_list_url(activity="repeat"),
        "expenses_url": _expenses_list_url(start_date, end_date),
    }

    if tab == "sales":
        trend_rows = list(
            sales.annotate(bucket=item_expression)
            .values("bucket")
            .annotate(total=Sum("total"), transactions=Count("id"))
            .order_by("bucket")
        )
        trend = _make_line_chart(
            trend_rows,
            start_date,
            end_date,
            grain,
            lambda bucket: _sales_list_url(
                max(start_date, _bucket_bounds(bucket, grain)[0]),
                min(end_date, _bucket_bounds(bucket, grain)[1]),
            ),
        )
        hourly = {row["hour"]: row for row in (
            sales.annotate(hour=ExtractHour("sale_date"))
            .values("hour")
            .annotate(total=Sum("total"), count=Count("id"))
            .order_by("hour")
        )}
        hours = []
        for hour in range(24):
            row = hourly.get(hour, {})
            hours.append({
                "hour": hour,
                "label": f"{hour:02d}:00",
                "total": row.get("total") or Decimal("0"),
                "count": row.get("count") or 0,
                "href": _sales_list_url(start_date, end_date, hour=hour),
            })
        max_hour = max((float(item["total"]) for item in hours), default=0) or 1
        for item in hours:
            item["bar_width"] = round(float(item["total"]) / max_hour * 100, 1)

        weekday_totals = [Decimal("0") for _ in range(7)]
        weekday_counts = [0 for _ in range(7)]
        for row in sales.annotate(day=TruncDate("sale_date")).values("day").annotate(
            total=Sum("total"), count=Count("id")
        ):
            day_index = row["day"].weekday()
            weekday_totals[day_index] += row["total"] or Decimal("0")
            weekday_counts[day_index] += row["count"]
        weekday_peak = max(range(7), key=lambda index: weekday_totals[index])
        max_weekday = max((float(value) for value in weekday_totals), default=0) or 1
        weekday_rows = []
        for index, label in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
            weekday_rows.append({
                "label": label,
                "total": weekday_totals[index],
                "count": weekday_counts[index],
                "heat": round(float(weekday_totals[index]) / max_weekday * 100),
                "href": _sales_list_url(start_date, end_date, weekday=index + 2 if index < 6 else 1),
            })

        payment_rows = list(
            Payment.objects.filter(
                business=business,
                sale__in=sales,
                payment_status="COMPLETED",
            )
            .values("payment_method")
            .annotate(total=Sum("amount"), count=Count("id"))
            .order_by("-total")
        )
        if not payment_rows:
            payment_rows = list(
                sales.values("payment_method")
                .annotate(total=Sum("total"), count=Count("id"))
                .order_by("-total")
            )
        payment_choices = dict(Sale.PAYMENT_METHOD_CHOICES)
        for row in payment_rows:
            row["label"] = payment_choices.get(row["payment_method"], row["payment_method"])
            row["href"] = _sales_list_url(
                start_date, end_date, payment_method=row["payment_method"]
            )
        payment_rows = _bar_rows(payment_rows, "total")
        best_payment = payment_rows[0]["label"] if payment_rows else None
        best_day = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")[weekday_peak]
        best_hour = max(hours, key=lambda item: item["total"])["label"] if any(item["total"] for item in hours) else None
        context.update({
            "trend": trend,
            "trend_takeaway": f"{best_day} is your strongest sales day." if current_revenue else "Sales trends will appear after your first sale.",
            "weekday_rows": weekday_rows,
            "weekday_takeaway": f"{best_day} brings in the most revenue." if current_revenue else "No weekday pattern yet.",
            "hours": hours,
            "hour_takeaway": f"Your busiest sales hour is around {best_hour}." if best_hour else "No hourly pattern yet.",
            "payment_rows": payment_rows,
            "payment_takeaway": f"{best_payment} is your most-used payment method." if best_payment else "Payment mix will appear when sales are recorded.",
            "average_sale": sales.aggregate(value=Avg("total"))["value"] or Decimal("0"),
            "transaction_count": sales.count(),
        })

    elif tab == "products":
        revenue_rows = list(
            sale_items.values("product_id", "product__name", "product__sku")
            .annotate(total_revenue=Sum("total"), units=Sum("quantity"))
            .order_by("-total_revenue", "product__name")[:10]
        )
        profit_rows = list(
            sale_items.values("product_id", "product__name", "product__sku")
            .annotate(total_profit=Sum(GROSS_PROFIT), total_revenue=Sum("subtotal"))
            .order_by("-total_profit")[:10]
        )
        for row in revenue_rows + profit_rows:
            row["href"] = _product_list_url(
                search=row["product__name"]
            )
        revenue_rows = _bar_rows(revenue_rows, "total_revenue")
        profit_rows = _bar_rows(profit_rows, "total_profit")

        recent_start = end_date - timedelta(days=89)
        mover_sale_filter = Q(
            sale_items__sale__business=business,
            sale_items__sale__order_status__in=["COMPLETED", "DELIVERED"],
            sale_items__sale__payment_status__in=["PAID", "PENDING", "PARTIAL", "OVERDUE"],
            sale_items__sale__sale_date__date__range=(recent_start, end_date),
            sale_items__product__business=business,
        )
        slow_movers = list(
            Product.objects.filter(business=business, is_active=True, current_stock__gt=0)
            .annotate(units_sold=Sum("sale_items__quantity", filter=mover_sale_filter))
            .filter(Q(units_sold__lt=5) | Q(units_sold__isnull=True))
            .order_by("units_sold", "name")[:10]
        )
        for product in slow_movers:
            product.href = _product_list_url(search=product.name)

        category_margin = list(
            Category.objects.filter(business=business)
            .annotate(
                category_revenue=Sum(
                    "products__sale_items__subtotal",
                    filter=Q(
                        products__business=business,
                        products__sale_items__sale__business=business,
                        products__sale_items__sale__order_status__in=["COMPLETED", "DELIVERED"],
                        products__sale_items__sale__payment_status__in=["PAID", "PENDING", "PARTIAL", "OVERDUE"],
                        products__sale_items__sale__sale_date__date__range=(start_date, end_date),
                    ),
                ),
                category_cost=Sum(
                    F("products__sale_items__cost_price") * F("products__sale_items__quantity"),
                    filter=Q(
                        products__business=business,
                        products__sale_items__sale__business=business,
                        products__sale_items__sale__order_status__in=["COMPLETED", "DELIVERED"],
                        products__sale_items__sale__payment_status__in=["PAID", "PENDING", "PARTIAL", "OVERDUE"],
                        products__sale_items__sale__sale_date__date__range=(start_date, end_date),
                    ),
                ),
            )
            .order_by("-category_revenue")
        )
        for category in category_margin:
            category.revenue_value = category.category_revenue or Decimal("0")
            category.profit_value = category.revenue_value - (category.category_cost or Decimal("0"))
            category.margin_percent = (
                category.profit_value / category.revenue_value * 100
                if category.revenue_value else Decimal("0")
            )
            category.bar_width = max(0, min(100, float(category.margin_percent)))
            category.href = _product_list_url(
                category_id=category.pk
            )
        category_margin = [category for category in category_margin if category.revenue_value]

        all_revenue_rows = list(
            sale_items.values("product_id").annotate(revenue=Sum("total")).order_by("-revenue")
        )
        all_product_revenue = sum((row["revenue"] or 0 for row in all_revenue_rows), Decimal("0"))
        cumulative = Decimal("0")
        abc_count = 0
        for row in all_revenue_rows:
            cumulative += row["revenue"] or 0
            abc_count += 1
            if all_product_revenue and cumulative / all_product_revenue >= Decimal("0.60"):
                break
        abc_percent = round(float(cumulative / all_product_revenue * 100)) if all_product_revenue else 0
        top_revenue_name = revenue_rows[0]["product__name"] if revenue_rows else None
        top_profit_name = profit_rows[0]["product__name"] if profit_rows else None
        top_margin_category = category_margin[0].name if category_margin else None
        previous_item_revenue = _sale_items(previous_sales, business).aggregate(
            total=Sum("total")
        )["total"] or Decimal("0")
        current_item_revenue = _sale_items(sales, business).aggregate(
            total=Sum("total")
        )["total"] or Decimal("0")
        context.update({
            "top_by_revenue": revenue_rows,
            "top_by_profit": profit_rows,
            "slow_movers": slow_movers,
            "category_margin": category_margin,
            "abc_count": abc_count,
            "abc_percent": abc_percent,
            "abc_sentence": f"{abc_count} products make {abc_percent}% of your sales." if all_product_revenue else "Product concentration appears after sales are recorded.",
            "top_revenue_takeaway": f"{top_revenue_name} leads by revenue." if top_revenue_name else "No product revenue in this period.",
            "top_profit_takeaway": f"{top_profit_name} leads by gross profit." if top_profit_name else "No product profit in this period.",
            "slow_movers_takeaway": f"{len(slow_movers)} stocked products sold fewer than five units in the last 90 days." if slow_movers else "No slow-moving stocked products found.",
            "category_margin_takeaway": f"{top_margin_category} has the highest sales value among categories." if top_margin_category else "Category margins appear after categorized sales.",
            "comparison_value": previous_item_revenue,
            "comparison_change": (
                (current_item_revenue - previous_item_revenue) / previous_item_revenue * 100
                if previous_item_revenue else None
            ),
            "product_revenue": all_product_revenue,
        })

    elif tab == "customers":
        buyer_sales = sales.filter(customer__isnull=False)
        buyer_ids = buyer_sales.values("customer_id").distinct()
        buyers_count = buyer_ids.count()
        returning_count = buyer_sales.filter(
            customer_id__in=Sale.objects.filter(
                business=business,
                customer__isnull=False,
                sale_date__date__lt=start_date,
                order_status__in=["COMPLETED", "DELIVERED"],
            ).exclude(payment_status="REFUNDED").values("customer_id")
        ).values("customer_id").distinct().count()
        new_count = buyers_count - returning_count
        previous_buyer_count = previous_sales.filter(
            customer__isnull=False
        ).values("customer_id").distinct().count()
        top_customers = list(
            Customer.objects.filter(business=business, id__in=buyer_ids)
            .annotate(
                total_spent=Sum("sales__total", filter=Q(
                    sales__business=business,
                    sales__order_status__in=["COMPLETED", "DELIVERED"],
                    sales__payment_status__in=["PAID", "PENDING", "PARTIAL", "OVERDUE"],
                    sales__sale_date__date__range=(start_date, end_date),
                )),
                order_count=Count("sales", filter=Q(
                    sales__business=business,
                    sales__order_status__in=["COMPLETED", "DELIVERED"],
                    sales__payment_status__in=["PAID", "PENDING", "PARTIAL", "OVERDUE"],
                    sales__sale_date__date__range=(start_date, end_date),
                ), distinct=True),
            )
            .order_by("-total_spent", "name")[:10]
        )
        for customer in top_customers:
            customer.href = _customer_list_url(search=customer.name)
        frequency_rows = list(
            buyer_sales.values("customer_id")
            .annotate(
                orders=Count("id"),
                first_order=Min("sale_date"),
                last_order=Max("sale_date"),
            )
            .filter(orders__gt=1)
        )
        frequency = (
            sum(
                (row["last_order"].date() - row["first_order"].date()).days / (row["orders"] - 1)
                for row in frequency_rows
            ) / len(frequency_rows)
            if frequency_rows else None
        )
        inactive_customers = list(
            Customer.objects.filter(business=business, is_active=True)
            .annotate(
                last_purchase=Max(
                    "sales__sale_date",
                    filter=Q(
                        sales__business=business,
                        sales__order_status__in=["COMPLETED", "DELIVERED"],
                    ),
                )
            )
            .filter(Q(last_purchase__isnull=True) | Q(last_purchase__date__lt=today - timedelta(days=30)))
            .order_by("last_purchase", "name")[:10]
        )
        for customer in inactive_customers:
            customer.href = _customer_list_url(search=customer.name)
        top_customer_name = top_customers[0].name if top_customers else None
        context.update({
            "new_customers": new_count,
            "returning_customers": returning_count,
            "buyers_count": buyers_count,
            "top_customers": top_customers,
            "purchase_frequency": frequency,
            "inactive_customers": inactive_customers,
            "customer_takeaway": f"{new_count} new and {returning_count} returning customers bought in this period." if buyers_count else "Customer activity will appear after attributed sales.",
            "top_customer_takeaway": f"{top_customer_name} is your top customer by sales." if top_customer_name else "No customer-linked sales in this period.",
            "frequency_takeaway": f"Repeat buyers return about every {frequency:.0f} days on average." if frequency is not None else "Purchase frequency appears when customers make repeat purchases.",
            "inactive_takeaway": f"{len(inactive_customers)} customers have not purchased in over 30 days." if inactive_customers else "No inactive customers found.",
            "comparison_value": previous_sales.filter(customer__isnull=False).values("customer_id").distinct().count(),
            "comparison_change": (
                (buyers_count - previous_buyer_count) / previous_buyer_count * 100
                if previous_buyer_count else None
            ),
        })

    else:
        gross_profit = sale_items.aggregate(total=Sum(GROSS_PROFIT))["total"] or Decimal("0")
        previous_profit = _sale_items(previous_sales, business).aggregate(
            total=Sum(GROSS_PROFIT)
        )["total"] or Decimal("0")
        expenses = Expense.objects.filter(
            business=business,
            expense_date__range=(start_date, end_date),
        )
        total_expenses = expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0")
        previous_expenses = Expense.objects.filter(
            business=business,
            expense_date__range=(previous_start, previous_end),
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
        expenses_by_category = list(
            expenses.values("category_id", "category__name")
            .annotate(total=Sum("amount"), count=Count("id"))
            .order_by("-total")
        )
        for row in expenses_by_category:
            row["label"] = row["category__name"] or "Uncategorized"
            row["href"] = _expenses_list_url(
                start_date,
                end_date,
                category=row["category_id"] or "uncategorized",
            )
        expenses_by_category = _bar_rows(expenses_by_category, "total")

        financial_item_expression, _ = _bucket_expression(
            start_date, end_date, field="sale__sale_date"
        )
        profit_rows = list(
            sale_items.annotate(bucket=financial_item_expression)
            .values("bucket")
            .annotate(total=Sum(GROSS_PROFIT))
            .order_by("bucket")
        )
        expense_rows = list(expenses.values("expense_date").annotate(total=Sum("amount")))
        gross_by_bucket = {
            _bucket_start(row["bucket"], grain): row["total"] or Decimal("0")
            for row in profit_rows
        }
        expense_by_bucket = {}
        for row in expense_rows:
            bucket = _bucket_start(row["expense_date"], grain)
            expense_by_bucket[bucket] = expense_by_bucket.get(bucket, Decimal("0")) + (row["total"] or Decimal("0"))
        financial_buckets = _bucket_dates(start_date, end_date, grain)
        financial_trend = []
        max_trend = max((
            max(
                abs(float(gross_by_bucket.get(bucket, 0))),
                abs(float(expense_by_bucket.get(bucket, 0))),
            )
            for bucket in financial_buckets
        ), default=0) or 1
        for bucket in financial_buckets:
            gross = gross_by_bucket.get(bucket, Decimal("0"))
            expense = expense_by_bucket.get(bucket, Decimal("0"))
            if grain == "week":
                label = f"Week of {bucket:%d %b}"
            elif grain == "month":
                label = bucket.strftime("%b %Y")
            else:
                label = bucket.strftime("%d %b")
            financial_trend.append({
                "label": label,
                "gross_profit": gross,
                "expenses": expense,
                "net": gross - expense,
                "gross_width": round(abs(float(gross)) / max_trend * 100, 1),
                "expense_width": round(abs(float(expense)) / max_trend * 100, 1),
                "net_width": round(abs(float(gross - expense)) / max_trend * 100, 1),
                "sales_href": _sales_list_url(
                    max(start_date, _bucket_bounds(bucket, grain)[0]),
                    min(end_date, _bucket_bounds(bucket, grain)[1]),
                ),
                "expenses_href": _expenses_list_url(
                    max(start_date, _bucket_bounds(bucket, grain)[0]),
                    min(end_date, _bucket_bounds(bucket, grain)[1]),
                ),
            })
        context.update({
            "gross_profit": gross_profit,
            "total_expenses": total_expenses,
            "net_profit": gross_profit - total_expenses,
            "expenses_by_category": expenses_by_category,
            "financial_trend": financial_trend,
            "comparison_value": previous_profit - previous_expenses,
            "comparison_change": (
                (gross_profit - total_expenses - (previous_profit - previous_expenses))
                / abs(previous_profit - previous_expenses) * 100
                if previous_profit - previous_expenses else None
            ),
            "previous_net": previous_profit - previous_expenses,
            "current_net": gross_profit - total_expenses,
            "profit_takeaway": f"Gross profit is {business.currency} {gross_profit:,.0f} for the period." if gross_profit else "Gross profit appears when products have recorded cost prices and sales.",
            "expense_takeaway": f"{expenses_by_category[0]['label']} is the largest expense category." if expenses_by_category else "No expenses in this period.",
            "net_takeaway": f"Net result is {business.currency} {gross_profit - total_expenses:,.0f} after expenses." if gross_profit or total_expenses else "Net trend appears when sales and expenses are recorded.",
        })
        if compare_enabled:
            context["net_change"] = (
                (context["current_net"] - context["previous_net"]) / abs(context["previous_net"]) * 100
                if context["previous_net"] else None
            )

    if compare_enabled and "comparison_value" not in context:
        context["comparison_value"] = previous_revenue
    return render(request, "analytics/explorer.html", context)
