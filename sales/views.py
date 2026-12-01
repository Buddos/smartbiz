from django.shortcuts import render, redirect, get_object_or_404
from django.template.loader import render_to_string
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.paginator import Paginator
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.forms import UUIDField
from django.http import HttpResponse
from io import BytesIO
from xml.sax.saxutils import escape
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from django.http import JsonResponse, HttpResponse
from django.db import models, transaction
from django.db.models import Q, Sum, Count, Avg, Max
from django.utils import timezone
from django.urls import reverse
from django.contrib.staticfiles import finders
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.csrf import csrf_exempt
import csv
import json
from datetime import datetime, timedelta
from decimal import Decimal

from .models import (
    HardwareQuotation,
    HardwareQuotationItem,
    CustomerMpesaCredit,
    MpesaBusinessSettings,
    MpesaTransaction,
    Sale,
    SaleItem,
    Payment,
    Return,
)
from .forms import (
    BarberSaleItemFormSet,
    HardwareQuotationForm,
    HardwareQuotationItemFormSet,
    SaleForm,
    SaleItemFormSet,
    PaymentForm,
    ReturnForm,
    SaleSearchForm,
)
from products.models import Category, Product
from customers.models import Customer
from accounts.models import User, UserActivity
from inventory.models import InventoryTransaction
from accounts.decorators import business_required, permission_required, role_required
from businesses.capabilities import sale_template_for_business
from businesses.models import BusinessSettings
from barber.models import Appointment
from salon.models import SalonAppointment
from .offline_sales import OfflineSaleError, sync_one_offline_sale
from .mpesa import (
    DarajaError,
    callback_url,
    initiate_stk_push,
    normalize_phone,
    register_c2b_urls,
    test_connection as test_daraja_connection,
)
from .mpesa_services import process_c2b_confirmation, process_stk_callback
from realtime.events import queue_business_event


def _sale_metadata_from_form(form, existing=None):
    metadata = dict(existing or {})
    for field_name in ('table_reference', 'order_type', 'transaction_code', 'serial_number', 'warranty_period'):
        value = form.cleaned_data.get(field_name)
        if value:
            metadata[field_name] = value
    served_by = form.cleaned_data.get('served_by')
    if served_by:
        metadata['served_by'] = {'id': str(served_by.id), 'name': served_by.get_full_name() or served_by.email}
    return metadata

# === Sale Views ===

@login_required
@business_required
@permission_required("record_sales")
def hardware_quotations_view(request):
    if request.user.business.business_type != "HARDWARE":
        messages.error(request, "Quotations are available in the Hardware Shop workspace.")
        return redirect("dashboard")

    business = request.user.business
    form = HardwareQuotationForm(business=business)
    item_formset = HardwareQuotationItemFormSet(
        prefix="items", form_kwargs={"business": business}
    )
    if request.method == "POST":
        form = HardwareQuotationForm(request.POST, business=business)
        item_formset = HardwareQuotationItemFormSet(
            request.POST, prefix="items", form_kwargs={"business": business}
        )
        if form.is_valid() and item_formset.is_valid():
            lines = [
                line for line in item_formset.cleaned_data
                if line and line.get("product") and not line.get("DELETE")
            ]
            subtotal = sum(
                (line["quantity"] * line["unit_price"] for line in lines),
                Decimal("0"),
            )
            discount = form.cleaned_data.get("discount") or Decimal("0")
            if discount > subtotal:
                form.add_error("discount", "Discount cannot exceed the quotation subtotal.")
            else:
                with transaction.atomic():
                    quotation = form.save(commit=False)
                    quotation.business = business
                    quotation.created_by = request.user
                    quotation.subtotal = subtotal
                    quotation.total = subtotal - discount
                    quotation.discount = discount
                    if quotation.customer:
                        quotation.customer_name = quotation.customer.name
                        quotation.customer_phone = quotation.customer.phone or quotation.customer_phone
                        quotation.customer_email = quotation.customer.email or quotation.customer_email
                    quotation.save()
                    HardwareQuotationItem.objects.bulk_create([
                        HardwareQuotationItem(
                            quotation=quotation,
                            product=line["product"],
                            product_name=line["product"].name,
                            product_sku=line["product"].sku,
                            unit=line["product"].unit,
                            quantity=line["quantity"],
                            unit_price=line["unit_price"],
                        )
                        for line in lines
                    ])
                messages.success(request, f"Quotation {quotation.quotation_number} created.")
                return redirect("sales:quotation_detail", quotation_id=quotation.id)

    quotations = HardwareQuotation.objects.filter(
        business=business
    ).select_related("customer", "created_by").order_by("-created_at")
    quotation_products = list(
        Product.objects.filter(business=business, is_active=True)
        .order_by("name")
        .values("id", "name", "sku", "unit", "selling_price")
    )
    status_filter = request.GET.get("status", "")
    if status_filter in {choice[0] for choice in HardwareQuotation.STATUS_CHOICES}:
        quotations = quotations.filter(status=status_filter)
    return render(request, "sales/quotations.html", {
        "title": "Quotations",
        "form": form,
        "item_formset": item_formset,
        "quotations": Paginator(quotations, 20).get_page(request.GET.get("page")),
        "status_filter": status_filter,
        "status_choices": HardwareQuotation.STATUS_CHOICES,
        "quotation_count": HardwareQuotation.objects.filter(business=business).count(),
        "quotation_products": quotation_products,
    })


@login_required
@business_required
@permission_required("record_sales")
def hardware_quotation_detail_view(request, quotation_id):
    quotation = get_object_or_404(
        HardwareQuotation.objects.select_related("customer", "created_by", "converted_sale")
        .prefetch_related("items"),
        id=quotation_id,
        business=request.user.business,
    )
    if request.user.business.business_type != "HARDWARE":
        messages.error(request, "Quotations are available in the Hardware Shop workspace.")
        return redirect("dashboard")
    return render(request, "sales/quotation_detail.html", {
        "title": quotation.quotation_number,
        "quotation": quotation,
        "today": timezone.localdate(),
    })


@require_POST
@login_required
@business_required
@permission_required("record_sales")
def hardware_quotation_action_view(request, quotation_id):
    if request.user.business.business_type != "HARDWARE":
        messages.error(request, "Quotations are available in the Hardware Shop workspace.")
        return redirect("dashboard")
    with transaction.atomic():
        quotation = get_object_or_404(
            HardwareQuotation.objects.select_for_update(),
            id=quotation_id,
            business=request.user.business,
        )
        action = request.POST.get("action")
        transitions = {
            "send": ({"DRAFT"}, "SENT"),
            "accept": ({"SENT"}, "ACCEPTED"),
            "decline": ({"DRAFT", "SENT", "ACCEPTED"}, "DECLINED"),
        }
        transition = transitions.get(action)
        if transition is None or quotation.status not in transition[0]:
            messages.error(request, "This quotation can no longer be changed that way.")
        elif (
            action == "accept"
            and quotation.valid_until
            and quotation.valid_until < timezone.localdate()
        ):
            messages.error(request, "This quotation has expired and cannot be accepted.")
        else:
            quotation.status = transition[1]
            quotation.save(update_fields=["status", "updated_at"])
            messages.success(request, f"Quotation {quotation.quotation_number} marked {quotation.get_status_display().lower()}.")
    return redirect("sales:quotation_detail", quotation_id=quotation_id)


@login_required
@business_required
@permission_required("record_sales")
def hardware_quotation_convert_view(request, quotation_id):
    quotation = get_object_or_404(
        HardwareQuotation,
        id=quotation_id,
        business=request.user.business,
    )
    if request.user.business.business_type != "HARDWARE":
        messages.error(request, "Quotations are available in the Hardware Shop workspace.")
        return redirect("dashboard")
    if quotation.status != "ACCEPTED":
        messages.error(request, "Accept this quotation before converting it to a sale.")
        return redirect("sales:quotation_detail", quotation_id=quotation.id)
    if quotation.valid_until and quotation.valid_until < timezone.localdate():
        messages.error(request, "This quotation has expired and cannot be converted.")
        return redirect("sales:quotation_detail", quotation_id=quotation.id)
    return redirect(f"{reverse('sales:create')}?quotation={quotation.id}")


@login_required
@business_required
@permission_required('record_sales')
def sale_list_view(request):
    """List all sales with search and filters."""
    business = request.user.business
    sales = Sale.objects.filter(business=business)
    quick_range = request.GET.get("range", "")
    if business.business_type == "ELECTRONICS" and quick_range:
        local_today = timezone.localdate()
        if quick_range == "today":
            sales = sales.filter(sale_date__date=local_today)
        elif quick_range == "week":
            sales = sales.filter(sale_date__date__gte=local_today - timedelta(days=local_today.weekday()))
        elif quick_range == "month":
            sales = sales.filter(sale_date__date__gte=local_today.replace(day=1))
    
    # Search form
    form = SaleSearchForm(request.GET or None)
    
    if form.is_valid():
        # Search by invoice number or customer
        search = form.cleaned_data.get('search')
        if search:
            sales = sales.filter(
                Q(sale_number__icontains=search) |
                Q(customer_name__icontains=search) |
                Q(customer_phone__icontains=search) |
                Q(sale_items__product_name__icontains=search) |
                Q(metadata__serial_number__icontains=search)
            ).distinct()
        
        # Date range
        date_from = form.cleaned_data.get('date_from')
        if date_from:
            sales = sales.filter(sale_date__date__gte=date_from)
        
        date_to = form.cleaned_data.get('date_to')
        if date_to:
            sales = sales.filter(sale_date__date__lte=date_to)
        
        # Payment status
        payment_status = form.cleaned_data.get('payment_status')
        if payment_status:
            sales = sales.filter(payment_status=payment_status)
        
        # Payment method
        payment_method = form.cleaned_data.get('payment_method')
        if payment_method:
            sales = sales.filter(payment_method=payment_method)
        
        # Amount range
        min_amount = form.cleaned_data.get('min_amount')
        if min_amount:
            sales = sales.filter(total__gte=min_amount)
        
        max_amount = form.cleaned_data.get('max_amount')
        if max_amount:
            sales = sales.filter(total__lte=max_amount)

    cashier_id = request.GET.get("cashier", "")
    if cashier_id:
        sales = sales.filter(created_by_id=cashier_id)
    if request.GET.get("order_status"):
        sales = sales.filter(order_status=request.GET["order_status"])

    delivery_filter = business.business_type == "HARDWARE" and request.GET.get("delivery") == "1"
    if delivery_filter:
        sales = sales.filter(Q(delivery_address__gt="") | Q(delivery_date__isnull=False))
    
    # Default ordering
    sales = sales.select_related("customer", "created_by").prefetch_related("sale_items").order_by('-sale_date')
    
    # Pagination
    paginator = Paginator(sales, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Summary stats
    today = timezone.now().date()
    today_sales = sales.filter(sale_date__date=today)
    
    stats = {
        'total_sales': sales.count(),
        'today_sales': today_sales.count(),
        'today_revenue': today_sales.aggregate(total=Sum('total'))['total'] or 0,
        'total_revenue': sales.aggregate(total=Sum('total'))['total'] or 0,
        'average_sale': sales.aggregate(avg=Avg('total'))['avg'] or 0,
        'pending_payments': sales.filter(payment_status='PENDING').count(),
    }

    electronics_stats = None
    cashiers = None
    if business.business_type == "ELECTRONICS":
        all_sales = Sale.objects.filter(business=business)
        today_sales = all_sales.filter(sale_date__date=today)
        today_returns = Return.objects.filter(
            business=business,
            return_date__date=today,
            status__in=["APPROVED", "PROCESSED"],
        )
        electronics_stats = {
            "today_total": today_sales.aggregate(total=Sum("total"))["total"] or 0,
            "today_transactions": today_sales.count(),
            "today_average": today_sales.aggregate(avg=Avg("total"))["avg"] or 0,
            "completed_today": today_sales.filter(order_status="COMPLETED").count(),
            "returns_today": today_returns.count(),
            "refunds_today": today_returns.aggregate(total=Sum("refund_amount"))["total"] or 0,
        }
        cashiers = User.objects.filter(
            business=business, is_active=True, sales_created__isnull=False
        ).distinct().order_by("first_name", "last_name")

    return render(request, 'electronics/sales.html' if electronics_stats else 'sales/list.html', {
        'page_obj': page_obj,
        'form': form,
        'stats': stats,
        'electronics_stats': electronics_stats,
        'cashiers': cashiers,
        'cashier_filter': cashier_id,
        'order_status_filter': request.GET.get("order_status", ""),
        'order_status_choices': Sale.ORDER_STATUS_CHOICES,
        'title': 'Deliveries' if delivery_filter else 'Sales',
        'delivery_filter': delivery_filter,
    })

@login_required
@business_required
@permission_required('record_sales')
def sale_create_view(request):
    """Create a new sale."""
    business = request.user.business
    invoice_mode = request.GET.get('mode') == 'invoice' or request.POST.get('mode') == 'invoice'
    active_appointment = None
    appointment_id_value = ""
    quotation_id_value = request.POST.get("quotation_id", request.GET.get("quotation", "")).strip()
    active_quotation = None
    active_promotions = []
    selected_promotion_id = request.POST.get("promotion_id", "").strip()
    if business.business_type == "WHOLESALE":
        from wholesale.models import WholesalePromotion

        now = timezone.now()
        active_promotions = list(
            WholesalePromotion.objects.filter(
                business=business,
                status__in=["ACTIVE", "SCHEDULED"],
                starts_at__lte=now,
            )
            .filter(
                Q(ends_at__isnull=True)
                | Q(auto_expire=False)
                | Q(ends_at__gte=now)
            )
            .prefetch_related("products")
            .order_by("name")
        )
    
    if request.method == 'POST':
        appointment_id_value = request.POST.get("appointment_id", "").strip()
        quotation_id_value = request.POST.get("quotation_id", "").strip()
        form = SaleForm(request.POST, business=business)
        item_formset = BarberSaleItemFormSet if business.business_type == "BARBER" else SaleItemFormSet
        formset = item_formset(request.POST, business=business)
        manual_mpesa_reference = request.POST.get("transaction_code", "").strip().upper()
        manual_mpesa_duplicate = (
            request.POST.get("payment_method") == "M-PESA"
            and bool(manual_mpesa_reference)
            and (
                Payment.objects.filter(
                    business=business, mpesa_receipt=manual_mpesa_reference
                ).exists()
                or MpesaTransaction.objects.filter(
                    business=business, mpesa_receipt=manual_mpesa_reference
                ).exists()
            )
        )
        if manual_mpesa_duplicate:
            form.add_error(
                "transaction_code",
                "This M-Pesa receipt has already been used for this business.",
            )
        
        if form.is_valid() and formset.is_valid() and not manual_mpesa_duplicate:
            with transaction.atomic():
                locked_products = {}
                requested_quantities = {}
                if quotation_id_value:
                    try:
                        quotation_id = UUIDField().clean(quotation_id_value)
                    except ValidationError:
                        form.add_error(None, "This quotation link is invalid.")
                    else:
                        active_quotation = (
                            HardwareQuotation.objects.select_for_update()
                            .filter(id=quotation_id, business=business)
                            .first()
                        )
                        if (
                            business.business_type != "HARDWARE"
                            or active_quotation is None
                            or active_quotation.status != "ACCEPTED"
                            or active_quotation.converted_sale_id is not None
                            or (
                                active_quotation.valid_until
                                and active_quotation.valid_until < timezone.localdate()
                            )
                        ):
                            form.add_error(None, "This quotation is no longer available for checkout.")
                        elif not form.errors and formset.is_valid():
                            quotation_items = list(active_quotation.items.all())
                            submitted_lines = sorted(
                                (
                                    str(item_form.cleaned_data["product"].pk),
                                    item_form.cleaned_data["quantity"],
                                    item_form.cleaned_data["unit_price"],
                                )
                                for item_form in formset.forms
                                if item_form.cleaned_data
                                and not item_form.cleaned_data.get("DELETE", False)
                            )
                            quoted_lines = sorted(
                                (
                                    str(item.product_id),
                                    item.quantity,
                                    item.unit_price,
                                )
                                for item in quotation_items
                            )
                            customer = form.cleaned_data.get("customer")
                            if (
                                any(item.product_id is None for item in quotation_items)
                                or submitted_lines != quoted_lines
                                or (customer.id if customer else None) != active_quotation.customer_id
                                or form.cleaned_data.get("customer_name", "")
                                != active_quotation.customer_name
                                or form.cleaned_data.get("customer_phone", "")
                                != active_quotation.customer_phone
                                or form.cleaned_data.get("customer_email", "")
                                != active_quotation.customer_email
                                or form.cleaned_data.get("discount", Decimal("0"))
                                != active_quotation.discount
                            ):
                                form.add_error(
                                    None,
                                    "Checkout details must match the accepted quotation. "
                                    "Reopen the quotation to start checkout again.",
                                )
                if business.business_type in {"ELECTRONICS", "HARDWARE"}:
                    for item_form in formset.forms:
                        if not item_form.cleaned_data or item_form.cleaned_data.get("DELETE", False):
                            continue
                        product = item_form.cleaned_data["product"]
                        product_key = str(product.pk)
                        requested_quantities[product_key] = (
                            requested_quantities.get(product_key, 0)
                            + item_form.cleaned_data["quantity"]
                        )
                    locked_products = {
                        str(product.pk): product
                        for product in Product.objects.select_for_update().filter(
                            business=business,
                            pk__in=requested_quantities,
                        )
                    }
                    for product_key, quantity in requested_quantities.items():
                        product = locked_products.get(product_key)
                        first_form = next(
                            item_form
                            for item_form in formset.forms
                            if item_form.cleaned_data
                            and not item_form.cleaned_data.get("DELETE", False)
                            and str(item_form.cleaned_data["product"].pk) == product_key
                        )
                        if product is None:
                            first_form.add_error(
                                "product",
                                "This product is no longer available in your catalog. Refresh and try again.",
                            )
                        elif quantity > product.current_stock:
                            first_form.add_error(
                                "quantity",
                                f"Only {product.current_stock} unit(s) remain; "
                                f"{quantity} were requested across this cart.",
                            )
                if business.business_type in {"ELECTRONICS", "HARDWARE"} and not form.errors and not any(formset.errors):
                    subtotal = sum(
                        (
                            item_form.cleaned_data["quantity"]
                            * item_form.cleaned_data["unit_price"]
                            for item_form in formset.forms
                            if item_form.cleaned_data
                            and not item_form.cleaned_data.get("DELETE", False)
                        ),
                        start=0,
                    )
                    if form.cleaned_data.get("discount", 0) > subtotal:
                        form.add_error("discount", "Discount cannot exceed the sale subtotal.")

                appointment_id = None
                appointment = None
                if appointment_id_value:
                    try:
                        appointment_id = UUIDField().clean(appointment_id_value)
                    except ValidationError:
                        form.add_error(None, "This appointment is invalid. Refresh the page and try again.")
                if appointment_id and business.business_type == "BARBER":
                    appointments = Appointment.objects.select_for_update().filter(
                        id=appointment_id,
                        business=business,
                        status="IN_CHAIR",
                    )
                    if request.user.role == "BARBER":
                        appointments = appointments.filter(barber=request.user)
                    appointment = appointments.first()
                    if appointment is None:
                        form.add_error(None, "This appointment is no longer active. Refresh the page and try again.")

                if appointment_id and business.business_type == "SALON":
                    appointment = SalonAppointment.objects.select_for_update().filter(
                        id=appointment_id,
                        business=business,
                        status__in=["CHECKED_IN", "IN_SERVICE"],
                        sale__isnull=True,
                    ).select_related("customer", "stylist").prefetch_related("services").first()
                    if appointment is None:
                        form.add_error(None, "This salon appointment is no longer ready for checkout.")

                if appointment_id and business.business_type not in {"BARBER", "SALON"}:
                    form.add_error(None, "Appointments can only be linked to barber or salon sales.")

                promotion_application = None
                if business.business_type == "WHOLESALE" and selected_promotion_id:
                    try:
                        promotion_id = UUIDField().clean(selected_promotion_id)
                    except ValidationError:
                        form.add_error(None, "Select a valid promotion.")
                    else:
                        promotion = (
                            WholesalePromotion.objects.select_for_update()
                            .filter(business=business, pk=promotion_id)
                            .first()
                        )
                        promo_now = timezone.now()
                        is_active_now = bool(
                            promotion
                            and promotion.status in {"ACTIVE", "SCHEDULED"}
                            and promotion.starts_at <= promo_now
                            and (
                                not promotion.auto_expire
                                or promotion.ends_at is None
                                or promotion.ends_at >= promo_now
                            )
                        )
                        if not is_active_now or promotion not in active_promotions:
                            form.add_error(None, "This promotion is no longer active.")
                        elif form.is_valid() and formset.is_valid():
                            customer = form.cleaned_data.get("customer")
                            if promotion.customer_tiers and (
                                customer is None
                                or customer.customer_tier.casefold()
                                not in {tier.strip().casefold() for tier in promotion.tier_list}
                            ):
                                form.add_error(None, "This promotion is not available for this customer's tier.")
                            elif promotion.weekdays_only and timezone.localdate().weekday() >= 5:
                                form.add_error(None, "This promotion is only valid on weekdays.")
                            elif promotion.weekends_only and timezone.localdate().weekday() < 5:
                                form.add_error(None, "This promotion is only valid on weekends.")
                            elif (
                                promotion.max_total_uses is not None
                                and promotion.redemptions.count() >= promotion.max_total_uses
                            ):
                                form.add_error(None, "This promotion has reached its redemption limit.")
                            elif (
                                promotion.exclude_existing_discounts
                                and form.cleaned_data.get("discount", Decimal("0")) > 0
                            ):
                                form.add_error(None, "This promotion cannot be combined with another discount.")
                            else:
                                selected_forms = [
                                    item_form for item_form in formset.forms
                                    if item_form.cleaned_data
                                    and not item_form.cleaned_data.get("DELETE", False)
                                ]
                                applicable_product_ids = set(
                                    promotion.products.values_list("pk", flat=True)
                                )
                                eligible_forms = [
                                    item_form for item_form in selected_forms
                                    if not applicable_product_ids
                                    or item_form.cleaned_data["product"].pk in applicable_product_ids
                                ]
                                eligible_quantity = sum(
                                    item_form.cleaned_data["quantity"] for item_form in eligible_forms
                                )
                                eligible_subtotal = sum(
                                    (
                                        item_form.cleaned_data["quantity"]
                                        * item_form.cleaned_data["unit_price"]
                                        for item_form in eligible_forms
                                    ),
                                    Decimal("0"),
                                )
                                order_subtotal = sum(
                                    (
                                        item_form.cleaned_data["quantity"]
                                        * item_form.cleaned_data["unit_price"]
                                        for item_form in selected_forms
                                    ),
                                    Decimal("0"),
                                )
                                customer_name = (
                                    customer.name if customer else form.cleaned_data.get("customer_name", "")
                                )
                                if customer:
                                    customer_redemptions = promotion.redemptions.filter(
                                        customer=customer
                                    ).count()
                                elif customer_name.strip():
                                    customer_redemptions = promotion.redemptions.filter(
                                        customer__isnull=True,
                                        customer_name__iexact=customer_name,
                                    ).count()
                                else:
                                    customer_redemptions = 0
                                discount = Decimal("0")
                                if promotion.max_uses_per_customer is not None and (
                                    (customer is None and not customer_name.strip())
                                    or customer_redemptions >= promotion.max_uses_per_customer
                                ):
                                    form.add_error(
                                        None,
                                        "A customer name is required for this promotion."
                                        if customer is None and not customer_name.strip()
                                        else "This customer has reached the promotion usage limit.",
                                    )
                                elif eligible_quantity < promotion.min_quantity:
                                    form.add_error(None, "The order does not meet this promotion's minimum quantity.")
                                elif order_subtotal < promotion.min_order_value:
                                    form.add_error(None, "The order does not meet this promotion's minimum value.")
                                elif eligible_subtotal <= 0:
                                    form.add_error(None, "The order has no products covered by this promotion.")
                                elif promotion.promotion_type == "BUY_X_GET_Y":
                                    if promotion.free_quantity < 1:
                                        form.add_error(None, "This promotion has no free quantity configured.")
                                    else:
                                        free_units = (
                                            eligible_quantity
                                            // (promotion.min_quantity + promotion.free_quantity)
                                        ) * promotion.free_quantity
                                        if promotion.max_free_per_order:
                                            free_units = min(free_units, promotion.max_free_per_order)
                                        for item_form in sorted(
                                            eligible_forms,
                                            key=lambda entry: entry.cleaned_data["unit_price"],
                                        ):
                                            item_quantity = item_form.cleaned_data["quantity"]
                                            free_from_item = min(item_quantity, free_units)
                                            discount += (
                                                item_form.cleaned_data["unit_price"] * free_from_item
                                            )
                                            free_units -= free_from_item
                                        if discount <= 0:
                                            form.add_error(None, "The order does not qualify for a free item yet.")
                                elif promotion.discount_percent:
                                    discount = (
                                        eligible_subtotal * promotion.discount_percent / Decimal("100")
                                    ).quantize(Decimal("0.01"))
                                elif promotion.discount_amount:
                                    discount = min(eligible_subtotal, promotion.discount_amount)
                                if not form.errors and not any(formset.errors):
                                    discount += form.cleaned_data.get("discount", Decimal("0"))
                                    if discount > order_subtotal:
                                        form.add_error(None, "The total discount cannot exceed the sale subtotal.")
                                    else:
                                        promotion_application = {
                                            "promotion": promotion,
                                            "discount": discount - form.cleaned_data.get(
                                                "discount", Decimal("0")
                                            ),
                                            "eligible_quantity": eligible_quantity,
                                            "eligible_revenue": eligible_subtotal,
                                            "customer": customer,
                                            "customer_name": customer_name,
                                        }

                if not form.errors and not any(formset.errors):
                    sale = form.save(commit=False)
                    sale.business = business
                    sale.created_by = request.user
                    if promotion_application:
                        sale.discount = (
                            form.cleaned_data.get("discount", Decimal("0"))
                            + promotion_application["discount"]
                        )
                    tax_settings = None
                    if business.business_type == "ELECTRONICS":
                        tax_settings = BusinessSettings.objects.filter(business=business).first()
                        sale.metadata["tax"] = {
                            "enabled": bool(tax_settings and tax_settings.tax_enabled),
                            "rate": str(tax_settings.tax_rate if tax_settings else Decimal("0")),
                            "inclusive": bool(tax_settings and tax_settings.tax_inclusive),
                        }
                    if business.business_type == "BARBER":
                        sale.barber = (
                            (appointment.barber if appointment and appointment.barber_id else None) or
                            form.cleaned_data.get("served_by") or
                            (request.user if request.user.role == "BARBER" else None)
                        )
                    sale.metadata = _sale_metadata_from_form(form, sale.metadata)
                    if active_quotation:
                        sale.metadata["quotation_number"] = active_quotation.quotation_number
                    if business.business_type == "SALON" and appointment and appointment.stylist_id:
                        sale.metadata["served_by"] = {
                            "id": str(appointment.stylist_id),
                            "name": appointment.stylist.get_full_name() or appointment.stylist.email,
                        }
                    sale.save()
                    if active_quotation:
                        active_quotation.status = "CONVERTED"
                        active_quotation.converted_sale = sale
                        active_quotation.save(
                            update_fields=["status", "converted_sale", "updated_at"]
                        )

                    formset.instance = sale
                    formset.save()
                    if business.business_type == "ELECTRONICS":
                        tax_rate = (
                            tax_settings.tax_rate
                            if tax_settings and tax_settings.tax_enabled
                            else Decimal("0")
                        )
                        for item in sale.sale_items.select_related("product"):
                            item.tax_rate = (
                                tax_rate
                                if locked_products[str(item.product_id)].is_taxable
                                else Decimal("0")
                            )
                            item.save()
                    sale.recalculate()
                    if promotion_application:
                        from wholesale.models import WholesalePromotionRedemption

                        WholesalePromotionRedemption.objects.create(
                            business=business,
                            promotion=promotion_application["promotion"],
                            sale=sale,
                            customer=promotion_application["customer"],
                            customer_name=promotion_application["customer_name"],
                            eligible_quantity=promotion_application["eligible_quantity"],
                            revenue=max(
                                promotion_application["eligible_revenue"]
                                - promotion_application["discount"],
                                Decimal("0"),
                            ),
                            discount_amount=promotion_application["discount"],
                        )
                    if sale.payment_method in {"CASH", "CARD", "BANK"} and sale.amount_paid == 0:
                        sale.amount_paid = sale.total
                        sale.save()
                        if business.business_type == "RETAIL":
                            Payment.objects.create(
                                sale=sale,
                                business=business,
                                amount=sale.total,
                                payment_method=sale.payment_method,
                                payment_status="COMPLETED",
                                is_verified=True,
                                verification_source="CASHIER",
                                receipt_number=sale.sale_number,
                                notes="Payment recorded during POS checkout.",
                                created_by=request.user,
                                payment_date=sale.sale_date,
                            )
                    elif sale.payment_method == "M-PESA" and manual_mpesa_reference:
                        try:
                            with transaction.atomic():
                                Payment.objects.create(
                                    sale=sale,
                                    business=business,
                                    amount=sale.total,
                                    payment_method="M-PESA",
                                    payment_status="PENDING",
                                    mpesa_phone=sale.customer_phone,
                                    mpesa_receipt=manual_mpesa_reference,
                                    reference_number=manual_mpesa_reference,
                                    receipt_number=sale.sale_number,
                                    notes="Manual M-Pesa receipt awaiting manager verification.",
                                    created_by=request.user,
                                    is_verified=False,
                                    verification_source="MANUAL",
                                    metadata={"unverified_manual_entry": True},
                                )
                            sale.metadata["manual_mpesa_status"] = "unverified"
                            sale.save(update_fields=["metadata", "updated_at"])
                        except IntegrityError:
                            sale.metadata["manual_mpesa_status"] = "duplicate"
                            sale.save(update_fields=["metadata", "updated_at"])
                            messages.error(
                                request,
                                "This manual M-Pesa receipt was used by another sale. The sale is still unpaid; verify the receipt before retrying.",
                            )
                    for item_form in formset:
                        if item_form.cleaned_data and not item_form.cleaned_data.get("DELETE", False):
                            product = item_form.cleaned_data["product"]
                            quantity = item_form.cleaned_data["quantity"]
                            if business.business_type == "RETAIL":
                                stock_product = Product.objects.get(
                                    pk=product.pk,
                                    business=business,
                                )
                                InventoryTransaction.objects.create(
                                    business=business,
                                    product=stock_product,
                                    transaction_type="SALE",
                                    quantity=quantity,
                                    unit_cost=stock_product.purchase_price,
                                    reference_type="SALE",
                                    reference_id=str(sale.pk),
                                    reference_number=sale.sale_number,
                                    notes="Stock issued during POS checkout.",
                                    status="COMPLETED",
                                    created_by=request.user,
                                    transaction_date=sale.sale_date,
                                )
                            elif business.business_type not in {"ELECTRONICS", "HARDWARE"} and not (
                                business.business_type == "SALON"
                                and product.metadata.get("salon_service")
                            ):
                                product.current_stock = max(0, product.current_stock - quantity)
                                product.save()
                    if business.business_type in {"ELECTRONICS", "HARDWARE"}:
                        for product_key, quantity in requested_quantities.items():
                            product = locked_products[product_key]
                            product.current_stock -= quantity
                            product.save()

                    if appointment:
                        if business.business_type == "BARBER":
                            appointment.sale = sale
                            appointment.status = "DONE"
                            appointment.completed_at = timezone.now()
                            appointment.save(update_fields=["sale", "status", "completed_at", "updated_at"])
                        else:
                            appointment.sale = sale
                            appointment.status = "COMPLETED"
                            appointment.save(update_fields=["sale", "status", "updated_at"])

                    UserActivity.objects.create(
                        user=request.user,
                        action='CREATE',
                        model_name='Sale',
                        object_id=str(sale.id),
                        changes={'sale_number': sale.sale_number, 'total': float(sale.total)},
                        business=business,
                        ip_address=request.META.get('REMOTE_ADDR'),
                        user_agent=request.META.get('HTTP_USER_AGENT', '')
                    )

                    messages.success(request, f'Invoice #{sale.sale_number} created successfully!' if invoice_mode else f'Sale #{sale.sale_number} created successfully!')
                    return redirect('sales:detail', sale_id=sale.id)
        if appointment_id_value and business.business_type == "BARBER":
            try:
                posted_appointment_id = UUIDField().clean(appointment_id_value)
            except ValidationError:
                posted_appointment_id = None
            if posted_appointment_id:
                appointments = Appointment.objects.filter(
                    business=business,
                    id=posted_appointment_id,
                    status="IN_CHAIR",
                )
                if request.user.role == "BARBER":
                    appointments = appointments.filter(barber=request.user)
                active_appointment = appointments.select_related("customer", "service", "chair", "barber").first()
        elif appointment_id_value and business.business_type == "SALON":
            try:
                posted_appointment_id = UUIDField().clean(appointment_id_value)
            except ValidationError:
                posted_appointment_id = None
            if posted_appointment_id:
                active_appointment = SalonAppointment.objects.filter(
                    business=business,
                    id=posted_appointment_id,
                    status__in=["CHECKED_IN", "IN_SERVICE"],
                    sale__isnull=True,
                ).select_related("customer", "stylist").prefetch_related("services").first()
    else:
        initial = {}
        if quotation_id_value:
            try:
                quotation_uuid = UUIDField().clean(quotation_id_value)
            except ValidationError:
                raise Http404("This quotation link is invalid.")
            active_quotation = get_object_or_404(
                HardwareQuotation.objects.prefetch_related("items"),
                id=quotation_uuid,
                business=business,
                status="ACCEPTED",
                converted_sale__isnull=True,
            )
            if business.business_type != "HARDWARE":
                raise Http404("This quotation is not available in this workspace.")
            if active_quotation.valid_until and active_quotation.valid_until < timezone.localdate():
                messages.error(request, "This quotation has expired and cannot be converted.")
                return redirect("sales:quotation_detail", quotation_id=active_quotation.id)
            initial = {
                "customer": active_quotation.customer_id or "",
                "customer_name": active_quotation.customer_name,
                "customer_phone": active_quotation.customer_phone,
                "customer_email": active_quotation.customer_email,
                "discount": active_quotation.discount,
                "notes": active_quotation.notes,
            }
        if business.business_type == "BARBER":
            appointments = Appointment.objects.filter(
                business=business,
                status="IN_CHAIR",
            )
            requested_appointment_id = request.GET.get("appointment", "").strip()
            if requested_appointment_id:
                try:
                    requested_appointment_id = str(UUIDField().clean(requested_appointment_id))
                except ValidationError:
                    requested_appointment_id = ""
                if requested_appointment_id:
                    appointments = appointments.filter(id=requested_appointment_id)
                else:
                    appointments = appointments.none()
            elif request.user.role == "BARBER":
                appointments = appointments.filter(barber=request.user)
            active_appointment = appointments.select_related(
                "customer", "service", "barber", "chair"
            ).first()
            if active_appointment:
                appointment_id_value = str(active_appointment.id)
                if active_appointment.barber_id:
                    initial["served_by"] = active_appointment.barber
                initial = {
                    "customer": active_appointment.customer_id or "",
                    "customer_name": active_appointment.display_client_name,
                    "customer_phone": active_appointment.client_phone or (
                        active_appointment.customer.phone if active_appointment.customer_id else ""
                    ),
                    **initial,
                }
        elif business.business_type == "SALON":
            requested_appointment_id = request.GET.get("appointment", "").strip()
            if requested_appointment_id:
                try:
                    requested_appointment_id = UUIDField().clean(requested_appointment_id)
                except ValidationError:
                    requested_appointment_id = None
                active_appointment = (
                    SalonAppointment.objects.filter(
                        id=requested_appointment_id,
                        business=business,
                        status__in=["CHECKED_IN", "IN_SERVICE"],
                        sale__isnull=True,
                    )
                    .select_related("customer", "stylist")
                    .prefetch_related("services")
                    .first()
                    if requested_appointment_id else None
                )
                if active_appointment is None:
                    from django.http import Http404
                    raise Http404("This salon appointment is not available for checkout.")
                appointment_id_value = str(active_appointment.id)
                initial = {
                    "customer": active_appointment.customer_id or "",
                    "customer_name": active_appointment.display_client_name,
                    "customer_phone": active_appointment.display_client_phone,
                    "served_by": active_appointment.stylist_id or "",
                }
        if business.business_type == "ELECTRONICS" and request.GET.get("customer"):
            customer = get_object_or_404(
                Customer,
                id=request.GET["customer"],
                business=business,
                is_active=True,
            )
            initial.update({
                "customer": customer,
                "customer_name": customer.name,
                "customer_phone": customer.phone,
                "customer_email": customer.email,
            })
        form = SaleForm(business=business, initial=initial)
        item_formset = BarberSaleItemFormSet if business.business_type == "BARBER" else SaleItemFormSet
        initial_items = []
        if active_quotation:
            initial_items = [
                {
                    "product": item.product.name if item.product_id else item.product_name,
                    "quantity": item.quantity,
                    "unit_price": item.unit_price,
                }
                for item in active_quotation.items.all()
            ]
        if business.business_type == "SALON" and active_appointment:
            services = list(active_appointment.services.filter(
                business=business,
                is_active=True,
                metadata__salon_service=True,
            ).order_by("name"))
            if len(services) != active_appointment.services.count():
                messages.error(
                    request,
                    "A booked service is no longer active. Reactivate it before checking out this appointment.",
                )
                return redirect("salon:appointments")
            initial_items = [
                {
                    "product": service.name,
                    "quantity": 1,
                    "unit_price": service.selling_price,
                }
                for service in services
            ]
        formset = item_formset(business=business)
        if initial_items:
            formset.extra = max(formset.extra, len(initial_items))
            for item_form, item_initial in zip(formset.forms, initial_items):
                item_form.initial.update(item_initial)
    
    sale_template = sale_template_for_business(business)
    electronics_products = (
        Product.objects.filter(business=business, is_active=True)
        .select_related("category")
        .order_by("name")
        if business.business_type == "ELECTRONICS"
        else Product.objects.none()
    )
    recent_electronics_products = Product.objects.none()
    frequent_electronics_products = Product.objects.none()
    tax_settings = (
        BusinessSettings.objects.filter(business=business).first()
        if business.business_type == "ELECTRONICS"
        else None
    )
    if business.business_type == "ELECTRONICS":
        recent_cutoff = timezone.now() - timedelta(days=7)
        recent_electronics_products = (
            electronics_products.filter(
                sale_items__sale__business=business,
                sale_items__sale__sale_date__gte=recent_cutoff,
            )
            .annotate(last_sold=Max("sale_items__sale__sale_date"))
            .order_by("-last_sold", "name")[:4]
        )
        frequent_electronics_products = (
            electronics_products.annotate(
                recent_units_sold=Sum(
                    "sale_items__quantity",
                    filter=Q(
                        sale_items__sale__business=business,
                        sale_items__sale__sale_date__gte=recent_cutoff,
                    ),
                )
            )
            .filter(recent_units_sold__gt=0)
            .order_by("-recent_units_sold", "name")[:4]
        )
    quick_products = Product.objects.filter(
        business=business,
        is_active=True,
    ).order_by("name")
    if business.business_type != "RESTAURANT":
        quick_products = quick_products[:24]
    hardware_products = (
        Product.objects.filter(business=business, is_active=True)
        .select_related("category")
        .order_by("name")
        if business.business_type == "HARDWARE"
        else Product.objects.none()
    )
    entry_template = sale_template['entry_template']
    if business.business_type == "HARDWARE" and invoice_mode:
        entry_template = "sales/entries/hardware_invoice.html"
    return render(request, entry_template, {
        'form': form,
        'formset': formset,
        'title': 'Create Invoice' if invoice_mode else sale_template['title'],
        'invoice_mode': invoice_mode,
        'sale_template': sale_template,
        'quick_products': quick_products,
        'electronics_products': electronics_products,
        'hardware_products': hardware_products,
        'hardware_categories': (
            Category.objects.filter(
                business=business,
                is_active=True,
                products__is_active=True,
                products__business=business,
            ).distinct().order_by("name")
            if business.business_type == "HARDWARE"
            else Category.objects.none()
        ),
        'recent_electronics_products': recent_electronics_products,
        'frequent_electronics_products': frequent_electronics_products,
        'electronics_categories': (
            Category.objects.filter(
                business=business,
                is_active=True,
                products__is_active=True,
                products__business=business,
            ).distinct().order_by("name")
            if business.business_type == "ELECTRONICS"
            else Category.objects.none()
        ),
        'electronics_customers': form.fields["customer"].queryset if business.business_type == "ELECTRONICS" else (),
        'electronics_tax': {
            'enabled': bool(tax_settings and tax_settings.tax_enabled),
            'rate': tax_settings.tax_rate if tax_settings else Decimal("0"),
            'inclusive': bool(tax_settings and tax_settings.tax_inclusive),
        },
        'active_appointment': active_appointment,
        'appointment_id_value': appointment_id_value,
        'quotation_id_value': quotation_id_value,
        'active_promotions': active_promotions,
        'selected_promotion_id': selected_promotion_id,
    })

@login_required
@business_required
@permission_required('record_sales')
def sale_detail_view(request, sale_id):
    """View sale details."""
    sale = get_object_or_404(Sale, id=sale_id, business=request.user.business)
    items = sale.sale_items.all()
    payments = sale.payments.all()
    business = sale.business
    invoice_settings = getattr(business, 'settings', None)
    currency = business.currency or 'KES'
    offline_sync = sale.metadata.get('offline_sync', {})
    invoice_number = sale.sale_number if offline_sync else f"{invoice_settings.invoice_prefix if invoice_settings else 'INV-'}{sale.sale_number.split('-')[-1]}"
    served_by = sale.metadata.get('served_by', {})
    transaction_code = sale.metadata.get('transaction_code', '')
    latest_mpesa_transaction = sale.mpesa_transactions.order_by("-created_at").first()
    
    # Check if return exists
    try:
        return_obj = sale.returns.first()
    except Return.DoesNotExist:
        return_obj = None
    customer_summary = None
    if sale.customer_id:
        customer_summary = sale.customer.sales.aggregate(
            purchases=Count("id"),
            spent=Sum("total"),
        )
    
    return render(request, (
        'electronics/sale_detail.html'
        if business.business_type == "ELECTRONICS"
        else 'sales/detail.html'
    ), {
        'sale': sale,
        'items': items,
        'payments': payments,
        'return_obj': return_obj,
        'customer_summary': customer_summary,
        'business': business,
        'settings': invoice_settings,
        'invoice_number': invoice_number,
        'served_by': sale.metadata.get('served_by', {}),
        'transaction_code': sale.metadata.get('transaction_code', ''),
        'sale_serial_number': sale.metadata.get('serial_number', ''),
        'warranty_period': sale.metadata.get('warranty_period', ''),
        'receipt_payment': payments.filter(payment_status='COMPLETED').first(),
        'currency': business.currency or 'KES',
        'mpesa_configured': MpesaBusinessSettings.objects.filter(
            business=business, encrypted_passkey__gt=""
        ).exists(),
        'mpesa_transaction': latest_mpesa_transaction,
        'manual_mpesa_unverified': sale.metadata.get("manual_mpesa_status") == "unverified",
        'title': f'Sale #{sale.sale_number}',
    })

@login_required
@business_required
@permission_required('record_sales')
@require_POST
def send_invoice_view(request, sale_id):
    """Email a rendered invoice to the client's saved email address."""
    sale = get_object_or_404(Sale, id=sale_id, business=request.user.business)
    recipient = sale.customer_email or (sale.customer.email if sale.customer else '')
    if not recipient:
        messages.error(request, 'Add a client email before sending this invoice.')
        return redirect('sales:detail', sale_id=sale.id)
    business_settings = getattr(sale.business, 'settings', None)
    html = render_to_string('sales/invoice.html', {
        'sale': sale,
        'items': sale.sale_items.all(),
        'business': sale.business,
        'settings': business_settings,
    })
    email = EmailMessage(
        subject=f'Invoice {sale.sale_number} from {sale.business.name}',
        body=html,
        to=[recipient],
    )
    email.content_subtype = 'html'
    email.send(fail_silently=False)
    messages.success(request, f'Invoice sent to {recipient}.')
    return redirect('sales:detail', sale_id=sale.id)

@login_required
@business_required
@permission_required('record_sales')
def invoice_pdf_view(request, sale_id):
    """Download a complete, client-ready PDF invoice."""
    sale = get_object_or_404(
        Sale.objects.select_related('business', 'customer'),
        id=sale_id,
        business=request.user.business,
    )
    business = sale.business
    invoice_settings = getattr(business, 'settings', None)
    currency = business.currency or 'KES'
    offline_sync = sale.metadata.get('offline_sync', {})
    invoice_number = sale.sale_number if offline_sync else f"{invoice_settings.invoice_prefix if invoice_settings else 'INV-'}{sale.sale_number.split('-')[-1]}"
    served_by = sale.metadata.get('served_by', {})
    transaction_code = sale.metadata.get('transaction_code', '')
    items = sale.sale_items.all()
    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f'Invoice {sale.sale_number}',
        author=business.name,
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name='InvoiceSmall', parent=styles['Normal'], fontSize=8.5, leading=11, textColor=colors.HexColor('#5c6c66')))
    styles.add(ParagraphStyle(name='InvoiceLabel', parent=styles['Normal'], fontSize=8, leading=10, textColor=colors.HexColor('#71817a'), uppercase=True))
    styles.add(ParagraphStyle(name='InvoiceRight', parent=styles['Normal'], fontSize=9, leading=12, alignment=TA_RIGHT))
    styles.add(ParagraphStyle(name='InvoiceTotal', parent=styles['Normal'], fontSize=11, leading=14, fontName='Helvetica-Bold'))
    story = []

    business_lines = [Paragraph('<b><font color="#0f6e56" size="18">SmartBiz AI</font></b>', styles['Normal']), Paragraph(f'<b><font color="#17211e" size="16">{escape(business.name)}</font></b>', styles['Normal'])]
    if business.address or business.city:
        business_lines.append(Paragraph(f'{escape(business.address or "")}{", " if business.address and business.city else ""}{escape(business.city or "")}', styles['InvoiceSmall']))
    business_lines.append(Paragraph(f'{escape(business.phone_number or "")} {"·" if business.phone_number and business.email else ""} {escape(business.email or "")}', styles['InvoiceSmall']))
    if business.logo and business.logo.name:
        try:
            logo = Image(business.logo.path, width=16 * mm, height=16 * mm)
            logo.hAlign = 'LEFT'
            business_lines.insert(0, logo)
        except (OSError, AttributeError):
            pass
    invoice_lines = [Paragraph('<font size="25">INVOICE</font>', styles['Normal']), Paragraph(f'#{invoice_number}', styles['InvoiceSmall'])]
    if sale.metadata.get('offline_sync'):
        invoice_lines.append(Paragraph('<b>Offline receipt · synchronized</b>', styles['InvoiceSmall']))
        offline_sync = sale.metadata['offline_sync']
        if offline_sync.get('total_mismatch') or offline_sync.get('price_mismatches'):
            invoice_lines.append(Paragraph('Review: offline total or price differs from current values. Recorded prices are the prices charged.', styles['InvoiceSmall']))
    invoice_lines.extend([Paragraph(f'Date: {sale.sale_date.strftime("%d %b %Y")}', styles['InvoiceSmall']), Paragraph(f'Time: {sale.sale_date.strftime("%I:%M %p")}', styles['InvoiceSmall']), Paragraph(f'Status: {sale.get_payment_status_display()}', styles['InvoiceSmall'])])
    header = Table([[business_lines, invoice_lines]], colWidths=[115 * mm, 55 * mm])
    header.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('ALIGN', (1, 0), (1, 0), 'RIGHT'), ('BOTTOMPADDING', (0, 0), (-1, -1), 10), ('LINEBELOW', (0, 0), (-1, 0), 0.6, colors.HexColor('#dfe7e3'))]))
    story.extend([header, Spacer(1, 8 * mm)])

    recipient = sale.customer_name or (sale.customer.name if sale.customer else 'Walk-in Client')
    recipient_contact = sale.customer_email or (sale.customer.email if sale.customer else '')
    bill_to = [Paragraph('BILL TO', styles['InvoiceLabel']), Paragraph(f'<b>{escape(recipient)}</b>', styles['Normal']), Paragraph(f'{escape(recipient_contact)}{" · " if recipient_contact and sale.customer_phone else ""}{escape(sale.customer_phone or "")}', styles['InvoiceSmall'])]
    payment_details = [Paragraph('PAYMENT DETAILS', styles['InvoiceLabel']), Paragraph(f'Method: {escape(sale.get_payment_method_display())}', styles['InvoiceSmall']), Paragraph(f'Reference: {escape(transaction_code or "Not provided")}', styles['InvoiceSmall']), Paragraph(f'Status: {sale.get_payment_status_display()}', styles['InvoiceSmall'])]
    info_table = Table([[bill_to, payment_details]], colWidths=[85 * mm, 85 * mm])
    info_table.setStyle(TableStyle([('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#cdd6d1')), ('LINEBEFORE', (1, 0), (1, 0), 0.5, colors.HexColor('#cdd6d1')), ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('LEFTPADDING', (0, 0), (-1, -1), 8), ('RIGHTPADDING', (0, 0), (-1, -1), 8), ('TOPPADDING', (0, 0), (-1, -1), 8), ('BOTTOMPADDING', (0, 0), (-1, -1), 8)]))
    story.extend([info_table, Spacer(1, 7 * mm)])

    table_data = [[Paragraph('<b>Service / Product</b>', styles['InvoiceSmall']), Paragraph('<b>Staff</b>', styles['InvoiceSmall']), Paragraph('<b>Qty</b>', styles['InvoiceSmall']), Paragraph(f'<b>Unit Price ({escape(currency)})</b>', styles['InvoiceSmall']), Paragraph(f'<b>Amount ({escape(currency)})</b>', styles['InvoiceSmall'])]]
    for item in items:
        table_data.append([Paragraph(escape(item.product_name), styles['Normal']), Paragraph(escape(served_by.get('name', '-')), styles['InvoiceSmall']), str(item.quantity), f'{item.unit_price:,.2f}', f'{item.total:,.2f}'])
    invoice_table = Table(table_data, colWidths=[57 * mm, 35 * mm, 18 * mm, 30 * mm, 30 * mm], repeatRows=1)
    invoice_table.setStyle(TableStyle([('GRID', (0, 0), (-1, -1), 0.35, colors.HexColor('#dfe7e3')), ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f4f8f6')), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('ALIGN', (2, 1), (-1, -1), 'RIGHT'), ('TOPPADDING', (0, 0), (-1, -1), 8), ('BOTTOMPADDING', (0, 0), (-1, -1), 8)]))
    story.extend([invoice_table, Spacer(1, 7 * mm)])

    totals = [['Subtotal', f'{currency} {sale.subtotal:,.2f}']]
    if sale.tax:
        totals.append(['Tax', f'{currency} {sale.tax:,.2f}'])
    if sale.discount:
        totals.append(['Discount', f'- {currency} {sale.discount:,.2f}'])
    totals.append(['Total Amount Due', f'{currency} {sale.total:,.2f}'])
    totals_table = Table([[Paragraph(label, styles['InvoiceTotal'] if label == 'Total Amount Due' else styles['Normal']), Paragraph(value, styles['InvoiceTotal'] if label == 'Total Amount Due' else styles['Normal'])] for label, value in totals], colWidths=[125 * mm, 45 * mm])
    totals_table.setStyle(TableStyle([('ALIGN', (1, 0), (1, -1), 'RIGHT'), ('LINEABOVE', (0, -1), (-1, -1), 0.7, colors.HexColor('#9bb8aa')), ('TOPPADDING', (0, 0), (-1, -1), 5), ('BOTTOMPADDING', (0, 0), (-1, -1), 5)]))
    story.append(totals_table)
    if invoice_settings and (invoice_settings.invoice_terms or invoice_settings.invoice_footer):
        notes = [Paragraph('<b>NOTES</b>', styles['InvoiceLabel'])]
        if invoice_settings.invoice_terms:
            notes.append(Paragraph(f'<b>Payment terms:</b> {escape(invoice_settings.invoice_terms)}', styles['InvoiceSmall']))
        if invoice_settings.invoice_footer:
            notes.append(Paragraph(escape(invoice_settings.invoice_footer), styles['InvoiceSmall']))
        story.extend([Spacer(1, 10 * mm), Table([[notes]], colWidths=[170 * mm], style=TableStyle([('LINEABOVE', (0, 0), (-1, 0), 0.5, colors.HexColor('#dfe7e3')), ('TOPPADDING', (0, 0), (-1, -1), 8)]))])
    story.append(Spacer(1, 8 * mm))
    story.append(Paragraph('Thank you for choosing us. We look forward to serving you again.', styles['InvoiceSmall']))
    document.build(story)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{sale.sale_number}.pdf"'
    return response

@login_required
@business_required
@permission_required('record_sales')
def sale_update_view(request, sale_id):
    """Update a sale."""
    sale = get_object_or_404(Sale, id=sale_id, business=request.user.business)
    business = request.user.business
    
    # Don't allow editing if payment is completed
    if sale.payment_status == 'PAID':
        messages.warning(request, 'This sale has been paid and cannot be edited.')
        return redirect('sales:detail', sale_id=sale.id)
    
    if request.method == 'POST':
        form = SaleForm(request.POST, instance=sale, business=business)
        formset = SaleItemFormSet(request.POST, instance=sale, business=business)
        
        if form.is_valid() and formset.is_valid():
            with transaction.atomic():
                # Update sale
                sale = form.save()
                sale.metadata = _sale_metadata_from_form(form, sale.metadata)
                sale.save(update_fields=['metadata', 'updated_at'])
                
                # Update stock for changed items
                for item_form in formset:
                    if item_form.cleaned_data:
                        product = item_form.cleaned_data.get('product')
                        if product:
                            # Get original quantity if updating existing item
                            if item_form.instance.pk:
                                original_qty = item_form.instance.quantity
                                new_qty = item_form.cleaned_data['quantity']
                                diff = new_qty - original_qty
                                product.current_stock -= diff
                                product.save()
                
                formset.save()
                
                messages.success(request, f'Sale #{sale.sale_number} updated successfully!')
                return redirect('sales:detail', sale_id=sale.id)
    else:
        form = SaleForm(instance=sale, business=business)
        formset = SaleItemFormSet(instance=sale, business=business)
    
    return render(request, 'sales/form.html', {
        'form': form,
        'formset': formset,
        'sale': sale,
        'title': f'Edit Sale #{sale.sale_number}',
        'sale_template': sale_template_for_business(business),
    })

@login_required
@business_required
@require_POST
@permission_required('record_sales')
def sale_delete_view(request, sale_id):
    """Delete a sale (only if not paid)."""
    sale = get_object_or_404(Sale, id=sale_id, business=request.user.business)
    
    if sale.payment_status == 'PAID':
        messages.error(request, 'Cannot delete a paid sale.')
        return redirect('sales:detail', sale_id=sale.id)
    
    with transaction.atomic():
        # Restore stock
        for item in sale.sale_items.all():
            product = item.product
            product.current_stock += item.quantity
            product.save()
        
        sale_number = sale.sale_number
        sale.delete()
        
        messages.success(request, f'Sale #{sale_number} deleted successfully!')
        return redirect('sales:list')

# === Payment Views ===

@login_required
@business_required
@permission_required('record_sales')
def payment_create_view(request, sale_id):
    """Process a payment for a sale."""
    sale = get_object_or_404(Sale, id=sale_id, business=request.user.business)
    
    if sale.payment_status == 'PAID':
        messages.warning(request, 'This sale is already fully paid.')
        return redirect('sales:detail', sale_id=sale.id)
    
    if request.method == 'POST':
        form = PaymentForm(request.POST)
        if form.is_valid():
            mpesa_reference = form.cleaned_data.get("reference_number", "").strip().upper()
            if form.cleaned_data["payment_method"] == "M-PESA" and not mpesa_reference:
                form.add_error("reference_number", "Enter the M-Pesa receipt code.")
            if mpesa_reference and (
                Payment.objects.filter(business=sale.business, mpesa_receipt=mpesa_reference).exists()
                or MpesaTransaction.objects.filter(business=sale.business, mpesa_receipt=mpesa_reference).exists()
            ):
                form.add_error("reference_number", "This M-Pesa receipt has already been used for this business.")
        if form.is_valid():
            with transaction.atomic():
                payment = form.save(commit=False)
                payment.sale = sale
                payment.business = request.user.business
                payment.created_by = request.user
                is_manual_mpesa = payment.payment_method == "M-PESA"
                payment.payment_status = "PENDING" if is_manual_mpesa else "COMPLETED"
                payment.is_verified = not is_manual_mpesa
                payment.verification_source = "MANUAL" if is_manual_mpesa else "CASHIER"
                if is_manual_mpesa:
                    payment.mpesa_receipt = payment.reference_number.strip().upper()
                payment.save()
                
                if not is_manual_mpesa:
                    sale.amount_paid += payment.amount
                    sale.save()
                
                # Log activity
                UserActivity.objects.create(
                    user=request.user,
                    action='CREATE',
                    model_name='Payment',
                    object_id=str(payment.id),
                    changes={'amount': float(payment.amount), 'method': payment.payment_method},
                    business=request.user.business,
                    ip_address=request.META.get('REMOTE_ADDR'),
                    user_agent=request.META.get('HTTP_USER_AGENT', '')
                )
                
                if is_manual_mpesa:
                    messages.info(request, "Manual M-Pesa receipt recorded as unverified. A manager must approve it before the sale is marked paid.")
                else:
                    messages.success(request, f'Payment of KSh {payment.amount:,.2f} received successfully!')
                return redirect('sales:detail', sale_id=sale.id)
    else:
        form = PaymentForm()
    
    return render(request, 'sales/payment.html', {
        'form': form,
        'sale': sale,
        'title': f'Process Payment - Sale #{sale.sale_number}',
    })


def _is_mpesa_manager(user):
    return user.is_authenticated and (user.is_superuser or user.role in {"OWNER", "MANAGER", "ADMIN"})


@login_required
@business_required
@role_required(["OWNER", "ADMIN", "SUPER_ADMIN"])
@require_POST
def mpesa_settings_save_view(request):
    business = request.user.business
    shortcode = request.POST.get("shortcode", "").strip()
    shortcode_type = request.POST.get("shortcode_type", "PAYBILL").upper()
    environment = request.POST.get("environment", "sandbox").lower()
    passkey = request.POST.get("passkey", "")
    if not shortcode or len(shortcode) > 20 or not shortcode.isdigit():
        messages.error(request, "Enter a valid numeric M-Pesa shortcode.")
        return redirect("businesses:settings")
    if shortcode_type not in {"TILL", "PAYBILL"} or environment not in {"sandbox", "production"}:
        messages.error(request, "Choose a valid shortcode type and Daraja environment.")
        return redirect("businesses:settings")
    configuration, _ = MpesaBusinessSettings.objects.get_or_create(
        business=business,
        defaults={"shortcode": shortcode, "shortcode_type": shortcode_type, "environment": environment},
    )
    configuration.shortcode = shortcode
    configuration.shortcode_type = shortcode_type
    configuration.environment = environment
    if passkey:
        try:
            configuration.set_passkey(passkey)
        except DarajaError as error:
            messages.error(request, str(error))
            return redirect("businesses:settings")
    configuration.save()
    messages.success(request, "M-Pesa settings saved. The passkey is encrypted and will not be shown again.")
    return redirect("businesses:settings")


@login_required
@business_required
@role_required(["OWNER", "ADMIN", "SUPER_ADMIN"])
@require_POST
def mpesa_test_connection_view(request):
    configuration = MpesaBusinessSettings.objects.filter(business=request.user.business).first()
    if not configuration or not configuration.encrypted_passkey:
        return JsonResponse({"success": False, "message": "Save a shortcode and passkey first."}, status=400)
    try:
        test_daraja_connection(configuration)
    except DarajaError as error:
        return JsonResponse({"success": False, "message": str(error)}, status=502)
    return JsonResponse({"success": True, "message": f"Connected to Daraja {configuration.environment}."})


@login_required
@business_required
@role_required(["OWNER", "ADMIN", "SUPER_ADMIN"])
@require_POST
def mpesa_register_c2b_view(request):
    configuration = MpesaBusinessSettings.objects.filter(business=request.user.business).first()
    if not configuration or not configuration.encrypted_passkey:
        return JsonResponse({"success": False, "message": "Save the M-Pesa shortcode and passkey first."}, status=400)
    try:
        response = register_c2b_urls(settings_obj=configuration, request=request)
    except DarajaError as error:
        return JsonResponse({"success": False, "message": str(error)}, status=502)
    if str(response.get("ResponseCode", "")) != "0":
        return JsonResponse({"success": False, "message": str(response.get("ResponseDescription", "Safaricom did not register the URLs."))}, status=400)
    return JsonResponse({"success": True, "message": "C2B validation and confirmation URLs registered with Safaricom."})


@login_required
@business_required
@permission_required("record_sales")
@require_POST
def mpesa_stk_start_view(request, sale_id):
    sale = get_object_or_404(Sale, pk=sale_id, business=request.user.business)
    if sale.payment_status == "PAID" or sale.total <= sale.amount_paid:
        return JsonResponse({"error": "This sale is already paid."}, status=409)
    configuration = MpesaBusinessSettings.objects.filter(business=sale.business).first()
    if not configuration or not configuration.encrypted_passkey:
        return JsonResponse({"error": "Ask the business owner to configure Daraja M-Pesa first."}, status=400)
    if MpesaTransaction.objects.filter(
        sale=sale,
        transaction_type="STK",
        status__in=["initiated", "pending"],
        created_at__gte=timezone.now() - timedelta(seconds=90),
    ).exists():
        return JsonResponse({"error": "An M-Pesa request is already waiting for confirmation."}, status=409)
    try:
        phone = normalize_phone(request.POST.get("phone"))
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    amount_due = sale.total - sale.amount_paid
    if amount_due != amount_due.to_integral_value():
        return JsonResponse({"error": "STK Push supports whole Kenyan shillings. Use manual entry for this amount."}, status=400)
    mpesa_transaction = MpesaTransaction.objects.create(
        business=sale.business,
        sale=sale,
        transaction_type="STK",
        phone=phone,
        amount=amount_due,
        status="initiated",
    )
    try:
        response = initiate_stk_push(
            settings_obj=configuration,
            request=request,
            transaction=mpesa_transaction,
            phone=phone,
        )
    except DarajaError as error:
        mpesa_transaction.status = "failed"
        mpesa_transaction.result_description = str(error)
        mpesa_transaction.save(update_fields=["status", "result_description", "updated_at"])
        return JsonResponse({"error": str(error), "transaction_id": str(mpesa_transaction.pk)}, status=502)
    if str(response.get("ResponseCode", "")) != "0" or not response.get("CheckoutRequestID"):
        mpesa_transaction.status = "failed"
        mpesa_transaction.result_code = str(response.get("ResponseCode", "ERROR"))[:20]
        mpesa_transaction.result_description = str(response.get("ResponseDescription", "Daraja rejected the STK request."))[:1000]
        mpesa_transaction.save(update_fields=["status", "result_code", "result_description", "updated_at"])
        return JsonResponse({"error": mpesa_transaction.result_description}, status=502)
    mpesa_transaction.status = "pending"
    mpesa_transaction.checkout_request_id = str(response["CheckoutRequestID"])[:100]
    mpesa_transaction.merchant_request_id = str(response.get("MerchantRequestID", ""))[:100]
    mpesa_transaction.result_description = str(response.get("CustomerMessage", "STK request sent."))[:1000]
    mpesa_transaction.save(update_fields=[
        "status", "checkout_request_id", "merchant_request_id", "result_description", "updated_at",
    ])
    queue_business_event(sale.business_id, "mpesa_transaction", "CREATE", mpesa_transaction.pk)
    return JsonResponse({
        "transaction_id": str(mpesa_transaction.pk),
        "status": mpesa_transaction.status,
        "message": mpesa_transaction.result_description,
        "status_url": reverse("sales:mpesa_stk_status", kwargs={"transaction_id": mpesa_transaction.pk}),
        "cancel_url": reverse("sales:mpesa_stk_cancel", kwargs={"transaction_id": mpesa_transaction.pk}),
    })


@login_required
@business_required
@permission_required("record_sales")
@require_GET
def mpesa_stk_status_view(request, transaction_id):
    mpesa_transaction = get_object_or_404(
        MpesaTransaction, pk=transaction_id, business=request.user.business
    )
    if mpesa_transaction.status == "pending" and mpesa_transaction.created_at <= timezone.now() - timedelta(seconds=90):
        mpesa_transaction.status = "timeout"
        mpesa_transaction.result_description = "No confirmation arrived within 90 seconds."
        mpesa_transaction.save(update_fields=["status", "result_description", "updated_at"])
        queue_business_event(mpesa_transaction.business_id, "mpesa_transaction", "UPDATE", mpesa_transaction.pk)
    response = JsonResponse({
        "status": mpesa_transaction.status,
        "message": mpesa_transaction.result_description,
        "receipt": mpesa_transaction.mpesa_receipt,
    })
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@business_required
@permission_required("record_sales")
@require_POST
def mpesa_stk_cancel_view(request, transaction_id):
    mpesa_transaction = get_object_or_404(
        MpesaTransaction, pk=transaction_id, business=request.user.business
    )
    if mpesa_transaction.status == "pending":
        mpesa_transaction.status = "cancelled"
        mpesa_transaction.result_description = "Cashier stopped waiting for the STK response."
        mpesa_transaction.save(update_fields=["status", "result_description", "updated_at"])
        queue_business_event(mpesa_transaction.business_id, "mpesa_transaction", "UPDATE", mpesa_transaction.pk)
    return JsonResponse({"status": mpesa_transaction.status})


@csrf_exempt
@require_POST
def mpesa_stk_callback_view(request, callback_token):
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = {}
    if isinstance(payload, dict):
        process_stk_callback(callback_token=callback_token, payload=payload)
    return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})


@csrf_exempt
@require_POST
def mpesa_c2b_validation_view(request, callback_token):
    exists = MpesaBusinessSettings.objects.filter(callback_token=callback_token).exists()
    response = JsonResponse({
        "ResultCode": 0 if exists else 1,
        "ResultDesc": "Accepted" if exists else "Rejected",
    })
    return response


@csrf_exempt
@require_POST
def mpesa_c2b_confirmation_view(request, callback_token):
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = {}
    if isinstance(payload, dict):
        process_c2b_confirmation(callback_token=callback_token, payload=payload)
    return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})


@login_required
@business_required
@permission_required("record_sales")
@require_GET
def mpesa_unmatched_view(request):
    from customers.models import Customer

    transactions = MpesaTransaction.objects.filter(
        business=request.user.business,
        transaction_type__in=["C2B", "STK"],
        status="success",
        sale__isnull=True,
    ).exclude(customer_credit__isnull=False).order_by("-created_at")
    customer_credits = CustomerMpesaCredit.objects.filter(
        business=request.user.business,
    ).select_related("customer", "transaction").order_by("-created_at")[:100]
    sales = Sale.objects.filter(
        business=request.user.business,
        payment_status__in=["PENDING", "PARTIAL"],
    ).order_by("-sale_date")[:200]
    customers = Customer.objects.filter(business=request.user.business, is_active=True).order_by("name")
    return render(request, "sales/mpesa_unmatched.html", {
        "transactions": transactions,
        "sales": sales,
        "customers": customers,
        "customer_credits": customer_credits,
        "title": "Unmatched M-Pesa payments",
    })


@login_required
@business_required
@permission_required("record_sales")
@require_POST
@transaction.atomic
def mpesa_attach_unmatched_view(request, transaction_id):
    mpesa_transaction = get_object_or_404(
        MpesaTransaction.objects.select_for_update(),
        pk=transaction_id,
        business=request.user.business,
        transaction_type__in=["C2B", "STK"],
        status="success",
        sale__isnull=True,
    )
    target_type = request.POST.get("target_type")
    target_id = request.POST.get("target_id")
    if target_type == "sale":
        sale = get_object_or_404(
            Sale.objects.select_for_update(),
            pk=target_id,
            business=request.user.business,
            payment_status__in=["PENDING", "PARTIAL"],
        )
        due = sale.total - sale.amount_paid
        if mpesa_transaction.amount > due:
            messages.error(request, "This payment is larger than the sale balance. Choose another sale or allocate it as customer credit.")
            return redirect("sales:mpesa_unmatched")
        try:
            with transaction.atomic():
                payment = Payment.objects.create(
                    sale=sale,
                    business=request.user.business,
                    amount=mpesa_transaction.amount,
                    payment_method="M-PESA",
                    payment_status="COMPLETED",
                    mpesa_phone=mpesa_transaction.phone,
                    mpesa_receipt=mpesa_transaction.mpesa_receipt,
                    reference_number=mpesa_transaction.mpesa_receipt,
                    receipt_number=sale.sale_number,
                    notes="Verified Daraja C2B payment allocated to sale.",
                    created_by=request.user,
                    is_verified=True,
                    verification_source="DARAJA_C2B",
                    metadata={"mpesa_transaction_id": str(mpesa_transaction.pk)},
                )
                sale.amount_paid += payment.amount
                sale.save()
                mpesa_transaction.sale = sale
                mpesa_transaction.save(update_fields=["sale", "updated_at"])
        except IntegrityError:
            messages.error(request, "This M-Pesa receipt has already been allocated. Refresh and review the transaction.")
            return redirect("sales:mpesa_unmatched")
        messages.success(request, f"Payment {mpesa_transaction.mpesa_receipt} allocated to sale {sale.sale_number}.")
    elif target_type == "customer":
        customer = get_object_or_404(
            Customer.objects.select_for_update(),
            pk=target_id,
            business=request.user.business,
            is_active=True,
        )
        try:
            with transaction.atomic():
                CustomerMpesaCredit.objects.create(
                    business=request.user.business,
                    customer=customer,
                    transaction=mpesa_transaction,
                    amount=mpesa_transaction.amount,
                    created_by=request.user,
                )
                mpesa_transaction.customer = customer
                mpesa_transaction.save(update_fields=["customer", "updated_at"])
        except IntegrityError:
            messages.error(request, "This payment has already been allocated.")
            return redirect("sales:mpesa_unmatched")
        messages.success(request, f"Payment {mpesa_transaction.mpesa_receipt} added to {customer.name}'s customer credit.")
    else:
        messages.error(request, "Choose a sale or customer credit account.")
    return redirect("sales:mpesa_unmatched")


@login_required
@business_required
@require_POST
@transaction.atomic
def mpesa_approve_manual_sale_view(request, sale_id):
    if not _is_mpesa_manager(request.user):
        return JsonResponse({"error": "Only a manager or owner can approve manual M-Pesa receipts."}, status=403)
    sale = get_object_or_404(
        Sale.objects.select_for_update(), pk=sale_id, business=request.user.business
    )
    receipt = str(sale.metadata.get("transaction_code", "")).strip().upper()
    if sale.payment_method != "M-PESA" or not receipt or sale.metadata.get("manual_mpesa_status") != "unverified":
        return JsonResponse({"error": "No unverified manual M-Pesa receipt is waiting for approval."}, status=409)
    amount = sale.total - sale.amount_paid
    try:
        with transaction.atomic():
            payment = Payment.objects.select_for_update().filter(
                business=sale.business,
                sale=sale,
                mpesa_receipt=receipt,
                is_verified=False,
                payment_status="PENDING",
            ).first()
            if payment:
                payment.amount = amount
                payment.payment_status = "COMPLETED"
                payment.is_verified = True
                payment.verification_source = "MANUAL_OVERRIDE"
                payment.notes = "Manual M-Pesa receipt approved by a manager."
                payment.metadata = {"manual_override": True}
                payment.save(update_fields=[
                    "amount", "payment_status", "is_verified", "verification_source",
                    "notes", "metadata", "updated_at",
                ])
            else:
                if Payment.objects.filter(business=sale.business, mpesa_receipt=receipt).exists():
                    return JsonResponse({"error": "This receipt code has already been recorded."}, status=409)
                payment = Payment.objects.create(
                    sale=sale,
                    business=sale.business,
                    amount=amount,
                    payment_method="M-PESA",
                    payment_status="COMPLETED",
                    mpesa_phone=sale.customer_phone,
                    mpesa_receipt=receipt,
                    reference_number=receipt,
                    receipt_number=sale.sale_number,
                    notes="Manual M-Pesa receipt approved by a manager.",
                    created_by=request.user,
                    is_verified=True,
                    verification_source="MANUAL_OVERRIDE",
                    metadata={"manual_override": True},
                )
            sale.amount_paid += amount
            sale.metadata["manual_mpesa_status"] = "approved"
            sale.save(update_fields=[
                "amount_paid", "payment_status", "balance_due", "total", "metadata", "updated_at",
            ])
            UserActivity.objects.create(
                user=request.user,
                action="UPDATE",
                model_name="Manual M-Pesa Override",
                object_id=str(payment.pk),
                changes={"sale_number": sale.sale_number, "receipt": receipt, "amount": str(payment.amount)},
                business=sale.business,
                ip_address=request.META.get("REMOTE_ADDR"),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )
    except IntegrityError:
        return JsonResponse({"error": "Receipt was used by another payment. No approval was recorded."}, status=409)
    return JsonResponse({"success": True, "message": "Manual M-Pesa receipt approved and sale updated."})


@login_required
@business_required
@require_POST
@transaction.atomic
def mpesa_approve_manual_payment_view(request, payment_id):
    if not _is_mpesa_manager(request.user):
        return JsonResponse({"error": "Only a manager or owner can approve manual M-Pesa receipts."}, status=403)
    payment = get_object_or_404(
        Payment.objects.select_for_update(),
        pk=payment_id,
        business=request.user.business,
        payment_method="M-PESA",
        is_verified=False,
        payment_status="PENDING",
    )
    sale = payment.sale
    if payment.amount > sale.total - sale.amount_paid:
        return JsonResponse({"error": "Payment exceeds the remaining sale balance."}, status=400)
    with transaction.atomic():
        payment.payment_status = "COMPLETED"
        payment.is_verified = True
        payment.verification_source = "MANUAL_OVERRIDE"
        payment.notes = f"{payment.notes}\nApproved by {request.user.email}."
        payment.save(update_fields=["payment_status", "is_verified", "verification_source", "notes", "updated_at"])
        sale.amount_paid += payment.amount
        sale.save()
        UserActivity.objects.create(
            user=request.user,
            action="UPDATE",
            model_name="Manual M-Pesa Override",
            object_id=str(payment.pk),
            changes={"sale_number": sale.sale_number, "receipt": payment.mpesa_receipt, "amount": str(payment.amount)},
            business=sale.business,
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
    return JsonResponse({"success": True, "message": "Manual M-Pesa receipt approved."})

@login_required
@business_required
@permission_required('record_sales')
def payment_receipt_view(request, payment_id):
    """View and print payment receipt."""
    payment = get_object_or_404(Payment, id=payment_id, business=request.user.business)
    sale = payment.sale
    
    return render(request, 'sales/receipt.html', {
        'payment': payment,
        'sale': sale,
        'business': request.user.business,
        'title': f'Receipt - {payment.payment_number}',
    })

# === Return Views ===

@login_required
@business_required
@permission_required('record_sales')
def return_create_view(request, sale_id):
    """Process a return for a sale."""
    sale = get_object_or_404(Sale, id=sale_id, business=request.user.business)
    
    if request.method == 'POST':
        form = ReturnForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                return_obj = form.save(commit=False)
                return_obj.sale = sale
                return_obj.business = request.user.business
                return_obj.created_by = request.user
                return_obj.save()
                
                # Update stock
                items_data = return_obj.items
                for product_id, quantity in items_data.items():
                    try:
                        product = Product.objects.get(id=product_id, business=request.user.business)
                        product.current_stock += quantity
                        product.save()
                    except Product.DoesNotExist:
                        pass
                
                # Update sale total
                sale.total -= return_obj.refund_amount
                sale.save()
                
                messages.success(request, f'Return #{return_obj.return_number} processed successfully!')
                return redirect('sales:detail', sale_id=sale.id)
    else:
        # Pre-populate with sale items
        initial_items = {}
        for item in sale.sale_items.all():
            initial_items[str(item.product.id)] = item.quantity
        form = ReturnForm(initial={'items': json.dumps(initial_items)})
    
    return render(request, 'sales/return_form.html', {
        'form': form,
        'sale': sale,
        'title': f'Process Return - Sale #{sale.sale_number}',
    })

# === API Views ===

@login_required
@business_required
@require_GET
def offline_catalog_view(request):
    business = request.user.business
    if business.business_type != "RETAIL":
        return JsonResponse({"error": "Offline checkout is available for retail businesses only."}, status=404)
    if not request.user.has_permission("record_sales"):
        return JsonResponse({"error": "You do not have permission to record sales."}, status=403)

    products = list(
        Product.objects.filter(business=business, is_active=True)
        .order_by("name")
        .values(
            "id", "name", "sku", "barcode", "selling_price", "current_stock", "is_taxable",
        )
    )
    for product in products:
        product["id"] = str(product["id"])
        product["selling_price"] = str(product["selling_price"])

    customers = Customer.objects.filter(
        business=business,
        is_active=True,
    ).annotate(
        credit_balance=Sum(
            "sales__balance_due",
            filter=Q(
                sales__business=business,
                sales__payment_method="CREDIT",
                sales__balance_due__gt=0,
            ),
        )
    ).order_by("name").values(
        "id", "name", "credit_limit", "credit_balance",
    )
    customer_rows = []
    for customer in customers:
        customer_rows.append({
            "id": str(customer["id"]),
            "name": customer["name"],
            "credit_limit": str(customer["credit_limit"]),
            "credit_balance": str(customer["credit_balance"] or Decimal("0")),
        })

    branches = list(
        business.branches.filter(is_active=True)
        .order_by("-is_main", "name")
        .values("id", "name", "is_main")
    )
    for branch in branches:
        branch["id"] = str(branch["id"])

    settings = BusinessSettings.objects.filter(business=business).first()
    tax = (
        {"enabled": False, "rate": "0", "inclusive": False}
        if business.business_type == "RETAIL"
        else {
            "enabled": settings.tax_enabled if settings else True,
            "rate": str(settings.tax_rate if settings else Decimal("16")),
            "inclusive": settings.tax_inclusive if settings else True,
        }
    )
    response = JsonResponse({
        "business_id": str(business.pk),
        "user_id": str(request.user.pk),
        "generated_at": timezone.now().isoformat(),
        "cashier_name": request.user.get_full_name() or request.user.email,
        "currency": business.currency or "KES",
        "products": products,
        "customers": customer_rows,
        "branches": branches,
        "tax": tax,
    })
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@business_required
@require_POST
def offline_sales_sync_view(request):
    business = request.user.business
    if business.business_type != "RETAIL":
        return JsonResponse({"error": "Offline checkout is available for retail businesses only."}, status=404)
    if not request.user.has_permission("record_sales"):
        return JsonResponse({"error": "You do not have permission to record sales."}, status=403)
    try:
        body = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Request body must be valid JSON."}, status=400)
    queued_sales = body.get("sales") if isinstance(body, dict) else None
    if not isinstance(queued_sales, list) or not queued_sales or len(queued_sales) > 25:
        return JsonResponse({"error": "Submit between 1 and 25 queued sales per batch."}, status=400)

    results = []
    for payload in queued_sales:
        client_sale_id = str(payload.get("client_sale_id", "")) if isinstance(payload, dict) else ""
        try:
            with transaction.atomic():
                result = sync_one_offline_sale(
                    user=request.user,
                    business=business,
                    payload=payload,
                )
            result["client_sale_id"] = client_sale_id
            results.append(result)
        except OfflineSaleError as error:
            results.append({
                "client_sale_id": client_sale_id,
                "status": "failed",
                "reason": str(error),
            })

    response = JsonResponse({"results": results})
    response["Cache-Control"] = "private, no-store"
    return response


def offline_service_worker_view(request):
    worker_path = finders.find("js/offline-sales-sw.js")
    if not worker_path:
        return HttpResponse("Offline worker is unavailable.", status=404)
    with open(worker_path, "r", encoding="utf-8") as worker_file:
        response = HttpResponse(worker_file.read(), content_type="application/javascript")
    response["Service-Worker-Allowed"] = "/sales/"
    response["Cache-Control"] = "no-cache"
    return response


@login_required
@business_required
@permission_required('record_sales')
def get_sale_stats(request):
    """Get sales statistics for dashboard."""
    business = request.user.business
    today = timezone.now().date()
    
    # Today's stats
    today_sales = Sale.objects.filter(business=business, sale_date__date=today)
    
    # This week
    week_start = today - timedelta(days=today.weekday())
    week_sales = Sale.objects.filter(business=business, sale_date__date__gte=week_start)
    
    # This month
    month_start = today.replace(day=1)
    month_sales = Sale.objects.filter(business=business, sale_date__date__gte=month_start)
    
    data = {
        'today': {
            'count': today_sales.count(),
            'revenue': today_sales.aggregate(total=Sum('total'))['total'] or 0,
        },
        'week': {
            'count': week_sales.count(),
            'revenue': week_sales.aggregate(total=Sum('total'))['total'] or 0,
        },
        'month': {
            'count': month_sales.count(),
            'revenue': month_sales.aggregate(total=Sum('total'))['total'] or 0,
        },
        'top_products': list(
            SaleItem.objects.filter(
                sale__business=business,
                sale__sale_date__date__gte=month_start
            ).values('product__name').annotate(
                total_sold=Sum('quantity'),
                total_revenue=Sum('total')
            ).order_by('-total_sold')[:10]
        ),
        'payment_methods': list(
            Sale.objects.filter(business=business).values('payment_method').annotate(
                count=Count('id'),
                total=Sum('total')
            ).order_by('-total')
        ),
    }
    
    return JsonResponse(data)

@login_required
@business_required
@permission_required('record_sales')
def get_sale_by_invoice(request):
    """Get sale details by invoice number."""
    invoice = request.GET.get('invoice')
    if not invoice:
        return JsonResponse({'error': 'Invoice number required'}, status=400)
    
    try:
        sale = Sale.objects.get(sale_number=invoice, business=request.user.business)
        items = sale.sale_items.values(
            'product__name', 'quantity', 'unit_price', 'total'
        )
        
        return JsonResponse({
            'id': str(sale.id),
            'sale_number': sale.sale_number,
            'customer_name': sale.customer_name,
            'customer_phone': sale.customer_phone,
            'total': float(sale.total),
            'payment_status': sale.payment_status,
            'items': list(items),
        })
    except Sale.DoesNotExist:
        return JsonResponse({'error': 'Sale not found'}, status=404)

@login_required
@business_required
@permission_required('record_sales')
def export_sales_csv(request):
    """Export sales to CSV."""
    business = request.user.business
    date_from = request.GET.get('date_from')
    date_to = request.GET.get('date_to')
    
    sales = Sale.objects.filter(business=business)
    
    if date_from:
        sales = sales.filter(sale_date__date__gte=date_from)
    if date_to:
        sales = sales.filter(sale_date__date__lte=date_to)
    
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="sales_{timezone.now().strftime("%Y%m%d")}.csv"'
    
    writer = csv.writer(response)
    writer.writerow([
        'Invoice #', 'Date', 'Customer', 'Phone', 'Subtotal', 'Tax', 
        'Discount', 'Total', 'Payment Method', 'Payment Status'
    ])
    
    for sale in sales:
        writer.writerow([
            sale.sale_number,
            sale.sale_date.strftime('%Y-%m-%d %H:%M'),
            sale.customer_name,
            sale.customer_phone,
            float(sale.subtotal),
            float(sale.tax),
            float(sale.discount),
            float(sale.total),
            sale.payment_method,
            sale.payment_status,
        ])
    
    return response