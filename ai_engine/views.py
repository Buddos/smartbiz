from datetime import date, timedelta
import hashlib
import json
import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from accounts.decorators import business_required, role_required
from .action_registry import action_catalog, get_action
from .autopilot import (
    calculate_data_readiness,
    decide_approval,
    request_action,
    undo_activity,
)
from .models import (
    AIInsight,
    AIInsightFeedback,
    AIRecommendation,
    ActionAutonomy,
    ApprovalRequest,
    AutopilotSettings,
    EngineActivity,
    ForecastResult,
    PlanItem,
)
from .explanation_text import confidence_details, method_label
from .services import (
    answer_question,
    get_data_quality_flags,
    run_intelligence_pipeline,
    run_sales_forecast,
)
from sales.models import Sale


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ACCOUNTANT"])
def intelligence_home(request):
    business = request.user.business
    insight_queryset = AIInsight.objects.filter(business=business).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
    )
    category = request.GET.get("category", "all").lower()
    if request.user.role == "ACCOUNTANT":
        insight_queryset = insight_queryset.filter(insight_type__in={"SALES", "EXPENSE"})
    category_types = {
        "sales": {"SALES"},
        "stock": {"INVENTORY", "PRODUCT"},
        "money": {"EXPENSE"},
        "customers": {"CUSTOMER"},
    }
    if category in category_types:
        insight_queryset = insight_queryset.filter(insight_type__in=category_types[category])

    status_filter = request.GET.get("status", "new").lower()
    if status_filter == "new":
        insight_queryset = insight_queryset.filter(
            status="active",
        ).filter(Q(remind_at__isnull=True) | Q(remind_at__lte=timezone.now()))
    elif status_filter == "accepted":
        insight_queryset = insight_queryset.filter(status="actioned")
    elif status_filter == "dismissed":
        insight_queryset = insight_queryset.filter(status="dismissed")
    elif status_filter != "all" and status_filter != "done":
        status_filter = "new"
        insight_queryset = insight_queryset.filter(status="active")

    if status_filter == "done":
        done_ids = AIRecommendation.objects.filter(
            business=business,
            status="DONE",
            related_insight__isnull=False,
        ).values_list("related_insight_id", flat=True)
        insight_queryset = insight_queryset.filter(id__in=done_ids)

    insights = list(insight_queryset.order_by("-score", "-severity_score", "-created_at")[:12]) if business else []
    if status_filter == "new":
        top_priorities = list(insights[:5])
    else:
        top_priorities = []

    recs = AIRecommendation.objects.filter(
        business=business,
    ).exclude(status="DISMISSED").order_by("-due_date", "-created_at") if business else []
    if request.user.role == "ACCOUNTANT":
        recs = recs.filter(category__in={"Sales", "Expense", "Money", "Financial"})
    accepted_recommendations = recs.filter(status="ACCEPTED")[:12]
    done_recommendations = recs.filter(status="DONE")[:12]
    for recommendation in accepted_recommendations:
        recommendation.apply_price_params_text = ""
        recommendation.outcome_text = json.dumps(
            recommendation.outcome_measurements,
            indent=2,
            sort_keys=True,
        ) if recommendation.outcome_measurements else ""
        if recommendation.action_key == "profit.pricing_guidance":
            plan_item = recommendation.plan_items.filter(
                business=business,
            ).order_by("-created_at").first()
            preview = plan_item.preview if plan_item else {}
            if preview.get("product_id") and preview.get("suggested_price"):
                recommendation.apply_price_params_text = json.dumps({
                    "product_id": preview["product_id"],
                    "new_price": preview["suggested_price"],
                    "recommendation_id": str(recommendation.pk),
                })
    forecast = ForecastResult.objects.filter(business=business).first() if business else None
    quality = get_data_quality_flags(business) if business else {"warnings": []}
    if request.user.role == "ACCOUNTANT":
        quality["warnings"] = [
            warning for warning in quality["warnings"]
            if "negative stock" not in warning.casefold()
        ]
    for insight in insights:
        recommendation = insight.recommendations.order_by("-created_at").first()
        if not insight.recommendation:
            insight.recommendation = (
                recommendation.suggestion if recommendation
                else _("Review the records linked to this insight before deciding what to do.")
            )
        if not insight.data_as_of:
            insight.data_as_of = insight.created_at
        insight.confidence_details = confidence_details(insight)
        insight.method_name, insight.method_help = method_label(insight.source)
        if insight.severity_score >= 0.8:
            insight.severity_label = _("High")
            insight.severity_tone = "urgent"
        elif insight.severity_score >= 0.5:
            insight.severity_label = _("Medium")
            insight.severity_tone = "attention"
        else:
            insight.severity_label = _("Low")
            insight.severity_tone = "good"
        insight.data_link = reverse("ai_engine:insight_data", kwargs={"insight_id": insight.id})
        if insight.related_entity_id and insight.insight_type in {"PRODUCT", "INVENTORY"}:
            insight.action_url = reverse("products:detail", kwargs={"product_id": insight.related_entity_id})
            insight.action_label = _("Review product")
        else:
            insight.action_url = reverse("analytics:sales") + "?period=30d"
            insight.action_label = _("Review sales")

    today = timezone.localdate()
    monday_summary = None
    if today.weekday() == 0:
        this_week_start = today - timedelta(days=7)
        previous_week_start = this_week_start - timedelta(days=7)
        this_sales = Sale.objects.filter(
            business=business,
            order_status="COMPLETED",
            sale_date__date__gte=this_week_start,
            sale_date__date__lt=today,
        ).exclude(payment_status="REFUNDED").aggregate(total=Sum("total"))["total"] or 0
        prior_sales = Sale.objects.filter(
            business=business,
            order_status="COMPLETED",
            sale_date__date__gte=previous_week_start,
            sale_date__date__lt=this_week_start,
        ).exclude(payment_status="REFUNDED").aggregate(total=Sum("total"))["total"] or 0
        last_week_insights = AIInsight.objects.filter(
            business=business,
            created_at__date__gte=this_week_start,
            created_at__date__lt=today,
        )
        if request.user.role == "ACCOUNTANT":
            last_week_insights = last_week_insights.filter(insight_type__in={"SALES", "EXPENSE"})
        monday_summary = {
            "this_sales": this_sales,
            "prior_sales": prior_sales,
            "wins": last_week_insights.filter(severity_score__lt=0.5).order_by("-score")[:3],
            "fixes": last_week_insights.filter(severity_score__gte=0.5).order_by("-score")[:3],
        }
    autopilot_context = {}
    if business and request.user.role in {"OWNER", "MANAGER", "ACCOUNTANT"}:
        expired_approvals = ApprovalRequest.objects.filter(
            business=business,
            status="PENDING",
            expires_at__lte=timezone.now(),
        )
        expired_plan_item_ids = list(expired_approvals.values_list("plan_item_id", flat=True))
        expired_approvals.update(status="EXPIRED", decided_at=timezone.now())
        PlanItem.objects.filter(id__in=expired_plan_item_ids).update(status="EXPIRED")
        autopilot_settings = AutopilotSettings.objects.get_or_create(business=business)[0]
        readiness = calculate_data_readiness(business)
        actions = []
        for action in action_catalog():
            action_config = ActionAutonomy.objects.get_or_create(
                business=business,
                action_key=action.key,
                defaults={"autonomy": action.default_autonomy},
            )[0]
            actions.append({
                "definition": action,
                "config": action_config,
                "trust": _trust_summary_for_view(business, action.key),
                "high_risk": action.risk == "high",
                "maximum_autonomy_index": ("OFF", "SHADOW", "SUGGEST", "PREPARE", "AUTO").index(
                    action.maximum_autonomy
                ),
                "idempotency_key": str(uuid.uuid4()),
            })
        approvals = ApprovalRequest.objects.filter(
            business=business,
            status="PENDING",
            expires_at__gt=timezone.now(),
        ).select_related("plan_item").order_by("created_at")
        approvals = [
            approval for approval in approvals
            if request.user.role in approval.approver_roles
            and (not get_action(approval.action_key).financial or request.user.role == "ACCOUNTANT")
        ]
        for approval in approvals:
            approval.preview_text = json.dumps(approval.dry_run_preview, indent=2, sort_keys=True)
            approval.params_text = json.dumps(approval.params, indent=2, sort_keys=True)
        pending_recommendation_ids = ApprovalRequest.objects.filter(
            business=business,
            status="PENDING",
            plan_item__recommendation__isnull=False,
        ).values_list("plan_item__recommendation_id", flat=True)
        suggestions = AIRecommendation.objects.none()
        if request.user.role != "ACCOUNTANT":
            suggestions = list(AIRecommendation.objects.filter(
                business=business,
                status="OPEN",
                action_key__in=[action.key for action in action_catalog()],
            ).exclude(id__in=pending_recommendation_ids))
            from .profit_optimizer import impact_rank

            suggestions.sort(
                key=lambda suggestion: impact_rank(suggestion.impact_estimate),
                reverse=True,
            )
        for suggestion in suggestions:
            plan_item = suggestion.plan_items.filter(business=business).order_by("-created_at").first()
            suggestion.preview_text = (
                json.dumps(plan_item.preview, indent=2, sort_keys=True)
                if plan_item else "{}"
            )
        activities = EngineActivity.objects.filter(business=business).select_related(
            "actor_user",
        ).order_by("-created_at")[:10]
        now = timezone.now()
        for activity in activities:
            activity.can_undo = bool(
                activity.status == "EXECUTED"
                and activity.reversible
                and activity.undo_expires_at
                and activity.undo_expires_at > now
            )
            activity.preview_text = json.dumps(activity.before_snapshot, indent=2, sort_keys=True)
            activity.result_text = json.dumps(activity.result, indent=2, sort_keys=True)
        autopilot_context = {
            "autopilot_settings": autopilot_settings,
            "autopilot_readiness": readiness,
            "autopilot_actions": actions,
            "autopilot_approvals": approvals,
            "autopilot_suggestions": suggestions,
            "autopilot_activities": activities,
            "autopilot_can_configure": request.user.role in {"OWNER", "MANAGER"},
            "autopilot_can_approve": request.user.role in {"OWNER", "MANAGER", "ACCOUNTANT"},
            "autopilot_can_manage": request.user.role in {"OWNER", "MANAGER"},
            "autonomy_levels": ActionAutonomy.LEVELS,
        }
    return render(request, "ai_engine/home.html", {
        "insights": insights,
        "top_priorities": top_priorities,
        "recommendations": recs,
        "accepted_recommendations": accepted_recommendations,
        "done_recommendations": done_recommendations,
        "forecast": forecast,
        "data_quality_warnings": quality["warnings"],
        "selected_category": category,
        "selected_status": status_filter,
        "monday_summary": monday_summary,
        "title": "AI Insights",
        **autopilot_context,
    })


def _trust_summary_for_view(business, action_key):
    from .autopilot import _trust_summary

    return _trust_summary(business, action_key)


def _autopilot_error(request, error):
    messages.error(request, str(error))
    return redirect("ai_engine:home")


@login_required
@business_required
@role_required(["OWNER", "MANAGER"])
@require_POST
@transaction.atomic
def autopilot_pause_view(request):
    business = request.user.business
    pause_value = request.POST.get("paused")
    if pause_value not in {"0", "1"}:
        return _autopilot_error(request, "Choose whether to pause or resume Autopilot.")
    pause = pause_value == "1"
    settings, _ = AutopilotSettings.objects.select_for_update().get_or_create(business=business)
    if pause:
        settings.paused = True
        settings.anomaly_paused = False
        settings.pause_reason = "Paused by the business owner or manager."
        settings.paused_at = timezone.now()
    else:
        settings.paused = False
        settings.anomaly_paused = False
        settings.pause_reason = ""
        settings.paused_at = None
    settings.updated_by = request.user
    settings.save(update_fields=[
        "paused", "anomaly_paused", "pause_reason", "paused_at", "updated_by", "updated_at",
    ])
    from accounts.models import UserActivity

    UserActivity.objects.create(
        user=request.user,
        business=business,
        action="UPDATE",
        model_name="AutopilotSettings",
        object_id=str(business.id),
        changes={"paused": pause},
    )
    messages.success(request, "Autopilot paused." if pause else "Autopilot resumed.")
    return redirect("ai_engine:home")


@login_required
@business_required
@role_required(["OWNER", "MANAGER"])
@require_POST
@transaction.atomic
def autopilot_business_autonomy_view(request):
    autonomy = request.POST.get("autonomy", "").upper()
    if autonomy not in dict(ActionAutonomy.LEVELS):
        return _autopilot_error(request, "Choose a valid business-level Autopilot mode.")
    if autonomy == "AUTO" and (
        request.user.role != "OWNER"
        or request.POST.get("owner_confirmation") != "yes"
    ):
        return _autopilot_error(request, "Only an Owner can confirm automatic mode for the business.")
    settings, _created = AutopilotSettings.objects.select_for_update().get_or_create(
        business=request.user.business,
    )
    previous = settings.autonomy
    settings.autonomy = autonomy
    settings.updated_by = request.user
    settings.save(update_fields=["autonomy", "updated_by", "updated_at"])
    from accounts.models import UserActivity

    UserActivity.objects.create(
        user=request.user,
        business=request.user.business,
        action="UPDATE",
        model_name="AutopilotSettings",
        object_id=str(settings.business_id),
        changes={"autonomy_from": previous, "autonomy_to": autonomy},
    )
    messages.success(request, f"Business-level Autopilot mode updated to {settings.get_autonomy_display()}.")
    return redirect("ai_engine:home")


@login_required
@business_required
@role_required(["OWNER", "MANAGER"])
@require_POST
@transaction.atomic
def autopilot_autonomy_view(request, action_key):
    try:
        action = get_action(action_key)
    except ValueError as error:
        return _autopilot_error(request, error)
    autonomy = request.POST.get("autonomy", "").upper()
    if autonomy not in dict(ActionAutonomy.LEVELS):
        return _autopilot_error(request, "Choose a valid Autopilot mode.")
    autonomy_order = ("OFF", "SHADOW", "SUGGEST", "PREPARE", "AUTO")
    if autonomy_order.index(autonomy) > autonomy_order.index(action.maximum_autonomy):
        return _autopilot_error(
            request,
            f"This action cannot be configured above {action.maximum_autonomy.title()}.",
        )
    if action.risk == "high" and autonomy in {"PREPARE", "AUTO"}:
        return _autopilot_error(request, "High-risk actions are capped at Suggest.")
    if autonomy == "AUTO" and not _trust_summary_for_view(
        request.user.business,
        action.key,
    )["eligible_for_auto"]:
        return _autopilot_error(
            request,
            "Automatic mode is offered only after 20 proposals reach 90% acceptance with no reversals.",
        )
    business_settings = AutopilotSettings.objects.get_or_create(
        business=request.user.business,
    )[0]
    if autonomy == "AUTO" and business_settings.autonomy != "AUTO":
        return _autopilot_error(
            request,
            "Set business-level Autopilot to Auto before enabling this action's automatic mode.",
        )
    if autonomy == "AUTO" and (
        request.user.role != "OWNER"
        or request.POST.get("owner_confirmation") != "yes"
    ):
        return _autopilot_error(request, "Only an Owner can confirm automatic mode for an action.")
    AutopilotSettings.objects.select_for_update().get_or_create(
        business=request.user.business,
    )
    config, _ = ActionAutonomy.objects.select_for_update().get_or_create(
        business=request.user.business,
        action_key=action.key,
        defaults={"autonomy": action.default_autonomy},
    )
    old_value = config.autonomy
    config.autonomy = autonomy
    config.updated_by = request.user
    config.save(update_fields=["autonomy", "updated_by", "updated_at"])
    from accounts.models import UserActivity

    UserActivity.objects.create(
        user=request.user,
        business=request.user.business,
        action="UPDATE",
        model_name="ActionAutonomy",
        object_id=str(config.id),
        changes={"action_key": action.key, "from": old_value, "to": autonomy},
    )
    messages.success(request, f"{action.description} mode updated to {autonomy.title()}.")
    return redirect("ai_engine:home")


@login_required
@business_required
@role_required(["OWNER", "MANAGER"])
@require_POST
def autopilot_request_action_view(request, action_key):
    try:
        action = get_action(action_key)
        params = json.loads(request.POST.get("params", "{}"))
        if not isinstance(params, dict):
            raise ValueError("Action parameters must be an object.")
        candidates = (
            action.detector(request.user.business)
            if not params and action.detector
            else [params]
        )
        if not candidates:
            messages.info(request, "No records currently meet this action's detector.")
            return redirect("ai_engine:home")
        outcomes = []
        base_key = request.POST.get("idempotency_key") or str(uuid.uuid4())
        for candidate in candidates[:action.limits.max_per_day]:
            candidate_hash = hashlib.sha256(
                json.dumps(candidate, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()[:16]
            outcomes.append(request_action(
                request.user.business,
                action_key,
                candidate,
                actor=request.user,
                idempotency_key=f"{base_key}-{candidate_hash}"[:120],
            ))
    except (ValueError, PermissionError) as error:
        return _autopilot_error(request, error)
    activities = [outcome["activity"] for outcome in outcomes]
    if all(outcome.get("duplicate") for outcome in outcomes):
        messages.info(request, "This request was already recorded.")
    else:
        pending = sum(activity.status == "PENDING_APPROVAL" for activity in activities)
        suggestions = sum(activity.status == "SUGGESTED" for activity in activities)
        shadows = sum(activity.status == "SHADOW" for activity in activities)
        failed = [activity for activity in activities if activity.status in {"FAILED", "DENIED"}]
        if failed:
            reason = failed[0].result.get("error") or " ".join(failed[0].result.get("reasons", []))
            messages.error(request, "Autopilot blocked or failed an action: " + reason)
        elif pending:
            messages.success(request, f"{pending} action(s) prepared and waiting for approval.")
        elif suggestions:
            messages.success(request, f"{suggestions} action suggestion(s) recorded for review.")
        elif shadows:
            messages.info(request, f"Shadow mode recorded {shadows} action(s) it would have taken.")
        else:
            messages.success(request, f"{len(activities)} Autopilot action(s) completed.")
    return redirect("ai_engine:home")


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ACCOUNTANT"])
@require_POST
def autopilot_approval_view(request, approval_id, decision):
    if decision not in {"approve", "edit", "reject"}:
        return _autopilot_error(request, "Choose approve, edit, or reject.")
    try:
        edited_params = None
        if decision == "edit":
            edited_params = json.loads(request.POST.get("params", ""))
            if not isinstance(edited_params, dict):
                raise ValueError("Edited action parameters must be an object.")
        activity = decide_approval(
            approval_id,
            request.user.business,
            request.user,
            decision,
            edited_params=edited_params,
            rejection_reason=request.POST.get("reason", ""),
        )
    except (ValueError, PermissionError) as error:
        return _autopilot_error(request, error)
    if activity and activity.status == "FAILED":
        return _autopilot_error(
            request,
            "The action failed and was recorded: " + activity.result.get("error", "unknown error"),
        )
    if isinstance(activity, dict) and activity.get("expired"):
        return _autopilot_error(request, "This approval request expired.")
    messages.success(request, {
        "approve": "Approved action executed through its registered service.",
        "edit": "The preview was updated. Review it, then approve it separately.",
        "reject": "Approval rejected and the reason recorded.",
    }[decision])
    return redirect("ai_engine:home")


@login_required
@business_required
@role_required(["OWNER", "MANAGER"])
@require_POST
def autopilot_undo_view(request, activity_id):
    try:
        undo_activity(activity_id, request.user.business, request.user)
    except (ValueError, PermissionError) as error:
        return _autopilot_error(request, error)
    messages.success(request, "The Autopilot action was undone.")
    return redirect("ai_engine:home")


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ACCOUNTANT"])
@require_POST
def generate_view(request):
    if not request.user.business:
        messages.warning(request, "Set up a business before generating insights.")
        return redirect("businesses:setup")
    created = run_intelligence_pipeline(request.user.business)
    if created:
        messages.success(request, f"Generated {len(created)} new data-based business insights.")
    else:
        messages.info(
            request,
            "Your business insights are up to date. New insights appear when business data changes.",
        )
    return redirect("ai_engine:home")


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ACCOUNTANT"])
@require_POST
def forecast_view(request):
    if not request.user.business:
        messages.warning(request, "Set up a business before generating a forecast.")
        return redirect("businesses:setup")
    run_sales_forecast(request.user.business)
    messages.success(request, "A sales forecast was generated. Treat it as an estimate, not a guarantee.")
    return redirect("ai_engine:home")


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
@never_cache
@require_GET
def assistant_view(request):
    return render(request, "ai_engine/assistant.html", {
        "title": "SmartBiz AI",
        "business": request.user.business,
    })


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
@require_POST
def assistant_question_view(request):
    business = request.user.business
    if business is None:
        return JsonResponse({"error": "A business must be selected before asking business questions."}, status=403)

    question = request.POST.get("question", "").strip()
    if not question:
        return JsonResponse({"error": "Enter a question to continue."}, status=400)
    if len(question) > 1000:
        return JsonResponse({"error": "Questions must be 1,000 characters or fewer."}, status=400)

    answer = answer_question(business, question)
    if any(term in question.lower() for term in ("profit", "margin", "profitable")):
        from sales.models import SaleItem

        today = timezone.localdate()
        start = today.replace(day=1)
        if "last month" in question.lower() or "previous month" in question.lower():
            end = start - timedelta(days=1)
            start = end.replace(day=1)
        else:
            end = today
        missing_costs = SaleItem.objects.filter(
            sale__business=business,
            sale__order_status="COMPLETED",
            sale__sale_date__date__gte=start,
            sale__sale_date__date__lte=end,
            cost_price__lte=0,
        ).exists()
        if missing_costs:
            answer = _(
                "I cannot calculate gross profit reliably because some sale items have no cost price. "
                "Add the missing cost prices, then ask again."
            )

    today = timezone.localdate()
    answer_period_start = today.replace(day=1)
    answer_period_end = today
    lowered_question = question.lower()
    if "last month" in lowered_question or "previous month" in lowered_question:
        answer_period_end = answer_period_start - timedelta(days=1)
        answer_period_start = answer_period_end.replace(day=1)
    elif "last 7 days" in lowered_question or "past 7 days" in lowered_question:
        answer_period_start = today - timedelta(days=6)
    elif "last week" in lowered_question or "previous week" in lowered_question:
        answer_period_end = today - timedelta(days=today.weekday() + 1)
        answer_period_start = answer_period_end - timedelta(days=6)
    elif "this week" in lowered_question or "week to date" in lowered_question:
        answer_period_start = today - timedelta(days=today.weekday())
    elif "yesterday" in lowered_question:
        answer_period_start = answer_period_end = today - timedelta(days=1)
    elif "today" in lowered_question:
        answer_period_start = answer_period_end = today
    elif "last 30 days" in lowered_question or "past 30 days" in lowered_question:
        answer_period_start = today - timedelta(days=29)

    topic = "sales"
    report_url = (
        reverse("ai_engine:assistant_data")
        + f"?start={answer_period_start.isoformat()}&end={answer_period_end.isoformat()}"
    )
    data_used = _("completed sales and entered expenses")
    if any(term in lowered_question for term in ("stock", "inventory", "reorder")):
        data_used = _("current product stock and reorder levels")
        topic = "stock"
    elif any(term in lowered_question for term in ("profit", "margin")):
        data_used = _("completed sales and recorded sale-item costs")
        topic = "profit"
    elif any(term in lowered_question for term in ("expense", "spending", "costs")):
        data_used = _("entered expenses")
        topic = "expenses"
    if any(term in lowered_question for term in ("top", "best", "sold the most", "products", "best seller")):
        data_used = _("completed sale items by product")
        topic = "products"
    if topic != "sales":
        report_url += f"&topic={topic}"
    return JsonResponse({
        "answer": answer,
        "based_on": {
            "period": f"{answer_period_start:%d %b %Y}–{answer_period_end:%d %b %Y}",
            "data": data_used,
            "report_url": report_url,
        },
    })


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ACCOUNTANT"])
@require_GET
def insight_data_view(request, insight_id):
    insight = get_object_or_404(
        AIInsight, id=insight_id, business=request.user.business,
    )
    if request.user.role == "ACCOUNTANT" and insight.insight_type not in {"SALES", "EXPENSE"}:
        return JsonResponse({"error": _("This insight is not available for your role.")}, status=403)
    return JsonResponse({
        "title": insight.title,
        "observation": insight.observation,
        "period_start": insight.period_start.isoformat() if insight.period_start else None,
        "period_end": insight.period_end.isoformat() if insight.period_end else None,
        "transaction_count": insight.transaction_count,
        "metadata": insight.metadata,
    })


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
@require_GET
def assistant_data_view(request):
    from django.db.models import F, Sum
    from expenses.models import Expense
    from products.models import Product
    from sales.models import Sale, SaleItem

    try:
        period_start = date.fromisoformat(request.GET["start"])
        period_end = date.fromisoformat(request.GET["end"])
    except (KeyError, ValueError):
        return JsonResponse({"error": _("A valid start and end date are required.")}, status=400)
    if period_start > period_end or (period_end - period_start).days > 366:
        return JsonResponse({"error": _("Choose a valid period of no more than one year.")}, status=400)
    sales = Sale.objects.filter(
        business=request.user.business,
        order_status="COMPLETED",
        sale_date__date__gte=period_start,
        sale_date__date__lte=period_end,
    )

    def format_money(value):
        return f"KES {value or 0:,.2f}"

    report = {
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "completed_sales_total": format_money(sales.aggregate(total=Sum("total"))["total"]),
        "transaction_count": sales.count(),
    }
    topic = request.GET.get("topic", "sales")
    if topic in {"sales", "profit"}:
        report["expenses_total"] = format_money(Expense.objects.filter(
            business=request.user.business,
            expense_date__gte=period_start,
            expense_date__lte=period_end,
        ).aggregate(total=Sum("amount"))["total"])
    if topic == "profit":
        items = SaleItem.objects.filter(
            sale__in=sales,
        )
        report["missing_costs"] = items.filter(cost_price__lte=0).count()
        report["recorded_item_costs"] = format_money(items.aggregate(
            total=Sum(F("quantity") * F("cost_price")),
        )["total"])
    elif topic == "expenses":
        expenses = Expense.objects.filter(
            business=request.user.business,
            expense_date__gte=period_start,
            expense_date__lte=period_end,
        )
        report["expenses_total"] = format_money(expenses.aggregate(total=Sum("amount"))["total"])
        report["expense_count"] = expenses.count()
    elif topic == "stock":
        products = Product.objects.filter(business=request.user.business, is_active=True)
        report["active_product_count"] = products.count()
        report["products_at_or_below_reorder"] = products.filter(
            current_stock__lte=F("reorder_level"),
        ).count()
    elif topic == "products":
        report["top_products"] = list(SaleItem.objects.filter(
            sale__in=sales,
        ).values("product_name").annotate(
            units=Sum("quantity"), revenue=Sum("total"),
        ).order_by("-revenue", "product_name")[:5])
    return JsonResponse(report)


@login_required
@business_required
@require_POST
def recommendation_status(request, rec_id, status):
    rec = get_object_or_404(AIRecommendation, id=rec_id, business=request.user.business)
    if request.user.role not in {"OWNER", "MANAGER", "ACCOUNTANT"} and not request.user.is_superuser:
        return redirect("ai_engine:home")
    if request.user.role == "ACCOUNTANT" and rec.category not in {"Sales", "Expense", "Money", "Financial"}:
        return redirect("ai_engine:home")
    if status in dict(AIRecommendation.STATUS):
        if rec.action_key and status == "DISMISSED":
            rejection_reason = request.POST.get("reason", "").strip()
            if not rejection_reason:
                messages.error(request, "Provide a reason when dismissing an Autopilot suggestion.")
                return redirect("ai_engine:home")
            rec.outcome_note = rejection_reason[:1000]
        rec.status = status
        update_fields = ["status", "updated_at"]
        if status == "ACCEPTED" and not rec.accepted_at:
            rec.accepted_at = timezone.now()
            update_fields.append("accepted_at")
        if status == "DISMISSED" and rec.accepted_at:
            rec.accepted_at = None
            update_fields.append("accepted_at")
        if rec.action_key and status == "DISMISSED":
            update_fields.append("outcome_note")
        rec.save(update_fields=update_fields)
        messages.success(request, "Recommendation updated.")
    return redirect("ai_engine:home")


@login_required
@business_required
@require_POST
def insight_feedback_view(request, insight_id, action):
    insight = get_object_or_404(AIInsight, id=insight_id, business=request.user.business)
    if request.user.role not in {"OWNER", "MANAGER", "ACCOUNTANT"} and not request.user.is_superuser:
        return redirect("ai_engine:home")
    if request.user.role == "ACCOUNTANT" and insight.insight_type not in {"SALES", "EXPENSE"}:
        return redirect("ai_engine:home")
    if action not in {"ACCEPTED", "DISMISSED", "EDITED"}:
        return redirect("ai_engine:home")
    note = request.POST.get("note", "").strip()
    reason = request.POST.get("reason", "").strip()
    if action == "DISMISSED":
        allowed_reasons = {"not_relevant", "already_done", "incorrect", "wrong_data", "other"}
        if reason not in allowed_reasons:
            messages.error(request, _("Choose a reason before dismissing this insight."))
            return redirect("ai_engine:home")
        if reason == "other" and not note:
            messages.error(request, _("Add a short note for the other reason."))
            return redirect("ai_engine:home")
        note = f"{reason}: {note}" if note else reason
    AIInsightFeedback.objects.create(
        insight=insight,
        business=request.user.business,
        user=request.user,
        action=action,
        model_version=insight.source_model,
        note=note,
    )
    if action == "ACCEPTED":
        insight.status = "actioned"
        insight.save(update_fields=["status"])
        suggestion = insight.recommendation or "Review this insight and take the suggested action."
        AIRecommendation.objects.update_or_create(
            business=request.user.business,
            related_insight=insight,
            defaults={
                "category": insight.insight_type.title(),
                "title": insight.title,
                "suggestion": suggestion,
                "priority": "HIGH" if insight.severity_score >= 0.8 else "MEDIUM",
                "status": "ACCEPTED",
                "due_date": timezone.localdate() + timedelta(days=3),
                "owner": request.user,
            },
        )
    elif action == "DISMISSED":
        insight.status = "dismissed"
        insight.dismissed_reason = reason
        insight.dismissed_at = timezone.now()
        insight.save(update_fields=["status", "dismissed_reason", "dismissed_at"])
    else:
        insight.mark_feedback("active")
    messages.success(request, "Insight feedback recorded.")
    return redirect("ai_engine:home")


@login_required
@business_required
@require_POST
def insight_remind_view(request, insight_id):
    insight = get_object_or_404(AIInsight, id=insight_id, business=request.user.business)
    if request.user.role not in {"OWNER", "MANAGER", "ACCOUNTANT"}:
        return redirect("ai_engine:home")
    if request.user.role == "ACCOUNTANT" and insight.insight_type not in {"SALES", "EXPENSE"}:
        return redirect("ai_engine:home")
    insight.remind_at = timezone.now() + timedelta(days=1)
    insight.save(update_fields=["remind_at"])
    messages.success(request, "We'll remind you about this insight tomorrow.")
    return redirect("ai_engine:home")


@login_required
@business_required
@require_POST
def insight_status_view(request, insight_id, status):
    insight = get_object_or_404(AIInsight, id=insight_id, business=request.user.business)
    if request.user.role not in {"OWNER", "MANAGER", "ACCOUNTANT"}:
        return redirect("ai_engine:home")
    if request.user.role == "ACCOUNTANT" and insight.insight_type not in {"SALES", "EXPENSE"}:
        return redirect("ai_engine:home")
    target_status = {"READ": "read", "NEW": "active"}.get(status.upper())
    if not target_status:
        return redirect("ai_engine:home")
    insight.status = target_status
    insight.save(update_fields=["status"])
    if status.upper() == "READ":
        AIInsightFeedback.objects.create(
            insight=insight,
            business=request.user.business,
            user=request.user,
            action="READ",
            model_version=insight.source_model,
        )
    messages.success(request, "Insight status updated.")
    return redirect("ai_engine:home")


@login_required
@business_required
@require_POST
def insight_undo_dismiss_view(request, insight_id):
    insight = get_object_or_404(AIInsight, id=insight_id, business=request.user.business)
    if request.user.role not in {"OWNER", "MANAGER", "ACCOUNTANT"}:
        return redirect("ai_engine:home")
    if request.user.role == "ACCOUNTANT" and insight.insight_type not in {"SALES", "EXPENSE"}:
        return redirect("ai_engine:home")
    insight.status = "active"
    insight.dismissed_reason = ""
    insight.dismissed_at = None
    insight.save(update_fields=["status", "dismissed_reason", "dismissed_at"])
    AIInsightFeedback.objects.create(
        insight=insight,
        business=request.user.business,
        user=request.user,
        action="UNDONE",
        model_version=insight.source_model,
        note="Dismissal undone",
    )
    messages.success(request, "Dismissal undone.")
    return redirect("ai_engine:home")


@login_required
@business_required
@require_POST
def recommendation_outcome_view(request, rec_id):
    rec = get_object_or_404(AIRecommendation, id=rec_id, business=request.user.business)
    if request.user.role not in {"OWNER", "MANAGER", "ACCOUNTANT"}:
        return redirect("ai_engine:home")
    if request.user.role == "ACCOUNTANT" and rec.category not in {"Sales", "Expense", "Money", "Financial"}:
        return redirect("ai_engine:home")
    outcome = request.POST.get("outcome", "").upper()
    if outcome not in {"YES", "NO", "NOT_SURE"}:
        messages.error(request, "Choose whether this action helped.")
        return redirect("ai_engine:home")
    rec.outcome = outcome
    rec.outcome_note = request.POST.get("note", "").strip()
    rec.save(update_fields=["outcome", "outcome_note", "updated_at"])
    messages.success(request, "Outcome recorded.")
    return redirect("ai_engine:home")
