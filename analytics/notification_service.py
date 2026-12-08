from django.db import connection
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from ai_engine.models import AIInsight
from inventory.models import InventoryAlert

from .models import BusinessInsight, DashboardNotificationRead


def notification_read_tracking_available():
    return (
        DashboardNotificationRead._meta.db_table
        in connection.introspection.table_names()
    )


def visible_notification_records(user, business):
    records = []
    can_view_insights = user.is_superuser or user.role in {"OWNER", "MANAGER"}
    can_view_ai_insights = user.is_superuser or user.role in {
        "OWNER", "MANAGER", "ACCOUNTANT",
    }
    can_view_inventory_alerts = user.is_superuser or (
        user.role in {"OWNER", "MANAGER"}
        and user.has_permission("manage_inventory")
    )

    if can_view_insights:
        records.extend(
            ("business_insight", insight)
            for insight in BusinessInsight.objects.filter(
                business=business,
                is_dismissed=False,
            ).order_by("-generated_at")
        )

    if can_view_ai_insights:
        ai_insights = AIInsight.objects.filter(
            business=business,
            status="active",
        ).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
        )
        if user.role == "ACCOUNTANT":
            ai_insights = ai_insights.filter(insight_type__in={"SALES", "EXPENSE"})
        records.extend(
            ("ai_insight", insight)
            for insight in ai_insights.order_by("-created_at")
        )

    if can_view_inventory_alerts:
        records.extend(
            ("inventory_alert", alert)
            for alert in InventoryAlert.objects.filter(
                business=business,
                status="ACTIVE",
            ).select_related("product").order_by("-created_at")
        )
    return records


def dashboard_notification_items(user, business, *, read_tracking_available=True):
    reads = set()
    if read_tracking_available:
        reads = set(
            DashboardNotificationRead.objects.filter(
                business=business,
                user=user,
            ).values_list("source_type", "source_id")
        )
    insight_url = reverse("ai_engine:home") + "#insights"
    alert_url = reverse("inventory:alerts")
    items = []

    for source_type, record in visible_notification_records(user, business):
        source_id = record.pk
        if (source_type, source_id) in reads:
            continue
        if source_type == "business_insight":
            title = record.title
            message = record.description
            timestamp = record.generated_at
            icon = "fa-lightbulb"
            url = insight_url
        elif source_type == "ai_insight":
            title = record.title
            message = " ".join(
                part for part in (record.observation, record.interpretation) if part
            )
            timestamp = record.created_at
            icon = "fa-lightbulb"
            url = insight_url
        else:
            title = record.product.name
            message = record.message
            timestamp = record.created_at
            icon = "fa-triangle-exclamation"
            url = alert_url

        items.append({
            "title": title,
            "message": message,
            "timestamp": timestamp,
            "icon": icon,
            "url": url,
            "source_type": source_type,
            "source_id": source_id,
            "mark_read_url": reverse(
                "analytics:notification_mark_read",
                kwargs={"source_type": source_type, "source_id": source_id},
            ),
        })

    return sorted(items, key=lambda item: item["timestamp"], reverse=True)


def notification_cache_key(user, business):
    return (
        f"dash_notif:v2:{business.id}:{user.id}:"
        f"{user.role}:{int(user.is_superuser)}"
    )
