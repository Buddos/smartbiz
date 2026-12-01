from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from accounts.decorators import business_required, role_required
from .models import AIInsight, AIInsightFeedback, AIRecommendation, ForecastResult
from .explanation_text import confidence_details, method_label
from .services import (
    answer_question,
    get_data_quality_flags,
    run_intelligence_pipeline,
    run_sales_forecast,
)


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
def intelligence_home(request):
    business = request.user.business
    insights = AIInsight.objects.filter(
        business=business, status="active",
    ).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
    ).order_by("-score", "-created_at")[:12] if business else []
    recs = AIRecommendation.objects.filter(business=business, status="OPEN").order_by("-created_at")[:12] if business else []
    forecast = ForecastResult.objects.filter(business=business).first() if business else None
    quality = get_data_quality_flags(business) if business else {"warnings": []}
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
        elif insight.severity_score >= 0.5:
            insight.severity_label = _("Medium")
        else:
            insight.severity_label = _("Low")
        insight.data_link = reverse("ai_engine:insight_data", kwargs={"insight_id": insight.id})
        if insight.related_entity_id and insight.insight_type in {"PRODUCT", "INVENTORY"}:
            insight.action_url = reverse("products:detail", kwargs={"product_id": insight.related_entity_id})
            insight.action_label = _("Review product")
        else:
            insight.action_url = reverse("analytics:sales") + "?period=30d"
            insight.action_label = _("Review sales")
    return render(request, "ai_engine/home.html", {
        "insights": insights,
        "recommendations": recs,
        "forecast": forecast,
        "data_quality_warnings": quality["warnings"],
        "title": "Business insights",
    })


@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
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
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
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
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
@require_GET
def insight_data_view(request, insight_id):
    insight = get_object_or_404(
        AIInsight, id=insight_id, business=request.user.business,
    )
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
    if status in dict(AIRecommendation.STATUS):
        rec.status = status
        rec.save(update_fields=["status", "updated_at"])
        messages.success(request, "Recommendation updated.")
    return redirect("ai_engine:home")


@login_required
@business_required
@require_POST
def insight_feedback_view(request, insight_id, action):
    insight = get_object_or_404(AIInsight, id=insight_id, business=request.user.business)
    if action not in {"ACCEPTED", "DISMISSED", "EDITED"}:
        return redirect("ai_engine:home")
    note = request.POST.get("note", "").strip()
    reason = request.POST.get("reason", "").strip()
    if action == "DISMISSED":
        allowed_reasons = {"not_relevant", "already_done", "incorrect", "other"}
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
    insight.mark_feedback("actioned" if action == "ACCEPTED" else "dismissed" if action == "DISMISSED" else "active")
    messages.success(request, "Insight feedback recorded.")
    return redirect("ai_engine:home")
