from datetime import date

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import render
from django.utils import timezone

from accounts.decorators import business_required, role_required

from .autopilot_value import (
    autopilot_value_pdf,
    build_autopilot_value_report,
    log_autopilot_value_export,
)


VALUE_REPORT_ROLES = ["OWNER", "MANAGER"]


def _report_period(request):
    today = timezone.localdate()
    try:
        start = date.fromisoformat(request.GET["start"]) if request.GET.get("start") else today.replace(day=1)
        end = date.fromisoformat(request.GET["end"]) if request.GET.get("end") else today
    except (TypeError, ValueError):
        raise ValueError("Choose valid report dates.") from None
    if start > end:
        raise ValueError("The start date must be on or before the end date.")
    return start, end


@login_required
@business_required
@role_required(VALUE_REPORT_ROLES)
def autopilot_value_report_view(request):
    try:
        start, end = _report_period(request)
    except ValueError as error:
        return HttpResponseBadRequest(str(error))
    report = build_autopilot_value_report(request.user.business, start, end)
    return render(request, "reports/autopilot_value.html", {
        "report": report,
        "title": "SmartBiz monthly value report",
    })


@login_required
@business_required
@role_required(VALUE_REPORT_ROLES)
def autopilot_value_report_pdf_view(request):
    try:
        start, end = _report_period(request)
    except ValueError as error:
        return HttpResponseBadRequest(str(error))
    report = build_autopilot_value_report(request.user.business, start, end)
    content = autopilot_value_pdf(report)
    filename = log_autopilot_value_export(request, report, content)
    response = HttpResponse(content, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
