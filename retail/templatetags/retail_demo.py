from django import template

from retail.models import DemoRecord


register = template.Library()


@register.simple_tag(takes_context=True)
def demo_data_state(context):
    request = context.get("request")
    user = getattr(request, "user", None)
    business = getattr(user, "business", None)
    if not user or not user.is_authenticated or not business:
        return {"exists": False, "can_clear": False}
    return {
        "exists": DemoRecord.objects.filter(business=business).exists(),
        "can_clear": user.role == "OWNER",
    }
