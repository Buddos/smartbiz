import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta, timezone as datetime_timezone
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import IntegrityError, transaction
from django.db.models import Count, F, Max, Min, Q, Sum
from django.utils import timezone

from accounts.models import UserActivity
from businesses.models import BusinessSettings
from inventory.models import InventoryTransaction, StockCount, StockCountItem
from products.models import Product
from retail.models import RetailSupplier
from sales.models import Sale

from .action_registry import (
    get_action,
    validate_action_params,
)
from .models import (
    AIInsight,
    AIRecommendation,
    ActionAutonomy,
    ApprovalRequest,
    AutopilotSettings,
    EngineActivity,
    PlanItem,
    PlanRun,
)


logger = logging.getLogger(__name__)
SHADOW_DAYS = 14
APPROVAL_TTL = timedelta(hours=24)
UNDO_WINDOW = timedelta(hours=4)


@dataclass(frozen=True)
class PolicyResult:
    decision: str
    effective_mode: str
    reasons: tuple[str, ...]
    readiness_score: int


def _business_timezone(business):
    try:
        return ZoneInfo(business.timezone)
    except (ZoneInfoNotFoundError, TypeError):
        return timezone.get_current_timezone()


def _business_now(business, now=None):
    now = now or timezone.now()
    return timezone.localtime(now, _business_timezone(business))


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else 0


def calculate_data_readiness(business, now=None):
    now = _business_now(business, now)
    products = Product.objects.filter(business=business, is_active=True)
    product_totals = products.aggregate(
        count=Count("id"),
        costs=Count("id", filter=Q(purchase_price__gt=0)),
        prices=Count("id", filter=Q(selling_price__gt=0)),
        categories=Count("id", filter=Q(category__isnull=False)),
    )
    product_count = product_totals["count"] or 0
    first_sale = Sale.objects.filter(
        business=business,
        order_status="COMPLETED",
        sale_date__lte=now,
    ).aggregate(first=Min("sale_date"))["first"]
    history_days = (
        max(0, (now.date() - timezone.localtime(first_sale, _business_timezone(business)).date()).days + 1)
        if first_sale else 0
    )

    latest_count = StockCount.objects.filter(
        business=business,
        status__in=["APPROVED", "COMPLETED"],
        count_date__gte=now.date() - timedelta(days=90),
        count_date__lte=now.date(),
    ).order_by("-count_date", "-created_at").first()
    covered_products = 0
    count_accuracy = 0
    if latest_count and product_count:
        count_items = StockCountItem.objects.filter(
            stock_count=latest_count,
            product__business=business,
            product__is_active=True,
        )
        item_count = count_items.count()
        covered_products = count_items.values("product_id").distinct().count()
        count_accuracy = _ratio(count_items.filter(difference=0).count(), item_count)
    stock_coverage = _ratio(covered_products, product_count)
    stock_points = 15 * ((stock_coverage * 0.5) + (count_accuracy * 0.5)) if latest_count else 0

    supplier_names = {
        supplier.name.strip().casefold()
        for supplier in RetailSupplier.objects.filter(business=business, is_active=True)
        if supplier.lead_time_days > 0
    }
    supplier_coverage = (
        sum(
            1 for supplier_name in products.values_list("supplier_name", flat=True)
            if supplier_name and supplier_name.strip().casefold() in supplier_names
        ) / product_count
        if product_count else 0
    )

    cost_points = 25 * _ratio(product_totals["costs"], product_count)
    price_points = 15 * _ratio(product_totals["prices"], product_count)
    history_points = 20 * min(history_days / 28, 1)
    category_points = 10 * _ratio(product_totals["categories"], product_count)
    supplier_points = 15 * supplier_coverage

    checks = [
        {
            "key": "costs",
            "label": "Cost prices",
            "points": round(cost_points),
            "max_points": 25,
            "fix": (
                f"Add purchase costs to {product_count - (product_totals['costs'] or 0)} active products."
                if product_count > (product_totals["costs"] or 0) else ""
            ),
        },
        {
            "key": "prices",
            "label": "Selling prices",
            "points": round(price_points),
            "max_points": 15,
            "fix": (
                f"Set selling prices for {product_count - (product_totals['prices'] or 0)} active products."
                if product_count > (product_totals["prices"] or 0) else ""
            ),
        },
        {
            "key": "history",
            "label": "Sales history",
            "points": round(history_points),
            "max_points": 20,
            "fix": (
                f"Record at least 14 days of sales history; this shop has {history_days} days."
                if history_days < 14 else ""
            ),
        },
        {
            "key": "stock",
            "label": "Stock-count accuracy",
            "points": round(stock_points),
            "max_points": 15,
            "fix": (
                "Complete a recent stock count and reconcile differences."
                if not latest_count or stock_coverage < 1 or count_accuracy < 1 else ""
            ),
        },
        {
            "key": "categories",
            "label": "Product categories",
            "points": round(category_points),
            "max_points": 10,
            "fix": (
                f"Assign categories to {product_count - (product_totals['categories'] or 0)} active products."
                if product_count > (product_totals["categories"] or 0) else ""
            ),
        },
        {
            "key": "suppliers",
            "label": "Suppliers and lead times",
            "points": round(supplier_points),
            "max_points": 15,
            "fix": (
                "Add active suppliers and lead times to products that need replenishment."
                if supplier_coverage < 1 else ""
            ),
        },
    ]
    if not product_count:
        checks.append({
            "key": "catalog",
            "label": "Active product catalog",
            "points": 0,
            "max_points": 0,
            "fix": "Add active products before enabling retail actions.",
        })
    score = min(100, max(0, sum(check["points"] for check in checks)))
    fixes = [check["fix"] for check in checks if check["fix"]]
    return {
        "score": score,
        "history_days": history_days,
        "active_products": product_count,
        "checks": checks,
        "fixes": fixes,
    }


def automation_controls_context(business, now=None):
    from .action_registry import action_catalog

    now = now or timezone.now()
    shadow_since = now - timedelta(days=14)
    group_for_prefix = {
        "inventory": "Stock",
        "payments": "Money",
        "expenses": "Money",
        "retail": "Money",
        "customers": "Customers",
        "catalog": "Data",
        "messaging": "Data",
        "insights": "Data",
        "profit": "Money",
    }
    never_does = {
        "Stock": "Never changes stock without registered checks and the required approval.",
        "Money": "Never moves real money, sends a payment, or changes a price without approval.",
        "Customers": "Never contacts a customer without recorded consent and owner approval.",
        "Data": "Never sends WhatsApp from the platform number or changes business records outside registered actions.",
    }
    never_does_by_action = {
        "retail.reorder_drafts": "Never sends or marks a purchase order as ordered.",
        "payments.match_unmatched_mpesa": "Never matches an ambiguous payment or moves money.",
        "payments.allocate_customer_credit": "Never allocates more than the recorded customer credit.",
        "customers.payment_reminder": "Never sends a message; consent and owner approval are required.",
        "inventory.adjust_count_variance": "Never adjusts stock without manager approval.",
        "inventory.clearance_proposal": "Never applies a discount or changes a shelf price.",
        "profit.apply_price": "Never changes a selling price without owner approval.",
        "insights.shop_digest": "Never sends WhatsApp or SMS messages.",
    }
    settings, _ = AutopilotSettings.objects.get_or_create(business=business)
    readiness = calculate_data_readiness(business, now)
    groups = {name: [] for name in ("Stock", "Money", "Customers", "Data")}
    for action in action_catalog():
        group = (
            "Stock" if action.key == "retail.reorder_drafts"
            else group_for_prefix.get(action.key.split(".", 1)[0], "Data")
        )
        config, _ = ActionAutonomy.objects.get_or_create(
            business=business,
            action_key=action.key,
            defaults={"autonomy": action.default_autonomy},
        )
        shadow_activities = EngineActivity.objects.filter(
            business=business,
            action_key=action.key,
            mode="shadow",
            status="SHADOW",
            created_at__gte=shadow_since,
        )
        shadow = shadow_activities.aggregate(count=Count("id"), latest=Max("created_at"))
        latest_shadow = shadow_activities.only("result").order_by("-created_at").first()
        money_limits = (
            f"up to KES {action.limits.max_value_per_action:,.0f} per action "
            f"and KES {action.limits.max_value_per_day:,.0f} per day"
            if action.limits.max_value_per_action or action.limits.max_value_per_day
            else "no KES-value limit"
        )
        groups[group].append({
            "definition": action,
            "config": config,
            "trust": _trust_summary(business, action.key),
            "maximum_autonomy_index": ("OFF", "SHADOW", "SUGGEST", "PREPARE", "AUTO").index(
                action.maximum_autonomy
            ),
            "shadow_count": shadow["count"] or 0,
            "shadow_latest": shadow["latest"],
            "shadow_summary": (
                (latest_shadow.result or {}).get("summary", "")
                if latest_shadow else ""
            ),
            "never_does": never_does_by_action.get(action.key, never_does[group]),
            "limit_summary": (
                f"Up to {action.limits.max_per_day} actions/day; "
                f"{action.limits.max_items_per_bulk_change} items/change; "
                f"{money_limits}."
            ),
        })
    return {
        "autopilot_settings": settings,
        "autopilot_readiness": readiness,
        "automation_groups": groups,
        "autonomy_levels": ActionAutonomy.LEVELS,
    }


def _trust_summary(business, action_key):
    resolved = AIRecommendation.objects.filter(
        business=business,
        action_key=action_key,
        status__in=["ACCEPTED", "DONE", "DISMISSED"],
    )
    accepted = resolved.filter(status__in=["ACCEPTED", "DONE"]).count()
    rejected = resolved.filter(status="DISMISSED").count()
    proposals = accepted + rejected
    reversals = EngineActivity.objects.filter(
        business=business,
        action_key=action_key,
        reversed_at__isnull=False,
    ).count()
    eligible = proposals >= 20 and accepted / proposals >= 0.9 and reversals == 0
    return {
        "proposals": proposals,
        "accepted": accepted,
        "rejected": rejected,
        "reversals": reversals,
        "acceptance_rate": round(accepted / proposals * 100) if proposals else 0,
        "eligible_for_auto": eligible,
    }


def _quiet_hours_active(business, now=None):
    settings = BusinessSettings.objects.filter(business=business).only(
        "quiet_hours_start", "quiet_hours_end",
    ).first()
    if not settings or not settings.quiet_hours_start or not settings.quiet_hours_end:
        return False
    local_time = _business_now(business, now).time()
    start, end = settings.quiet_hours_start, settings.quiet_hours_end
    if start <= end:
        return start <= local_time < end
    return local_time >= start or local_time < end


def _same_params(left, right):
    return json.dumps(left, sort_keys=True, separators=(",", ":")) == json.dumps(
        right, sort_keys=True, separators=(",", ":")
    )


def _cooling_off_reason(business, action_key, params, now):
    cutoff = now - timedelta(days=14)
    dismissed_recommendations = AIRecommendation.objects.filter(
        business=business,
        action_key=action_key,
        status="DISMISSED",
        updated_at__gte=cutoff,
    ).only("action_params")
    if any(_same_params(recommendation.action_params, params) for recommendation in dismissed_recommendations):
        return "This action was dismissed within the last 14 days; review the data before proposing it again."
    rejected = ApprovalRequest.objects.filter(
        business=business,
        action_key=action_key,
        status="REJECTED",
        created_at__gte=cutoff,
    ).only("params")
    if any(_same_params(request.params, params) for request in rejected):
        return "This action was dismissed within the last 14 days; review the data before proposing it again."
    reversed_activities = EngineActivity.objects.filter(
        business=business,
        action_key=action_key,
        reversed_at__gte=cutoff,
    ).only("params")
    if any(_same_params(activity.params, params) for activity in reversed_activities):
        return "This action was reversed within the last 14 days; review the data before proposing it again."
    return ""


def _daily_usage(business, action, now):
    local_now = _business_now(business, now)
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    starts_at = midnight.astimezone(datetime_timezone.utc)
    activities = EngineActivity.objects.filter(
        business=business,
        action_key=action.key,
        status__in=["EXECUTED", "UNDONE", "FAILED"],
        created_at__gte=starts_at,
    )
    totals = activities.aggregate(
        count=Count("id"),
        value=Sum("estimated_value"),
    )
    return totals["count"] or 0, totals["value"] or Decimal("0")


def _stock_drop_anomaly(business, now):
    transactions = InventoryTransaction.objects.filter(
        business=business,
        transaction_type="ADJUSTMENT",
        transaction_date__gte=now - timedelta(hours=24),
        status="COMPLETED",
    ).values_list("previous_stock", "new_stock")
    previous_total = 0
    drop_total = 0
    for previous, current in transactions:
        previous_total += max(previous, 0)
        drop_total += max(previous - current, 0)
    if drop_total >= 10 and previous_total and drop_total / previous_total >= 0.3:
        return f"Stock adjustments reduced recorded stock by {drop_total} units in 24 hours."
    return ""


def pause_autopilot_for_anomaly(business, reason, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        settings, _ = AutopilotSettings.objects.select_for_update().get_or_create(
            business=business,
            defaults={"paused": True},
        )
        was_anomaly_paused = settings.anomaly_paused
        settings.paused = True
        settings.anomaly_paused = True
        settings.pause_reason = reason[:250]
        settings.paused_at = now
        settings.save(update_fields=[
            "paused", "anomaly_paused", "pause_reason", "paused_at", "updated_at",
        ])
    if not was_anomaly_paused:
        dedupe_key = f"autopilot-pause:{business.id}:{now:%Y%m%d%H}"
        AIInsight.objects.get_or_create(
            business=business,
            dedupe_key=dedupe_key,
            defaults={
                "insight_type": "INVENTORY",
                "source": "RULE",
                "title": "Autopilot paused for a safety review",
                "observation": reason,
                "interpretation": "A deterministic safety monitor paused automated actions.",
                "recommendation": "Review recent activity and resume Autopilot only after checking the records.",
                "insight_kind": "autopilot_alert",
                "source_model": "autopilot.policy.v1",
                "severity_score": 1,
                "confidence": 1,
                "score": 1,
                "delivery_band": "critical",
                "status": "active",
            },
        )
    return settings


def safety_monitor_reason(business, now=None):
    now = now or timezone.now()
    undone = EngineActivity.objects.filter(
        business=business,
        reversed_at__gte=now - timedelta(hours=24),
    ).count()
    if undone >= 3:
        return f"{undone} Autopilot actions were undone in the last 24 hours."

    errors = EngineActivity.objects.filter(
        business=business,
        status="FAILED",
        created_at__gte=now - timedelta(hours=1),
    ).count()
    if errors >= 3:
        return f"{errors} Autopilot actions failed in the last hour."

    return _stock_drop_anomaly(business, now)


@transaction.atomic
def evaluate_policy(action_key, params, business, context=None, preview=None, now=None):
    context = context or {}
    now = now or timezone.now()
    try:
        action = get_action(action_key)
        params = validate_action_params(action, params)
    except ValueError as error:
        return PolicyResult("DENY", "OFF", (str(error),), 0)

    if business.business_type != "RETAIL":
        return PolicyResult("DENY", "OFF", ("This action is available only for retail businesses.",), 0)

    anomaly = safety_monitor_reason(business, now)
    if anomaly:
        pause_autopilot_for_anomaly(business, anomaly, now)

    settings, _ = AutopilotSettings.objects.select_for_update().get_or_create(
        business=business,
        defaults={"paused": True},
    )
    if settings.paused or settings.anomaly_paused:
        reason = settings.pause_reason or "Autopilot is paused for this business."
        return PolicyResult("DENY", "OFF", (reason,), 0)
    if settings.autonomy == "OFF":
        return PolicyResult("DENY", "OFF", ("Business-level Autopilot is turned off.",), 0)

    actor = context.get("actor")
    explicit_approval = bool(context.get("explicit_approval"))
    if actor is not None:
        if actor.business_id != business.id and not actor.is_superuser:
            return PolicyResult("DENY", "OFF", ("This user cannot act for another business.",), 0)
        allowed_roles = action.allowed_approver_roles if explicit_approval else action.allowed_request_roles
        if actor.role not in allowed_roles and not actor.is_superuser:
            return PolicyResult("DENY", "OFF", ("Your role cannot request this action.",), 0)
    if explicit_approval and actor is None:
        return PolicyResult("DENY", "OFF", ("An authorized approver is required.",), 0)
    if explicit_approval and action.financial and actor.role != "ACCOUNTANT" and not actor.is_superuser:
        return PolicyResult("DENY", "OFF", ("A finance-related action must be approved by an Accountant.",), 0)

    config, _ = ActionAutonomy.objects.get_or_create(
        business=business,
        action_key=action.key,
        defaults={"autonomy": action.default_autonomy},
    )
    requested_mode = config.autonomy
    reasons = []
    effective_mode = requested_mode

    if requested_mode == "OFF":
        return PolicyResult("DENY", "OFF", ("This action is turned off for the business.",), 0)
    mode_order = {"OFF": 0, "SHADOW": 1, "SUGGEST": 2, "PREPARE": 3, "AUTO": 4}
    if requested_mode not in mode_order or settings.autonomy not in mode_order:
        return PolicyResult("DENY", "OFF", ("An invalid autonomy level is configured.",), 0)
    if mode_order[requested_mode] > mode_order[settings.autonomy]:
        effective_mode = settings.autonomy
        reasons.append(
            f"Business-level autonomy is {settings.get_autonomy_display}; "
            f"this action cannot exceed that mode."
        )
    if requested_mode != "SHADOW" and now < config.created_at + timedelta(days=SHADOW_DAYS):
        effective_mode = "SHADOW"
        reasons.append(f"New action types run in Shadow for their first {SHADOW_DAYS} days.")

    if mode_order[effective_mode] > mode_order[action.maximum_autonomy]:
        effective_mode = action.maximum_autonomy
        reasons.append(
            f"This action is capped at {action.maximum_autonomy.title()} autonomy."
        )

    readiness = calculate_data_readiness(business, now)
    if readiness["score"] < action.minimum_readiness or readiness["history_days"] < action.minimum_history_days:
        reasons.append(
            f"Data readiness is {readiness['score']}/100; this action requires "
            f"{action.minimum_readiness}/100 and {action.minimum_history_days} days of history."
        )
        reasons.extend(readiness["fixes"])
        if effective_mode in {"AUTO", "PREPARE"}:
            effective_mode = "SUGGEST"

    if action.risk == "high" and effective_mode in {"PREPARE", "AUTO"}:
        effective_mode = "SUGGEST"
        reasons.append("High-risk actions are capped at Suggest and can never be prepared or automatic.")

    if preview and preview.get("force_suggest") and effective_mode in {"PREPARE", "AUTO"}:
        effective_mode = "SUGGEST"
        reasons.append(preview.get("autonomy_reason") or "This case requires a suggestion and human review.")
    if (
        action.auto_condition
        and preview is not None
        and not action.auto_condition(preview)
        and effective_mode == "AUTO"
    ):
        effective_mode = "SUGGEST"
        reasons.append(preview.get("autonomy_reason") or "This case does not meet the action's automatic criteria.")

    trust = _trust_summary(business, action.key)
    if effective_mode == "AUTO" and not trust["eligible_for_auto"]:
        effective_mode = "SUGGEST"
        reasons.append(
            "Automatic mode is not available until at least 20 proposals have 90% acceptance "
            "and no reversals."
        )

    if effective_mode == "AUTO" and _quiet_hours_active(business, now) and not explicit_approval:
        effective_mode = "SUGGEST"
        reasons.append("Quiet hours are active; this action was downgraded to Suggest.")

    if preview is not None:
        value = action.value_from_preview(preview)
        item_count = int(preview.get("item_count", 0))
        if value > action.limits.max_value_per_action:
            return PolicyResult(
                "DENY",
                effective_mode,
                tuple(reasons + [
                    f"Estimated value {value:.2f} exceeds the per-action limit of "
                    f"{action.limits.max_value_per_action:.2f}."
                ]),
                readiness["score"],
            )
        if item_count > action.limits.max_items_per_bulk_change:
            return PolicyResult(
                "DENY",
                effective_mode,
                tuple(reasons + [
                    f"This change has {item_count} items; the limit is "
                    f"{action.limits.max_items_per_bulk_change}."
                ]),
                readiness["score"],
            )
        used_count, used_value = _daily_usage(business, action, now)
        if used_count >= action.limits.max_per_day:
            return PolicyResult(
                "DENY",
                effective_mode,
                tuple(reasons + [f"Daily action limit ({action.limits.max_per_day}) reached."]),
                readiness["score"],
            )
        if used_value + value > action.limits.max_value_per_day:
            return PolicyResult(
                "DENY",
                effective_mode,
                tuple(reasons + [
                    f"Daily KES limit of {action.limits.max_value_per_day:.2f} would be exceeded."
                ]),
                readiness["score"],
            )

    cooling_reason = _cooling_off_reason(business, action.key, params, now)
    if cooling_reason:
        return PolicyResult("DENY", effective_mode, tuple(reasons + [cooling_reason]), readiness["score"])

    if explicit_approval:
        return PolicyResult("ALLOW_AUTO", "approved", tuple(reasons), readiness["score"])
    if effective_mode == "SHADOW":
        return PolicyResult("ALLOW_AUTO", "shadow", tuple(reasons), readiness["score"])
    if effective_mode == "AUTO":
        return PolicyResult("ALLOW_AUTO", "auto", tuple(reasons), readiness["score"])
    if effective_mode in {"SUGGEST", "PREPARE"}:
        return PolicyResult("NEEDS_APPROVAL", effective_mode.lower(), tuple(reasons), readiness["score"])
    return PolicyResult("DENY", "OFF", tuple(reasons or ["No safe autonomy mode is configured."]), readiness["score"])


def _activity_result(activity):
    return {
        "activity": activity,
        "duplicate": True,
    }


def _create_activity(
    *,
    business,
    run,
    plan_item,
    action,
    mode,
    status,
    params,
    preview,
    result,
    idempotency_key,
    actor=None,
    approval=None,
    estimated_value=Decimal("0"),
):
    return EngineActivity.objects.create(
        business=business,
        run=run,
        plan_item=plan_item,
        approval_request=approval,
        action_key=action.key,
        mode=mode,
        status=status,
        params=params,
        before_snapshot=preview,
        after_snapshot=result if status == "EXECUTED" else {},
        result=result,
        reversible=action.reversible and status == "EXECUTED",
        undo_expires_at=timezone.now() + UNDO_WINDOW if status == "EXECUTED" and action.reversible else None,
        expected_impact={
            "estimated_value": str(estimated_value),
            "minutes_saved": action.estimated_minutes_saved,
        },
        measured_impact=result.get("measured_impact", {}) if isinstance(result, dict) else {},
        estimated_value=estimated_value,
        minutes_saved=action.estimated_minutes_saved,
        idempotency_key=idempotency_key,
        actor_user=actor,
        actor_label=actor.get_full_name() or actor.email if actor else "SmartBiz Autopilot",
    )


def _plan_run(business, key, trigger, actor):
    existing = PlanRun.objects.filter(business=business, idempotency_key=key).first()
    if existing:
        return existing
    try:
        with transaction.atomic():
            return PlanRun.objects.create(
                business=business,
                idempotency_key=key,
                trigger=trigger,
                created_by=actor,
            )
    except IntegrityError:
        existing = PlanRun.objects.filter(business=business, idempotency_key=key).first()
        if existing:
            return existing
        raise


def _recommendation_for_plan_item(business, item, action, preview):
    total = action.value_from_preview(preview)
    product_count = preview.get("item_count", 0)
    recommendation, _ = AIRecommendation.objects.get_or_create(
        business=business,
        action_key=action.key,
        action_params=item.params,
        status="OPEN",
        defaults={
            "category": preview.get("recommendation_category", "Inventory"),
            "title": preview.get("title", action.description),
            "suggestion": (
                preview.get("summary")
                or f"Review a draft change covering {product_count} item(s), "
                f"with an estimated value of {business.currency} {total:.2f}."
            ),
            "priority": "MEDIUM",
            "owner": item.run.created_by,
            "impact_estimate": preview.get("impact_estimate", {}),
            "baseline_metrics": preview.get("baseline_metrics", {}),
        },
    )
    changed = []
    if not recommendation.impact_estimate and preview.get("impact_estimate"):
        recommendation.impact_estimate = preview["impact_estimate"]
        changed.append("impact_estimate")
    if not recommendation.baseline_metrics and preview.get("baseline_metrics"):
        recommendation.baseline_metrics = preview["baseline_metrics"]
        changed.append("baseline_metrics")
    if changed:
        recommendation.save(update_fields=[*changed, "updated_at"])
    item.estimated_impact = preview.get("impact_estimate", item.estimated_impact)
    item.save(update_fields=["estimated_impact", "updated_at"])
    return recommendation


def _write_user_audit(user, business, action, object_id, changes):
    if not user:
        return
    UserActivity.objects.create(
        user=user,
        business=business,
        action=action,
        model_name="Autopilot",
        object_id=str(object_id),
        changes=changes,
    )


@transaction.atomic
def request_action(
    business,
    action_key,
    params=None,
    *,
    actor=None,
    trigger="MANUAL",
    idempotency_key=None,
    force_confirmation=False,
):
    params = validate_action_params(
        get_action(action_key),
        {} if params is None else params,
    )
    idempotency_key = str(idempotency_key or uuid.uuid4())
    AutopilotSettings.objects.get_or_create(
        business=business,
        defaults={"paused": True},
    )
    AutopilotSettings.objects.select_for_update().get(business=business)
    existing = EngineActivity.objects.filter(
        business=business,
        idempotency_key=idempotency_key,
    ).first()
    if existing:
        if existing.action_key != action_key or not _same_params(existing.params, params):
            raise ValueError("This idempotency key was already used for a different action.")
        return _activity_result(existing)
    if len(idempotency_key) > 120:
        raise ValueError("Idempotency keys must be 120 characters or fewer.")

    action = get_action(action_key)
    open_recommendation = AIRecommendation.objects.filter(
        business=business,
        action_key=action_key,
        action_params=params,
        status="OPEN",
    ).first()
    if open_recommendation:
        unresolved = EngineActivity.objects.filter(
            business=business,
            action_key=action_key,
            plan_item__recommendation=open_recommendation,
            status__in=["SUGGESTED", "PENDING_APPROVAL", "SHADOW"],
        ).order_by("-created_at").first()
        if unresolved:
            return _activity_result(unresolved)
    run_key = "request:" + hashlib.sha256(idempotency_key.encode()).hexdigest()
    run = _plan_run(business, run_key, trigger, actor)
    preview = action.dry_run(business, params)
    policy = evaluate_policy(action_key, params, business, {"actor": actor}, preview)

    item_status = {
        "shadow": "SHADOW",
        "suggest": (
            "PENDING_APPROVAL"
            if action.requires_explicit_approval or force_confirmation
            else "SUGGESTED"
        ),
        "prepare": "PENDING_APPROVAL",
        "auto": "EXECUTED",
    }.get(policy.effective_mode, "DENIED")
    item = PlanItem.objects.create(
        business=business,
        run=run,
        action_key=action_key,
        params=params,
        preview=preview,
        reason=" ".join(policy.reasons) or action.description,
        estimated_impact={
            "estimated_value": str(action.value_from_preview(preview)),
            "readiness_score": policy.readiness_score,
        },
        estimated_value=action.value_from_preview(preview),
        minutes_saved=action.estimated_minutes_saved,
        status=item_status,
    )
    if policy.decision == "DENY":
        activity = _create_activity(
            business=business, run=run, plan_item=item, action=action,
            mode="suggest", status="DENIED", params=params, preview=preview,
            result={"reasons": list(policy.reasons)}, idempotency_key=idempotency_key,
            actor=actor, estimated_value=action.value_from_preview(preview),
        )
        run.status = "COMPLETED"
        run.summary = "Action denied by deterministic safety policy."
        run.completed_at = timezone.now()
        run.save(update_fields=["status", "summary", "completed_at"])
        return {"activity": activity, "duplicate": False, "policy": policy}

    if policy.effective_mode == "shadow":
        result = {
            "would_have_done": preview,
            "summary": preview.get("summary") or f"Would perform: {action.description}",
            "reasons": list(policy.reasons),
        }
        activity = _create_activity(
            business=business, run=run, plan_item=item, action=action,
            mode="shadow", status="SHADOW", params=params, preview=preview,
            result=result, idempotency_key=idempotency_key, actor=actor,
            estimated_value=action.value_from_preview(preview),
        )
    elif policy.effective_mode == "auto":
        try:
            result = action.executor(business, params, {
                "actor": actor,
                "system_actor": actor is None,
                "expected_preview": preview,
            })
        except Exception as error:
            logger.exception("Autopilot action %s failed for business %s", action.key, business.id)
            item.status = "FAILED"
            item.save(update_fields=["status", "updated_at"])
            activity = _create_activity(
                business=business, run=run, plan_item=item, action=action,
                mode="auto", status="FAILED", params=params, preview=preview,
                result={"error": str(error)}, idempotency_key=idempotency_key, actor=actor,
                estimated_value=action.value_from_preview(preview),
            )
            run.status = "FAILED"
            run.summary = f"{action.key} failed: {error}"
            run.completed_at = timezone.now()
            run.save(update_fields=["status", "summary", "completed_at"])
            failures = EngineActivity.objects.filter(
                business=business,
                status="FAILED",
                created_at__gte=timezone.now() - timedelta(hours=1),
            ).count()
            if failures >= 3:
                pause_autopilot_for_anomaly(
                    business,
                    f"{failures} Autopilot actions failed in the last hour.",
                )
            return {"activity": activity, "duplicate": False, "error": str(error)}
        else:
            activity = _create_activity(
                business=business, run=run, plan_item=item, action=action,
                mode="auto", status="EXECUTED", params=params, preview=preview,
                result=result, idempotency_key=idempotency_key, actor=actor,
                estimated_value=action.value_from_preview(preview),
            )
    else:
        recommendation = _recommendation_for_plan_item(business, item, action, preview)
        item.recommendation = recommendation
        item.save(update_fields=["recommendation", "updated_at"])
        if (
            policy.effective_mode == "prepare"
            or action.requires_explicit_approval
            or force_confirmation
        ):
            approval = ApprovalRequest.objects.create(
                business=business,
                plan_item=item,
                action_key=action_key,
                params=params,
                dry_run_preview=preview,
                reason=" ".join(policy.reasons) or action.description,
                estimated_impact=item.estimated_impact,
                expires_at=timezone.now() + APPROVAL_TTL,
                approver_roles=list(action.allowed_approver_roles),
                created_by=actor,
            )
            result = {"approval_request_id": str(approval.id), "preview": preview}
            activity = _create_activity(
                business=business, run=run, plan_item=item, action=action,
                mode=policy.effective_mode, status="PENDING_APPROVAL", params=params,
                preview=preview, result=result, idempotency_key=idempotency_key,
                actor=actor, approval=approval,
                estimated_value=action.value_from_preview(preview),
            )
        else:
            activity = _create_activity(
                business=business, run=run, plan_item=item, action=action,
                mode="suggest", status="SUGGESTED", params=params, preview=preview,
                result={"recommendation_id": str(recommendation.id), "preview": preview},
                idempotency_key=idempotency_key, actor=actor,
                estimated_value=action.value_from_preview(preview),
            )

    run.status = "COMPLETED"
    run.summary = f"{action.key}: {activity.get_status_display()}."
    run.completed_at = timezone.now()
    run.save(update_fields=["status", "summary", "completed_at"])
    return {"activity": activity, "duplicate": False, "policy": policy}


@transaction.atomic
def decide_approval(approval_id, business, actor, decision, *, edited_params=None, rejection_reason=""):
    approval = get_object_or_404_approval(approval_id, business)
    if approval.status != "PENDING":
        raise ValueError("This approval request is no longer pending.")
    if approval.expires_at <= timezone.now():
        approval.status = "EXPIRED"
        approval.decided_at = timezone.now()
        approval.save(update_fields=["status", "decided_at", "updated_at"])
        approval.plan_item.status = "EXPIRED"
        approval.plan_item.save(update_fields=["status", "updated_at"])
        return {"expired": True}

    action = get_action(approval.action_key)
    if actor.business_id != business.id and not actor.is_superuser:
        raise PermissionError("This user cannot approve actions for another business.")
    if actor.role not in approval.approver_roles and not actor.is_superuser:
        raise PermissionError("Your role cannot approve this action.")
    if action.financial and actor.role != "ACCOUNTANT" and not actor.is_superuser:
        raise PermissionError("A finance-related action must be approved by an Accountant.")

    if decision == "reject":
        if not rejection_reason.strip():
            raise ValueError("Provide a reason when rejecting an action.")
        approval.status = "REJECTED"
        approval.rejected_by = actor
        approval.rejection_reason = rejection_reason.strip()[:1000]
        approval.decided_at = timezone.now()
        approval.save(update_fields=[
            "status", "rejected_by", "rejection_reason", "decided_at", "updated_at",
        ])
        approval.plan_item.status = "REJECTED"
        approval.plan_item.save(update_fields=["status", "updated_at"])
        if approval.plan_item.recommendation_id:
            AIRecommendation.objects.filter(id=approval.plan_item.recommendation_id).update(
                status="DISMISSED",
                updated_at=timezone.now(),
            )
        activity = EngineActivity.objects.filter(
            approval_request=approval,
            status__in=["PENDING_APPROVAL", "FAILED"],
        ).first()
        if activity:
            activity.status = "REJECTED"
            activity.actor_user = actor
            activity.actor_label = actor.get_full_name() or actor.email
            activity.result = {
                **activity.result,
                "rejection_reason": approval.rejection_reason,
            }
            activity.save(update_fields=["status", "actor_user", "actor_label", "result"])
        _write_user_audit(actor, business, "UPDATE", approval.id, {
            "decision": "rejected",
            "reason": approval.rejection_reason,
        })
        return None

    if decision not in {"approve", "edit"}:
        raise ValueError("Choose approve, edit, or reject.")
    params = validate_action_params(action, edited_params) if decision == "edit" else approval.params
    preview = action.dry_run(business, params)
    policy = evaluate_policy(
        action.key,
        params,
        business,
        {"actor": actor, "explicit_approval": True},
        preview,
    )
    if policy.decision != "ALLOW_AUTO":
        raise ValueError("The action is blocked by safety policy: " + " ".join(policy.reasons))
    if decision == "approve" and preview != approval.dry_run_preview:
        raise ValueError("Action data changed after preparation. Save and review the updated preview before approving.")
    if decision == "edit":
        approval.params = params
        approval.dry_run_preview = preview
        approval.plan_item.params = params
        approval.plan_item.preview = preview
        approval.plan_item.save(update_fields=["params", "preview", "updated_at"])
        approval.save(update_fields=["params", "dry_run_preview", "updated_at"])
        _write_user_audit(actor, business, "UPDATE", approval.id, {
            "decision": "edited",
            "action_key": action.key,
            "params": params,
        })
        return None
    try:
        result = action.executor(business, params, {
            "actor": actor,
            "approved_by": actor,
            "expected_preview": preview,
        })
    except Exception as error:
        logger.exception("Approved Autopilot action %s failed for business %s", action.key, business.id)
        activity = EngineActivity.objects.filter(
            approval_request=approval,
            status__in=["PENDING_APPROVAL", "FAILED"],
        ).first()
        if activity:
            activity.status = "FAILED"
            activity.result = {"error": str(error)}
            activity.actor_user = actor
            activity.actor_label = actor.get_full_name() or actor.email
            activity.save(update_fields=["status", "result", "actor_user", "actor_label"])
            PlanItem.objects.filter(id=approval.plan_item_id).update(status="FAILED")
        failures = EngineActivity.objects.filter(
            business=business,
            status="FAILED",
            created_at__gte=timezone.now() - timedelta(hours=1),
        ).count()
        if failures >= 3:
            pause_autopilot_for_anomaly(
                business,
                f"{failures} Autopilot actions failed in the last hour.",
            )
        return activity
    approval.status = "APPROVED"
    approval.params = params
    approval.dry_run_preview = preview
    approval.approved_by = actor
    approval.decided_at = timezone.now()
    approval.save(update_fields=[
        "status", "params", "dry_run_preview", "approved_by", "decided_at", "updated_at",
    ])
    item = approval.plan_item
    item.params = params
    item.preview = preview
    item.status = "EXECUTED"
    item.save(update_fields=["params", "preview", "status", "updated_at"])
    if item.recommendation_id:
        AIRecommendation.objects.filter(id=item.recommendation_id).update(
            status="ACCEPTED",
            accepted_at=timezone.now(),
            updated_at=timezone.now(),
        )
    activity = EngineActivity.objects.filter(
        approval_request=approval,
        status__in=["PENDING_APPROVAL", "FAILED"],
    ).first()
    if activity:
        activity.status = "EXECUTED"
        activity.mode = "approved"
        activity.params = params
        activity.before_snapshot = preview
        activity.after_snapshot = result
        activity.result = {
            **result,
            "approval": f"Approved by {actor.get_full_name() or actor.email}; prepared by SmartBiz.",
            "measured_impact": result.get("measured_impact", {}),
        }
        activity.actor_user = actor
        activity.actor_label = actor.get_full_name() or actor.email
        activity.reversible = action.reversible
        activity.undo_expires_at = timezone.now() + UNDO_WINDOW if action.reversible else None
        activity.estimated_value = action.value_from_preview(preview)
        activity.save(update_fields=[
            "status", "mode", "params", "before_snapshot", "after_snapshot",
            "result", "actor_user", "actor_label", "reversible", "undo_expires_at",
            "estimated_value", "measured_impact",
        ])
    _write_user_audit(actor, business, "UPDATE", approval.id, {
        "decision": decision,
        "action_key": action.key,
        "params": params,
    })
    return activity


def get_object_or_404_approval(approval_id, business):
    try:
        return ApprovalRequest.objects.select_for_update().get(
            id=approval_id,
            business=business,
        )
    except ApprovalRequest.DoesNotExist as error:
        raise ValueError("Approval request not found.") from error


@transaction.atomic
def undo_activity(activity_id, business, actor):
    try:
        activity = EngineActivity.objects.select_for_update().get(
            id=activity_id,
            business=business,
            status="EXECUTED",
        )
    except EngineActivity.DoesNotExist as error:
        raise ValueError("Executed action not found in this business.") from error
    if actor.business_id != business.id and not actor.is_superuser:
        raise PermissionError("This user cannot undo actions for another business.")
    if actor.role not in {"OWNER", "MANAGER"} and not actor.is_superuser:
        raise PermissionError("Only an Owner or Manager can undo Autopilot actions.")
    if not activity.reversible or activity.reversed_at or not activity.undo_expires_at:
        raise ValueError("This action cannot be undone.")
    if activity.undo_expires_at <= timezone.now():
        raise ValueError("The undo window for this action has expired.")
    action = get_action(activity.action_key)
    result = action.undo_handler(
        business,
        activity.before_snapshot,
        activity.after_snapshot,
        activity.params,
    )
    now = timezone.now()
    activity.reversed_at = now
    activity.reversed_by = actor
    activity.status = "UNDONE"
    activity.result = {**activity.result, "undo_result": result}
    activity.save(update_fields=["reversed_at", "reversed_by", "status", "result"])
    if activity.plan_item_id:
        PlanItem.objects.filter(id=activity.plan_item_id).update(status="UNDONE")
    _write_user_audit(actor, business, "UPDATE", activity.id, {
        "action_key": activity.action_key,
        "reversed_at": now.isoformat(),
    })
    undone = EngineActivity.objects.filter(
        business=business,
        reversed_at__gte=now - timedelta(hours=24),
    ).count()
    if undone >= 3:
        pause_autopilot_for_anomaly(
            business,
            f"{undone} Autopilot actions were undone in the last 24 hours.",
            now,
        )
    return activity
