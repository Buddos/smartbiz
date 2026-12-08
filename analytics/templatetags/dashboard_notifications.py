from django import template
from django.core.cache import cache
from django.middleware.csrf import get_token
from django.urls import reverse

from analytics.notification_service import (
    dashboard_notification_items,
    notification_cache_key,
    notification_read_tracking_available,
)


register = template.Library()


@register.inclusion_tag("partials/_dashboard_notifications.html", takes_context=True)
def dashboard_notifications(context):
    request = context.get("request")
    user = getattr(request, "user", None)
    business = getattr(user, "business", None)
    if not user or not user.is_authenticated or not business:
        return {
            "items": [],
            "unread_count": 0,
            "can_view_inventory_alerts": False,
            "can_view_ai_insights": False,
        }

    get_token(request)
    can_view_inventory_alerts = user.is_superuser or (
        user.role in {"OWNER", "MANAGER"} and user.has_permission("manage_inventory")
    )
    can_view_ai_insights = user.is_superuser or user.role in {"OWNER", "MANAGER", "ACCOUNTANT"}

    cache_key = notification_cache_key(user, business)
    cached_payload = cache.get(cache_key)
    if cached_payload is not None:
        return cached_payload

    read_tracking_available = notification_read_tracking_available()
    items = dashboard_notification_items(
        user,
        business,
        read_tracking_available=read_tracking_available,
    )

    payload = {
        "items": items,
        "unread_count": len(items),
        "read_tracking_available": read_tracking_available,
        "can_view_inventory_alerts": can_view_inventory_alerts,
        "can_view_ai_insights": can_view_ai_insights,
        "mark_all_read_url": reverse("analytics:notifications_mark_all_read"),
    }
    cache.set(cache_key, payload, 45)
    return payload
