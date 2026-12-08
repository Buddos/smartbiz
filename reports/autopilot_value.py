from decimal import Decimal, InvalidOperation
from io import BytesIO

from django.db.models import Sum
from django.http import HttpResponse
from django.utils import timezone

from ai_engine.models import AIRecommendation, EngineActivity
from analytics.models import ExportLog


def _decimal(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def _range_sum(recommendations, key):
    low = Decimal("0")
    high = Decimal("0")
    count = 0
    for recommendation in recommendations:
        value_range = (recommendation.impact_estimate or {}).get(key, {})
        if not isinstance(value_range, dict):
            continue
        try:
            row_low = Decimal(str(value_range["low"]))
            row_high = Decimal(str(value_range["high"]))
        except (KeyError, InvalidOperation, TypeError, ValueError):
            continue
        if row_low < 0 or row_high < row_low:
            continue
        low += row_low
        high += row_high
        count += 1
    return low, high, count


def build_autopilot_value_report(business, start, end):
    activities = EngineActivity.objects.filter(
        business=business,
        status="EXECUTED",
        created_at__date__range=(start, end),
    )
    totals = activities.aggregate(minutes=Sum("minutes_saved"))
    minutes = totals["minutes"] or 0
    activity_rows = list(activities.only("action_key", "measured_impact", "before_snapshot"))
    matched_count = 0
    matched_amount = Decimal("0")
    for activity in activity_rows:
        if activity.action_key != "payments.match_unmatched_mpesa":
            continue
        measured = activity.measured_impact or {}
        matched_count += 1
        matched_amount += _decimal(measured.get("matched_amount"))

    accepted_prices = AIRecommendation.objects.filter(
        business=business,
        action_key="profit.pricing_guidance",
        status__in=["ACCEPTED", "DONE"],
        accepted_at__date__range=(start, end),
    )
    price_low, price_high, price_estimates = _range_sum(
        accepted_prices,
        "monthly_profit_kes",
    )
    measured_price_delta = Decimal("0")
    measured_price_count = 0
    for recommendation in accepted_prices:
        measurements = recommendation.outcome_measurements or {}
        result = measurements.get("30") or measurements.get("14") or {}
        actual = result.get("actual_metrics", {})
        if "gross_profit_before" not in actual or "gross_profit_after" not in actual:
            continue
        measured_price_delta += (
            _decimal(actual["gross_profit_after"]) - _decimal(actual["gross_profit_before"])
        )
        measured_price_count += 1

    clearance_recommendations = AIRecommendation.objects.filter(
        business=business,
        action_key="inventory.clearance_proposal",
        created_at__date__range=(start, end),
    )
    clearance_cash_low, clearance_cash_high, clearance_count = _range_sum(
        clearance_recommendations,
        "cash_release_kes",
    )
    clearance_margin_low, clearance_margin_high, _ = _range_sum(
        clearance_recommendations,
        "margin_given_up_kes",
    )
    clearance_discounts = []
    for recommendation in clearance_recommendations:
        item = recommendation.plan_items.filter(business=business).order_by("-created_at").first()
        if not item:
            continue
        try:
            discount = Decimal(str(item.preview["discount_percent"]))
        except (KeyError, InvalidOperation, TypeError, ValueError):
            continue
        clearance_discounts.append(discount)
    if clearance_discounts:
        discount_text = (
            f"{min(clearance_discounts):.1f}%–{max(clearance_discounts):.1f}% proposed"
        )
    else:
        discount_text = "No recorded clearance proposal"

    rows = [
        {
            "metric": "Time saved",
            "expected": f"{minutes} minutes ({Decimal(minutes) / 60:.2f} hours estimated)",
            "measured": "Estimated from registered action time; not directly timed.",
            "caveat": "Minutes saved are the action registry's estimate, not a stopwatch measurement.",
        },
        {
            "metric": "Stockout days avoided",
            "expected": "Not recorded as a forecast measure",
            "measured": "Not yet measurable",
            "caveat": "The ledger records stock checks and recommendations, but not verified prevented stockout days.",
        },
        {
            "metric": "Debts recovered after reminders",
            "expected": "Reminder preparations are recorded; expected recovery is not estimated",
            "measured": "Not yet measurable",
            "caveat": "The platform records prepared reminders, not customer message delivery or subsequent payment attribution.",
        },
        {
            "metric": "Accepted price changes",
            "expected": (
                f"KES {price_low:,.0f}–{price_high:,.0f} monthly estimated"
                if price_estimates else "No accepted price estimate in this period"
            ),
            "measured": (
                f"KES {measured_price_delta:,.2f} gross-profit change across "
                f"{measured_price_count} measured recommendation(s)"
                if measured_price_count else "No completed 14/30-day outcome measurement yet"
            ),
            "caveat": "Measured before/after gross profit is based on recorded sales; control-group unit comparisons are separate and do not prove causation.",
        },
        {
            "metric": "Clearance discounts and cash released",
            "expected": (
                f"KES {clearance_cash_low:,.0f}–{clearance_cash_high:,.0f} cash-release range; "
                f"KES {clearance_margin_low:,.0f}–{clearance_margin_high:,.0f} margin-given-up range"
                if clearance_count else "No clearance impact range in this period"
            ),
            "measured": f"{discount_text}; cash released is not tracked as a completed clearance sale.",
            "caveat": "Clearance entries are proposals only. SmartBiz does not apply the discount or infer that stock was sold.",
        },
        {
            "metric": "M-Pesa payments matched",
            "expected": f"{matched_count} completed match(es)",
            "measured": f"{matched_count} match(es), KES {matched_amount:,.2f} recorded",
            "caveat": "Amounts come from successful, ledger-recorded payment matches in the selected period.",
        },
    ]
    return {
        "business": business,
        "start": start,
        "end": end,
        "rows": rows,
        "action_count": len(activity_rows),
        "minutes_saved": minutes,
    }


def autopilot_value_pdf(report):
    from html import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    output = BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=landscape(A4),
        rightMargin=12 * mm,
        leftMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        title="SmartBiz monthly value report",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="ValueCell", parent=styles["BodyText"], fontSize=8, leading=10))
    title = Paragraph(
        f"<b>SmartBiz monthly value report — {escape(report['business'].name)}</b>",
        styles["Title"],
    )
    period = Paragraph(
        f"Period: {report['start']:%d %b %Y} to {report['end']:%d %b %Y}",
        styles["Normal"],
    )
    table_data = [[
        Paragraph("<b>Measure</b>", styles["ValueCell"]),
        Paragraph("<b>Expected</b>", styles["ValueCell"]),
        Paragraph("<b>Measured</b>", styles["ValueCell"]),
        Paragraph("<b>Caveat</b>", styles["ValueCell"]),
    ]]
    for row in report["rows"]:
        table_data.append([
            Paragraph(escape(row[key]), styles["ValueCell"])
            for key in ("metric", "expected", "measured", "caveat")
        ])
    table = Table(table_data, colWidths=[38 * mm, 67 * mm, 67 * mm, 90 * mm], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f6e56")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#dce5df")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f7faf8")]),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    document.build([title, period, Spacer(1, 6 * mm), table])
    return output.getvalue()


def log_autopilot_value_export(request, report, content):
    filename = f"smartbiz_monthly_value_{report['start']}_{report['end']}.pdf"
    ExportLog.objects.create(
        business=request.user.business,
        user=request.user,
        export_type="PDF",
        module="FINANCIAL",
        file_name=filename,
        file_size=len(content),
        parameters={"report": "autopilot-monthly-value"},
        date_range={
            "start": report["start"].isoformat(),
            "end": report["end"].isoformat(),
        },
        completed_at=timezone.now(),
    )
    return filename
