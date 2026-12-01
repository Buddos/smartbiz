from django.utils.translation import gettext as _


INSIGHT_TEMPLATES = {
    "sales_trend_observation": _(
        "Completed sales were {current} over {period}, compared with {previous} in the prior 30 days ({change:+.1f}%)."
    ),
    "sales_trend_interpretation": _(
        "Sales moved {direction}. This is a comparison of recorded totals, not a guarantee of future sales."
    ),
    "sales_trend_recommendation": _(
        "Review the products and transactions behind this change, then monitor the next period."
    ),
    "daily_observation": _(
        "The latest complete day had {latest} in completed sales, compared with a 30-day daily average of {average}."
    ),
    "daily_interpretation": _(
        "This day was outside the usual range in the recorded data. Check for one-time events before acting."
    ),
    "daily_recommendation": _(
        "Review that day's products and transactions to understand the change."
    ),
    "stock_observation": _(
        "Current stock is {stock} units; the reorder level is {reorder}. About {days} days of stock remain based on recent sales."
    ),
    "stock_interpretation": _(
        "Stock is at or below the reorder level. Confirm supplier lead time before ordering."
    ),
    "stock_recommendation": _(
        "Review recent sales and supplier lead time for {product} before restocking."
    ),
    "slow_observation": _(
        "No units of {product} were recorded in the last 30 days; {stock} remain in stock."
    ),
    "slow_interpretation": _(
        "Demand may have changed. Check pricing and recent sales before buying more."
    ),
    "slow_recommendation": _(
        "Review demand and consider a promotion before increasing stock."
    ),
    "top_product_observation": _(
        "{product} had the most recorded sales value over {period}, with {units} units sold and {revenue} in sales."
    ),
    "top_product_interpretation": _(
        "This product had the highest recorded sales value in this period. It may not stay the top seller."
    ),
    "top_product_recommendation": _(
        "Check stock against recent sales before placing another order."
    ),
    "expense_observation": _(
        "Recorded expenses were {current} over the last 30 days, compared with {previous} in the 30 days before that ({change:+.1f}%)."
    ),
    "expense_interpretation": _(
        "Totals alone do not show why expenses changed. Check the largest categories."
    ),
    "expense_recommendation": _(
        "Compare the largest expense categories with the prior period."
    ),
    "stock_days_observation": _(
        "Current stock is {stock} units; the reorder level is {reorder}."
    ),
}

METHOD_LABELS = {
    "RULE": (_("Rule"), _("A fixed business rule checks a recorded value against a set limit.")),
    "STAT": (_("Statistics"), _("A comparison with your own recorded history.")),
    "ML": (_("Forecast"), _("A trained model estimates future results from past data.")),
    "AI": (_("Statistics"), _("A summary based on your own recorded business data.")),
}


def insight_text(template_name, **values):
    return INSIGHT_TEMPLATES[template_name].format(**values)


def method_label(source):
    return METHOD_LABELS.get(source, METHOD_LABELS["RULE"])


def confidence_details(insight):
    limitations = insight.limitations.splitlines() if insight.limitations else []
    count = insight.transaction_count
    coverage_days = (insight.metadata or {}).get("sales_days_covered")

    if insight.confidence < 0.5:
        label = _("Low")
    elif insight.confidence < 0.75:
        label = _("Medium")
    else:
        label = _("High")

    if coverage_days is not None and coverage_days < 14:
        reason = _("only %(days)s days of sales history") % {"days": coverage_days}
    elif count < 5:
        reason = _("only %(count)s transactions were used") % {"count": count}
    elif limitations:
        reason = limitations[0].rstrip(".").lower()
    else:
        reason = _("enough records were available for this comparison")

    return {
        "label": label,
        "reason": _("%(label)s: %(reason)s.") % {"label": label, "reason": reason},
        "limitations": limitations or [_("Figures use records saved in SmartBiz; unrecorded activity is not included.")],
    }
