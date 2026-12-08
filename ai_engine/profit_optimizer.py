import math
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import transaction
from django.db.models import Count, F, Max, Q, Sum
from django.utils import timezone

from businesses.models import BusinessSettings
from expenses.models import Expense, RecurringExpense
from inventory.models import StockCountItem
from products.models import Product
from retail.models import (
    CashDrawerSession,
    RetailCreditDue,
    RetailPurchaseOrderItem,
    RetailPurchaseOrderReceiptItem,
)
from sales.models import Payment, Return, Sale, SaleItem

from .action_registry import ActionDefinition, ActionLimits
from .models import AIRecommendation, EngineActivity, FeatureSnapshot
from products.services import update_selling_price


_ZERO = Decimal("0")
_CENT = Decimal("0.01")


def _decimal(value):
    return Decimal(str(value or "0"))


def _business_today(business, now=None):
    now = now or timezone.now()
    try:
        return timezone.localtime(now, ZoneInfo(business.timezone)).date()
    except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
        return timezone.localtime(now).date()


def _confidence_for_business(business, action_key, base):
    resolved = AIRecommendation.objects.filter(
        business=business,
        action_key=action_key,
        status__in=["ACCEPTED", "DONE", "DISMISSED"],
    )
    totals = resolved.aggregate(
        count=Count("id"),
        accepted=Count("id", filter=Q(status__in=["ACCEPTED", "DONE"])),
    )
    count = totals["count"]
    if count < 5:
        return min(0.98, max(0.1, base)), 0.25, None
    acceptance = totals["accepted"] / count
    confidence = base * (0.8 + 0.4 * acceptance)
    minimum_confidence = (
        0.6 if acceptance < 0.5
        else 0.35 if count >= 20 and acceptance >= 0.9
        else 0.45
    )
    return (
        min(0.98, max(0.1, confidence)),
        minimum_confidence,
        round(acceptance, 2),
    )


def _impact_estimate(
    business,
    action_key,
    low,
    high,
    confidence,
    assumptions,
    data_used,
    *,
    additional_ranges=None,
):
    low = max(_ZERO, _decimal(low)).quantize(_CENT)
    high = max(low, _decimal(high)).quantize(_CENT)
    if high <= low:
        high = (low + max(Decimal("1"), low * Decimal("0.1"))).quantize(_CENT)
    confidence, minimum_confidence, acceptance_rate = _confidence_for_business(
        business,
        action_key,
        confidence,
    )
    estimate = {
        "period": "monthly",
        "currency": "KES",
        "monthly_profit_kes": {
            "low": str(low),
            "high": str(high),
        },
        "confidence": round(confidence, 2),
        "confidence_percent": round(confidence * 100),
        "shop_feedback": {
            "minimum_confidence_to_propose": minimum_confidence,
            "acceptance_rate": acceptance_rate,
        },
        "assumptions": list(assumptions),
        "data_used": list(data_used),
    }
    if additional_ranges:
        estimate.update(additional_ranges)
    return estimate


def impact_rank(estimate):
    impact = estimate.get("monthly_profit_kes", {})
    low = _decimal(impact.get("low"))
    high = _decimal(impact.get("high"))
    return ((low + high) / 2) * _decimal(estimate.get("confidence"))


def _impact_summary(estimate):
    impact = estimate["monthly_profit_kes"]
    low = _decimal(impact["low"]).quantize(Decimal("1"))
    high = _decimal(impact["high"]).quantize(Decimal("1"))
    confidence = round(float(estimate["confidence"]) * 100)
    return f"Estimated monthly profit impact: KES {low:,.0f}-{high:,.0f} (confidence {confidence}%)."


def thresholded_detector(action_key, detector, dry_run):
    def detect(business, now=None):
        eligible = []
        for params in detector(business, now):
            preview = dry_run(business, params)
            estimate = preview.get("impact_estimate", {})
            feedback = estimate.get("shop_feedback", {})
            if estimate.get("confidence", 0) >= feedback.get("minimum_confidence_to_propose", 0):
                eligible.append(params)
        return eligible

    detect.__name__ = f"detect_{action_key.replace('.', '_')}"
    return detect


def target_margin_percent(business):
    configured = BusinessSettings.objects.filter(business=business).values_list(
        "target_gross_margin_percent", flat=True,
    ).first()
    return _decimal(configured or "12")


def _sales_stats(business, product, start, end):
    lines = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=start,
        sale__sale_date__date__lte=end,
        product=product,
    )
    result = lines.aggregate(
        units=Sum("quantity"),
        revenue=Sum("total"),
        cost=Sum(F("quantity") * F("cost_price")),
        sales=Count("sale_id", distinct=True),
        zero_cost_lines=Count("id", filter=Q(cost_price__lte=0)),
        discount=Sum("discount"),
    )
    return {
        "units": int(result["units"] or 0),
        "revenue": _decimal(result["revenue"]),
        "cost": _decimal(result["cost"]),
        "sales": int(result["sales"] or 0),
        "zero_cost_lines": int(result["zero_cost_lines"] or 0),
        "discount": _decimal(result["discount"]),
    }


def _supplier_cost_history(business, product):
    receipt_rows = list(
        RetailPurchaseOrderReceiptItem.objects.filter(
            order_item__product=product,
            receipt__order__business=business,
        )
        .select_related("receipt", "order_item__order__supplier")
        .order_by("receipt__received_at", "id")
    )
    if receipt_rows:
        return [
            {
                "cost": _decimal(row.actual_unit_cost),
                "date": row.receipt.received_at.date(),
                "supplier": row.order_item.order.supplier.name,
            }
            for row in receipt_rows
            if row.actual_unit_cost > 0
        ]
    order_rows = RetailPurchaseOrderItem.objects.filter(
        order__business=business,
        order__status__in=["RECEIVED", "PARTIAL"],
        product=product,
        received_quantity__gt=0,
    ).select_related("order__supplier").order_by("order__created_at", "id")
    return [
        {
            "cost": _decimal(row.unit_cost),
            "date": row.order.created_at.date(),
            "supplier": row.order.supplier.name,
        }
        for row in order_rows
        if row.unit_cost > 0
    ]


def _proposed_shelf_price(current, cost, target_margin):
    if current <= 0 or cost <= 0 or target_margin <= 0 or target_margin >= 100:
        return None
    minimum = (cost / (Decimal("1") - target_margin / Decimal("100"))).quantize(
        _CENT,
        rounding=ROUND_CEILING,
    )
    ceiling = current * Decimal("1.08")
    decade = (int(minimum) // 10) * 10
    rounded = Decimal(decade + 8)
    if rounded < minimum:
        rounded += Decimal("10")
    candidate = rounded.quantize(_CENT)
    if candidate > ceiling:
        candidate = minimum
    if candidate > ceiling or candidate <= current:
        return None
    return candidate


def _product_or_error(business, product_id):
    try:
        product_uuid = UUID(str(product_id))
    except (TypeError, ValueError, AttributeError) as error:
        raise ValueError("A valid product ID is required.") from error
    product = Product.objects.filter(
        business=business,
        id=product_uuid,
        is_active=True,
    ).first()
    if not product:
        raise ValueError("This product is no longer active in this shop.")
    return product


def _margin_leak_findings(business, product, as_of=None):
    as_of = as_of or _business_today(business)
    start_30 = as_of - timedelta(days=29)
    stats = _sales_stats(business, product, start_30, as_of)
    if stats["units"] <= 0 or product.purchase_price <= 0 or product.selling_price <= 0:
        return None

    cost = _decimal(product.purchase_price)
    price = _decimal(product.selling_price)
    target = target_margin_percent(business)
    margin_percent = (price - cost) / price * 100 if price else _ZERO
    minimum_price = cost / (Decimal("1") - target / Decimal("100"))
    history = _supplier_cost_history(business, product)
    prior_cost = history[-2]["cost"] if len(history) >= 2 else None
    latest_cost = history[-1]["cost"] if history else cost
    cost_rise = prior_cost is not None and latest_cost > prior_cost
    below_cost_lines = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=start_30,
        sale__sale_date__date__lte=as_of,
        product=product,
    ).filter(
        total__lt=F("quantity") * F("cost_price"),
    ).count()
    reasons = []
    if margin_percent < target:
        reasons.append("below_target_margin")
    prior_margin_percent = (
        (price - prior_cost) / price * 100
        if prior_cost is not None and price > 0 else _ZERO
    )
    if cost_rise and prior_margin_percent >= target and margin_percent < target:
        reasons.append("supplier_cost_increase_not_passed_on")
    if below_cost_lines:
        reasons.append("sales_below_cost")

    previous_start = as_of - timedelta(days=89)
    historical_lines = list(
        SaleItem.objects.filter(
            sale__business=business,
            sale__order_status="COMPLETED",
            sale__sale_date__date__gte=previous_start,
            sale__sale_date__date__lt=start_30,
            product=product,
        ).values("quantity", "unit_price", "discount", "sale__created_by_id")
    )
    recent_lines = list(
        SaleItem.objects.filter(
            sale__business=business,
            sale__order_status="COMPLETED",
            sale__sale_date__date__gte=start_30,
            sale__sale_date__date__lte=as_of,
            product=product,
        ).values("quantity", "unit_price", "discount", "sale__created_by_id")
    )
    old_rate = (
        sum((_decimal(row["discount"]) for row in historical_lines), _ZERO)
        / max(sum((_decimal(row["unit_price"]) * row["quantity"] for row in historical_lines), _ZERO), _ZERO + 1)
    )
    recent_rate = (
        stats["discount"]
        / max(sum((_decimal(row["unit_price"]) * row["quantity"] for row in recent_lines), _ZERO), _ZERO + 1)
    )
    discount_gap = max(_ZERO, recent_rate - old_rate)
    if discount_gap >= Decimal("0.02"):
        reasons.append("discounts_above_product_history")

    cashier_discount_rates = {}
    recent_cashiers = defaultdict(lambda: [_ZERO, _ZERO])
    old_cashiers = defaultdict(lambda: [_ZERO, _ZERO])
    for row in recent_lines:
        cashier = str(row["sale__created_by_id"] or "unknown")
        recent_cashiers[cashier][0] += _decimal(row["discount"])
        recent_cashiers[cashier][1] += _decimal(row["unit_price"]) * row["quantity"]
    for row in historical_lines:
        cashier = str(row["sale__created_by_id"] or "unknown")
        old_cashiers[cashier][0] += _decimal(row["discount"])
        old_cashiers[cashier][1] += _decimal(row["unit_price"]) * row["quantity"]
    for cashier, (discount, gross) in recent_cashiers.items():
        old_discount, old_gross = old_cashiers[cashier]
        current_cashier_rate = discount / max(gross, _ZERO + 1)
        previous_cashier_rate = old_discount / max(old_gross, _ZERO + 1)
        if current_cashier_rate - previous_cashier_rate >= Decimal("0.03"):
            cashier_user = (
                SaleItem.objects.filter(
                    sale__business=business,
                    sale__created_by_id=cashier if cashier != "unknown" else None,
                    product=product,
                    sale__sale_date__date__gte=start_30,
                    sale__sale_date__date__lte=as_of,
                )
                .values_list("sale__created_by__first_name", "sale__created_by__last_name")
                .first()
            )
            cashier_discount_rates[cashier] = {
                "discount_rate_30d": str(current_cashier_rate.quantize(Decimal("0.0001"))),
                "discount_rate_prior": str(previous_cashier_rate.quantize(Decimal("0.0001"))),
                "cashier_label": " ".join(part for part in (cashier_user or ()) if part) or "Unassigned cashier",
            }
            reasons.append("cashier_discount_rate_above_own_history")

    proposed = _proposed_shelf_price(price, cost, target)
    per_unit_uplift = max(_ZERO, (proposed or price) - price)
    if not reasons or not per_unit_uplift:
        return None
    low = per_unit_uplift * stats["units"] * Decimal("0.55")
    high = per_unit_uplift * stats["units"] * Decimal("0.9")
    if discount_gap:
        discount_cost = discount_gap * stats["revenue"]
        low += discount_cost * Decimal("0.3")
        high += discount_cost * Decimal("0.7")
    confidence = min(
        0.93,
        0.48 + min(stats["sales"], 20) * 0.018 + (0.08 if history else 0),
    )
    impact = _impact_estimate(
        business,
        "profit.margin_leak",
        low,
        high,
        confidence,
        [
            "Recent 30-day unit demand repeats at a similar monthly rate.",
            "Recovering the price gap does not reduce unit demand by more than the upper scenario allows.",
        ],
        [
            f"{stats['units']} units across {stats['sales']} completed sale(s) in the last 30 days.",
            f"Current cost KES {cost:.2f}, current selling price KES {price:.2f}, target margin {target:.2f}%.",
            *(
                [f"Received supplier cost changed from KES {prior_cost:.2f} to KES {latest_cost:.2f}."]
                if prior_cost is not None and latest_cost > prior_cost else []
            ),
            f"{below_cost_lines} recent sale line(s) recorded below cost.",
        ],
    )
    return {
        "stats": stats,
        "cost": cost,
        "price": price,
        "margin_percent": margin_percent,
        "target_margin": target,
        "prior_cost": prior_cost,
        "latest_cost": latest_cost,
        "cost_rise": cost_rise,
        "prior_margin_percent": prior_margin_percent,
        "below_cost_lines": below_cost_lines,
        "discount_gap": discount_gap,
        "cashier_discount_rates": cashier_discount_rates,
        "proposed_price": proposed,
        "reasons": sorted(set(reasons)),
        "impact_estimate": impact,
    }


def detect_margin_leaks(business, now=None):
    as_of = _business_today(business, now)
    product_ids = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=as_of - timedelta(days=29),
        sale__sale_date__date__lte=as_of,
    ).values_list("product_id", flat=True).distinct()
    candidates = []
    for product in Product.objects.filter(
        business=business,
        is_active=True,
        id__in=product_ids,
    ).order_by("name")[:200]:
        findings = _margin_leak_findings(business, product, as_of)
        if findings:
            candidates.append({"product_id": str(product.pk)})
    return candidates[:30]


def preview_margin_leak(business, params):
    product = _product_or_error(business, params.get("product_id"))
    findings = _margin_leak_findings(business, product)
    if not findings:
        raise ValueError("There is not enough recent sales or cost evidence for a margin-leak proposal.")
    prior_cost = findings["prior_cost"]
    lag_text = (
        f" Supplier cost rose from KES {prior_cost:.2f} to KES {findings['latest_cost']:.2f}."
        if prior_cost is not None and findings["latest_cost"] > prior_cost else ""
    )
    price_text = (
        f" Raising the price to KES {findings['proposed_price']:.2f} is one option."
        if findings["proposed_price"] else ""
    )
    summary = (
        f"{product.name} has a {findings['margin_percent']:.1f}% margin against the "
        f"{findings['target_margin']:.1f}% target.{lag_text}{price_text} "
        f"{_impact_summary(findings['impact_estimate'])}"
    )
    return {
        "title": f"Margin leak review: {product.name}",
        "recommendation_category": "Profit",
        "product_id": str(product.pk),
        "reasons": findings["reasons"],
        "current_cost": str(findings["cost"]),
        "current_price": str(findings["price"]),
        "current_margin_percent": str(findings["margin_percent"].quantize(Decimal("0.01"))),
        "target_margin_percent": str(findings["target_margin"]),
        "previous_received_cost": str(prior_cost) if prior_cost is not None else None,
        "latest_received_cost": str(findings["latest_cost"]),
        "suggested_price": str(findings["proposed_price"]) if findings["proposed_price"] else None,
        "units_30d": findings["stats"]["units"],
        "below_cost_sale_lines": findings["below_cost_lines"],
        "discount_gap": str(findings["discount_gap"]),
        "cashier_discount_rates": findings["cashier_discount_rates"],
        "impact_estimate": findings["impact_estimate"],
        "baseline_metrics": {
            "product_id": str(product.pk),
            "units_30d": findings["stats"]["units"],
            "revenue_30d": str(findings["stats"]["revenue"]),
            "gross_profit_30d": str(findings["stats"]["revenue"] - findings["stats"]["cost"]),
            "selling_price": str(findings["price"]),
            "cost_price": str(findings["cost"]),
        },
        "estimated_value": "0",
        "item_count": 1,
        "summary": summary,
    }


def _stable_demand(business, product, as_of=None, days=56):
    as_of = as_of or _business_today(business)
    start = as_of - timedelta(days=days - 1)
    rows = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=start,
        sale__sale_date__date__lte=as_of,
        product=product,
    ).values_list("sale__sale_date", "quantity")
    weekly = [0] * max(1, math.ceil(days / 7))
    for sale_date, quantity in rows:
        local_date = sale_date
        try:
            local_date = timezone.localtime(sale_date, ZoneInfo(business.timezone)).date()
        except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            local_date = timezone.localtime(sale_date).date()
        index = min((local_date - start).days // 7, len(weekly) - 1)
        if index >= 0:
            weekly[index] += int(quantity)
    mean = statistics.mean(weekly) if weekly else 0
    cv = statistics.pstdev(weekly) / mean if mean else None
    return {
        "weekly_units": weekly,
        "weekly_mean": mean,
        "coefficient_of_variation": cv,
        "stable": cv is not None and cv <= 0.5 and sum(weekly) >= 8,
    }


def detect_pricing_guidance(business, now=None):
    as_of = _business_today(business, now)
    recent_ids = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=as_of - timedelta(days=55),
        sale__sale_date__date__lte=as_of,
    ).values_list("product_id", flat=True).distinct()
    candidates = []
    target = target_margin_percent(business)
    for product in Product.objects.filter(
        business=business,
        is_active=True,
        id__in=recent_ids,
        purchase_price__gt=0,
        selling_price__gt=0,
    ).order_by("name")[:200]:
        price = _decimal(product.selling_price)
        cost = _decimal(product.purchase_price)
        if (price - cost) / price * 100 >= target:
            continue
        demand = _stable_demand(business, product, as_of)
        if demand["stable"] and _proposed_shelf_price(price, cost, target):
            candidates.append({"product_id": str(product.pk)})
    return candidates[:30]


def preview_pricing_guidance(business, params):
    product = _product_or_error(business, params.get("product_id"))
    as_of = _business_today(business)
    target = target_margin_percent(business)
    current_price = _decimal(product.selling_price)
    cost = _decimal(product.purchase_price)
    if current_price <= 0 or cost <= 0:
        raise ValueError("A positive selling price and cost are required for pricing guidance.")
    demand = _stable_demand(business, product, as_of)
    requested_price = params.get("requested_price")
    if requested_price is not None:
        try:
            proposed = _decimal(requested_price).quantize(_CENT)
        except (InvalidOperation, TypeError, ValueError) as error:
            raise ValueError("The requested price is invalid.") from error
        if not proposed.is_finite() or proposed <= current_price:
            raise ValueError("A proposed price must be above the current price.")
        if proposed > current_price * Decimal("1.08"):
            raise ValueError("The proposed price exceeds the 8% change limit.")
        if (proposed - cost) / proposed * 100 < target:
            raise ValueError("The proposed price would fall below the target margin.")
    else:
        proposed = _proposed_shelf_price(current_price, cost, target)
    if not demand["stable"] or not proposed:
        raise ValueError("Stable demand and a price within the 8% cap are required.")
    stats = _sales_stats(business, product, as_of - timedelta(days=29), as_of)
    price_change = proposed - current_price
    low = price_change * stats["units"] * Decimal("0.55")
    high = price_change * stats["units"] * Decimal("0.9")
    confidence = min(0.94, 0.6 + min(stats["sales"], 20) * 0.015)
    impact = _impact_estimate(
        business,
        "profit.pricing_guidance",
        low,
        high,
        confidence,
        [
            "The recent monthly unit rate remains within the observed weekly variation.",
            "The conservative scenario allows demand to fall by up to 45% after the price change.",
            "The price is only a proposal; it is not applied until an owner approves the separate Apply price action.",
        ],
        [
            f"{stats['units']} units sold in the last 30 days.",
            f"Weekly unit demand: {', '.join(str(value) for value in demand['weekly_units'])}.",
            f"Weekly coefficient of variation: {demand['coefficient_of_variation']:.3f}.",
            f"Recorded cost KES {cost:.2f}; current price KES {current_price:.2f}; target margin {target:.2f}%.",
        ],
    )
    summary = (
        f"Consider changing {product.name} from KES {current_price:.2f} to KES {proposed:.2f}. "
        f"The change is within the 8% cap and preserves at least the {target:.1f}% target margin. "
        f"{_impact_summary(impact)}"
    )
    control_ids = _pricing_control_group(business, product, as_of)
    control_baselines = {
        control_id: _sales_stats(
            business,
            _product_or_error(business, control_id),
            as_of - timedelta(days=29),
            as_of,
        )["units"]
        for control_id in control_ids
    }
    return {
        "title": f"Pricing guidance: {product.name}",
        "recommendation_category": "Profit",
        "product_id": str(product.pk),
        "current_price": str(current_price),
        "suggested_price": str(proposed),
        "cost_price": str(cost),
        "target_margin_percent": str(target),
        "price_change_percent": str((proposed - current_price) / current_price * 100),
        "demand_stability": demand,
        "impact_estimate": impact,
        "baseline_metrics": {
            "product_id": str(product.pk),
            "units_30d": stats["units"],
            "revenue_30d": str(stats["revenue"]),
            "gross_profit_30d": str(stats["revenue"] - stats["cost"]),
            "selling_price": str(current_price),
            "control_group_product_ids": control_ids,
            "control_group_baselines": control_baselines,
        },
        "estimated_value": "0",
        "item_count": 1,
        "summary": summary,
    }


def _assortment_classification(business, as_of=None):
    as_of = as_of or _business_today(business)
    start = as_of - timedelta(days=59)
    rows = list(
        SaleItem.objects.filter(
            sale__business=business,
            sale__order_status="COMPLETED",
            sale__sale_date__date__gte=start,
            sale__sale_date__date__lte=as_of,
        )
        .values("product_id")
        .annotate(revenue=Sum("total"), units=Sum("quantity"))
        .order_by("-revenue", "product_id")
    )
    total_revenue = sum((_decimal(row["revenue"]) for row in rows), _ZERO)
    abc = {}
    running = _ZERO
    for row in rows:
        share_before = running / total_revenue if total_revenue else _ZERO
        running += _decimal(row["revenue"])
        share_after = running / total_revenue if total_revenue else _ZERO
        abc[str(row["product_id"])] = (
            "A" if share_before < Decimal("0.8") else
            "B" if share_before < Decimal("0.95") else "C"
        )
        if share_after >= 1:
            break
    products = list(Product.objects.filter(business=business, is_active=True).order_by("name"))
    last_56 = as_of - timedelta(days=55)
    weekly_units = defaultdict(lambda: [0] * 8)
    lines = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=last_56,
        sale__sale_date__date__lte=as_of,
    ).values_list("product_id", "sale__sale_date", "quantity")
    for product_id, sale_date, quantity in lines:
        try:
            local_date = timezone.localtime(sale_date, ZoneInfo(business.timezone)).date()
        except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            local_date = timezone.localtime(sale_date).date()
        week_index = min((local_date - last_56).days // 7, 7)
        if week_index >= 0:
            weekly_units[str(product_id)][week_index] += int(quantity)
    result = {}
    revenue_by_id = {str(row["product_id"]): _decimal(row["revenue"]) for row in rows}
    for product in products:
        values = weekly_units[str(product.pk)]
        mean = statistics.mean(values)
        cv = statistics.pstdev(values) / mean if mean else None
        xyz = "X" if cv is not None and cv <= 0.5 else "Y" if cv is not None and cv <= 1 else "Z"
        snapshots = FeatureSnapshot.objects.filter(
            business=business,
            product=product,
            feature_date__gte=as_of - timedelta(days=29),
            feature_date__lte=as_of,
        ).values_list("feature_date", "features")
        stockout_dates = {
            feature_date for feature_date, features in snapshots
            if int(features.get("stock_level", 0)) <= 0
        }
        if product.current_stock <= 0:
            stockout_dates.add(as_of)
        stats = _sales_stats(business, product, as_of - timedelta(days=29), as_of)
        result[str(product.pk)] = {
            "abc": abc.get(str(product.pk), "C"),
            "xyz": xyz,
            "revenue_60d": str(revenue_by_id.get(str(product.pk), _ZERO)),
            "units_30d": stats["units"],
            "stockout_days": len(stockout_dates),
            "stock_observation_days": FeatureSnapshot.objects.filter(
                business=business,
                product=product,
                feature_date__gte=as_of - timedelta(days=29),
                feature_date__lte=as_of,
            ).values("feature_date").distinct().count(),
            "daily_units": Decimal(stats["units"]) / Decimal("30"),
            "margin_per_unit": max(_ZERO, _decimal(product.selling_price) - _decimal(product.purchase_price)),
            "cash_tied_up": _decimal(product.current_stock) * _decimal(product.purchase_price),
            "weekly_cv": cv,
        }
    return result


def detect_assortment(business, now=None):
    as_of = _business_today(business, now)
    classes = _assortment_classification(business, as_of)
    products = Product.objects.filter(business=business, is_active=True).order_by("name")
    return [
        {"product_id": str(product.pk)}
        for product in products
        if (
            classes[str(product.pk)]["abc"] == "A"
            and (classes[str(product.pk)]["stockout_days"] or product.current_stock <= product.reorder_level)
        ) or (
            classes[str(product.pk)]["abc"] == "C"
            and product.current_stock > 0
            and classes[str(product.pk)]["units_30d"] <= 2
        )
    ][:50]


def preview_assortment(business, params):
    product = _product_or_error(business, params.get("product_id"))
    as_of = _business_today(business)
    info = _assortment_classification(business, as_of)[str(product.pk)]
    if info["abc"] == "A":
        daily_profit = info["daily_units"] * info["margin_per_unit"]
        low = daily_profit * Decimal(max(info["stockout_days"], 1)) * Decimal("0.45")
        high = daily_profit * Decimal(max(info["stockout_days"], 1)) * Decimal("0.9")
        confidence = 0.55 if info["stock_observation_days"] < 14 else 0.82
        assumptions = [
            "Recent sales velocity is a proxy for demand while stock is unavailable.",
            "The lower scenario assumes some demand shifts to substitutes or another store.",
        ]
        if info["stock_observation_days"] < 14:
            assumptions.append("Historical stockout coverage is incomplete; only recorded daily snapshots are counted.")
        title = f"A-class availability review: {product.name}"
        recommendation = (
            f"{product.name} is an A-class item with {info['stockout_days']} observed stockout day(s) "
            f"across {info['stock_observation_days']} stock snapshot day(s)."
        )
        capital_range = None
    else:
        monthly_carry = info["cash_tied_up"] * Decimal("0.01")
        low = monthly_carry * Decimal("0.5")
        high = monthly_carry * Decimal("1.5")
        confidence = 0.58
        assumptions = [
            "Holding-cost proxy is 12% annual opportunity cost of cash tied in stock.",
            "Reducing the next order size does not interrupt demand for the item.",
        ]
        title = f"C-class cash review: {product.name}"
        recommendation = (
            f"{product.name} is a C-class item with {product.current_stock} unit(s) on hand "
            f"and KES {info['cash_tied_up']:.2f} of recorded purchase cost tied up."
        )
        capital_range = {
            "low": str((info["cash_tied_up"] * Decimal("0.1")).quantize(_CENT)),
            "high": str((info["cash_tied_up"] * Decimal("0.3")).quantize(_CENT)),
        }
    impact = _impact_estimate(
        business,
        "profit.assortment",
        low,
        high,
        confidence,
        assumptions,
        [
            f"ABC/XYZ class {info['abc']}-{info['xyz']} from this shop's last 60 days of sales.",
            f"{info['units_30d']} recent units; {info['stock_observation_days']} distinct stock snapshot day(s).",
        ],
        additional_ranges=(
            {"cash_release_kes": capital_range}
            if capital_range else {}
        ),
    )
    return {
        "title": title,
        "recommendation_category": "Profit",
        "product_id": str(product.pk),
        "abc_class": info["abc"],
        "xyz_class": info["xyz"],
        "stockout_days": info["stockout_days"],
        "stock_observation_days": info["stock_observation_days"],
        "units_30d": info["units_30d"],
        "cash_tied_up": str(info["cash_tied_up"]),
        "impact_estimate": impact,
        "baseline_metrics": {
            "product_id": str(product.pk),
            "stockout_days": info["stockout_days"],
            "stock": product.current_stock,
            "cash_tied_up": str(info["cash_tied_up"]),
        },
        "estimated_value": "0",
        "item_count": 1,
        "summary": f"{recommendation} {_impact_summary(impact)}",
    }


def _supplier_price_options(business, product):
    costs = defaultdict(list)
    rows = _supplier_cost_history(business, product)
    for row in rows:
        costs[row["supplier"]].append(row["cost"])
    options = [
        {
            "supplier": supplier,
            "latest_received_cost": str(prices[-1]),
            "lead_time_days": None,
        }
        for supplier, prices in costs.items()
    ]
    return sorted(options, key=lambda row: _decimal(row["latest_received_cost"]))


def _replenishment_analysis(business, as_of=None):
    as_of = as_of or _business_today(business)
    low_stock = list(
        Product.objects.filter(
            business=business,
            is_active=True,
            current_stock__lte=F("reorder_level"),
        ).order_by("name")
    )
    alternatives = []
    for product in low_stock:
        options = _supplier_price_options(business, product)
        if len({option["supplier"] for option in options}) > 1:
            supplier_leads = {
                supplier.name: supplier.lead_time_days
                for supplier in product.business.retail_suppliers.filter(is_active=True)
            }
            for option in options:
                option["lead_time_days"] = supplier_leads.get(option["supplier"])
            alternatives.append({
                "product_id": str(product.pk),
                "product": product.name,
                "current_supplier": product.supplier_name,
                "options": options,
                "quantity": max(1, product.reorder_quantity),
            })
    transport = list(
        Expense.objects.filter(
            business=business,
            expense_date__gte=as_of - timedelta(days=89),
            expense_date__lte=as_of,
        ).filter(
            Q(category__name__icontains="transport")
            | Q(title__icontains="transport")
            | Q(title__icontains="pickup")
            | Q(title__icontains="delivery")
        ).order_by("expense_date")
    )
    recent_transport = [
        expense for expense in transport
        if expense.expense_date >= as_of - timedelta(days=29)
    ]
    reorder_value = _ZERO
    for product in low_stock:
        reorder_value += _decimal(product.reorder_quantity) * _decimal(product.purchase_price)
    return {
        "low_stock_products": low_stock,
        "supplier_alternatives": alternatives,
        "transport_expenses_90d": transport,
        "transport_expenses_30d": recent_transport,
        "estimated_reorder_value": reorder_value,
    }


def detect_replenishment_economics(business, now=None):
    analysis = _replenishment_analysis(business, _business_today(business, now))
    if analysis["low_stock_products"] or analysis["supplier_alternatives"] or analysis["transport_expenses_30d"]:
        return [{}]
    return []


def preview_replenishment_economics(business, params):
    del params
    analysis = _replenishment_analysis(business)
    from .automation import preview_reorder_purchase_order_drafts

    consolidated_drafts = preview_reorder_purchase_order_drafts(business)
    alternatives = analysis["supplier_alternatives"]
    savings = _ZERO
    for item in alternatives:
        costs = [_decimal(option["latest_received_cost"]) for option in item["options"]]
        if costs:
            current = next(
                (
                    _decimal(option["latest_received_cost"])
                    for option in item["options"]
                    if option["supplier"] == item["current_supplier"]
                ),
                costs[-1],
            )
            savings += max(_ZERO, current - min(costs)) * item["quantity"]
    transport_costs = [_decimal(expense.amount) for expense in analysis["transport_expenses_30d"]]
    typical_trip = statistics.median(transport_costs) if transport_costs else _ZERO
    avoidable = typical_trip * min(2, max(0, len(analysis["transport_expenses_30d"]) - 1))
    low = (savings * Decimal("0.25")) + (avoidable * Decimal("0.25"))
    high = (savings * Decimal("0.75")) + (avoidable * Decimal("0.6"))
    impact = _impact_estimate(
        business,
        "profit.replenishment_economics",
        low,
        high,
        0.62 if alternatives else 0.48,
        [
            "Supplier price comparisons use the shop's own received purchase costs and do not assume equal product quality.",
            "The lower scenario saves one quarter of the modeled order-cost or transport opportunity.",
            "Delivery lead-time changes must be reviewed before changing suppliers.",
        ],
        [
            f"{len(analysis['low_stock_products'])} low-stock product(s) are in the shop's supplier-grouped replenishment plan.",
            f"{len(analysis['transport_expenses_30d'])} transport/delivery expenses were recorded in the last 30 days.",
            f"{len(alternatives)} product(s) have received-cost records from multiple suppliers.",
        ],
    )
    suggestion = (
        f"Consolidate low-stock orders by supplier, review {len(alternatives)} alternative supplier comparison(s), "
        f"and review recent emergency transport frequency. {_impact_summary(impact)}"
    )
    return {
        "title": "Replenishment economics review",
        "recommendation_category": "Profit",
        "low_stock_products": [
            {
                "product": product.name,
                "supplier": product.supplier_name,
                "quantity": product.reorder_quantity,
                "unit_cost": str(product.purchase_price),
            }
            for product in analysis["low_stock_products"]
        ],
        "supplier_alternatives": alternatives,
        "consolidated_draft_preview": consolidated_drafts,
        "transport_trips_30d": len(analysis["transport_expenses_30d"]),
        "transport_trips_90d": len(analysis["transport_expenses_90d"]),
        "estimated_reorder_value": str(analysis["estimated_reorder_value"]),
        "impact_estimate": impact,
        "baseline_metrics": {
            "transport_trips_30d": len(analysis["transport_expenses_30d"]),
            "transport_cost_30d": str(sum(transport_costs, _ZERO)),
            "reorder_value": str(analysis["estimated_reorder_value"]),
        },
        "estimated_value": "0",
        "item_count": len(analysis["low_stock_products"]),
        "summary": suggestion,
    }


def _credit_assessment_from_records(business, dues, payment_dates, as_of):
    if not dues:
        return None
    paid_days = []
    overdue_count = 0
    outstanding = _ZERO
    historical_credit = _ZERO
    for due in dues:
        sale = due.sale
        historical_credit += _decimal(sale.total)
        outstanding += _decimal(sale.balance_due)
        if sale.balance_due > 0 and due.due_date and due.due_date < as_of:
            overdue_count += 1
        if sale.balance_due <= 0:
            last_payment = payment_dates.get(sale.pk)
            if last_payment:
                sale_date = _business_today(business, sale.sale_date)
                paid_date = _business_today(business, last_payment)
                paid_days.append(max(0, (paid_date - sale_date).days))
    average_days = statistics.mean(paid_days) if paid_days else None
    overdue_rate = overdue_count / len(dues)
    outstanding_rate = float(outstanding / historical_credit) if historical_credit else 0
    score = 100.0
    score -= min(45, (average_days or 0) * 1.5)
    score -= overdue_rate * 40
    score -= min(30, outstanding_rate * 30)
    score = max(0.0, min(100.0, score))
    return {
        "score": round(score, 1),
        "credit_sales": len(dues),
        "average_days_to_pay": round(average_days, 1) if average_days is not None else None,
        "overdue_count": overdue_count,
        "overdue_rate": round(overdue_rate, 3),
        "outstanding": str(outstanding),
        "historical_credit": str(historical_credit),
        "outstanding_rate": round(outstanding_rate, 3),
    }


def _credit_assessments_for_business(business, as_of=None):
    as_of = as_of or _business_today(business)
    dues = list(
        RetailCreditDue.objects.filter(
            business=business,
            sale__business=business,
            sale__payment_method="CREDIT",
        ).select_related("sale").order_by("sale__customer_id", "sale__sale_date")
    )
    dues_by_customer = defaultdict(list)
    for due in dues:
        if due.sale.customer_id:
            dues_by_customer[due.sale.customer_id].append(due)
    payment_dates = {
        row["sale_id"]: row["last_payment"]
        for row in Payment.objects.filter(
            business=business,
            sale_id__in=[due.sale_id for due in dues],
            payment_status="COMPLETED",
        ).values("sale_id").annotate(last_payment=Max("payment_date"))
    }
    return {
        customer_id: _credit_assessment_from_records(
            business,
            customer_dues,
            payment_dates,
            as_of,
        )
        for customer_id, customer_dues in dues_by_customer.items()
    }


def _credit_assessment(business, customer_id, as_of=None):
    as_of = as_of or _business_today(business)
    dues = list(
        RetailCreditDue.objects.filter(
            business=business,
            sale__business=business,
            sale__customer_id=customer_id,
            sale__payment_method="CREDIT",
        ).select_related("sale").order_by("sale__sale_date")
    )
    payment_dates = {
        row["sale_id"]: row["last_payment"]
        for row in Payment.objects.filter(
            business=business,
            sale_id__in=[due.sale_id for due in dues],
            payment_status="COMPLETED",
        ).values("sale_id").annotate(last_payment=Max("payment_date"))
    }
    return _credit_assessment_from_records(business, dues, payment_dates, as_of)


def detect_credit_optimization(business, now=None):
    as_of = _business_today(business, now)
    return [
        {"customer_id": str(customer_id)}
        for customer_id, assessment in _credit_assessments_for_business(business, as_of).items()
        if assessment
    ][:50]


def preview_credit_optimization(business, params):
    try:
        customer_id = UUID(str(params.get("customer_id")))
    except (TypeError, ValueError, AttributeError) as error:
        raise ValueError("A valid customer ID is required.") from error
    assessment = _credit_assessment(business, customer_id)
    if not assessment:
        raise ValueError("This customer has no credit repayment history in this shop.")
    outstanding = _decimal(assessment["outstanding"])
    probability = Decimal(str(assessment["score"])) / Decimal("100")
    low = outstanding * probability * Decimal("0.05")
    high = outstanding * probability * Decimal("0.2")
    impact = _impact_estimate(
        business,
        "profit.credit_optimization",
        low,
        high,
        0.65 if assessment["credit_sales"] >= 3 else 0.42,
        [
            "The score uses recorded repayment time, overdue history, and outstanding amounts only.",
            "The recovery opportunity assumes a small portion of current exposure is collected or avoided each month.",
            "This is an advisory warning; it never blocks a sale or changes a credit limit automatically.",
        ],
        [
            f"{assessment['credit_sales']} recorded credit sale(s).",
            f"{assessment['overdue_count']} overdue open balance(s); total outstanding KES {outstanding:.2f}.",
            f"Average repayment time: {assessment['average_days_to_pay']} day(s) where paid history exists.",
        ],
    )
    if assessment["score"] < 40:
        advice = "Review the outstanding balance and consider pausing further credit until it is paid."
    elif assessment["score"] < 70:
        advice = "Review the next credit limit against the customer's recent repayment pattern."
    else:
        advice = "Repayment history supports reviewing a modest credit-limit increase."
    customer_name = (
        RetailCreditDue.objects.filter(
            business=business,
            sale__customer_id=customer_id,
        ).values_list("sale__customer_name", flat=True).first()
    )
    return {
        "title": f"Credit repayment review: {customer_name or 'Customer'}",
        "recommendation_category": "Profit",
        "customer_id": str(customer_id),
        "customer_name": customer_name or "Customer",
        "repayment_score": assessment["score"],
        "repayment_data": assessment,
        "advice": advice,
        "impact_estimate": impact,
        "baseline_metrics": {
            "customer_id": str(customer_id),
            "outstanding": assessment["outstanding"],
            "overdue_count": assessment["overdue_count"],
        },
        "estimated_value": "0",
        "item_count": assessment["credit_sales"],
        "summary": f"{advice} {_impact_summary(impact)}",
    }


def _loss_review_rows(business, as_of=None):
    as_of = as_of or _business_today(business)
    start = as_of - timedelta(days=29)
    variances = list(
        StockCountItem.objects.filter(
            stock_count__business=business,
            stock_count__status__in=["COMPLETED", "APPROVED"],
            stock_count__count_date__gte=start,
            stock_count__count_date__lte=as_of,
        ).exclude(difference=0)
        .values(
            "product__name",
            "difference",
            "stock_count__count_date",
            "stock_count__created_by__first_name",
            "stock_count__created_by__last_name",
        )[:50]
    )
    sales = Sale.objects.filter(
        business=business,
        sale_date__date__gte=start,
        sale_date__date__lte=as_of,
    )
    voids = list(
        sales.filter(order_status__in=["CANCELLED", "VOID", "VOIDED"])
        .values("sale_number", "total", "created_by__first_name", "created_by__last_name")[:50]
    )
    refunds = list(
        Return.objects.filter(
            business=business,
            status="PROCESSED",
            return_date__date__gte=start,
            return_date__date__lte=as_of,
        ).values("sale__created_by__first_name", "sale__created_by__last_name", "refund_amount")[:50]
    )
    large_discounts = list(
        sales.filter(subtotal__gt=0, discount__gt=0)
        .annotate(discount_pct=F("discount") * 100 / F("subtotal"))
        .filter(discount_pct__gte=10)
        .values("sale_number", "discount", "discount_pct", "created_by__first_name", "created_by__last_name")[:50]
    )
    drawers = list(
        CashDrawerSession.objects.filter(
            business=business,
            closed_at__date__gte=start,
            closed_at__date__lte=as_of,
            variance__isnull=False,
        ).values("opened_by__first_name", "opened_by__last_name", "variance", "closed_at")[:50]
    )
    return {
        "variances": variances,
        "voids": voids,
        "refunds": refunds,
        "large_discounts": large_discounts,
        "drawers": drawers,
    }


def detect_loss_review(business, now=None):
    rows = _loss_review_rows(business, _business_today(business, now))
    if any(rows.values()):
        return [{}]
    return []


def preview_loss_review(business, params):
    del params
    rows = _loss_review_rows(business)
    observations = (
        len(rows["variances"]) + len(rows["voids"]) + len(rows["refunds"])
        + len(rows["large_discounts"]) + len(rows["drawers"])
    )
    if not observations:
        raise ValueError("There are no recent loss-review records to summarize.")
    exposure = sum(
        (_decimal(row.get("refund_amount", row.get("discount", row.get("total", 0)))) for group in rows.values() for row in group),
        _ZERO,
    )
    impact = _impact_estimate(
        business,
        "profit.loss_review",
        exposure * Decimal("0.05"),
        max(Decimal("1"), exposure * Decimal("0.2")),
        0.42,
        [
            "This is a review opportunity, not a finding of wrongdoing.",
            "The opportunity range assumes only a small portion of recorded variances, refunds, and discounts is preventable.",
            "All listed activity is limited to this business and the last 30 days.",
        ],
        [
            f"{len(rows['variances'])} recorded stock-count discrepancies.",
            f"{len(rows['voids'])} void/cancelled sale(s); {len(rows['refunds'])} processed refund(s).",
            f"{len(rows['large_discounts'])} sale(s) with discounts of 10% or more; {len(rows['drawers'])} drawer variance record(s).",
        ],
    )
    summary = (
        f"Review {observations} stock, refund, void, discount, or drawer record(s) with the owner or manager. "
        f"No cause is inferred. {_impact_summary(impact)}"
    )
    return {
        "title": "Loss and shrinkage records to review",
        "recommendation_category": "Profit",
        "review_items": {
            "stock_variances": rows["variances"],
            "voids": rows["voids"],
            "refunds": rows["refunds"],
            "large_discounts": rows["large_discounts"],
            "drawer_variances": rows["drawers"],
        },
        "impact_estimate": impact,
        "baseline_metrics": {
            "review_item_count": observations,
            "recorded_exposure": str(exposure),
        },
        "estimated_value": "0",
        "item_count": observations,
        "summary": summary,
    }


def _pair_counts(business, as_of=None, days=90):
    as_of = as_of or _business_today(business)
    start = as_of - timedelta(days=days - 1)
    baskets = defaultdict(set)
    names = {}
    lines = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=start,
        sale__sale_date__date__lte=as_of,
    ).values_list("sale_id", "product_id", "product_name")
    for sale_id, product_id, product_name in lines:
        baskets[str(sale_id)].add(str(product_id))
        names[str(product_id)] = product_name
    counts = Counter()
    product_sales = Counter()
    for products in baskets.values():
        for product_id in products:
            product_sales[product_id] += 1
        sorted_ids = sorted(products)
        for index, first in enumerate(sorted_ids):
            for second in sorted_ids[index + 1:]:
                counts[(first, second)] += 1
    return baskets, names, counts, product_sales


def often_bought_hints(business, product_ids, *, minimum_baskets=3):
    _baskets, names, pairs, product_sales = _pair_counts(business)
    requested = {str(product_id) for product_id in product_ids}
    hints = {}
    for product_id in requested:
        options = []
        for (first, second), count in pairs.items():
            if product_id not in {first, second} or count < minimum_baskets:
                continue
            other = second if first == product_id else first
            options.append((count, other))
        options.sort(key=lambda item: (-item[0], names.get(item[1], "").casefold()))
        if options:
            count, other = options[0]
            hints[product_id] = {
                "product_id": other,
                "name": names.get(other, "another product"),
                "basket_count": count,
                "pair_rate": round(count / max(product_sales[product_id], 1), 3),
            }
    return hints


def detect_basket_cross_sell(business, now=None):
    _baskets, _names, pairs, _product_sales = _pair_counts(business, _business_today(business, now))
    return [{}] if any(count >= 3 for count in pairs.values()) else []


def preview_basket_cross_sell(business, params):
    del params
    baskets, names, pairs, product_sales = _pair_counts(business)
    ranked = sorted(pairs.items(), key=lambda item: (-item[1], item[0]))
    ranked = [(pair, count) for pair, count in ranked if count >= 3][:10]
    if not ranked:
        raise ValueError("At least three repeated baskets are required to suggest cross-sells.")
    pair, count = ranked[0]
    total_baskets = max(1, len(baskets))
    attach_rate = count / max(product_sales[pair[0]], 1)
    estimated_extra = count * Decimal("0.1")
    profit_per_extra_item = Decimal("8")
    low = estimated_extra * profit_per_extra_item * Decimal("0.5")
    high = estimated_extra * profit_per_extra_item * Decimal("1.5")
    impact = _impact_estimate(
        business,
        "profit.basket_cross_sell",
        low,
        high,
        min(0.9, 0.45 + count * 0.03),
        [
            "The hint only surfaces pairs already seen in the shop's own completed sales.",
            "The monthly opportunity assumes the POS hint adds one extra item to 10% of repeated-pair baskets.",
            "KES 8 is a conservative proxy for additional gross profit per extra item; actual margin varies by product.",
        ],
        [
            f"{len(baskets)} completed baskets in the last 90 days.",
            f"{count} baskets contained both {names.get(pair[0])} and {names.get(pair[1])}.",
            f"Observed co-purchase rate for the lead product: {attach_rate:.1%}.",
        ],
    )
    return {
        "title": "Often-bought-together POS hints",
        "recommendation_category": "Profit",
        "pairs": [
            {
                "product_ids": [first, second],
                "products": [names.get(first), names.get(second)],
                "basket_count": pair_count,
                "pair_rate": round(pair_count / max(product_sales[first], 1), 3),
            }
            for (first, second), pair_count in ranked
        ],
        "basket_count": total_baskets,
        "impact_estimate": impact,
        "baseline_metrics": {
            "basket_count": total_baskets,
            "top_pair_baskets": count,
            "pair_rate": round(attach_rate, 3),
        },
        "estimated_value": "0",
        "item_count": len(ranked),
        "summary": (
            f"Show a small 'Often bought with' hint for {names.get(pair[0])} and {names.get(pair[1])}; "
            "the cashier chooses whether to add the item. "
            f"{_impact_summary(impact)}"
        ),
    }


def _peak_hour_analysis(business, as_of=None):
    as_of = as_of or _business_today(business)
    start = as_of - timedelta(days=55)
    sales = Sale.objects.filter(
        business=business,
        order_status="COMPLETED",
        sale_date__date__gte=start,
        sale_date__date__lte=as_of,
    ).exclude(payment_status="REFUNDED").values_list("sale_date", "total")
    hours = Counter()
    weekdays = Counter()
    for sale_date, total in sales:
        try:
            local = timezone.localtime(sale_date, ZoneInfo(business.timezone))
        except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            local = timezone.localtime(sale_date)
        hours[local.hour] += _decimal(total)
        weekdays[local.weekday()] += _decimal(total)
    return hours, weekdays, (as_of - start).days + 1


def detect_peak_hours(business, now=None):
    hours, _weekdays, _days = _peak_hour_analysis(business, _business_today(business, now))
    return [{}] if sum(hours.values(), _ZERO) > 0 else []


def preview_peak_hours(business, params):
    del params
    hours, weekdays, history_days = _peak_hour_analysis(business)
    total = sum(hours.values(), _ZERO)
    if not total:
        raise ValueError("There is not enough completed-sale history to identify peak hours.")
    peak_hours = sorted(hours.items(), key=lambda item: (-item[1], item[0]))[:3]
    peak_days = sorted(weekdays.items(), key=lambda item: (-item[1], item[0]))[:2]
    peak_total = sum((value for _hour, value in peak_hours), _ZERO)
    opportunity = peak_total * Decimal("0.02")
    impact = _impact_estimate(
        business,
        "profit.peak_hours",
        opportunity * Decimal("0.25"),
        opportunity * Decimal("0.75"),
        min(0.85, 0.45 + history_days / 200),
        [
            "Sales concentration indicates when staff and replenishment should be ready; it does not prove a staffing change will increase sales.",
            "The profit opportunity assumes a 0.5%-1.5% improvement in served sales during the busiest hours.",
        ],
        [
            f"{history_days} calendar days of completed sales were examined.",
            f"Top local hours: {', '.join(f'{hour:02d}:00' for hour, _value in peak_hours)}.",
            "Top weekdays are derived from the business-local sale timestamps.",
        ],
    )
    weekday_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    top_weekday_names = [weekday_names[weekday] for weekday, _amount in peak_days]
    impact["data_used"][-1] = f"Top weekdays: {', '.join(top_weekday_names)}."
    window_start = min((hour for hour, _amount in peak_hours), default=0)
    window_end = max((hour for hour, _amount in peak_hours), default=0) + 1
    return {
        "title": "Peak-hour staffing and restocking insight",
        "recommendation_category": "Profit",
        "peak_hours": [{"hour": hour, "sales_value": str(value)} for hour, value in peak_hours],
        "peak_weekdays": [{"weekday": weekday_names[weekday], "sales_value": str(amount)} for weekday, amount in peak_days],
        "suggested_preparation_window": f"{max(0, window_start - 1):02d}:00-{window_end:02d}:00",
        "impact_estimate": impact,
        "baseline_metrics": {
            "peak_hour_sales": str(peak_total),
            "peak_hours": [hour for hour, _value in peak_hours],
        },
        "estimated_value": "0",
        "item_count": len(peak_hours),
        "summary": (
            f"Schedule shelf restocking and staff readiness before {max(0, window_start - 1):02d}:00; "
            f"the highest recorded hours are {', '.join(f'{hour:02d}:00' for hour, _amount in peak_hours)}. "
            f"{_impact_summary(impact)}"
        ),
    }


def _expense_optimization_analysis(business, as_of=None):
    as_of = as_of or _business_today(business)
    current_start = as_of - timedelta(days=29)
    prior_start = as_of - timedelta(days=59)
    current = list(
        Expense.objects.filter(
            business=business,
            expense_date__gte=current_start,
            expense_date__lte=as_of,
        ).select_related("category").order_by("expense_date")
    )
    prior = list(
        Expense.objects.filter(
            business=business,
            expense_date__gte=prior_start,
            expense_date__lt=current_start,
        ).select_related("category").order_by("expense_date")
    )
    current_categories = defaultdict(lambda: _ZERO)
    prior_categories = defaultdict(lambda: _ZERO)
    current_vendors = defaultdict(lambda: _ZERO)
    prior_vendors = defaultdict(lambda: _ZERO)
    for expense in current:
        category = expense.category.name if expense.category_id else "Uncategorized"
        current_categories[category] += _decimal(expense.amount)
        if expense.vendor.strip():
            current_vendors[(category, expense.vendor.strip().casefold())] += _decimal(expense.amount)
    for expense in prior:
        category = expense.category.name if expense.category_id else "Uncategorized"
        prior_categories[category] += _decimal(expense.amount)
        if expense.vendor.strip():
            prior_vendors[(category, expense.vendor.strip().casefold())] += _decimal(expense.amount)
    recurring = list(
        RecurringExpense.objects.filter(
            business=business,
            is_active=True,
            next_due_date__lte=as_of + timedelta(days=30),
        ).select_related("category")
    )
    transport = [
        expense for expense in current
        if (
            expense.category_id and "transport" in expense.category.name.casefold()
        ) or "pickup" in expense.title.casefold() or "delivery" in expense.title.casefold()
    ]
    increases = []
    for key, amount in current_vendors.items():
        previous = prior_vendors.get(key, _ZERO)
        if previous > 0 and amount > previous * Decimal("1.15"):
            increases.append({
                "vendor": key[1],
                "category": key[0],
                "current_amount": str(amount),
                "previous_amount": str(previous),
                "increase_percent": str(((amount - previous) / previous * 100).quantize(Decimal("0.1"))),
            })
    category_increases = []
    for category, amount in current_categories.items():
        previous = prior_categories.get(category, _ZERO)
        if previous > 0 and amount > previous * Decimal("1.15"):
            category_increases.append({
                "category": category,
                "current_amount": str(amount),
                "previous_amount": str(previous),
                "increase_percent": str(((amount - previous) / previous * 100).quantize(Decimal("0.1"))),
            })
    return {
        "current": current,
        "prior": prior,
        "current_categories": current_categories,
        "prior_categories": prior_categories,
        "recurring": recurring,
        "transport": transport,
        "increases": increases,
        "category_increases": category_increases,
    }


def detect_expense_optimization(business, now=None):
    analysis = _expense_optimization_analysis(business, _business_today(business, now))
    if analysis["increases"] or analysis["category_increases"] or analysis["recurring"] or len(analysis["transport"]) >= 2:
        return [{}]
    return []


def preview_expense_optimization(business, params):
    del params
    analysis = _expense_optimization_analysis(business)
    increases = analysis["increases"]
    if not increases and not analysis["category_increases"] and not analysis["recurring"] and len(analysis["transport"]) < 2:
        raise ValueError("There are not enough recent expense records for a cost review.")
    vendor_increase_total = sum(
        (
            _decimal(row["current_amount"]) - _decimal(row["previous_amount"])
            for row in increases
        ),
        _ZERO,
    )
    category_increase_total = sum(
        (
            _decimal(row["current_amount"]) - _decimal(row["previous_amount"])
            for row in analysis["category_increases"]
        ),
        _ZERO,
    )
    increase_total = max(vendor_increase_total, category_increase_total)
    recurring_total = sum((_decimal(row.amount) for row in analysis["recurring"]), _ZERO)
    typical_transport = (
        statistics.median([_decimal(row.amount) for row in analysis["transport"]])
        if analysis["transport"] else _ZERO
    )
    transport_saving = typical_transport * min(2, max(0, len(analysis["transport"]) - 1))
    opportunity = increase_total + recurring_total * Decimal("0.05") + transport_saving
    impact = _impact_estimate(
        business,
        "profit.expense_optimization",
        opportunity * Decimal("0.2"),
        max(Decimal("1"), opportunity * Decimal("0.6")),
        0.58 if increases else 0.45,
        [
            "Category/vendor comparisons use the prior 30-day shop records as a baseline.",
            "Recurring bills are review reminders, not assumed savings.",
            "Transport consolidation savings assume some nearby trips can be combined without delaying stock.",
        ],
        [
            f"{len(increases)} vendor/category increase(s) above 15%.",
            f"{len(analysis['category_increases'])} expense category increase(s) above 15%.",
            f"{len(analysis['recurring'])} active recurring bill(s) due within 30 days.",
            f"{len(analysis['transport'])} recorded transport/delivery expense(s) in the last 30 days.",
            *[
                f"{row['vendor']} ({row['category']}) increased by {row['increase_percent']}% in comparable windows."
                for row in increases
            ],
        ],
    )
    return {
        "title": "Expense optimization review",
        "recommendation_category": "Profit",
        "vendor_increases": increases,
        "category_increases": analysis["category_increases"],
        "recurring_bills_due": [
            {
                "title": row.title,
                "amount": str(row.amount),
                "due_date": row.next_due_date.isoformat(),
            }
            for row in analysis["recurring"]
        ],
        "transport_trips_30d": len(analysis["transport"]),
        "impact_estimate": impact,
        "baseline_metrics": {
            "vendor_increases": increases,
            "category_increases": analysis["category_increases"],
            "transport_spend_30d": str(sum((_decimal(row.amount) for row in analysis["transport"]), _ZERO)),
        },
        "estimated_value": "0",
        "item_count": (
            len(increases) + len(analysis["category_increases"])
            + len(analysis["recurring"]) + len(analysis["transport"])
        ),
        "summary": (
            f"Review vendor increases, upcoming recurring bills, and whether delivery trips can be grouped. "
            f"{_impact_summary(impact)}"
        ),
    }


def _pricing_control_group(business, product, as_of=None, candidates=5):
    as_of = as_of or _business_today(business)
    start = as_of - timedelta(days=55)
    baseline = _decimal(product.selling_price)
    options = (
        Product.objects.filter(
            business=business,
            is_active=True,
            category_id=product.category_id,
            purchase_price__gt=0,
            selling_price__gt=0,
        )
        .exclude(pk=product.pk)
        .order_by("name")
    )
    control_ids = []
    for control in options:
        if not baseline * Decimal("0.75") <= control.selling_price <= baseline * Decimal("1.25"):
            continue
        changed = EngineActivity.objects.filter(
            business=business,
            action_key="profit.apply_price",
            status="EXECUTED",
            params__product_id=str(control.pk),
            created_at__date__gte=start,
        ).exists()
        if changed:
            continue
        stats = _sales_stats(business, control, start, as_of)
        if stats["units"] > 0:
            control_ids.append(str(control.pk))
        if len(control_ids) >= candidates:
            break
    return control_ids


def compare_price_change_to_controls(*, product_before, product_after, control_before, control_after):
    before_product = _decimal(product_before)
    after_product = _decimal(product_after)
    before_control = _decimal(control_before)
    after_control = _decimal(control_after)
    product_change = (after_product - before_product) / before_product if before_product else _ZERO
    control_change = (after_control - before_control) / before_control if before_control else _ZERO
    return {
        "product_unit_change_percent": str((product_change * 100).quantize(Decimal("0.01"))),
        "control_unit_change_percent": str((control_change * 100).quantize(Decimal("0.01"))),
        "difference_in_change_percentage_points": str(((product_change - control_change) * 100).quantize(Decimal("0.01"))),
        "control_group_used": before_control > 0,
        "interpretation": (
            "The treated product changed more than similar control products."
            if before_control and product_change > control_change else
            "The treated product did not outperform the similar-product control group."
            if before_control else
            "No valid control-group baseline was available."
        ),
    }


def preview_dead_stock(business, product_id):
    product = _product_or_error(business, product_id)
    as_of = _business_today(business)
    start_90 = as_of - timedelta(days=89)
    stats_90 = _sales_stats(business, product, start_90, as_of)
    stats_30 = _sales_stats(business, product, as_of - timedelta(days=29), as_of)
    if product.current_stock <= 0 or product.purchase_price <= 0 or product.selling_price <= 0:
        raise ValueError("A stocked product with recorded cost and selling prices is required.")
    dead = stats_90["units"] == 0
    slow = stats_90["units"] <= 2
    if not (dead or slow):
        raise ValueError("Recent sales show this product is not dead or slow stock.")
    cost = _decimal(product.purchase_price)
    price = _decimal(product.selling_price)
    proposed = max(cost, price * Decimal("0.9")).quantize(_CENT)
    stock_cost = _decimal(product.current_stock) * cost
    low_cash = stock_cost * Decimal("0.1")
    high_cash = stock_cost * Decimal("0.3")
    margin_given_up_per_unit = max(_ZERO, price - cost) - max(_ZERO, proposed - cost)
    low_margin_given_up = margin_given_up_per_unit * max(1, min(product.current_stock, 1))
    high_margin_given_up = margin_given_up_per_unit * max(1, min(product.current_stock, max(1, product.current_stock // 3)))
    holding_cost = stock_cost * Decimal("0.01")
    impact = _impact_estimate(
        business,
        "inventory.clearance_proposal",
        holding_cost * Decimal("0.5"),
        holding_cost * Decimal("1.5"),
        0.42 if dead else 0.56,
        [
            "The estimate values released working capital at a 12% annual holding-cost proxy.",
            "The cash-release range assumes 10%-30% of on-hand units are sold during the next month.",
            "Discounted units may reduce gross margin; no price or bundle is applied automatically.",
        ],
        [
            f"{stats_90['units']} unit(s) sold in the last 90 days; {stats_30['units']} in the last 30 days.",
            f"{product.current_stock} units at KES {cost:.2f} recorded cost each.",
            f"Proposed review price KES {proposed:.2f}; current price KES {price:.2f}.",
        ],
        additional_ranges={
            "cash_release_kes": {
                "low": str(low_cash.quantize(_CENT)),
                "high": str(high_cash.quantize(_CENT)),
            },
            "margin_given_up_kes": {
                "low": str(low_margin_given_up.quantize(_CENT)),
                "high": str(high_margin_given_up.quantize(_CENT)),
            },
        },
    )
    return {
        "title": f"{'Dead' if dead else 'Slow'} stock review: {product.name}",
        "recommendation_category": "Profit",
        "product_id": str(product.pk),
        "product": product.name,
        "stock": product.current_stock,
        "units_90d": stats_90["units"],
        "cash_tied_up": str(stock_cost),
        "current_price": str(price),
        "cost_price": str(cost),
        "suggested_review_price": str(proposed),
        "discount_percent": str(((price - proposed) / price * 100).quantize(Decimal("0.1"))),
        "impact_estimate": impact,
        "baseline_metrics": {
            "product_id": str(product.pk),
            "stock": product.current_stock,
            "cash_tied_up": str(stock_cost),
            "units_30d": stats_30["units"],
        },
        "estimated_value": "0",
        "item_count": 1,
        "force_suggest": True,
        "autonomy_reason": "Dead- and slow-stock clearance is always Suggest-only.",
        "summary": (
            f"{product.name} has KES {stock_cost:.2f} of cost value tied up. Review a "
            f"{((price - proposed) / price * 100):.1f}% clearance price of KES {proposed:.2f}; "
            "the suggestion shows cash release and margin given up, but changes nothing. "
            f"{_impact_summary(impact)}"
        ),
    }


def detect_dead_stock(business, now=None):
    as_of = _business_today(business, now)
    start = as_of - timedelta(days=89)
    sold_ids = SaleItem.objects.filter(
        sale__business=business,
        sale__order_status="COMPLETED",
        sale__sale_date__date__gte=start,
        sale__sale_date__date__lte=as_of,
    ).values_list("product_id", flat=True).distinct()
    candidates = []
    for product in Product.objects.filter(
        business=business,
        is_active=True,
        current_stock__gt=0,
        purchase_price__gt=0,
        selling_price__gt=0,
    ).exclude(pk__in=sold_ids).order_by("-current_stock")[:30]:
        candidates.append({"product_id": str(product.pk)})
    if len(candidates) < 30:
        slow_ids = (
            SaleItem.objects.filter(
                sale__business=business,
                sale__order_status="COMPLETED",
                sale__sale_date__date__gte=start,
                sale__sale_date__date__lte=as_of,
            )
            .values("product_id")
            .annotate(units=Sum("quantity"))
            .filter(units__lte=2)
            .values_list("product_id", flat=True)
        )
        already_added = {item["product_id"] for item in candidates}
        for product in Product.objects.filter(
            business=business,
            is_active=True,
            current_stock__gt=0,
            purchase_price__gt=0,
            selling_price__gt=0,
            id__in=slow_ids,
        ).order_by("-current_stock"):
            if str(product.pk) not in already_added:
                candidates.append({"product_id": str(product.pk)})
                already_added.add(str(product.pk))
            if len(candidates) >= 30:
                break
    return candidates


def _credit_warning_map(business):
    result = {}
    for customer_id, assessment in _credit_assessments_for_business(business).items():
        if assessment and (assessment["score"] < 60 or assessment["overdue_count"]):
            result[str(customer_id)] = {
                "score": assessment["score"],
                "message": (
                    f"Repayment review score {assessment['score']}/100; "
                    f"{assessment['overdue_count']} overdue balance(s). Review before extending more credit."
                ),
            }
    return result


def credit_repayment_warnings(business):
    return _credit_warning_map(business)


def _price_change_activity(recommendation):
    return EngineActivity.objects.filter(
        business=recommendation.business,
        action_key="profit.apply_price",
        params__recommendation_id=str(recommendation.pk),
        status__in=["EXECUTED", "UNDONE"],
    ).order_by("created_at").first()


def _post_acceptance_metrics(recommendation, as_of, days, anchor):
    business = recommendation.business
    baseline = recommendation.baseline_metrics or {}
    product_id = baseline.get("product_id")
    if recommendation.action_key in {"profit.margin_leak", "profit.pricing_guidance"}:
        if recommendation.action_key == "profit.pricing_guidance":
            activity = _price_change_activity(recommendation)
            if not activity or activity.status != "EXECUTED":
                return None
            start = _business_today(business, activity.created_at)
            product_id = activity.result.get("product_id") or product_id
            if not product_id:
                return None
            product = _product_or_error(business, product_id)
            after_end = min(as_of, start + timedelta(days=days - 1))
            after = _sales_stats(business, product, start, after_end)
            before_start = start - timedelta(days=days)
            before_end = start - timedelta(days=1)
            before = _sales_stats(business, product, before_start, before_end)
            control_ids = baseline.get("control_group_product_ids", [])
            control_before = _ZERO
            control_after = _ZERO
            for control_id in control_ids:
                control = _product_or_error(business, control_id)
                control_before += _sales_stats(
                    business, control, before_start, before_end,
                )["units"]
                control_after += _sales_stats(
                    business, control, start, after_end,
                )["units"]
            comparison = compare_price_change_to_controls(
                product_before=before["units"],
                product_after=after["units"],
                control_before=control_before,
                control_after=control_after,
            )
            return {
                "product_id": str(product.pk),
                "price_before": activity.result.get("price_before"),
                "price_after": activity.result.get("price_after"),
                "units_before": before["units"],
                "units_after": after["units"],
                "gross_profit_before": str(before["revenue"] - before["cost"]),
                "gross_profit_after": str(after["revenue"] - after["cost"]),
                "control_group": comparison,
                "control_product_count": len(control_ids),
                "price_change_reversed": activity.status == "UNDONE",
            }
        if not product_id:
            return None
        product = _product_or_error(business, product_id)
        start = anchor
        end = min(as_of, anchor + timedelta(days=days - 1))
        stats = _sales_stats(business, product, start, end)
        return {
            "product_id": str(product.pk),
            "units": stats["units"],
            "revenue": str(stats["revenue"]),
            "gross_profit": str(stats["revenue"] - stats["cost"]),
            "selling_price": str(product.selling_price),
        }
    if recommendation.action_key == "profit.assortment":
        if not product_id:
            return None
        product = _product_or_error(business, product_id)
        info = _assortment_classification(business, as_of)[str(product.pk)]
        return {
            "product_id": str(product.pk),
            "stock": product.current_stock,
            "observed_stockout_days": info["stockout_days"],
            "stock_observation_days": info["stock_observation_days"],
            "units_30d": info["units_30d"],
            "cash_tied_up": str(info["cash_tied_up"]),
        }
    if recommendation.action_key == "profit.credit_optimization":
        customer_id = recommendation.action_params.get("customer_id")
        if customer_id:
            return _credit_assessment(business, customer_id, as_of)
        return None
    if recommendation.action_key == "profit.loss_review":
        rows = _loss_review_rows(business, as_of)
        return {"review_records": sum(len(values) for values in rows.values())}
    if recommendation.action_key == "profit.basket_cross_sell":
        start = anchor
        end = min(as_of, anchor + timedelta(days=days - 1))
        sale_metadata = list(
            Sale.objects.filter(
                business=business,
                order_status="COMPLETED",
                sale_date__date__gte=start,
                sale_date__date__lte=end,
            ).values_list("metadata", flat=True)
        )
        additions = [
            event
            for metadata in sale_metadata
            for event in (metadata or {}).get("cross_sell_additions", [])
        ]
        extra_items = sum(int(event.get("added_quantity", 0)) for event in additions)
        return {
            "sales_count": len(sale_metadata),
            "sales_with_cross_sell": sum(
                bool((metadata or {}).get("cross_sell_additions"))
                for metadata in sale_metadata
            ),
            "extra_items_added": extra_items,
            "extra_items_per_sale": round(extra_items / max(len(sale_metadata), 1), 3),
        }
    if recommendation.action_key == "profit.peak_hours":
        hours, _weekdays, days = _peak_hour_analysis(business, as_of)
        return {
            "history_days": days,
            "top_hours": [hour for hour, _value in sorted(
                hours.items(),
                key=lambda item: (-item[1], item[0]),
            )[:3]],
        }
    if recommendation.action_key == "profit.expense_optimization":
        analysis = _expense_optimization_analysis(business, as_of)
        return {
            "vendor_increase_count": len(analysis["increases"]),
            "transport_spend_30d": str(sum(
                (_decimal(row.amount) for row in analysis["transport"]),
                _ZERO,
            )),
        }
    if recommendation.action_key == "inventory.clearance_proposal":
        if not product_id:
            return None
        product = _product_or_error(business, product_id)
        stats = _sales_stats(business, product, as_of - timedelta(days=29), as_of)
        return {
            "product_id": str(product.pk),
            "stock": product.current_stock,
            "units_30d": stats["units"],
            "cash_tied_up": str(_decimal(product.current_stock) * _decimal(product.purchase_price)),
        }
    if recommendation.action_key == "profit.replenishment_economics":
        analysis = _replenishment_analysis(business, as_of)
        return {
            "low_stock_product_count": len(analysis["low_stock_products"]),
            "reorder_value": str(analysis["estimated_reorder_value"]),
            "transport_spend_30d": str(sum(
                (_decimal(row.amount) for row in analysis["transport_expenses_30d"]),
                _ZERO,
            )),
        }
    return None


def measure_recommendation_outcomes(business, now=None):
    now = now or timezone.now()
    as_of = _business_today(business, now)
    recommendations = AIRecommendation.objects.filter(
        business=business,
        status__in=["ACCEPTED", "DONE"],
        accepted_at__isnull=False,
    ).exclude(action_key="")
    updated = 0
    for recommendation in recommendations.iterator():
        measurements = dict(recommendation.outcome_measurements or {})
        applied = (
            _price_change_activity(recommendation)
            if recommendation.action_key == "profit.pricing_guidance"
            else None
        )
        anchor = (
            _business_today(business, applied.created_at)
            if applied
            else _business_today(business, recommendation.accepted_at)
        )
        if applied and applied.status == "UNDONE":
            continue
        for days in (14, 30):
            key = str(days)
            if key in measurements or as_of < anchor + timedelta(days=days):
                continue
            actual = _post_acceptance_metrics(recommendation, as_of, days, anchor)
            if actual is None:
                continue
            measurements[key] = {
                "measured_at": now.isoformat(),
                "days_after_acceptance": days,
                "expected_monthly_profit_kes": (
                    recommendation.impact_estimate.get("monthly_profit_kes", {})
                ),
                "actual_metrics": actual,
            }
            updated += 1
        if measurements != (recommendation.outcome_measurements or {}):
            recommendation.outcome_measurements = measurements
            recommendation.save(update_fields=["outcome_measurements", "updated_at"])
    return updated


def preview_apply_price(business, params):
    product = _product_or_error(business, params.get("product_id"))
    proposed = _decimal(params.get("new_price"))
    current = _decimal(product.selling_price)
    cost = _decimal(product.purchase_price)
    target = target_margin_percent(business)
    recommendation = None
    recommendation_id = params.get("recommendation_id")
    if recommendation_id:
        recommendation = AIRecommendation.objects.filter(
            business=business,
            id=recommendation_id,
            action_key="profit.pricing_guidance",
            status="ACCEPTED",
        ).first()
        if not recommendation:
            raise ValueError("Accept a current pricing suggestion before requesting a price change.")
        item = recommendation.plan_items.filter(business=business).order_by("-created_at").first()
        if not item or item.preview.get("product_id") != str(product.pk):
            raise ValueError("The pricing recommendation does not match this product.")
        allowed = _proposed_shelf_price(current, cost, target)
        if proposed != _decimal(item.preview.get("suggested_price")) or proposed != allowed:
            raise ValueError("The product price or pricing policy changed; refresh the suggestion.")
        impact_estimate = recommendation.impact_estimate
    else:
        guidance = preview_pricing_guidance(
            business,
            {"product_id": str(product.pk), "requested_price": str(proposed)},
        )
        if proposed != _decimal(guidance["suggested_price"]):
            raise ValueError("The product price or pricing policy changed; refresh the scenario.")
        impact_estimate = guidance["impact_estimate"]
    return {
        "title": f"Owner confirmation: change {product.name} price",
        "recommendation_category": "Profit",
        "recommendation_id": str(recommendation.id) if recommendation else None,
        "product_id": str(product.pk),
        "product": product.name,
        "price_before": str(current),
        "price_after": str(proposed),
        "cost_price": str(cost),
        "target_margin_percent": str(target),
        "resulting_margin_percent": str(((proposed - cost) / proposed * 100).quantize(Decimal("0.01"))),
        "price_change_percent": str(((proposed - current) / current * 100).quantize(Decimal("0.01"))),
        "impact_estimate": impact_estimate,
        "estimated_value": "0",
        "item_count": 1,
        "summary": "No price changes until the owner approves this preview.",
    }


@transaction.atomic
def execute_apply_price(business, params, context):
    preview = preview_apply_price(business, params)
    if context.get("expected_preview") is not None and preview != context["expected_preview"]:
        raise ValueError("The product price or recommendation changed; review the new preview.")
    actor = context.get("approved_by") or context.get("actor")
    product = update_selling_price(
        business=business,
        product_id=preview["product_id"],
        selling_price=preview["price_after"],
        actor=actor,
        expected_price=preview["price_before"],
    )
    return {
        "product_id": str(product.pk),
        "price_before": preview["price_before"],
        "price_after": str(product.selling_price),
        "recommendation_id": preview["recommendation_id"],
        "measured_impact": {"price_changes": 1},
    }


@transaction.atomic
def undo_apply_price(business, before, after, params):
    del before, params
    product = Product.objects.filter(
        business=business,
        pk=after["product_id"],
        is_active=True,
    ).first()
    if not product:
        raise ValueError("This product is no longer active in this shop.")
    product = update_selling_price(
        business=business,
        product_id=product.pk,
        selling_price=after["price_before"],
        expected_price=after["price_after"],
    )
    return {
        "product_id": str(product.pk),
        "restored_price": str(product.selling_price),
    }


def _empty_params(params):
    if params != {}:
        raise ValueError("This analysis action does not accept parameters.")
    return {}


def _id_params(field):
    def validate(params):
        if not isinstance(params, dict) or set(params) != {field}:
            raise ValueError(f"This action requires only a {field} UUID.")
        try:
            return {field: str(UUID(str(params[field])))}
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError(f"{field} must be a valid UUID.") from error

    return validate


def _apply_price_params(params):
    if not isinstance(params, dict) or set(params) not in (
        {"product_id", "new_price"},
        {"product_id", "new_price", "recommendation_id"},
    ):
        raise ValueError("This action requires a product and proposed price.")
    try:
        product_id = str(UUID(str(params["product_id"])))
        price = Decimal(str(params["new_price"]))
    except (TypeError, ValueError, AttributeError, InvalidOperation) as error:
        raise ValueError("The product, price, or recommendation is invalid.") from error
    if not price.is_finite() or price <= 0:
        raise ValueError("The proposed price must be greater than zero.")
    normalized = {
        "product_id": product_id,
        "new_price": str(price.quantize(_CENT)),
    }
    if "recommendation_id" in params:
        try:
            normalized["recommendation_id"] = str(UUID(str(params["recommendation_id"])))
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError("The pricing recommendation is invalid.") from error
    return normalized


def _analysis_action(
    *,
    key,
    description,
    properties,
    detector,
    dry_run,
    validator,
    max_items=50,
    roles=("OWNER", "MANAGER"),
    minutes=2,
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
        risk="medium" if key == "profit.loss_review" else "low",
        reversible=False,
        undo_handler=None,
        allowed_request_roles=roles,
        allowed_approver_roles=roles,
        minimum_readiness=30,
        minimum_history_days=14,
        default_autonomy="SUGGEST",
        maximum_autonomy="SUGGEST",
        requires_explicit_approval=False,
        limits=ActionLimits(
            max_per_day=30 if max_items > 1 else 2,
            max_value_per_action=Decimal("0"),
            max_value_per_day=Decimal("0"),
            max_items_per_bulk_change=max_items,
        ),
        dry_run=dry_run,
        executor=_suggestion_only_executor,
        value_from_preview=lambda _preview: Decimal("0"),
        estimated_minutes_saved=minutes,
        detector=thresholded_detector(key, detector, dry_run),
        param_validator=validator,
    )


def _suggestion_only_executor(business, params, context):
    del business, params, context
    raise ValueError("Profit optimizer analysis actions are Suggest-only.")


def profit_action_definitions():
    uuid_prop = {"type": "string", "format": "uuid"}
    empty_props = {}
    actions = {
        "profit.margin_leak": _analysis_action(
            key="profit.margin_leak",
            description="Find target-margin gaps, supplier price lag, excessive discounts, and below-cost sales.",
            properties={"product_id": uuid_prop},
            detector=detect_margin_leaks,
            dry_run=preview_margin_leak,
            validator=_id_params("product_id"),
            minutes=4,
        ),
        "profit.pricing_guidance": _analysis_action(
            key="profit.pricing_guidance",
            description="Suggest capped price changes for products with stable demand.",
            properties={"product_id": uuid_prop},
            detector=detect_pricing_guidance,
            dry_run=preview_pricing_guidance,
            validator=_id_params("product_id"),
            minutes=5,
        ),
        "profit.assortment": _analysis_action(
            key="profit.assortment",
            description="Classify assortment by ABC and XYZ and review stockouts or tied-up cash.",
            properties={"product_id": uuid_prop},
            detector=detect_assortment,
            dry_run=preview_assortment,
            validator=_id_params("product_id"),
            minutes=8,
        ),
        "profit.replenishment_economics": _analysis_action(
            key="profit.replenishment_economics",
            description="Review consolidated replenishment, emergency delivery cost, and supplier price alternatives.",
            properties=empty_props,
            detector=detect_replenishment_economics,
            dry_run=preview_replenishment_economics,
            validator=_empty_params,
            max_items=30,
            minutes=15,
        ),
        "profit.credit_optimization": _analysis_action(
            key="profit.credit_optimization",
            description="Score repayment behavior and suggest review of customer credit exposure.",
            properties={"customer_id": uuid_prop},
            detector=detect_credit_optimization,
            dry_run=preview_credit_optimization,
            validator=_id_params("customer_id"),
            minutes=4,
        ),
        "profit.loss_review": _analysis_action(
            key="profit.loss_review",
            description="Summarize shrinkage, void, refund, discount, and drawer records for review.",
            properties=empty_props,
            detector=detect_loss_review,
            dry_run=preview_loss_review,
            validator=_empty_params,
            max_items=100,
            roles=("OWNER", "MANAGER"),
            minutes=10,
        ),
        "profit.basket_cross_sell": _analysis_action(
            key="profit.basket_cross_sell",
            description="Suggest consent-free POS cross-sell hints from repeated shop baskets.",
            properties=empty_props,
            detector=detect_basket_cross_sell,
            dry_run=preview_basket_cross_sell,
            validator=_empty_params,
            max_items=10,
            minutes=5,
        ),
        "profit.peak_hours": _analysis_action(
            key="profit.peak_hours",
            description="Identify busy hours and weekdays for staffing and shelf-restock planning.",
            properties=empty_props,
            detector=detect_peak_hours,
            dry_run=preview_peak_hours,
            validator=_empty_params,
            max_items=10,
            minutes=8,
        ),
        "profit.expense_optimization": _analysis_action(
            key="profit.expense_optimization",
            description="Review rising expenses, recurring bills, and consolidatable transport trips.",
            properties=empty_props,
            detector=detect_expense_optimization,
            dry_run=preview_expense_optimization,
            validator=_empty_params,
            max_items=50,
            minutes=12,
        ),
        "profit.apply_price": ActionDefinition(
            key="profit.apply_price",
            description="Apply a reviewed product price after explicit owner approval.",
            input_schema={
                "type": "object",
                "properties": {
                    "product_id": uuid_prop,
                    "new_price": {"type": "string"},
                    "recommendation_id": uuid_prop,
                },
                "required": ["product_id", "new_price"],
                "additionalProperties": False,
            },
            risk="high",
            reversible=True,
            undo_handler=undo_apply_price,
            allowed_request_roles=("OWNER", "MANAGER"),
            allowed_approver_roles=("OWNER",),
            minimum_readiness=50,
            minimum_history_days=28,
            default_autonomy="SUGGEST",
            maximum_autonomy="SUGGEST",
            requires_explicit_approval=True,
            limits=ActionLimits(
                max_per_day=10,
                max_value_per_action=Decimal("0"),
                max_value_per_day=Decimal("0"),
                max_items_per_bulk_change=1,
            ),
            dry_run=preview_apply_price,
            executor=execute_apply_price,
            value_from_preview=lambda _preview: Decimal("0"),
            estimated_minutes_saved=1,
            financial=False,
            detector=_manual_only_detector,
            param_validator=_apply_price_params,
        ),
    }
    return actions


def preview_dead_stock_action(business, params):
    return preview_dead_stock(business, params["product_id"])


def _manual_only_detector(business, now=None):
    del business, now
    return []
