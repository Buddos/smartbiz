import json
import logging
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from statistics import mean, pstdev

import joblib
import numpy as np
import pandas as pd
from django.conf import settings
from django.db import transaction
from django.core.mail import send_mail
from django.db.models import F, Sum, Count
from django.db.models.functions import TruncDate
from django.utils import timezone
from django.utils.translation import gettext as _
from sklearn.linear_model import LinearRegression

from .explanation_text import insight_text
from expenses.models import Expense
from inventory.models import InventoryAlert
from products.models import Product
from retail.models import RetailCreditDue
from sales.models import Sale, SaleItem

from .models import AIInsight, AIInsightFeedback, AIRecommendation, FeatureSnapshot, ForecastResult, InsightDelivery


ENGINE_VERSION = "rules.v1"
logger = logging.getLogger(__name__)


def _money(value):
    return float(value or 0)


def get_data_quality_flags(business, as_of=None):
    """Return tenant-scoped data quality warnings for the latest 30-day window."""
    as_of = as_of or timezone.localdate()
    period_start = as_of - timedelta(days=29)
    sales = Sale.objects.filter(
        business=business,
        order_status="COMPLETED",
        sale_date__date__gte=period_start,
        sale_date__date__lte=as_of,
    )
    sales_days = sales.annotate(day=TruncDate("sale_date")).values("day").distinct().count()
    days_without_sales = max(0, 30 - sales_days)
    missing_costs = Product.objects.filter(
        business=business, is_active=True, purchase_price__lte=0,
    ).count() + SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=period_start,
        sale__sale_date__date__lte=as_of,
        cost_price__lte=0,
    ).count()
    negative_stock = Product.objects.filter(
        business=business, is_active=True, current_stock__lt=0,
    ).count()
    warnings = []
    if missing_costs:
        warnings.append(
            _("Cost prices are missing for %(count)s products or sale items.") % {"count": missing_costs}
        )
    if days_without_sales:
        warnings.append(
            _("No completed sales were recorded on %(count)s days in the last 30 days.") % {
                "count": days_without_sales,
            }
        )
    if negative_stock:
        warnings.append(
            _("%(count)s products have negative stock values.") % {"count": negative_stock}
        )
    return {
        "warnings": warnings,
        "sales_days_covered": sales_days,
        "days_without_sales": days_without_sales,
        "missing_cost_count": missing_costs,
        "negative_stock_count": negative_stock,
    }


def _score(severity, confidence, recency_penalty=0, duplicate_penalty=0):
    """Apply the documented ranking formula and keep the result in the 0-1 range."""
    value = (0.55 * severity) + (0.45 * confidence) - (0.15 * recency_penalty) - (0.25 * duplicate_penalty)
    return round(max(0.0, min(1.0, value)), 4)


def _severity_label(score):
    if score >= 0.8:
        return "CRITICAL"
    if score >= 0.5:
        return "WARNING"
    return "INFO"


def _delivery_band(score):
    if score >= 0.8:
        return "critical"
    if score >= 0.5:
        return "notable"
    return "background"


def _load_trusted_predictor(model_dir, model_name):
    """Load a local predictor only when its training report passed the trust gate."""
    model_path = Path(model_dir)
    report_path = model_path / "report.json"
    artifact_path = model_path / f"{model_name}.joblib"
    if not report_path.is_file() or not artifact_path.is_file():
        return None
    try:
        with report_path.open(encoding="utf-8") as report_file:
            report = json.load(report_file)
        if not report.get(model_name, {}).get("trusted") or not artifact_path.is_file():
            return None
        return joblib.load(artifact_path)
    except Exception:
        logger.exception("Could not load trusted AI predictor %s from %s", model_name, model_path)
        return None


def _trained_demand_forecast(business, horizon_days, as_of):
    """Forecast business-level units from completed sales using the trusted model."""
    artifact = _load_trusted_predictor(str(settings.AI_ENGINE_MODEL_DIR), "demand_forecast")
    if not artifact:
        return None

    business_type = {
        "RETAIL": "retail",
        "RESTAURANT": "food",
        "BARBER": "barber",
        "SALON": "salon",
        "WHOLESALE": "wholesale",
    }.get(business.business_type)
    if business_type is None:
        return None

    start = as_of - timedelta(days=90)
    rows = list(
        SaleItem.objects.filter(
            sale__business=business,
            sale__order_status="COMPLETED",
            sale__sale_date__date__gte=start,
            sale__sale_date__date__lt=as_of,
        )
        .annotate(day=TruncDate("sale__sale_date"))
        .values("day")
        .annotate(units=Sum("quantity"))
        .order_by("day")
    )
    units_by_day = {row["day"]: float(row["units"] or 0) for row in rows}
    if len(units_by_day) < 7:
        return None

    history_dates = [start + timedelta(days=offset) for offset in range(90)]
    history = [units_by_day.get(day, 0.0) for day in history_dates]
    if np.mean(history[-7:]) <= 0:
        return None

    actual_series = [
        {"date": str(day), "actual_units": round(units, 2)}
        for day, units in zip(history_dates[-30:], history[-30:])
    ]
    features = list(artifact["features"])
    predictions = []
    current_day = as_of - timedelta(days=1)

    for _ in range(horizon_days):
        tomorrow = current_day + timedelta(days=1)
        row = {
            "roll7": float(np.mean(history[-7:])),
            "lag1": history[-2],
            "units_sold": history[-1],
            "same_day_last_week": history[-7],
            "tom_dow": (current_day.weekday() + 1) % 7,
            "tom_payday": int(tomorrow.day >= 28 or tomorrow.day <= 2),
            "tom_holiday": 0,
            "tom_promo": 0,
        }
        for feature in features:
            if feature.startswith("t_"):
                row[feature] = int(feature == f"t_{business_type}")
        if any(feature not in row for feature in features):
            return None

        model_input = pd.DataFrame([row], columns=features)
        predicted_units = max(0.0, float(artifact["model"].predict(model_input)[0]) * row["roll7"])
        history.append(predicted_units)
        predictions.append({"date": str(tomorrow), "forecast_units": round(predicted_units, 2)})
        current_day = tomorrow

    predicted_total = sum(item["forecast_units"] for item in predictions)
    return ForecastResult.objects.create(
        business=business,
        metric="units",
        horizon_days=horizon_days,
        model_name="SmartBizDemandModel",
        predicted_value=round(Decimal(str(predicted_total)), 2),
        series=actual_series + predictions,
        notes=(
            "Trusted demand model trained on synthetic SmartBiz data and applied to this business's "
            "completed sales. It forecasts units, not revenue; promotions and public holidays are "
            "treated as inactive because those signals are not currently available here."
        ),
    )


def _feedback_penalty(business, dedupe_key):
    """Use recent dismissals as a transparent confidence adjustment."""
    feedback = AIInsightFeedback.objects.filter(
        business=business,
        insight__dedupe_key=dedupe_key,
        created_at__gte=timezone.now() - timedelta(days=30),
    )
    total = feedback.count()
    dismissed = feedback.filter(action="DISMISSED").count()
    return (dismissed / total) if total else 0


def build_feature_snapshots(business, as_of=None):
    """Compute tenant-scoped features once so rules do not repeatedly scan raw tables."""
    as_of = as_of or timezone.now().date()
    start_30 = as_of - timedelta(days=29)
    start_7 = as_of - timedelta(days=6)
    products = Product.objects.filter(business=business, is_active=True)
    snapshots = []
    category_features = {}
    category_rows = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=start_30,
        sale__sale_date__date__lte=as_of,
    ).values("product__category_id").annotate(
        units=Sum("quantity"), revenue=Sum("total"),
    )
    for row in category_rows:
        category_features[str(row["product__category_id"] or "uncategorized")] = {
            "units_sold_30d": int(row["units"] or 0),
            "revenue_30d": _money(row["revenue"]),
        }
    expense_trends = {}
    expense_rows = Expense.objects.filter(
        business=business,
        expense_date__gte=as_of - timedelta(days=59),
        expense_date__lte=as_of,
    ).values("category__name").annotate(total=Sum("amount"))
    for row in expense_rows:
        expense_trends[row["category__name"] or "Uncategorized"] = _money(row["total"])

    for product in products.iterator():
        sales = SaleItem.objects.filter(
            sale__business=business,
            sale__order_status="COMPLETED",
            product=product,
            sale__sale_date__date__gte=start_30,
            sale__sale_date__date__lte=as_of,
        ).aggregate(qty_total=Sum("quantity"), revenue_total=Sum("total"))
        recent = SaleItem.objects.filter(
            sale__business=business,
            sale__order_status="COMPLETED",
            product=product,
            sale__sale_date__date__gte=start_7,
            sale__sale_date__date__lte=as_of,
        ).aggregate(total=Sum("quantity"))
        units_30 = int(sales["qty_total"] or 0)
        units_7 = int(recent["total"] or 0)
        velocity = round(units_30 / 30, 4)
        features = {
            "units_sold_7d": units_7,
            "units_sold_30d": units_30,
            "revenue_30d": _money(sales["revenue_total"]),
            "stock_level": product.current_stock,
            "reorder_level": product.reorder_level,
            "stock_velocity_per_day": velocity,
            "days_of_stock": round(product.current_stock / velocity, 2) if velocity else None,
            "margin_percent": float(product.profit_margin),
            "weekday": as_of.weekday(),
            "category_features": category_features.get(str(product.category_id or "uncategorized"), {}),
            "expense_category_totals_60d": expense_trends,
        }
        snapshot, _ = FeatureSnapshot.objects.update_or_create(
            business=business,
            product=product,
            feature_date=as_of,
            defaults={"features": features, "captured_at": timezone.now()},
        )
        snapshots.append(snapshot)
    return snapshots


def _candidate_insights(business, snapshots, as_of):
    candidates = []
    start_30 = as_of - timedelta(days=29)
    previous_start = as_of - timedelta(days=59)
    previous_end = start_30 - timedelta(days=1)
    current_sales = Sale.objects.filter(
        business=business, order_status="COMPLETED",
        sale_date__date__gte=start_30, sale_date__date__lte=as_of,
    )
    previous_sales = Sale.objects.filter(
        business=business, order_status="COMPLETED",
        sale_date__date__range=[previous_start, previous_end],
    )
    current_revenue = current_sales.aggregate(total=Sum("total"))["total"] or 0
    previous_revenue = previous_sales.aggregate(total=Sum("total"))["total"] or 0

    if previous_revenue:
        change = float((current_revenue - previous_revenue) / previous_revenue * 100)
        if abs(change) >= 5:
            direction = "increased" if change > 0 else "declined"
            period = f"{start_30:%d %b}–{as_of:%d %b %Y}"
            candidates.append({
                "insight_type": "SALES", "insight_kind": "insight", "source": "STAT",
                "source_model": ENGINE_VERSION, "title": f"Sales {direction} compared with the previous period",
                "observation": insight_text(
                    "sales_trend_observation",
                    current=f"KES {_money(current_revenue):,.2f}",
                    previous=f"KES {_money(previous_revenue):,.2f}",
                    change=change,
                    period=period,
                ),
                "interpretation": insight_text("sales_trend_interpretation", direction=direction),
                "recommendation": insight_text("sales_trend_recommendation"),
                "severity": min(1.0, 0.55 + abs(change) / 100), "confidence": 0.86,
                "related_entity_id": "", "dedupe_key": f"sales-trend:{'up' if change > 0 else 'down'}",
                "metadata": {"current_revenue": _money(current_revenue), "previous_revenue": _money(previous_revenue), "change_pct": change},
                "period_start": previous_start,
                "period_end": as_of,
                "transaction_count": current_sales.count() + previous_sales.count(),
            })

    # Compare the latest recorded full day with the trailing daily distribution.
    daily = list(
        Sale.objects.filter(
            business=business,
            order_status="COMPLETED",
            sale_date__date__gte=start_30,
            sale_date__date__lt=as_of,
        )
        .extra(select={"day": "date(sale_date)"})
        .values("day")
        .annotate(day_total=Sum("total"), transaction_count=Count("id"))
        .order_by("day")
    )
    values = [_money(row["day_total"]) for row in daily]
    if len(values) >= 5:
        baseline = values[:-1]
        latest = values[-1]
        spread = pstdev(baseline) if len(baseline) > 1 else 0
        if spread and abs(latest - mean(baseline)) >= 2 * spread:
            direction = "above" if latest > mean(baseline) else "below"
            candidates.append({
                "insight_type": "SALES", "insight_kind": "alert", "source": "STAT",
                "source_model": ENGINE_VERSION, "title": f"Unusual daily sales: {direction} normal",
                "observation": insight_text(
                    "daily_observation",
                    latest=f"KES {latest:,.2f}",
                    average=f"KES {mean(baseline):,.2f}",
                ),
                "interpretation": insight_text("daily_interpretation"),
                "recommendation": insight_text("daily_recommendation"),
                "severity": 0.82, "confidence": 0.78, "related_entity_id": "",
                "dedupe_key": "sales-anomaly:latest-day", "metadata": {"latest": latest, "average": mean(baseline), "std_dev": spread},
                "period_start": start_30,
                "period_end": as_of,
                "transaction_count": sum(row["transaction_count"] for row in daily),
            })

    for snapshot in snapshots:
        feature = snapshot.features
        stock = feature["stock_level"]
        reorder = feature["reorder_level"]
        days = feature["days_of_stock"]
        product = snapshot.product
        if stock <= reorder:
            severity = 1.0 if stock == 0 else min(0.95, 0.7 + (reorder - stock + 1) / max(reorder + 1, 1) * 0.2)
            product_sales = SaleItem.objects.filter(
                sale__business=business,
                sale__order_status="COMPLETED",
                product=product,
                sale__sale_date__date__gte=start_30,
                sale__sale_date__date__lte=as_of,
            )
            candidates.append({
                "insight_type": "INVENTORY", "insight_kind": "alert", "source": "RULE",
                "source_model": ENGINE_VERSION, "title": f"{product.name} needs a stock review",
                "observation": insight_text(
                    "stock_observation",
                    stock=stock,
                    reorder=reorder,
                    days=f"{days:g}" if days is not None else _("unknown"),
                ),
                "interpretation": insight_text("stock_interpretation"),
                "recommendation": insight_text("stock_recommendation", product=product.name),
                "severity": severity, "confidence": 0.94 if stock == 0 else 0.88,
                "related_entity_id": str(product.id), "dedupe_key": f"stock:{product.id}",
                "metadata": feature,
                "period_start": start_30,
                "period_end": as_of,
                "transaction_count": product_sales.values("sale_id").distinct().count(),
            })
        if feature["units_sold_30d"] == 0 and stock > 0:
            candidates.append({
                "insight_type": "PRODUCT", "insight_kind": "recommendation", "source": "STAT",
                "source_model": ENGINE_VERSION, "title": f"{product.name} is slow-moving",
                "observation": insight_text("slow_observation", product=product.name, stock=stock),
                "interpretation": insight_text("slow_interpretation"),
                "recommendation": insight_text("slow_recommendation"),
                "severity": 0.6, "confidence": 0.82, "related_entity_id": str(product.id),
                "dedupe_key": f"slow-moving:{product.id}", "metadata": feature,
                "period_start": start_30,
                "period_end": as_of,
                "transaction_count": 0,
            })

    expenses = list(Expense.objects.filter(
        business=business, expense_date__gte=previous_start, expense_date__lte=as_of,
    ).values("expense_date", "amount", "category__name"))
    current_expenses = sum(_money(row["amount"]) for row in expenses if row["expense_date"] >= start_30)
    previous_expenses = sum(_money(row["amount"]) for row in expenses if row["expense_date"] < start_30)
    if previous_expenses and current_expenses > previous_expenses * 1.15:
        change = (current_expenses - previous_expenses) / previous_expenses * 100
        candidates.append({
            "insight_type": "EXPENSE", "insight_kind": "alert", "source": "STAT",
            "source_model": ENGINE_VERSION, "title": "Operating expenses increased",
            "observation": insight_text(
                "expense_observation",
                current=f"KES {current_expenses:,.2f}",
                previous=f"KES {previous_expenses:,.2f}",
                change=change,
            ),
            "interpretation": insight_text("expense_interpretation"),
            "recommendation": insight_text("expense_recommendation"),
            "severity": min(0.95, 0.6 + change / 100), "confidence": 0.8,
            "related_entity_id": "", "dedupe_key": "expense-trend:increase",
            "metadata": {"current_expenses": current_expenses, "previous_expenses": previous_expenses, "change_pct": change},
            "period_start": previous_start,
            "period_end": as_of,
            "transaction_count": len(expenses),
        })

    electricity_expenses = Expense.objects.filter(
        business=business,
        title__icontains="electricity",
        expense_date__range=[previous_start, as_of],
    ).values("expense_date", "amount")
    previous_electricity = sum(
        _money(row["amount"]) for row in electricity_expenses
        if row["expense_date"] < start_30
    )
    current_electricity = sum(
        _money(row["amount"]) for row in electricity_expenses
        if row["expense_date"] >= start_30
    )
    if previous_electricity and current_electricity > previous_electricity * 1.15:
        electricity_change = (
            (current_electricity - previous_electricity) / previous_electricity * 100
        )
        candidates.append({
            "insight_type": "EXPENSE", "insight_kind": "alert", "source": "STAT",
            "source_model": ENGINE_VERSION,
            "title": f"Electricity expense increased by {electricity_change:.0f}%",
            "observation": insight_text(
                "expense_observation",
                current=f"KES {current_electricity:,.2f}",
                previous=f"KES {previous_electricity:,.2f}",
                change=electricity_change,
            ),
            "interpretation": insight_text("expense_interpretation"),
            "recommendation": insight_text("expense_recommendation"),
            "severity": min(0.95, 0.6 + electricity_change / 100),
            "confidence": 0.82,
            "related_entity_id": "",
            "dedupe_key": "expense-category:electricity-increase",
            "metadata": {
                "category": "Electricity",
                "current_expenses": current_electricity,
                "previous_expenses": previous_electricity,
                "change_pct": electricity_change,
            },
            "period_start": previous_start,
            "period_end": as_of,
            "transaction_count": len(electricity_expenses),
        })

    overdue_dues = RetailCreditDue.objects.filter(
        business=business,
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__payment_method="CREDIT",
        sale__balance_due__gt=0,
        due_date__lt=as_of,
    ).select_related("sale__customer")
    customer_dues = {}
    for due in overdue_dues:
        sale = due.sale
        customer_id = sale.customer_id or sale.customer_name.strip().casefold()
        if not customer_id:
            continue
        row = customer_dues.setdefault(customer_id, {
            "name": sale.customer.name if sale.customer_id else sale.customer_name,
            "balance": 0,
            "oldest_due": due.due_date,
            "sale_count": 0,
        })
        row["balance"] += _money(sale.balance_due)
        row["oldest_due"] = min(row["oldest_due"], due.due_date)
        row["sale_count"] += 1
    for customer_id, row in customer_dues.items():
        candidates.append({
            "insight_type": "CUSTOMER", "insight_kind": "alert", "source": "RULE",
            "source_model": ENGINE_VERSION,
            "title": f"{row['name']} has overdue credit",
            "observation": (
                f"{row['name']} has KES {row['balance']:,.2f} in unpaid credit "
                f"due since {row['oldest_due']:%d %b %Y}."
            ),
            "interpretation": "This customer's agreed payment date has passed.",
            "recommendation": (
                "Review the customer's account and contact them using your usual process."
            ),
            "severity": 0.82,
            "confidence": 0.9,
            "related_entity_id": str(customer_id),
            "dedupe_key": f"overdue-credit:{customer_id}",
            "metadata": {
                "customer_name": row["name"],
                "overdue_balance": row["balance"],
                "oldest_due_date": row["oldest_due"].isoformat(),
            },
            "period_start": row["oldest_due"],
            "period_end": as_of,
            "transaction_count": row["sale_count"],
        })
    return candidates


@transaction.atomic
def run_intelligence_pipeline(business, as_of=None):
    """Run feature engineering, candidate generation, scoring, deduplication, and delivery persistence."""
    as_of = as_of or timezone.now().date()
    snapshots = build_feature_snapshots(business, as_of)
    candidates = _candidate_insights(business, snapshots, as_of)
    quality = get_data_quality_flags(business, as_of)
    created = []
    for candidate in candidates:
        candidate["metadata"] = {
            **candidate["metadata"],
            "sales_days_covered": quality["sales_days_covered"],
            "data_quality_warnings": quality["warnings"],
        }
        confidence = candidate["confidence"]
        if candidate["transaction_count"] < 5:
            confidence -= 0.15
        if quality["sales_days_covered"] < 14:
            confidence -= 0.15
        if quality["warnings"]:
            confidence -= min(0.24, len(quality["warnings"]) * 0.08)
        candidate["confidence"] = max(0.1, confidence)
        recent = AIInsight.objects.filter(
            business=business, dedupe_key=candidate["dedupe_key"],
            created_at__gte=timezone.now() - timedelta(days=7),
            status="active",
        ).exists()
        feedback_penalty = _feedback_penalty(business, candidate["dedupe_key"])
        score = _score(
            candidate["severity"],
            candidate["confidence"] * (1 - feedback_penalty * 0.5),
            recency_penalty=1 if recent else 0,
            duplicate_penalty=feedback_penalty,
        )
        if recent or score < 0.5:
            continue
        insight = AIInsight.objects.create(
            business=business,
            insight_type=candidate["insight_type"],
            source=candidate["source"],
            title=candidate["title"],
            observation=candidate["observation"],
            interpretation=candidate["interpretation"],
            recommendation=candidate["recommendation"],
            period_start=candidate["period_start"],
            period_end=candidate["period_end"],
            transaction_count=candidate["transaction_count"],
            data_as_of=timezone.now(),
            limitations="\n".join(quality["warnings"]),
            metadata=candidate["metadata"],
            insight_kind=candidate["insight_kind"],
            source_model=candidate["source_model"],
            severity_score=candidate["severity"],
            confidence=candidate["confidence"],
            score=score,
            related_entity_id=candidate["related_entity_id"],
            dedupe_key=candidate["dedupe_key"],
            status="active",
            delivery_band=_delivery_band(score),
            expires_at=timezone.now() + timedelta(days=7),
        )
        AIRecommendation.objects.create(
            business=business,
            category=candidate["insight_type"].title(),
            title=candidate["title"],
            suggestion=candidate["recommendation"],
            priority="HIGH" if score >= 0.8 else "MEDIUM",
            related_insight=insight,
        )
        InsightDelivery.objects.create(
            insight=insight,
            business=business,
            channel="DASHBOARD",
            status="SENT",
            sent_at=timezone.now(),
        )
        if score >= 0.8:
            critical_today = InsightDelivery.objects.filter(
                business=business,
                channel="EMAIL",
                status="SENT",
                sent_at__date=timezone.now().date(),
            ).count()
            if critical_today < 3 and business.email:
                try:
                    send_mail(
                        f"SmartBiz AI critical alert: {insight.title}",
                        f"{insight.observation}\n\nSuggested action: {candidate['recommendation']}",
                        getattr(settings, "DEFAULT_FROM_EMAIL", None),
                        [business.email],
                    )
                    InsightDelivery.objects.create(
                        insight=insight, business=business, channel="EMAIL",
                        status="SENT", sent_at=timezone.now(),
                    )
                except Exception as exc:
                    InsightDelivery.objects.create(
                        insight=insight, business=business, channel="EMAIL",
                        status="FAILED", error_message=str(exc),
                    )
            else:
                InsightDelivery.objects.create(
                    insight=insight, business=business, channel="EMAIL", status="SKIPPED",
                    error_message="Daily critical email limit reached or business email is missing.",
                )
        created.append(insight)
    return created


def generate_intelligence(business):
    """Rule + stats insights. AI interpretation is labelled separately from observations."""
    created_insights = []
    created_recs = []

    today = timezone.now().date()
    this_start = today - timedelta(days=30)
    prev_start = today - timedelta(days=60)
    prev_end = this_start - timedelta(days=1)

    this_sales = Sale.objects.filter(
        business=business, order_status="COMPLETED",
        sale_date__date__gte=this_start, sale_date__date__lte=today,
    )
    prev_sales = Sale.objects.filter(
        business=business, order_status="COMPLETED",
        sale_date__date__range=[prev_start, prev_end],
    )
    this_rev = this_sales.aggregate(t=Sum("total"))["t"] or 0
    prev_rev = prev_sales.aggregate(t=Sum("total"))["t"] or 0

    if prev_rev:
        change = ((this_rev - prev_rev) / prev_rev) * 100
        if change > 5:
            title = "Sales increased compared with the previous period"
            rec_text = insight_text("sales_trend_recommendation")
            severity = "SALES"
        elif change < -5:
            title = "Sales declined compared with the previous period"
            rec_text = insight_text("sales_trend_recommendation")
            severity = "SALES"
        else:
            title = "Sales are relatively stable"
            rec_text = insight_text("sales_trend_recommendation")
            severity = "SALES"
        insight = AIInsight.objects.create(
            business=business,
            insight_type=severity,
            source="STAT",
            title=title,
            observation=insight_text(
                "sales_trend_observation",
                current=f"KES {_money(this_rev):,.2f}",
                previous=f"KES {_money(prev_rev):,.2f}",
                change=float(change),
                period=f"{this_start:%d %b}–{today:%d %b %Y}",
            ),
            interpretation=insight_text(
                "sales_trend_interpretation",
                direction=_("increased") if change > 0 else _("declined"),
            ),
            recommendation=rec_text,
            period_start=prev_start,
            period_end=today,
            transaction_count=this_sales.count() + prev_sales.count(),
            data_as_of=timezone.now(),
            limitations="This comparison uses recorded completed sales only.",
            metadata={"current": _money(this_rev), "previous": _money(prev_rev), "change_pct": float(change)},
        )
        created_insights.append(insight)
        created_recs.append(
            AIRecommendation.objects.create(
                business=business,
                category="Sales",
                title=title,
                suggestion=rec_text,
                priority="HIGH" if abs(change) > 20 else "MEDIUM",
                related_insight=insight,
            )
        )

    top = (
        SaleItem.objects.filter(
            sale__business=business, sale__order_status="COMPLETED",
            sale__sale_date__date__gte=this_start, sale__sale_date__date__lte=today,
        )
        .values("product__name", "product_id")
        .annotate(qty=Sum("quantity"), revenue=Sum("total"), transaction_count=Count("sale_id", distinct=True))
        .order_by("-revenue")
        .first()
    )
    if top:
        insight = AIInsight.objects.create(
            business=business,
            insight_type="PRODUCT",
            source="STAT",
            title=f"Strongest seller: {top['product__name']}",
            observation=insight_text(
                "top_product_observation",
                product=top["product__name"],
                period=f"{this_start:%d %b}–{today:%d %b %Y}",
                units=top["qty"],
                revenue=f"KES {_money(top['revenue']):,.2f}",
            ),
            interpretation=insight_text("top_product_interpretation"),
            recommendation=insight_text("top_product_recommendation"),
            period_start=this_start,
            period_end=today,
            transaction_count=top["transaction_count"],
            data_as_of=timezone.now(),
            limitations="This comparison uses recorded completed product sales only.",
            metadata={"units": int(top["qty"] or 0), "revenue": _money(top["revenue"])},
        )
        created_insights.append(insight)
        created_recs.append(
            AIRecommendation.objects.create(
                business=business,
                category="Inventory",
                title=f"Review stock for {top['product__name']}",
                suggestion="Check reorder level against recent sales before the item runs out.",
                priority="HIGH",
                related_insight=insight,
            )
        )

    low_stock = Product.objects.filter(
        business=business, is_active=True, current_stock__lte=F("reorder_level")
    )
    for product in low_stock[:8]:
        insight = AIInsight.objects.create(
            business=business,
            insight_type="INVENTORY",
            source="RULE",
            title=f"{product.name} is approaching its reorder level",
            observation=insight_text(
                "stock_days_observation",
                stock=product.current_stock,
                reorder=product.reorder_level,
            ),
            interpretation=insight_text("stock_interpretation"),
            recommendation=insight_text("stock_recommendation", product=product.name),
            period_start=this_start,
            period_end=today,
            transaction_count=SaleItem.objects.filter(
                sale__business=business,
                sale__order_status="COMPLETED",
                product=product,
                sale__sale_date__date__gte=this_start,
                sale__sale_date__date__lte=today,
            ).values("sale_id").distinct().count(),
            data_as_of=timezone.now(),
            limitations="Stock levels reflect the latest saved inventory records.",
            metadata={"stock_level": product.current_stock, "reorder_level": product.reorder_level},
        )
        created_insights.append(insight)
        created_recs.append(
            AIRecommendation.objects.create(
                business=business,
                category="Inventory",
                title=f"Review stock for {product.name}",
                suggestion="Confirm recent sales and supplier lead time, then restock if needed.",
                priority="HIGH" if product.current_stock == 0 else "MEDIUM",
                related_insight=insight,
            )
        )
        InventoryAlert.objects.get_or_create(
            business=business,
            product=product,
            alert_type="OUT_OF_STOCK" if product.current_stock == 0 else "LOW_STOCK",
            status="ACTIVE",
            defaults={
                "severity": "CRITICAL" if product.current_stock == 0 else "WARNING",
                "message": f"{product.name}: {product.current_stock} vs reorder {product.reorder_level}",
                "current_value": product.current_stock,
                "threshold_value": product.reorder_level,
            },
        )

    current_expenses = Expense.objects.filter(
        business=business, expense_date__gte=this_start, expense_date__lte=today,
    )
    previous_expenses = Expense.objects.filter(
        business=business, expense_date__range=[prev_start, prev_end],
    )
    this_exp = current_expenses.aggregate(
        t=Sum("amount")
    )["t"] or 0
    prev_exp = previous_expenses.aggregate(t=Sum("amount"))["t"] or 0
    if prev_exp and this_exp > prev_exp * Decimal("1.15"):
        insight = AIInsight.objects.create(
            business=business,
            insight_type="EXPENSE",
            source="STAT",
            title="Operating expenses increased compared with the previous period",
            observation=insight_text(
                "expense_observation",
                current=f"KES {_money(this_exp):,.2f}",
                previous=f"KES {_money(prev_exp):,.2f}",
                change=float((this_exp - prev_exp) / prev_exp * 100),
            ),
            interpretation=insight_text("expense_interpretation"),
            recommendation=insight_text("expense_recommendation"),
            period_start=prev_start,
            period_end=today,
            transaction_count=current_expenses.count() + previous_expenses.count(),
            data_as_of=timezone.now(),
            limitations="Totals alone do not identify the cause of the change.",
            metadata={"current_expenses": _money(this_exp), "previous_expenses": _money(prev_exp)},
        )
        created_insights.append(insight)
        created_recs.append(
            AIRecommendation.objects.create(
                business=business,
                category="Expenses",
                title="Review the largest expense categories",
                suggestion="Open expense analytics and compare rent, transport, purchases, and utilities.",
                priority="HIGH",
                related_insight=insight,
            )
        )

    return created_insights, created_recs


def run_sales_forecast(business, horizon_days=7):
    """Simple linear regression on daily sales. Forecasts are estimates, not guarantees."""
    today = timezone.now().date()
    trained_forecast = _trained_demand_forecast(business, horizon_days, today)
    if trained_forecast:
        return trained_forecast

    start = today - timedelta(days=89)
    sales = (
        Sale.objects.filter(
            business=business, order_status="COMPLETED",
            sale_date__date__gte=start, sale_date__date__lt=today,
        )
        .extra(select={"day": "date(sale_date)"})
        .values("day")
        .annotate(total=Sum("total"))
        .order_by("day")
    )
    points = list(sales)
    notes = "Forecasts are estimates based on available history, not guarantees."
    if len(points) < 5:
        result = ForecastResult.objects.create(
            business=business,
            metric="sales",
            horizon_days=horizon_days,
            model_name="insufficient_data",
            predicted_value=0,
            series=[],
            notes="Not enough daily sales history yet. Record more transactions, then retry.",
        )
        return result

    y = np.array([float(p["total"] or 0) for p in points], dtype=float)
    x = np.arange(len(y)).reshape(-1, 1)
    model = LinearRegression()
    model.fit(x, y)
    pred = model.predict(np.arange(len(y), len(y) + horizon_days).reshape(-1, 1))
    in_sample = model.predict(x)
    mae = float(np.mean(np.abs(y - in_sample)))
    rmse = float(np.sqrt(np.mean((y - in_sample) ** 2)))
    denom = np.where(y == 0, 1, y)
    mape = float(np.mean(np.abs((y - in_sample) / denom)) * 100)
    series = [
        {"date": str(p["day"]), "actual": float(p["total"] or 0)} for p in points
    ]
    for i, value in enumerate(pred, start=1):
        series.append({"date": str(today + timedelta(days=i)), "forecast": round(float(value), 2)})
    return ForecastResult.objects.create(
        business=business,
        metric="sales",
        horizon_days=horizon_days,
        model_name="LinearRegression",
        predicted_value=round(Decimal(str(max(pred.sum(), 0))), 2),
        mae=mae,
        rmse=rmse,
        mape=mape,
        series=series,
        notes=notes,
    )


def answer_question(business, question):
    """Answer business questions from this tenant's records only; never call an external model."""
    q = (question or "").strip().lower()
    today = timezone.localdate()
    month_start = today.replace(day=1)
    if "last month" in q or "previous month" in q:
        period_end = month_start - timedelta(days=1)
        period_start = period_end.replace(day=1)
    elif "last week" in q or "previous week" in q:
        period_end = today - timedelta(days=today.weekday() + 1)
        period_start = period_end - timedelta(days=6)
    elif "this week" in q or "week to date" in q:
        period_start = today - timedelta(days=today.weekday())
        period_end = today
    elif "last 7 days" in q or "past 7 days" in q:
        period_start = today - timedelta(days=6)
        period_end = today
    elif "yesterday" in q:
        period_start = period_end = today - timedelta(days=1)
    elif "today" in q:
        period_start = period_end = today
    else:
        period_start, period_end = month_start, today
    if "last month" in q or "previous month" in q:
        period_label = period_start.strftime("%B %Y")
    elif "last week" in q or "previous week" in q:
        period_label = f"Last week ({period_start:%d %b}–{period_end:%d %b %Y})"
    elif "this week" in q or "week to date" in q:
        period_label = f"This week to date ({period_start:%d %b}–{period_end:%d %b %Y})"
    elif "last 7 days" in q or "past 7 days" in q:
        period_label = f"Last 7 days ({period_start:%d %b}–{period_end:%d %b %Y})"
    elif "yesterday" in q:
        period_label = f"Yesterday ({period_start:%d %b %Y})"
    elif "today" in q:
        period_label = f"Today ({period_start:%d %b %Y})"
    elif period_start.replace(day=1) == period_end.replace(day=1):
        period_label = period_start.strftime("%B %Y")
    else:
        period_label = f"{period_start:%d %b}–{period_end:%d %b %Y}"
    currency = "KES"
    month_sales = Sale.objects.filter(
        business=business,
        sale_date__date__gte=period_start,
        sale_date__date__lte=period_end,
        order_status="COMPLETED",
    )
    revenue = month_sales.aggregate(total=Sum("total"))["total"] or Decimal("0")
    expenses = Expense.objects.filter(
        business=business,
        expense_date__gte=period_start,
        expense_date__lte=period_end,
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0")

    def money(value):
        return f"{currency} {_money(value):,.2f}"

    broad_report_phrases = (
        "business report", "full report", "overall report", "overall business", "business overview",
        "business performance", "how is my business", "analyze my business",
        "analyse my business", "business health", "whole business", "report on my business",
        "summarize my business", "summarise my business", "give me an overview",
        "provide an overview", "full summary", "overall summary",
    )
    report_topics = (
        "sales", "revenue", "expense", "spending", "stock", "inventory", "product",
        "profit", "margin", "appointment", "booking", "reservation", "table", "kitchen",
        "supplier", "payable", "repair", "device",
    )
    generic_report = (
        "report" in q and not any(topic in q for topic in report_topics)
    ) or q in {"summarize everything", "summarise everything", "how is business doing"}

    if any(phrase in q for phrase in broad_report_phrases) or generic_report:
        completed_items = SaleItem.objects.filter(
            sale__business=business,
            sale__sale_date__date__gte=period_start,
            sale__sale_date__date__lte=period_end,
            sale__order_status="COMPLETED",
        )
        missing_item_costs = completed_items.filter(cost_price__lte=0).exists()
        item_cost = completed_items.aggregate(
            total=Sum(F("quantity") * F("cost_price")),
        )["total"] or Decimal("0")
        gross_profit = revenue - item_cost
        active_products = Product.objects.filter(business=business, is_active=True)
        low_stock = active_products.filter(current_stock__lte=F("reorder_level"))
        open_recommendations = AIRecommendation.objects.filter(
            business=business, status="OPEN",
        ).order_by("-created_at")
        report_lines = [
            f"Business report · {period_label}",
            "",
            "Sales & profitability",
            f"- Completed sales: {money(revenue)} across {month_sales.count()} transactions.",
            (
                f"- Estimated gross profit: {money(gross_profit)}, based on recorded product costs."
                if revenue and completed_items.exists() and not missing_item_costs
                else (
                    "- Estimated gross profit: not available because some sale items have no cost price."
                    if missing_item_costs
                    else "- Estimated gross profit: not available because completed sales with item records are missing."
                )
            ),
            f"- Recorded expenses: {money(expenses)}.",
            "",
            "Products & stock",
            f"- Active products: {active_products.count()}.",
            f"- Products at or below reorder level: {low_stock.count()}.",
        ]
        if low_stock.exists():
            stock_names = ", ".join(
                f"{product.name} ({product.current_stock} left)"
                for product in low_stock.order_by("current_stock", "name")[:4]
            )
            report_lines.append(f"- First to review: {stock_names}.")

        report_lines.extend([
            "",
            "Business priorities",
            f"- Open recommendations: {open_recommendations.count()}.",
        ])
        for recommendation in open_recommendations[:3]:
            report_lines.append(f"- {recommendation.title}: {recommendation.suggestion}")

        if business.business_type == "BARBER":
            from barber.models import Appointment

            upcoming = Appointment.objects.filter(
                business=business,
                start_time__date__gte=today,
                status__in=["BOOKED", "CONFIRMED", "WAITING"],
            ).count()
            report_lines.extend(["", "Appointments", f"- Upcoming booked, confirmed, or waiting: {upcoming}."])
        elif business.business_type == "SALON":
            from salon.models import SalonAppointment

            upcoming = SalonAppointment.objects.filter(
                business=business,
                starts_at__date__gte=today,
                status__in=["BOOKED", "CONFIRMED", "CHECKED_IN"],
            ).count()
            report_lines.extend(["", "Appointments", f"- Upcoming booked, confirmed, or checked-in: {upcoming}."])
        elif business.business_type == "RESTAURANT":
            from restaurant.models import KitchenTicket, RestaurantReservation, RestaurantTable

            reservations = RestaurantReservation.objects.filter(
                business=business,
                starts_at__date__gte=today,
                status__in=["PENDING", "CONFIRMED"],
            ).count()
            occupied_tables = RestaurantTable.objects.filter(
                business=business, status__in=["OCCUPIED", "BILL_REQUESTED"],
            ).count()
            open_tickets = KitchenTicket.objects.filter(
                sale__business=business, status__in=["NEW", "COOKING", "READY"],
            ).count()
            report_lines.extend([
                "", "Restaurant operations",
                f"- Upcoming reservations: {reservations}.",
                f"- Occupied or bill-requested tables: {occupied_tables}.",
                f"- Open kitchen tickets: {open_tickets}.",
            ])
        elif business.business_type == "ELECTRONICS":
            from electronics.models import RepairJob

            active_jobs = RepairJob.objects.filter(business=business).exclude(
                status__in=["COLLECTED", "CANCELLED"],
            )
            report_lines.extend([
                "", "Repair operations",
                f"- Open repair jobs: {active_jobs.count()}.",
                f"- Awaiting parts: {active_jobs.filter(status='AWAITING_PARTS').count()}.",
            ])
        elif business.business_type == "WHOLESALE":
            from wholesale.models import SupplierBill

            bills = SupplierBill.objects.filter(
                business=business, status__in=["OPEN", "PARTIAL", "DISPUTED"],
            ).prefetch_related("payments")
            outstanding = sum((bill.balance for bill in bills), Decimal("0"))
            overdue = sum(
                (bill.balance for bill in bills if bill.due_date < today),
                Decimal("0"),
            )
            report_lines.extend([
                "", "Supplier bills",
                f"- Outstanding balance: {money(outstanding)}.",
                f"- Past due: {money(overdue)}.",
            ])

        report_lines.extend([
            "",
            f"Sales and expenses cover {period_label}; stock levels, recommendations, and operational counts "
            "reflect current saved records. "
            "Gross profit is an estimate based on recorded sale-item costs and excludes "
            "expenses, taxes, and other adjustments.",
        ])
        return "\n".join(report_lines)

    if any(term in q for term in ("low stock", "reorder", "inventory", "stock", "out of stock")):
        items = list(
            Product.objects.filter(
                business=business, is_active=True, current_stock__lte=F("reorder_level")
            ).order_by("current_stock", "name")[:8]
        )
        if not items:
            return "No active products are currently at or below their recorded reorder level."
        lines = [
            f"- {product.name}: {product.current_stock} units on hand; reorder level {product.reorder_level}"
            for product in items
        ]
        return "Stock to review (from current inventory records):\n" + "\n".join(lines)

    if any(term in q for term in ("expense", "spending", "costs", "cost")):
        return (
            f"Recorded expenses for {period_label} total {money(expenses)}. "
            "This is the sum of entered expenses for the requested period; "
            "it does not include unrecorded costs."
        )

    if any(term in q for term in ("top", "best", "sold the most", "products", "best seller")):
        top = list(
            SaleItem.objects.filter(
                sale__business=business,
                sale__sale_date__date__gte=period_start,
                sale__sale_date__date__lte=period_end,
                sale__order_status="COMPLETED",
            )
            .values("product_name")
            .annotate(units=Sum("quantity"), revenue=Sum("total"))
            .order_by("-revenue", "product_name")[:5]
        )
        if not top:
            return f"No completed product sales are recorded for {period_label}."
        lines = [
            f"- {row['product_name']}: {row['units']} units; {money(row['revenue'])} recorded sales"
            for row in top
        ]
        return f"Top products by recorded sales value for {today:%B %Y}:\n" + "\n".join(lines)

    if any(term in q for term in ("profit", "margin", "profitable")):
        profit = month_sales.aggregate(
            revenue=Sum("total"),
        )["revenue"] or Decimal("0")
        profit_items = SaleItem.objects.filter(
            sale__business=business,
            sale__sale_date__date__gte=period_start,
            sale__sale_date__date__lte=period_end,
            sale__order_status="COMPLETED",
        )
        if profit_items.filter(cost_price__lte=0).exists():
            return (
                "I cannot calculate gross profit reliably because some sale items have no cost price. "
                "Add the missing cost prices, then ask again."
            )
        item_cost = profit_items.aggregate(total=Sum(F("quantity") * F("cost_price")))["total"] or Decimal("0")
        gross_profit = profit - item_cost
        if profit:
            margin = gross_profit / profit * 100
            return (
                f"Estimated gross profit for {period_label} is {money(gross_profit)} "
                f"({margin:.1f}% of recorded completed sales). This subtracts recorded sale-item "
                "costs only; expenses, taxes, and other adjustments are not included."
            )
        return f"There are no completed sales recorded for {period_label}, so a gross margin cannot be estimated."

    if any(term in q for term in ("appointment", "booking", "no-show", "no show")):
        if business.business_type == "BARBER":
            from barber.models import Appointment

            appointments = Appointment.objects.filter(business=business, start_time__date__gte=today)
            upcoming = appointments.filter(status__in=["BOOKED", "CONFIRMED", "WAITING"]).count()
            missed = appointments.filter(status="NO_SHOW").count()
            return (
                f"Barber records show {upcoming} upcoming booked/confirmed/waiting appointments "
                f"and {missed} no-shows from today onward."
            )
        if business.business_type == "SALON":
            from salon.models import SalonAppointment

            appointments = SalonAppointment.objects.filter(business=business, starts_at__date__gte=today)
            upcoming = appointments.filter(status__in=["BOOKED", "CONFIRMED", "CHECKED_IN"]).count()
            missed = appointments.filter(status="NO_SHOW").count()
            return (
                f"Salon records show {upcoming} upcoming booked/confirmed/checked-in appointments "
                f"and {missed} no-shows from today onward."
            )
        return "Appointment data is not configured for this business type."

    if any(term in q for term in ("reservation", "table", "kitchen", "order status")):
        if business.business_type == "RESTAURANT":
            from restaurant.models import KitchenTicket, RestaurantReservation, RestaurantTable

            reservations = RestaurantReservation.objects.filter(
                business=business,
                starts_at__date__gte=today,
                status__in=["PENDING", "CONFIRMED"],
            ).count()
            tables = RestaurantTable.objects.filter(business=business)
            occupied = tables.filter(status__in=["OCCUPIED", "BILL_REQUESTED"]).count()
            kitchen = KitchenTicket.objects.filter(
                sale__business=business, status__in=["NEW", "COOKING", "READY"]
            ).count()
            return (
                f"Restaurant operations recorded {reservations} upcoming pending/confirmed reservations, "
                f"{occupied} occupied or bill-requested tables, and {kitchen} open kitchen tickets."
            )
        return "Reservation and kitchen data is only available for restaurant businesses."

    if any(term in q for term in ("supplier bill", "payable", "overdue", "supplier payment")):
        if business.business_type == "WHOLESALE":
            from wholesale.models import SupplierBill

            bills = SupplierBill.objects.filter(
                business=business, status__in=["OPEN", "PARTIAL", "DISPUTED"]
            ).select_related("supplier").prefetch_related("payments")
            outstanding = Decimal("0")
            overdue = Decimal("0")
            for bill in bills:
                balance = bill.balance
                outstanding += balance
                if bill.due_date < today:
                    overdue += balance
            return (
                f"Recorded supplier bills show {money(outstanding)} outstanding, "
                f"of which {money(overdue)} is past its due date. Balances use payments currently "
                "recorded against open, partial, or disputed bills."
            )
        return "Supplier bill balances are not configured for this business type."

    if any(term in q for term in ("repair", "repair job", "device")):
        if business.business_type == "ELECTRONICS":
            from electronics.models import RepairJob

            active_jobs = RepairJob.objects.filter(business=business).exclude(
                status__in=["COLLECTED", "CANCELLED"]
            )
            waiting_parts = active_jobs.filter(status="AWAITING_PARTS").count()
            return (
                f"Electronics records show {active_jobs.count()} open repair jobs; "
                f"{waiting_parts} are marked as awaiting parts."
            )
        return "Repair-job data is only available for electronics businesses."

    if any(term in q for term in ("why", "changed", "attention", "recommendation")):
        recs = list(
            AIRecommendation.objects.filter(business=business, status="OPEN")
            .select_related("related_insight")
            .order_by("-created_at")[:5]
        )
        if recs:
            return "Open recommendations based on this business's recorded data:\n" + "\n".join(
                f"- {rec.title}: {rec.suggestion}" for rec in recs
            )
        return (
            f"No open recommendations are currently recorded. For {today:%B %Y}, "
            f"completed sales total {money(revenue)} and entered expenses total {money(expenses)}."
        )

    if any(term in q for term in ("sales", "sell", "sold", "revenue", "transaction")):
        return (
            f"For {period_label}, completed recorded sales total {money(revenue)} "
            f"across {month_sales.count()} transactions; entered expenses total {money(expenses)}. "
            "These totals use this business's records and exclude sales not marked completed."
        )

    return (
        "I can answer from this business's saved records about monthly sales, expenses, estimated "
        "gross profit, top products, low stock, and open recommendations. Depending on the business "
        "type, I can also summarize appointments, restaurant operations, supplier bills, or repair jobs. "
        "Ask a specific question such as “What products are low on stock?”"
    )
