from datetime import timedelta
from decimal import Decimal

from django.db.models import Avg, Count, F, Max, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from expenses.models import Expense
from inventory.models import InventoryTransaction
from products.models import Product
from retail.models import CashDrawerSession, RetailCreditDue
from sales.models import Sale, SaleItem


REPORTS = (
    {
        "key": "sales-summary",
        "group": "Sales",
        "title": "Sales summary",
        "icon": "fa-chart-line",
        "description": "Review revenue, completed sales and the average sale value.",
        "report_type": "SALES",
        "about": "Includes completed sales in the chosen dates. Cancelled, returned and refunded sales are excluded.",
        "chart_field": "revenue",
    },
    {
        "key": "sales-by-product",
        "group": "Sales",
        "title": "Sales by product",
        "icon": "fa-boxes-stacked",
        "description": "See which products contributed units and revenue.",
        "report_type": "SALES",
        "about": "Product totals use sale-line quantities and totals from completed sales within the selected dates.",
        "chart_field": "revenue",
    },
    {
        "key": "sales-by-cashier",
        "group": "Sales",
        "title": "Sales by cashier",
        "icon": "fa-user-tie",
        "description": "Compare completed transaction counts and revenue by cashier.",
        "report_type": "SALES",
        "about": "Cashier totals are based on the user who created each completed sale.",
        "chart_field": "revenue",
    },
    {
        "key": "profit-loss",
        "group": "Profit",
        "title": "Profit and loss",
        "icon": "fa-scale-balanced",
        "description": "Reconcile sales, cost of goods, gross profit and expenses.",
        "report_type": "PERFORMANCE",
        "about": "Revenue follows the Overview definition. Gross profit is revenue less recorded cost of goods; net is gross profit less recorded expenses. Profit is unavailable when active products or sold lines have missing costs.",
        "chart_field": "revenue",
    },
    {
        "key": "margins-by-product",
        "group": "Profit",
        "title": "Margins by product",
        "icon": "fa-percent",
        "description": "Compare product revenue, cost and gross margin.",
        "report_type": "PERFORMANCE",
        "about": "Gross profit is sale-line total less the recorded cost of the units sold. Margin is gross profit divided by revenue.",
        "chart_field": "gross_profit",
    },
    {
        "key": "stock-valuation",
        "group": "Stock",
        "title": "Stock valuation",
        "icon": "fa-box-open",
        "description": "Value current on-hand stock at recorded buying cost.",
        "report_type": "INVENTORY",
        "about": "Stock value is current on-hand quantity multiplied by the product's recorded buying price. Inventory quantities are not branch-specific in the current data model.",
        "chart_field": "stock_value",
    },
    {
        "key": "stock-movement",
        "group": "Stock",
        "title": "Stock movement",
        "icon": "fa-arrow-right-arrow-left",
        "description": "Trace stock changes, reasons, users and references.",
        "report_type": "INVENTORY",
        "about": "Movement rows come from completed inventory transactions in the selected date range. Inventory transactions do not currently record a branch.",
        "chart_field": "change",
    },
    {
        "key": "slow-moving-stock",
        "group": "Stock",
        "title": "Slow-moving stock",
        "icon": "fa-hourglass-half",
        "description": "Find products with stock but few sales in the selected period.",
        "report_type": "INVENTORY",
        "about": "Shows active products with stock on hand, ranked by units sold during the selected dates. Current stock is shown alongside sales.",
        "chart_field": "stock",
    },
    {
        "key": "debtors-ageing",
        "group": "Customers",
        "title": "Debtors ageing",
        "icon": "fa-clock-rotate-left",
        "description": "See outstanding credit by customer and days past due.",
        "report_type": "SALES",
        "about": "This is an as-of report: it includes outstanding credit balances on or before the selected end date, regardless of the start date. Age is measured from the recorded due date.",
        "chart_field": "balance",
    },
    {
        "key": "top-customers",
        "group": "Customers",
        "title": "Top customers",
        "icon": "fa-people-group",
        "description": "Rank customer-linked completed sales for the period.",
        "report_type": "SALES",
        "about": "Customers are ranked by completed sale totals in the chosen dates. Walk-in sales without a linked customer are not included.",
        "chart_field": "revenue",
    },
    {
        "key": "expenses-by-category",
        "group": "Money",
        "title": "Expenses by category",
        "icon": "fa-money-bill-transfer",
        "description": "Review recorded spending grouped by category.",
        "report_type": "EXPENSES",
        "about": "Includes expenses by expense date. Expenses are currently recorded at business level rather than by branch.",
        "chart_field": "amount",
    },
    {
        "key": "daily-cash-reconciliation",
        "group": "Money",
        "title": "Daily cash reconciliation",
        "icon": "fa-cash-register",
        "description": "Compare drawer expected cash with counted cash and variance.",
        "report_type": "FINANCIAL",
        "about": "Expected and counted totals come from saved cash-drawer sessions. Open sessions may not have a final counted amount yet.",
        "chart_field": "variance",
    },
)
REPORTS_BY_KEY = {report["key"]: report for report in REPORTS}
REPORT_GROUPS = ("Sales", "Profit", "Stock", "Customers", "Money")


def _sales(business, start, end, branch=None):
    sales = Sale.objects.filter(
        business=business,
        order_status="COMPLETED",
        sale_date__date__range=(start, end),
    ).exclude(payment_status="REFUNDED")
    if branch:
        sales = sales.filter(branch=branch)
    return sales


def _sale_items(business, start, end, branch=None):
    items = SaleItem.objects.filter(
        sale__in=_sales(business, start, end, branch),
        sale__business=business,
        product__business=business,
    )
    return items


def _summary_card(label, value, *, currency=True):
    return {"label": label, "value": value, "currency": currency}


def _table(columns, records):
    rows = []
    for record in records:
        rows.append({"cells": [record.get(field, "") for field in columns]})
    return rows


def _signed_movement(transaction):
    quantity = transaction.quantity
    if transaction.transaction_type in {"SALE", "WASTE", "RETURNED_TO_SUPPLIER"}:
        return -abs(quantity)
    return quantity


def build_report_data(business, report_key, start, end, branch=None):
    definition = REPORTS_BY_KEY[report_key]
    sales = _sales(business, start, end, branch)
    items = _sale_items(business, start, end, branch)
    revenue = sales.aggregate(total=Sum("total"))["total"] or Decimal("0")
    sales_count = sales.count()
    average_sale = sales.aggregate(value=Avg("total"))["value"] or Decimal("0")
    summary_cards = []
    columns = []
    records = []
    chart_records = []
    missing_costs = False

    if report_key == "sales-summary":
        daily = list(
            sales.annotate(day=TruncDate("sale_date"))
            .values("day")
            .annotate(revenue=Sum("total"), sales_count=Count("id"))
            .order_by("day")
        )
        columns = ["Date", "Completed sales", "Revenue"]
        records = [
            {"Date": row["day"], "Completed sales": row["sales_count"], "Revenue": row["revenue"]}
            for row in daily
        ]
        summary_cards = [
            _summary_card("Revenue", revenue),
            _summary_card("Completed sales", sales_count, currency=False),
            _summary_card("Average sale", average_sale),
        ]
        chart_records = [
            {"label": row["day"].strftime("%d %b"), "value": row["revenue"]}
            for row in daily
        ]

    elif report_key in {"sales-by-product", "margins-by-product"}:
        product_rows = list(
            items.values("product_id", "product__name", "product__sku")
            .annotate(
                units=Sum("quantity"),
                revenue=Sum("total"),
                cost=Sum(F("cost_price") * F("quantity")),
            )
            .order_by("-revenue", "product__name")
        )
        for row in product_rows:
            row["gross_profit"] = row["revenue"] - row["cost"]
            row["margin"] = row["gross_profit"] / row["revenue"] * 100 if row["revenue"] else Decimal("0")
            row["Product"] = row["product__name"]
            row["SKU"] = row["product__sku"]
            row["Units sold"] = row["units"]
            row["Revenue"] = row["revenue"]
            row["Cost of goods"] = row["cost"]
            row["Gross profit"] = row["gross_profit"]
            row["Margin"] = row["margin"]
        columns = ["Product", "SKU", "Units sold", "Revenue", "Cost of goods", "Gross profit", "Margin"]
        records = product_rows
        total_cost = items.aggregate(total=Sum(F("cost_price") * F("quantity")))["total"] or Decimal("0")
        gross = revenue - total_cost
        summary_cards = [
            _summary_card("Revenue", revenue),
            _summary_card("Cost of goods", total_cost),
            _summary_card("Gross profit", gross),
            _summary_card("Gross margin", gross / revenue * 100 if revenue else Decimal("0"), currency=False),
        ]
        chart_records = [
            {"label": row["Product"], "value": row["gross_profit"] if report_key == "margins-by-product" else row["revenue"]}
            for row in product_rows[:12]
        ]

    elif report_key == "sales-by-cashier":
        cashier_rows = list(
            sales.values("created_by__first_name", "created_by__last_name", "created_by__email")
            .annotate(sales_count=Count("id"), revenue=Sum("total"), average=Avg("total"))
            .order_by("-revenue")
        )
        for row in cashier_rows:
            full_name = " ".join(
                part for part in (row["created_by__first_name"], row["created_by__last_name"]) if part
            )
            row["Cashier"] = full_name or row["created_by__email"] or "Unknown"
            row["Completed sales"] = row["sales_count"]
            row["Revenue"] = row["revenue"]
            row["Average sale"] = row["average"]
        columns = ["Cashier", "Completed sales", "Revenue", "Average sale"]
        records = cashier_rows
        summary_cards = [
            _summary_card("Revenue", revenue),
            _summary_card("Completed sales", sales_count, currency=False),
            _summary_card("Cashiers", len(cashier_rows), currency=False),
        ]
        chart_records = [{"label": row["Cashier"], "value": row["revenue"]} for row in cashier_rows]

    elif report_key == "profit-loss":
        total_cost = items.aggregate(total=Sum(F("quantity") * F("cost_price")))["total"] or Decimal("0")
        missing_costs = (
            Product.objects.filter(business=business, is_active=True, purchase_price__lte=0).exists()
            or items.filter(cost_price__lte=0).exists()
        )
        gross_profit = None if missing_costs else revenue - total_cost
        expenses = Expense.objects.filter(
            business=business,
            expense_date__range=(start, end),
        )
        expense_total = expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0")
        net = None if missing_costs else gross_profit - expense_total
        daily_sales = {
            row["day"]: row
            for row in sales.annotate(day=TruncDate("sale_date"))
            .values("day")
            .annotate(revenue=Sum("total"))
        }
        daily_costs = {
            row["day"]: row["cost"] or Decimal("0")
            for row in items.annotate(day=TruncDate("sale__sale_date"))
            .values("day")
            .annotate(cost=Sum(F("quantity") * F("cost_price")))
        }
        daily_expenses = dict(
            expenses.values_list("expense_date").annotate(total=Sum("amount"))
        )
        current = start
        while current <= end:
            day_revenue = daily_sales.get(current, {}).get("revenue", Decimal("0"))
            day_cost = daily_costs.get(current, Decimal("0"))
            day_expense = daily_expenses.get(current, Decimal("0"))
            records.append({
                "Date": current,
                "Revenue": day_revenue,
                "Cost of goods": day_cost,
                "Gross profit": None if missing_costs else day_revenue - day_cost,
                "Expenses": day_expense,
                "Net": None if missing_costs else day_revenue - day_cost - day_expense,
            })
            chart_records.append({"label": current.strftime("%d %b"), "value": day_revenue})
            current += timedelta(days=1)
        columns = ["Date", "Revenue", "Cost of goods", "Gross profit", "Expenses", "Net"]
        summary_cards = [
            _summary_card("Revenue", revenue),
            _summary_card("Cost of goods", total_cost),
            _summary_card("Gross profit", gross_profit),
            _summary_card("Expenses", expense_total),
            _summary_card("Net", net),
        ]

    elif report_key == "stock-valuation":
        products = Product.objects.filter(
            business=business,
            is_active=True,
        ).select_related("category").order_by("name")
        total_value = Decimal("0")
        for product in products:
            stock_value = Decimal(product.current_stock) * product.purchase_price
            total_value += stock_value
            records.append({
                "Product": product.name,
                "SKU": product.sku,
                "Category": product.category.name if product.category else "Uncategorized",
                "On hand": product.current_stock,
                "Unit cost": product.purchase_price,
                "Stock value": stock_value,
            })
        columns = ["Product", "SKU", "Category", "On hand", "Unit cost", "Stock value"]
        summary_cards = [
            _summary_card("Stock value", total_value),
            _summary_card("Active products", len(records), currency=False),
            _summary_card("Units on hand", sum(row["On hand"] for row in records), currency=False),
        ]
        chart_records = [
            {"label": row["Product"], "value": row["Stock value"]}
            for row in sorted(records, key=lambda row: row["Stock value"], reverse=True)[:12]
        ]

    elif report_key == "stock-movement":
        transactions = InventoryTransaction.objects.filter(
            business=business,
            transaction_date__date__range=(start, end),
            status="COMPLETED",
        ).select_related("product", "created_by").order_by("-transaction_date")
        for transaction in transactions:
            change = _signed_movement(transaction)
            records.append({
                "Date": timezone.localtime(transaction.transaction_date),
                "Product": transaction.product.name,
                "Type": transaction.get_transaction_type_display(),
                "Change": change,
                "Reason": transaction.notes or "",
                "User": transaction.created_by.email if transaction.created_by else "",
                "Reference": transaction.reference_number or transaction.reference_type or "",
                "Unit cost": transaction.unit_cost,
                "Value": transaction.total_cost,
            })
        columns = ["Date", "Product", "Type", "Change", "Reason", "User", "Reference", "Unit cost", "Value"]
        summary_cards = [
            _summary_card("Movements", len(records), currency=False),
            _summary_card("Units moved", sum(abs(row["Change"]) for row in records), currency=False),
            _summary_card("Movement value", sum((row["Value"] for row in records), Decimal("0"))),
        ]
        chart_records = [
            {"label": row["Product"], "value": abs(row["Change"])}
            for row in records[:12]
        ]

    elif report_key == "slow-moving-stock":
        product_units = {
            row["product_id"]: row["units"] or 0
            for row in items.values("product_id").annotate(units=Sum("quantity"))
        }
        products = Product.objects.filter(
            business=business,
            is_active=True,
            current_stock__gt=0,
        ).select_related("category").order_by("name")
        for product in products:
            units = product_units.get(product.pk, 0)
            if units < 5:
                records.append({
                    "Product": product.name,
                    "SKU": product.sku,
                    "Category": product.category.name if product.category else "Uncategorized",
                    "Units sold": units,
                    "On hand": product.current_stock,
                    "Stock value": Decimal(product.current_stock) * product.purchase_price,
                })
        records.sort(key=lambda row: (row["Units sold"], row["Product"]))
        columns = ["Product", "SKU", "Category", "Units sold", "On hand", "Stock value"]
        summary_cards = [
            _summary_card("Slow-moving products", len(records), currency=False),
            _summary_card("Units on hand", sum(row["On hand"] for row in records), currency=False),
            _summary_card("Stock value", sum((row["Stock value"] for row in records), Decimal("0"))),
        ]
        chart_records = [{"label": row["Product"], "value": row["On hand"]} for row in records[:12]]

    elif report_key == "debtors-ageing":
        debtors = Sale.objects.filter(
            business=business,
            order_status="COMPLETED",
            payment_method="CREDIT",
            balance_due__gt=0,
            sale_date__date__lte=end,
        ).exclude(payment_status="REFUNDED").select_related("customer")
        if branch:
            debtors = debtors.filter(branch=branch)
        due_dates = {
            due.sale_id: due.due_date
            for due in RetailCreditDue.objects.filter(
                business=business,
                sale__in=debtors,
            )
        }
        ageing_totals = {
            "Not yet due": Decimal("0"),
            "1-30 days": Decimal("0"),
            "31-60 days": Decimal("0"),
            "61-90 days": Decimal("0"),
            "Over 90 days": Decimal("0"),
        }
        total_due = Decimal("0")
        for sale in debtors.order_by("customer_name", "sale_date"):
            due_date = due_dates.get(sale.pk)
            age_days = (end - due_date).days if due_date else 0
            if age_days <= 0:
                age_label = "Not yet due"
            elif age_days <= 30:
                age_label = "1-30 days"
            elif age_days <= 60:
                age_label = "31-60 days"
            elif age_days <= 90:
                age_label = "61-90 days"
            else:
                age_label = "Over 90 days"
            balance = sale.balance_due
            total_due += balance
            ageing_totals[age_label] += balance
            records.append({
                "Customer": sale.customer.name if sale.customer else sale.customer_name or "Walk-in",
                "Invoice": sale.sale_number,
                "Sale date": sale.sale_date,
                "Due date": due_date or "Not set",
                "Days overdue": max(age_days, 0) if due_date else "",
                "Age band": age_label,
                "Balance due": balance,
            })
        columns = ["Customer", "Invoice", "Sale date", "Due date", "Days overdue", "Age band", "Balance due"]
        summary_cards = [
            _summary_card("Outstanding credit", total_due),
            _summary_card("Open credit sales", len(records), currency=False),
            _summary_card("Over 30 days overdue", ageing_totals["31-60 days"] + ageing_totals["61-90 days"] + ageing_totals["Over 90 days"]),
        ]
        chart_records = [{"label": label, "value": value} for label, value in ageing_totals.items()]

    elif report_key == "top-customers":
        customer_rows = list(
            sales.filter(customer__isnull=False)
            .values("customer_id", "customer__name")
            .annotate(
                sales_count=Count("id"),
                revenue=Sum("total"),
                balance=Sum("balance_due"),
                last_sale=Max("sale_date"),
            )
            .order_by("-revenue", "customer__name")
        )
        for row in customer_rows:
            row["Customer"] = row["customer__name"]
            row["Completed sales"] = row["sales_count"]
            row["Revenue"] = row["revenue"]
            row["Outstanding balance"] = row["balance"]
            row["Last sale"] = row["last_sale"]
        columns = ["Customer", "Completed sales", "Revenue", "Outstanding balance", "Last sale"]
        records = customer_rows
        summary_cards = [
            _summary_card("Customer-linked revenue", sum((row["revenue"] for row in customer_rows), Decimal("0"))),
            _summary_card("Customers", len(customer_rows), currency=False),
            _summary_card("Completed sales", sum(row["sales_count"] for row in customer_rows), currency=False),
        ]
        chart_records = [{"label": row["Customer"], "value": row["revenue"]} for row in customer_rows[:12]]

    elif report_key == "expenses-by-category":
        expenses = Expense.objects.filter(
            business=business,
            expense_date__range=(start, end),
        )
        expense_rows = list(
            expenses.values("category__name")
            .annotate(amount=Sum("amount"), entries=Count("id"))
            .order_by("-amount")
        )
        total_expenses = expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0")
        for row in expense_rows:
            records.append({
                "Category": row["category__name"] or "Uncategorized",
                "Expenses": row["entries"],
                "Amount": row["amount"],
                "Share (%)": row["amount"] / total_expenses * 100 if total_expenses else Decimal("0"),
            })
        columns = ["Category", "Expenses", "Amount", "Share (%)"]
        summary_cards = [
            _summary_card("Total expenses", total_expenses),
            _summary_card("Categories", len(records), currency=False),
            _summary_card("Expense entries", expenses.count(), currency=False),
        ]
        chart_records = [{"label": row["Category"], "value": row["Amount"]} for row in records]

    elif report_key == "daily-cash-reconciliation":
        sessions = CashDrawerSession.objects.filter(
            business=business,
            opened_at__date__range=(start, end),
        ).select_related("branch", "opened_by").order_by("-opened_at")
        if branch:
            sessions = sessions.filter(branch=branch)
        for session in sessions:
            records.append({
                "Date": timezone.localtime(session.opened_at),
                "Branch": session.branch.name if session.branch else "Main / unassigned",
                "Cashier": session.opened_by.get_full_name() or session.opened_by.email if session.opened_by else "Unknown",
                "Opening float": session.opening_balance,
                "Expected cash": session.expected_balance,
                "Counted cash": session.counted_balance if session.counted_balance is not None else "Not counted",
                "Variance": session.variance if session.variance is not None else "",
                "Status": "Closed" if session.closed_at else "Open",
            })
        columns = ["Date", "Branch", "Cashier", "Opening float", "Expected cash", "Counted cash", "Variance", "Status"]
        counted_sessions = [session for session in sessions if session.counted_balance is not None]
        summary_cards = [
            _summary_card("Drawer sessions", len(records), currency=False),
            _summary_card("Expected cash", sum((session.expected_balance for session in sessions), Decimal("0"))),
            _summary_card("Counted cash", sum((session.counted_balance or 0 for session in counted_sessions), Decimal("0"))),
            _summary_card("Variance", sum((session.variance or 0 for session in counted_sessions), Decimal("0"))),
        ]
        chart_records = [
            {"label": row["Branch"], "value": abs(row["Variance"] or 0)}
            for row in records[:12]
        ]

    if not summary_cards:
        summary_cards = [_summary_card("Rows", len(records), currency=False)]

    chart_max = max((abs(float(row["value"] or 0)) for row in chart_records), default=0) or 1
    chart = [
        {
            "label": row["label"],
            "value": row["value"],
            "width": round(abs(float(row["value"] or 0)) / chart_max * 100, 1),
        }
        for row in chart_records[:20]
    ]

    if report_key in {
        "stock-valuation",
        "stock-movement",
        "slow-moving-stock",
        "expenses-by-category",
        "profit-loss",
    } and branch:
        about = definition["about"] + " Some figures are business-wide because this source data is not branch-specific."
    else:
        about = definition["about"]

    return {
        "definition": definition,
        "columns": columns,
        "rows": _table(columns, records),
        "summary_cards": summary_cards,
        "chart": chart,
        "about": about,
        "missing_costs": missing_costs,
        "row_count": len(records),
        "revenue": revenue,
        "sales_count": sales_count,
    }
