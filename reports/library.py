import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.decorators import business_required, role_required
from analytics.models import ExportLog
from businesses.models import BusinessBranch

from .models import Report
from .services import REPORTS, REPORTS_BY_KEY, REPORT_GROUPS, build_report_data


REPORT_ACCESS_ROLES = ["OWNER", "MANAGER", "ACCOUNTANT"]
PERIOD_CHOICES = (
    ("today", "Today"),
    ("last7", "Last 7 days"),
    ("last30", "Last 30 days"),
    ("this_month", "This month"),
    ("last_month", "Last month"),
    ("custom", "Custom dates"),
)
EXPORT_MODULES = {
    "SALES": "SALES",
    "PRODUCTS": "PRODUCTS",
    "INVENTORY": "INVENTORY",
    "CUSTOMERS": "CUSTOMERS",
    "EXPENSES": "EXPENSES",
    "FINANCIAL": "FINANCIAL",
    "PERFORMANCE": "FINANCIAL",
}


def _parse_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        try:
            return datetime.strptime(value.replace("Sept.", "Sep."), "%b. %d, %Y").date()
        except (AttributeError, TypeError, ValueError):
            raise ValueError("Choose valid report dates.") from None


def _filters(params, business):
    today = timezone.localdate()
    period = params.get("period", "")
    raw_start = params.get("start")
    raw_end = params.get("end")
    if not period and (raw_start or raw_end):
        period = "custom"
    if period == "today":
        start = end = today
    elif period == "last7":
        start, end = today - timedelta(days=6), today
    elif period == "last30" or not period:
        start, end = today - timedelta(days=29), today
        period = "last30"
    elif period == "this_month":
        start, end = today.replace(day=1), today
    elif period == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
    elif period == "custom":
        if not raw_start or not raw_end:
            raise ValueError("Select both a start date and an end date.")
        start, end = _parse_date(raw_start), _parse_date(raw_end)
    else:
        raise ValueError("Choose a valid report date preset.")
    if start > end:
        raise ValueError("The start date must be on or before the end date.")

    branch_id = params.get("branch", "")
    branch = None
    if branch_id:
        try:
            branch = BusinessBranch.objects.get(
                pk=branch_id,
                business=business,
                is_active=True,
            )
        except (BusinessBranch.DoesNotExist, ValidationError, ValueError):
            raise ValueError("Choose a branch belonging to your business.") from None
    compare = params.get("compare", "1") in {"1", "true", "on"}
    return {
        "period": period,
        "start": start,
        "end": end,
        "branch": branch,
        "branch_id": str(branch.pk) if branch else "",
        "compare": compare,
    }


def _with_comparison(report_data, business, report_key, filters):
    if not filters["compare"]:
        return
    duration = (filters["end"] - filters["start"]).days + 1
    previous_end = filters["start"] - timedelta(days=1)
    previous_start = previous_end - timedelta(days=duration - 1)
    previous = build_report_data(
        business,
        report_key,
        previous_start,
        previous_end,
        branch=filters["branch"],
    )
    for current, prior in zip(report_data["summary_cards"], previous["summary_cards"]):
        current_value = current["value"]
        previous_value = prior["value"]
        current["previous_value"] = previous_value
        current["change_percent"] = (
            (current_value - previous_value) / abs(previous_value) * 100
            if isinstance(current_value, (int, float, Decimal))
            and isinstance(previous_value, (int, float, Decimal))
            and previous_value
            else None
        )


def _filter_url(report_key, filters):
    query = {
        "period": filters["period"],
        "start": filters["start"].isoformat(),
        "end": filters["end"].isoformat(),
        "branch": filters["branch_id"],
        "compare": "1" if filters["compare"] else "0",
    }
    return f"{reverse('reports:run', kwargs={'report_key': report_key})}?{urlencode(query)}"


def _run_context(request, report_key, filters):
    definition = REPORTS_BY_KEY[report_key]
    branches = BusinessBranch.objects.filter(
        business=request.user.business,
        is_active=True,
    )
    report_data = build_report_data(
        request.user.business,
        report_key,
        filters["start"],
        filters["end"],
        branch=filters["branch"],
    )
    _with_comparison(report_data, request.user.business, report_key, filters)
    generated_at = timezone.localtime()
    return {
        "title": definition["title"],
        "report_definition": definition,
        "report_data": report_data,
        "start": filters["start"],
        "end": filters["end"],
        "period": filters["period"],
        "period_choices": PERIOD_CHOICES,
        "branches": branches,
        "selected_branch": filters["branch"],
        "branch_id": filters["branch_id"],
        "compare": filters["compare"],
        "generated_by": request.user.get_full_name() or request.user.email,
        "generated_at": generated_at,
        "data_up_to": timezone.localdate(),
        "export_query": urlencode({
            "period": filters["period"],
            "start": filters["start"].isoformat(),
            "end": filters["end"].isoformat(),
            "branch": filters["branch_id"],
            "compare": "1" if filters["compare"] else "0",
        }),
        "saved_filter_url": _filter_url(report_key, filters),
        "report_key": report_key,
        "user_business": request.user.business,
    }


@login_required
@business_required
@role_required(REPORT_ACCESS_ROLES)
def report_library_view(request):
    try:
        filters = _filters(request.GET, request.user.business)
    except ValueError as error:
        return HttpResponseBadRequest(str(error))
    saved_filters = Report.objects.filter(
        business=request.user.business,
        summary__saved_filter=True,
    ).order_by("-created_at")
    for saved in saved_filters:
        report_key = saved.summary.get("report_key")
        query = urlencode({
            "period": saved.summary.get("period", "custom"),
            "start": saved.period_start.isoformat(),
            "end": saved.period_end.isoformat(),
            "branch": saved.summary.get("branch_id", ""),
            "compare": "1" if saved.summary.get("compare") else "0",
        })
        saved.report_url = (
            f"{reverse('reports:run', kwargs={'report_key': report_key})}?{query}"
            if report_key in REPORTS_BY_KEY else ""
        )
    recent_reports = Report.objects.filter(
        business=request.user.business,
    ).exclude(summary__saved_filter=True).select_related("created_by")[:10]
    return render(request, "reports/list.html", {
        "title": "Reports",
        "report_groups": REPORT_GROUPS,
        "report_cards": REPORTS,
        "saved_filters": saved_filters,
        "recent_reports": recent_reports,
        "start": filters["start"],
        "end": filters["end"],
    })


@login_required
@business_required
@role_required(REPORT_ACCESS_ROLES)
def report_run_view(request, report_key):
    if report_key not in REPORTS_BY_KEY:
        return HttpResponseBadRequest("Choose a report from the report library.")
    try:
        filters = _filters(request.GET, request.user.business)
    except ValueError as error:
        return HttpResponseBadRequest(str(error))
    context = _run_context(request, report_key, filters)
    return render(request, "reports/detail.html", context)


@login_required
@business_required
@role_required(REPORT_ACCESS_ROLES)
@require_POST
def save_report_filter_view(request):
    report_key = request.POST.get("report_key", "")
    if report_key not in REPORTS_BY_KEY:
        return HttpResponseBadRequest("Choose a report from the report library.")
    try:
        filters = _filters(request.POST, request.user.business)
    except ValueError as error:
        return HttpResponseBadRequest(str(error))
    definition = REPORTS_BY_KEY[report_key]
    title = request.POST.get("name", "").strip() or definition["title"]
    Report.objects.create(
        business=request.user.business,
        report_type=definition["report_type"],
        title=title[:200],
        period_start=filters["start"],
        period_end=filters["end"],
        summary={
            "saved_filter": True,
            "report_key": report_key,
            "period": filters["period"],
            "branch_id": filters["branch_id"],
            "compare": filters["compare"],
        },
        created_by=request.user,
    )
    messages.success(request, f"Saved filter for {definition['title']}.")
    return redirect(_filter_url(report_key, filters))


def _safe_spreadsheet_value(value):
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _export_rows(report_data):
    return [
        [column for column in report_data["columns"]],
        *[
            [_safe_spreadsheet_value(value) for value in row["cells"]]
            for row in report_data["rows"]
        ],
    ]


def _csv_content(context):
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow([context["title"]])
    writer.writerow(["Period", context["start"].isoformat(), context["end"].isoformat()])
    if context["selected_branch"]:
        writer.writerow(["Branch", context["selected_branch"].name])
    for card in context["report_data"]["summary_cards"]:
        writer.writerow([card["label"], card["value"] if card["value"] is not None else "Not available"])
    writer.writerow([])
    writer.writerows(_export_rows(context["report_data"]))
    return output.getvalue().encode("utf-8-sig")


def _excel_content(context):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = context["title"][:31]
    sheet.append([context["title"]])
    sheet.append(["Period", context["start"].isoformat(), context["end"].isoformat()])
    if context["selected_branch"]:
        sheet.append(["Branch", context["selected_branch"].name])
    for card in context["report_data"]["summary_cards"]:
        sheet.append([card["label"], card["value"] if card["value"] is not None else "Not available"])
    sheet.append([])
    header_row = sheet.max_row + 1
    for row in _export_rows(context["report_data"]):
        sheet.append(row)
    for cell in sheet[header_row]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="0F6E56")
    sheet.freeze_panes = f"B{header_row + 1}"
    sheet.auto_filter.ref = f"A{header_row}:{chr(64 + len(context['report_data']['columns']))}{sheet.max_row}"
    for column in sheet.columns:
        letter = column[0].column_letter
        width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 36)
        sheet.column_dimensions[letter].width = width
        for cell in column:
            cell.alignment = Alignment(vertical="top")
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _pdf_content(context):
    from html import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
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
        title=context["title"],
        author=context["generated_by"],
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="ReportCell", parent=styles["BodyText"], fontSize=7, leading=9))
    styles.add(ParagraphStyle(name="ReportHead", parent=styles["BodyText"], fontSize=8, leading=10, textColor=colors.white))
    story = [
        Paragraph(f"<b>{escape(context['title'])}</b>", styles["Title"]),
        Paragraph(
            f"Period: {context['start']:%d %b %Y} to {context['end']:%d %b %Y}"
            + (f" | Branch: {escape(context['selected_branch'].name)}" if context["selected_branch"] else ""),
            styles["Normal"],
        ),
        Spacer(1, 5 * mm),
    ]
    summary_rows = [[card["label"], "Not available" if card["value"] is None else str(card["value"])] for card in context["report_data"]["summary_cards"]]
    if summary_rows:
        summary_table = Table(summary_rows, colWidths=[55 * mm, 40 * mm])
        summary_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eff6f2")),
            ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#173b31")),
            ("GRID", (0, 0), (-1, -1), .35, colors.HexColor("#dce5df")),
            ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("PADDING", (0, 0), (-1, -1), 5),
        ]))
        story.extend([summary_table, Spacer(1, 5 * mm)])

    headers = [Paragraph(f"<b>{escape(str(column))}</b>", styles["ReportHead"]) for column in context["report_data"]["columns"]]
    table_data = [headers]
    for row in context["report_data"]["rows"]:
        table_data.append([
            Paragraph(escape(str(value if value is not None else "-")), styles["ReportCell"])
            for value in row["cells"]
        ])
    widths = [landscape(A4)[0] * .92 / max(len(headers), 1)] * len(headers)
    report_table = Table(table_data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    report_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f6e56")),
        ("GRID", (0, 0), (-1, -1), .3, colors.HexColor("#dce5df")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f7faf8")]),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([report_table, Spacer(1, 4 * mm)])
    story.append(Paragraph(
        f"Generated by {escape(context['generated_by'])} | {timezone.localtime():%d %b %Y %H:%M} | Data up to {context['data_up_to']:%d %b %Y}",
        styles["ReportCell"],
    ))
    document.build(story)
    return output.getvalue()


@login_required
@business_required
@role_required(REPORT_ACCESS_ROLES)
def report_export_view(request, report_key):
    if report_key not in REPORTS_BY_KEY:
        return HttpResponseBadRequest("Choose a report from the report library.")
    try:
        filters = _filters(request.GET, request.user.business)
    except ValueError as error:
        return HttpResponseBadRequest(str(error))
    context = _run_context(request, report_key, filters)
    export_format = request.GET.get("format", "csv").lower()
    formats = {
        "csv": ("CSV", "text/csv", _csv_content),
        "excel": (
            "EXCEL",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            _excel_content,
        ),
        "pdf": ("PDF", "application/pdf", _pdf_content),
    }
    if export_format not in formats:
        return HttpResponseBadRequest("Choose CSV, Excel or PDF export.")
    export_type, content_type, build_content = formats[export_format]
    content = build_content(context)
    filename = f"{report_key}_{filters['start']}_{filters['end']}.{ 'xlsx' if export_format == 'excel' else export_format }"
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    ExportLog.objects.create(
        business=request.user.business,
        user=request.user,
        export_type=export_type,
        module=EXPORT_MODULES[context["report_definition"]["report_type"]],
        file_name=filename,
        file_size=len(content),
        parameters={"report_key": report_key, "format": export_format},
        filters={
            "branch_id": filters["branch_id"],
            "compare": filters["compare"],
            "period": filters["period"],
        },
        date_range={
            "start": filters["start"].isoformat(),
            "end": filters["end"].isoformat(),
        },
        completed_at=timezone.now(),
    )
    return response


@login_required
@business_required
@role_required(REPORT_ACCESS_ROLES)
def report_record_detail_view(request, report_id):
    report = get_object_or_404(Report, id=report_id, business=request.user.business)
    if report.summary.get("saved_filter"):
        report_key = report.summary.get("report_key")
        if report_key not in REPORTS_BY_KEY:
            return HttpResponseBadRequest("This saved filter refers to an unavailable report.")
        query = urlencode({
            "period": report.summary.get("period", "custom"),
            "start": report.period_start.isoformat(),
            "end": report.period_end.isoformat(),
            "branch": report.summary.get("branch_id", ""),
            "compare": "1" if report.summary.get("compare") else "0",
        })
        return redirect(
            f"{reverse('reports:run', kwargs={'report_key': report_key})}?{query}"
        )
    return render(request, "reports/detail.html", {
        "title": report.title,
        "report": report,
        "generated_by": report.created_by.get_full_name() if report.created_by else "Unknown",
        "generated_at": report.created_at,
        "data_up_to": report.period_end,
    })
