from django.shortcuts import render, redirect, get_object_or_404
from django.template.loader import render_to_string
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.paginator import Paginator
from django.core.mail import EmailMessage
from django.http import HttpResponse, JsonResponse
from io import BytesIO
from xml.sax.saxutils import escape
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum, Count, Avg
from django.utils import timezone
from django.urls import reverse
from businesses.models import BusinessSettings
from django.contrib.staticfiles import finders
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.csrf import csrf_exempt
import csv
import json
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import UUID

from .models import (
    CustomerMpesaCredit,
    MpesaBusinessSettings,
    MpesaTransaction,
    Sale,
    SaleItem,
    Payment,
    Return,
)
from .forms import (
    SaleForm,
    SaleItemFormSet,
    PaymentForm,
    ReturnForm,
    SaleSearchForm,
)
from products.models import Product, Category, ProductIdentificationRequest
from products.barcodes import barcode_lookup_values, canonical_gtin
from customers.models import Customer
from accounts.models import User, UserActivity
from inventory.models import InventoryTransaction
from accounts.decorators import business_required, permission_required, role_required
from businesses.capabilities import sale_template_for_business
from .offline_sales import OfflineSaleError, sync_one_offline_sale
from .mpesa import (
    DarajaError,
    initiate_stk_push,
    normalize_phone,
    register_c2b_urls,
    test_connection as test_daraja_connection,
)
from .mpesa_services import process_c2b_confirmation, process_stk_callback
from .payhero import (
    PayHeroError,
    callback_secret_matches,
    initiate_stk_push as initiate_payhero_stk_push,
    payhero_is_configured,
)
from .payhero_services import process_payhero_callback
from realtime.events import queue_business_event
from retail.models import RetailCreditDue


def _sale_metadata_from_form(form, existing=None):
    metadata = dict(existing or {})
    transaction_code = form.cleaned_data.get('transaction_code')
    if transaction_code:
        metadata['transaction_code'] = transaction_code
    return metadata


def _parse_cross_sell_events(raw):
    if not raw:
        return []
    try:
        events = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("Cross-sell tracking details are invalid.") from error
    if not isinstance(events, list) or len(events) > 30:
        raise ValueError("Cross-sell tracking details are invalid.")
    normalized = []
    seen = set()
    for event in events:
        if not isinstance(event, dict) or set(event) != {"source_product_id", "suggested_product_id"}:
            raise ValueError("Cross-sell tracking details are invalid.")
        try:
            source_id = str(UUID(str(event["source_product_id"])))
            suggested_id = str(UUID(str(event["suggested_product_id"])))
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError("Cross-sell tracking details are invalid.") from error
        if source_id == suggested_id:
            raise ValueError("A product cannot be its own cross-sell suggestion.")
        if (source_id, suggested_id) in seen:
            raise ValueError("Cross-sell tracking details contain a repeated pair.")
        seen.add((source_id, suggested_id))
        normalized.append({
            "source_product_id": source_id,
            "suggested_product_id": suggested_id,
        })
    return normalized


def _validated_cross_sell_events(business, sale_items, events):
    if not events:
        return []
    from ai_engine.profit_optimizer import often_bought_hints

    quantities = {
        str(item.product_id): item.quantity
        for item in sale_items
    }
    hints = often_bought_hints(
        business,
        [event["source_product_id"] for event in events],
    )
    validated = []
    for event in events:
        source_id = event["source_product_id"]
        suggested_id = event["suggested_product_id"]
        hint = hints.get(source_id)
        if (
            source_id in quantities
            and suggested_id in quantities
            and hint
            and hint["product_id"] == suggested_id
        ):
            validated.append({
                **event,
                "added_quantity": quantities[suggested_id],
            })
    return validated

# === Sale Views ===

@login_required
@business_required
def sale_list_view(request):
    """List sales for the current business with search and filters."""
    business = request.user.business
    if not (request.user.has_permission("record_sales") or request.user.role == "ACCOUNTANT"):
        return redirect("dashboard")
    sales = Sale.objects.filter(business=business)
    if request.user.role == "STAFF":
        sales = sales.filter(created_by=request.user)

    period = request.GET.get("period", "month")
    today = timezone.localdate()
    date_from = request.GET.get("date_from", "")
    date_to = request.GET.get("date_to", "")
    if period == "today" and not date_from:
        date_from = str(today)
    elif period == "week" and not date_from:
        date_from = str(today - timedelta(days=6))
    elif period == "month" and not date_from:
        date_from = str(today.replace(day=1))
    if date_to == "" and date_from:
        date_to = str(today)

    form = SaleSearchForm(request.GET or None)

    if form.is_valid():
        search = form.cleaned_data.get('search')
        if search:
            sales = sales.filter(
                Q(sale_number__icontains=search)
                | Q(customer_name__icontains=search)
                | Q(customer_phone__icontains=search)
                | Q(sale_items__product_name__icontains=search)
            ).distinct()
        date_from = form.cleaned_data.get('date_from')
        if date_from:
            sales = sales.filter(sale_date__date__gte=date_from)
        date_to = form.cleaned_data.get('date_to')
        if date_to:
            sales = sales.filter(sale_date__date__lte=date_to)
        payment_status = form.cleaned_data.get('payment_status')
        if payment_status:
            sales = sales.filter(payment_status=payment_status)
        payment_method = form.cleaned_data.get('payment_method')
        if payment_method:
            sales = sales.filter(payment_method=payment_method)
        min_amount = form.cleaned_data.get('min_amount')
        if min_amount:
            sales = sales.filter(total__gte=min_amount)
        max_amount = form.cleaned_data.get('max_amount')
        if max_amount:
            sales = sales.filter(total__lte=max_amount)

    cashier_id = request.GET.get('cashier', '')
    if cashier_id:
        sales = sales.filter(created_by_id=cashier_id)
    customer_id = request.GET.get("customer", "")
    if customer_id:
        sales = sales.filter(customer_id=customer_id)
    order_status = request.GET.get('order_status', '')
    if order_status:
        sales = sales.filter(order_status=order_status)
    hour = request.GET.get("hour", "")
    if hour:
        try:
            hour_value = int(hour)
        except ValueError:
            messages.error(request, "Choose a valid sale hour.")
        else:
            if 0 <= hour_value <= 23:
                sales = sales.filter(sale_date__hour=hour_value)
            else:
                messages.error(request, "Choose a valid sale hour.")
    weekday = request.GET.get("weekday", "")
    if weekday:
        try:
            weekday_value = int(weekday)
        except ValueError:
            messages.error(request, "Choose a valid weekday.")
        else:
            if 1 <= weekday_value <= 7:
                sales = sales.filter(sale_date__week_day=weekday_value)
            else:
                messages.error(request, "Choose a valid weekday.")

    tab = request.GET.get("tab", "all")
    if tab == "unpaid":
        sales = sales.filter(
            Q(payment_method="CREDIT", balance_due__gt=0)
            | Q(payment_status__in=["PENDING", "PARTIAL"])
        ).exclude(payment_status="REFUNDED")
    elif tab == "refunds":
        sales = sales.filter(
            Q(payment_status="REFUNDED") | Q(order_status="RETURNED") | Q(returns__status="PROCESSED")
        ).distinct()
    elif tab == "cancelled":
        sales = sales.filter(order_status="CANCELLED")

    sales = sales.select_related('customer', 'created_by').prefetch_related(
        'sale_items'
    ).order_by('-sale_date')
    page_obj = Paginator(sales, 20).get_page(request.GET.get('page'))
    today_sales = sales.filter(sale_date__date=timezone.localdate())
    revenue_sales = sales.exclude(
        Q(payment_status="REFUNDED") | Q(order_status__in=["CANCELLED", "RETURNED"])
    )
    stats = {
        'total_sales': sales.count(),
        'today_sales': today_sales.count(),
        'today_revenue': revenue_sales.filter(sale_date__date=timezone.localdate()).aggregate(total=Sum('total'))['total'] or 0,
        'total_revenue': revenue_sales.aggregate(total=Sum('total'))['total'] or 0,
        'collected': revenue_sales.aggregate(total=Sum('amount_paid'))['total'] or 0,
        'outstanding': revenue_sales.filter(payment_method="CREDIT").aggregate(total=Sum('balance_due'))['total'] or 0,
        'refunds': Payment.objects.filter(
            sale__in=sales,
            payment_status="REFUNDED",
        ).aggregate(total=Sum("amount"))["total"] or 0,
        'average_sale': sales.aggregate(avg=Avg('total'))['avg'] or 0,
        'pending_payments': sales.filter(payment_status='PENDING').count(),
    }
    cashiers = User.objects.filter(
        business=business, is_active=True, sales_created__isnull=False
    ).distinct().order_by('first_name', 'last_name')
    return render(request, 'sales/list.html', {
        'page_obj': page_obj,
        'form': form,
        'stats': stats,
        'cashiers': cashiers,
        'cashier_filter': cashier_id,
        'order_status_filter': order_status,
        'order_status_choices': Sale.ORDER_STATUS_CHOICES,
        'tab': tab,
        'period': period,
        'date_from': date_from,
        'date_to': date_to,
        'customer_filter': customer_id,
        'customers': Customer.objects.filter(business=business, is_active=True).order_by("name"),
        'can_manage': request.user.has_permission("manage_products") or request.user.has_permission("record_sales"),
        'accountant_readonly': request.user.role == "ACCOUNTANT",
        'title': 'Sales',
    })

@login_required
@business_required
@permission_required('record_sales')
def sale_create_view(request):
    """Create a retail sale from the business product catalog."""
    business = request.user.business
    business_settings, _ = BusinessSettings.objects.get_or_create(
        business=business,
        defaults={"accepted_payment_methods": ["CASH", "M-PESA", "CARD", "BANK", "CREDIT"]},
    )
    accepted_payment_methods = business_settings.accepted_payment_methods or [
        "CASH", "M-PESA", "CARD", "BANK", "CREDIT",
    ]
    invoice_mode = request.GET.get('mode') == 'invoice' or request.POST.get('mode') == 'invoice'
    start_stk_after_creation = False
    requested_credit_sale = request.method == "GET" and request.GET.get("credit") == "1"
    credit_sale_unavailable = (
        requested_credit_sale and "CREDIT" not in accepted_payment_methods
    )
    start_credit_sale = requested_credit_sale and not credit_sale_unavailable
    selected_customer_id = (
        request.POST.get("customer", "")
        if request.method == "POST"
        else request.GET.get("customer", "")
    )
    credit_sale_customer = None

    if request.method == 'POST':
        form = SaleForm(request.POST, business=business)
        formset = SaleItemFormSet(request.POST, business=business)
        quick_customer_name = request.POST.get('quick_customer_name', '').strip()
        quick_customer_phone = request.POST.get('quick_customer_phone', '').strip()
        if not form.data.get('customer') and quick_customer_name:
            customer, _ = Customer.objects.get_or_create(
                business=business,
                name=quick_customer_name,
                phone=quick_customer_phone,
                defaults={
                    'is_active': True,
                    'credit_limit': business_settings.default_credit_limit,
                },
            )
            mutable = request.POST.copy()
            mutable['customer'] = str(customer.pk)
            mutable['customer_name'] = customer.name
            mutable['customer_phone'] = customer.phone
            form = SaleForm(mutable, business=business)
        manual_mpesa_reference = request.POST.get('transaction_code', '').strip().upper()
        manual_mpesa_duplicate = (
            request.POST.get('payment_method') == 'M-PESA'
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
        split_payments = []
        split_payments_raw = request.POST.get('split_payments', '').strip()
        if split_payments_raw:
            try:
                split_payments = json.loads(split_payments_raw)
            except json.JSONDecodeError:
                form.add_error(None, 'Payment details are invalid. Please review the payment split.')
            if not isinstance(split_payments, list):
                split_payments = []
                form.add_error(None, 'Payment details are invalid. Please review the payment split.')
        try:
            cross_sell_events = _parse_cross_sell_events(
                request.POST.get("cross_sell_events", ""),
            )
        except ValueError as error:
            cross_sell_events = []
            form.add_error(None, str(error))

        if manual_mpesa_duplicate:
            form.add_error(
                'transaction_code',
                'This M-Pesa receipt has already been used for this business.',
            )

        if form.is_valid() and formset.is_valid() and not manual_mpesa_duplicate:
            credit_promised_to_pay_date = None
            if form.cleaned_data.get("payment_method") == "CREDIT":
                promised_date_value = request.POST.get("promised_to_pay_date", "").strip()
                try:
                    credit_promised_to_pay_date = datetime.strptime(
                        promised_date_value, "%Y-%m-%d"
                    ).date()
                except ValueError:
                    form.add_error(
                        None,
                        "Enter the customer's promised payment date for this credit sale.",
                    )
                else:
                    if credit_promised_to_pay_date < timezone.localdate():
                        form.add_error(
                            None,
                            "The promised payment date cannot be in the past.",
                        )
            for item_form in formset.forms:
                if (
                    not item_form.cleaned_data
                    or item_form.cleaned_data.get('DELETE', False)
                    or not item_form.cleaned_data.get('is_custom_item')
                ):
                    continue
                barcode = item_form.cleaned_data.get('custom_item_barcode', '').strip()
                gtin = canonical_gtin(barcode)
                if not gtin or not ProductIdentificationRequest.objects.filter(
                    business=business,
                    gtin=gtin,
                    status__in=["PENDING", "APPROVED"],
                ).exists():
                    item_form.add_error(
                        'product',
                        'A manager review request is required before selling this unlisted barcode.',
                    )

            credit_customer = form.cleaned_data.get('customer')
            if form.cleaned_data.get('payment_method') == 'CREDIT' and credit_customer:
                credit_total = sum(
                    (
                        item.cleaned_data['quantity'] * item.cleaned_data['unit_price']
                        for item in formset.forms
                        if item.cleaned_data and not item.cleaned_data.get('DELETE', False)
                    ),
                    Decimal('0'),
                ) - form.cleaned_data.get('discount', Decimal('0'))
                outstanding = Sale.objects.filter(
                    business=business,
                    customer=credit_customer,
                    payment_method='CREDIT',
                    balance_due__gt=0,
                ).aggregate(total=Sum('balance_due'))['total'] or Decimal('0')
                if outstanding + credit_total > credit_customer.credit_limit:
                    form.add_error(
                        'customer',
                        f'Credit limit exceeded. Available credit is '
                        f'{max(Decimal("0"), credit_customer.credit_limit - outstanding):,.2f}.',
                    )
            with transaction.atomic():
                requested_quantities = {}
                for item_form in formset.forms:
                    if not item_form.cleaned_data or item_form.cleaned_data.get('DELETE', False):
                        continue
                    product = item_form.cleaned_data['product']
                    if product is None:
                        continue
                    product_key = str(product.pk)
                    requested_quantities[product_key] = (
                        requested_quantities.get(product_key, 0)
                        + item_form.cleaned_data['quantity']
                    )
                locked_products = {
                    str(product.pk): product
                    for product in Product.objects.select_for_update().filter(
                        business=business, pk__in=requested_quantities
                    )
                }
                for product_key, quantity in requested_quantities.items():
                    product = locked_products.get(product_key)
                    item_form = next(
                        item for item in formset.forms
                        if item.cleaned_data
                        and not item.cleaned_data.get('DELETE', False)
                        and str(item.cleaned_data['product'].pk) == product_key
                    )
                    if product is None:
                        item_form.add_error(
                            'product',
                            'This product is no longer available. Refresh and try again.',
                        )
                    elif quantity > product.current_stock and not business_settings.allow_out_of_stock_sales:
                        item_form.add_error(
                            'quantity',
                            f'Only {product.current_stock} unit(s) remain; '
                            f'{quantity} were requested across this cart.',
                        )

                if not form.errors and not any(formset.errors):
                    subtotal = sum(
                        (
                            item.cleaned_data['quantity'] * item.cleaned_data['unit_price']
                            for item in formset.forms
                            if item.cleaned_data and not item.cleaned_data.get('DELETE', False)
                        ),
                        Decimal('0'),
                    )
                    if form.cleaned_data.get('discount', Decimal('0')) > subtotal:
                        form.add_error('discount', 'Discount cannot exceed the sale subtotal.')
                    elif (
                        subtotal > 0
                        and form.cleaned_data.get('discount', Decimal('0')) / subtotal * Decimal("100")
                        > business_settings.discount_approval_limit
                        and request.user.role not in {"OWNER", "MANAGER", "ADMIN"}
                    ):
                        form.add_error(
                            "discount",
                            f"This discount exceeds the {business_settings.discount_approval_limit}% "
                            "approval limit. Ask an owner or manager to complete the sale.",
                        )
                    accepted_methods = set(business_settings.accepted_payment_methods or {
                        "CASH", "M-PESA", "CARD", "BANK", "CREDIT",
                    })
                    if split_payments:
                        split_total = Decimal('0')
                        for payment_entry in split_payments:
                            try:
                                split_amount = Decimal(str(payment_entry.get("amount", "0")))
                                split_method = str(payment_entry.get("method", "")).upper()
                                invalid_payment = split_amount <= 0 or split_method not in accepted_methods
                            except (AttributeError, TypeError, ValueError, InvalidOperation):
                                form.add_error(None, "Payment details are invalid. Please review the payment split.")
                                break
                            if invalid_payment:
                                form.add_error(
                                    None,
                                    "Each payment must have a positive amount and use a method enabled in Business Settings.",
                                )
                                break
                            split_total += split_amount
                        else:
                            discount = form.cleaned_data.get('discount', Decimal('0'))
                            tax = Decimal('0')
                            if business_settings.vat_registered:
                                for item in formset.forms:
                                    if (
                                        not item.cleaned_data
                                        or item.cleaned_data.get('DELETE', False)
                                        or (
                                            item.cleaned_data['product'] is not None
                                            and not item.cleaned_data['product'].is_taxable
                                        )
                                    ):
                                        continue
                                    line_subtotal = (
                                        item.cleaned_data['quantity'] * item.cleaned_data['unit_price']
                                    )
                                    taxable_base = max(
                                        Decimal('0'),
                                        line_subtotal - (
                                            discount * line_subtotal / subtotal if subtotal else Decimal('0')
                                        ),
                                    )
                                    line_tax = taxable_base * business_settings.tax_rate / (
                                        Decimal('100') + business_settings.tax_rate
                                        if business_settings.tax_inclusive
                                        else Decimal('100')
                                    )
                                    tax += line_tax.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                            estimated_total = subtotal - discount + (
                                Decimal('0') if business_settings.tax_inclusive else tax
                            )
                            if split_total > estimated_total:
                                form.add_error(None, 'Payment amounts cannot exceed the sale total.')
                    elif form.cleaned_data.get("payment_method") not in accepted_methods:
                        form.add_error(
                            "payment_method",
                            "This payment method is not enabled in Business Settings.",
                        )

                if not form.errors and not any(formset.errors):
                    mpesa_entries = [
                        entry for entry in split_payments
                        if isinstance(entry, dict)
                        and str(entry.get("method", "")).upper() == "M-PESA"
                    ]
                    has_mpesa_payment = (
                        bool(mpesa_entries)
                        if split_payments
                        else form.cleaned_data.get("payment_method") == "M-PESA"
                    )
                    mpesa_references = [
                        str(entry.get("reference") or manual_mpesa_reference).strip()
                        for entry in mpesa_entries
                    ]
                    if split_payments:
                        auto_stk_entries = [
                            entry for entry, reference in zip(mpesa_entries, mpesa_references)
                            if not reference
                        ]
                        has_manual_mpesa_split = any(mpesa_references)
                    else:
                        auto_stk_entries = (
                            [{}]
                            if form.cleaned_data.get("payment_method") == "M-PESA"
                            and not manual_mpesa_reference
                            else []
                        )
                        has_manual_mpesa_split = False

                    if auto_stk_entries and has_manual_mpesa_split:
                        form.add_error(
                            None,
                            "Use either an M-Pesa receipt or an STK request for this sale, not both.",
                        )
                    if auto_stk_entries and any(
                        str(entry.get("method", "")).upper() == "CREDIT"
                        for entry in split_payments
                        if isinstance(entry, dict)
                    ):
                        form.add_error(
                            None,
                            "M-Pesa STK cannot be combined with credit in one split payment.",
                        )
                    if auto_stk_entries:
                        phone_candidate = next(
                            (
                                str(entry.get("phone", "")).strip()
                                for entry in auto_stk_entries
                                if entry.get("phone")
                            ),
                            "",
                        ) or str(form.cleaned_data.get("customer_phone") or "").strip()
                        try:
                            form.cleaned_data["customer_phone"] = normalize_phone(phone_candidate)
                        except ValueError as error:
                            form.add_error("customer_phone", str(error))
                        start_stk_after_creation = not form.errors

                if not form.errors and not any(formset.errors):
                    sale = form.save(commit=False)
                    sale.business = business
                    sale.created_by = request.user
                    if has_mpesa_payment:
                        sale.payment_method = "M-PESA"
                        sale.order_status = "PENDING"
                    sale.metadata = _sale_metadata_from_form(form, sale.metadata)
                    sale.metadata["tax"] = {
                        "enabled": business_settings.vat_registered,
                        "rate": str(business_settings.tax_rate),
                        "inclusive": business_settings.tax_inclusive,
                    }
                    sale.save()
                    if sale.payment_method == 'CREDIT' and sale.customer_id:
                        try:
                            due_days = int(request.POST.get(
                                'credit_due_days',
                                business_settings.default_credit_period_days,
                            ))
                        except (TypeError, ValueError):
                            due_days = 7
                        due_days = due_days if due_days in {7, 14, 30} else business_settings.default_credit_period_days
                        RetailCreditDue.objects.update_or_create(
                            sale=sale,
                            defaults={
                                'business': business,
                                'due_date': timezone.localdate() + timedelta(days=due_days),
                                'promised_to_pay_date': credit_promised_to_pay_date,
                            },
                        )
                    formset.instance = sale
                    sale_items = formset.save(commit=False)
                    custom_forms = {
                        id(item_form.instance): item_form
                        for item_form in formset.forms
                        if item_form.cleaned_data
                        and not item_form.cleaned_data.get('DELETE', False)
                    }
                    for sale_item in sale_items:
                        item_form = custom_forms[id(sale_item)]
                        if sale_item.product_id is None:
                            sale_item.product_name = item_form.cleaned_data['custom_item_name'].strip()
                            sale_item.product_sku = item_form.cleaned_data.get('custom_item_barcode', '').strip()
                            sale_item.cost_price = Decimal("0")
                        sale_item.tax_rate = (
                            business_settings.tax_rate
                            if business_settings.vat_registered
                            and (sale_item.product is None or sale_item.product.is_taxable)
                            else Decimal("0")
                        )
                        sale_item.save()
                    for deleted_item in formset.deleted_objects:
                        deleted_item.delete()
                    sale.recalculate()
                    validated_cross_sell_events = _validated_cross_sell_events(
                        business,
                        sale_items,
                        cross_sell_events,
                    )
                    if validated_cross_sell_events:
                        sale.metadata["cross_sell_additions"] = validated_cross_sell_events
                        sale.save(update_fields=["metadata"])

                    split_total = Decimal('0')
                    settled_split_total = Decimal('0')
                    if isinstance(split_payments, list) and split_payments:
                        for payment_entry in split_payments:
                            split_amount = Decimal(str(payment_entry.get('amount', '0')))
                            split_method = str(payment_entry.get('method', '')).upper()
                            payment_reference = str(
                                payment_entry.get("reference") or manual_mpesa_reference
                            ).strip()
                            split_total += split_amount
                            if split_method == "M-PESA" and not payment_reference:
                                continue
                            Payment.objects.create(
                                sale=sale,
                                business=business,
                                amount=split_amount,
                                payment_method=split_method,
                                payment_status='PENDING' if split_method in {'M-PESA', 'CREDIT'} else 'COMPLETED',
                                is_verified=split_method != 'M-PESA',
                                verification_source='CASHIER',
                                mpesa_phone=str(payment_entry.get('phone', '')),
                                mpesa_receipt=payment_reference if split_method == "M-PESA" else "",
                                reference_number=payment_reference,
                                receipt_number=sale.sale_number,
                                notes='Payment recorded during POS checkout.',
                                created_by=request.user,
                                payment_date=sale.sale_date,
                            )
                            if split_method not in {"M-PESA", "CREDIT"}:
                                settled_split_total += split_amount

                    if split_total > 0:
                        sale.amount_paid = settled_split_total
                        sale.save()
                        sale.recalculate()
                    elif sale.payment_method in {'CASH', 'CARD', 'BANK'} and sale.amount_paid == 0:
                        sale.amount_paid = sale.total
                        sale.save()
                        Payment.objects.create(
                            sale=sale,
                            business=business,
                            amount=sale.total,
                            payment_method=sale.payment_method,
                            payment_status='COMPLETED',
                            is_verified=True,
                            verification_source='CASHIER',
                            receipt_number=sale.sale_number,
                            notes='Payment recorded during POS checkout.',
                            created_by=request.user,
                            payment_date=sale.sale_date,
                        )
                    elif sale.payment_method == 'M-PESA' and manual_mpesa_reference:
                        try:
                            with transaction.atomic():
                                Payment.objects.create(
                                    sale=sale,
                                    business=business,
                                    amount=sale.total,
                                    payment_method='M-PESA',
                                    payment_status='PENDING',
                                    mpesa_phone=sale.customer_phone,
                                    mpesa_receipt=manual_mpesa_reference,
                                    reference_number=manual_mpesa_reference,
                                    receipt_number=sale.sale_number,
                                    notes='Manual M-Pesa receipt awaiting manager verification.',
                                    created_by=request.user,
                                    is_verified=False,
                                    verification_source='MANUAL',
                                    metadata={'unverified_manual_entry': True},
                                )
                            sale.metadata['manual_mpesa_status'] = 'unverified'
                            sale.save(update_fields=['metadata', 'updated_at'])
                        except IntegrityError:
                            sale.metadata['manual_mpesa_status'] = 'duplicate'
                            sale.save(update_fields=['metadata', 'updated_at'])
                            messages.error(
                                request,
                                'This manual M-Pesa receipt was used by another sale. '
                                'The sale is still unpaid; verify the receipt before retrying.',
                            )

                    for product_key, quantity in requested_quantities.items():
                        product = locked_products[product_key]
                        InventoryTransaction.objects.create(
                            business=business,
                            product=product,
                            transaction_type='SALE',
                            quantity=quantity,
                            unit_cost=product.purchase_price,
                            reference_type='SALE',
                            reference_id=str(sale.pk),
                            reference_number=sale.sale_number,
                            notes='Stock issued during POS checkout.',
                            status='COMPLETED',
                            created_by=request.user,
                            transaction_date=sale.sale_date,
                        )

                    UserActivity.objects.create(
                        user=request.user,
                        action='CREATE',
                        model_name='Sale',
                        object_id=str(sale.id),
                        changes={'sale_number': sale.sale_number, 'total': float(sale.total)},
                        business=business,
                        ip_address=request.META.get('REMOTE_ADDR'),
                        user_agent=request.META.get('HTTP_USER_AGENT', ''),
                    )
                    message = (
                        f'Invoice #{sale.sale_number} created successfully!'
                        if invoice_mode else f'Sale #{sale.sale_number} created successfully!'
                    )
                    if start_stk_after_creation:
                        messages.info(request, f'{message} Sending the M-Pesa STK request now.')
                    else:
                        messages.success(request, message)
                    request.session["pos_success_sale_id"] = str(sale.id)
                    detail_url = reverse('sales:detail', kwargs={'sale_id': sale.id})
                    if start_stk_after_creation:
                        detail_url = f"{detail_url}?start_stk=1"
                    return redirect(detail_url)
    else:
        initial = {}
        customer_id = request.GET.get('customer')
        if customer_id:
            customer = get_object_or_404(
                Customer, id=customer_id, business=business, is_active=True
            )
            credit_sale_customer = customer
            initial.update({
                'customer': customer,
                'customer_name': customer.name,
                'customer_phone': customer.phone,
                'customer_email': customer.email,
            })
        if start_credit_sale:
            initial["payment_method"] = "CREDIT"
        form = SaleForm(business=business, initial=initial)
        formset = SaleItemFormSet(business=business)

    sale_template = sale_template_for_business(business)
    top_product_ids = (
        SaleItem.objects.filter(sale__business=business)
        .values('product_id')
        .annotate(units=Sum('quantity'))
        .order_by('-units', 'product_id')[:12]
    )
    top_ids = [row['product_id'] for row in top_product_ids]
    quick_products = list(
        Product.objects.filter(
            business=business,
            is_active=True,
            pk__in=top_ids,
        )
    )
    quick_products.sort(key=lambda product: top_ids.index(product.pk) if product.pk in top_ids else len(top_ids))
    if len(quick_products) < 12:
        existing_ids = {product.pk for product in quick_products}
        for product in Product.objects.filter(
            business=business,
            is_active=True,
        ).exclude(pk__in=existing_ids).order_by('-created_at')[:12 - len(quick_products)]:
            quick_products.append(product)

    pos_customers = list(
        Customer.objects.filter(business=business, is_active=True)
        .annotate(
            credit_balance=Sum(
                'sales__balance_due',
                filter=Q(
                    sales__business=business,
                    sales__payment_method='CREDIT',
                    sales__balance_due__gt=0,
                ),
            ),
            overdue_balance=Sum(
                'sales__balance_due',
                filter=Q(
                    sales__business=business,
                    sales__payment_method='CREDIT',
                    sales__balance_due__gt=0,
                    sales__retail_credit_due__due_date__lt=timezone.localdate(),
                ),
            ),
        )
        .order_by('name')
    )
    from ai_engine.profit_optimizer import credit_repayment_warnings, often_bought_hints

    customer_warnings = credit_repayment_warnings(business)
    for customer in pos_customers:
        warning = customer_warnings.get(str(customer.pk))
        customer.repayment_warning = warning["message"] if warning else ""
    pos_products = list(
        Product.objects.filter(
            business=business,
            is_active=True,
        ).select_related('category').order_by('name')
    )
    cross_sell_hints = often_bought_hints(
        business,
        [product.pk for product in pos_products],
    )
    for product in pos_products:
        hint = cross_sell_hints.get(str(product.pk))
        product.pos_often_bought_hint = hint["name"] if hint else ""
        product.pos_often_bought_id = hint["product_id"] if hint else ""
    for product in quick_products:
        hint = cross_sell_hints.get(str(product.pk))
        product.pos_often_bought_hint = hint["name"] if hint else ""
        product.pos_often_bought_id = hint["product_id"] if hint else ""
    return render(request, sale_template['entry_template'], {
        'form': form,
        'formset': formset,
        'title': 'Create Invoice' if invoice_mode else sale_template['title'],
        'invoice_mode': invoice_mode,
        'sale_template': sale_template,
        'quick_products': quick_products,
        'pos_categories': Category.objects.filter(
            business=business,
            is_active=True,
        ).order_by('display_order', 'name'),
        'pos_customers': pos_customers,
        'pos_products': pos_products,
        'can_view_financials': request.user.role in {'OWNER', 'MANAGER', 'ACCOUNTANT'} or request.user.is_superuser,
        'accepted_payment_methods': accepted_payment_methods,
        'selected_customer_id': selected_customer_id,
        'credit_sale_customer': credit_sale_customer,
        'credit_sale_requested': requested_credit_sale,
        'credit_sale_unavailable': credit_sale_unavailable,
        'pos_initial_payment_method': (
            request.POST.get("payment_method", accepted_payment_methods[0])
            if request.method == "POST"
            else ("CREDIT" if start_credit_sale else accepted_payment_methods[0])
        ),
        'promised_date_default': timezone.localdate() + timedelta(
            days=business_settings.default_credit_period_days
        ),
        'today': timezone.localdate(),
        'default_credit_period_days': business_settings.default_credit_period_days,
        'discount_approval_limit': business_settings.discount_approval_limit,
        'allow_out_of_stock_sales': business_settings.allow_out_of_stock_sales,
        'pos_tax_enabled': business_settings.vat_registered,
        'pos_tax_rate': business_settings.tax_rate,
        'pos_tax_inclusive': business_settings.tax_inclusive,
        'currency': business.currency or "KES",
        'scanner_mode': 'pos',
        'scanner_business_id': str(business.pk),
        'scanner_user_id': str(request.user.pk),
        'can_manage_products': request.user.has_permission('manage_products'),
    })

@login_required
@business_required
def sale_detail_view(request, sale_id):
    """View sale details."""
    sale_queryset = Sale.objects.filter(business=request.user.business)
    if request.user.role == "STAFF":
        sale_queryset = sale_queryset.filter(created_by=request.user)
    if not (request.user.has_permission("record_sales") or request.user.role == "ACCOUNTANT"):
        return redirect("dashboard")
    sale = get_object_or_404(sale_queryset, id=sale_id)
    pos_success = request.session.pop("pos_success_sale_id", None) == str(sale.id)
    items = sale.sale_items.all()
    payments = sale.payments.all()
    business = sale.business
    invoice_settings = getattr(business, 'settings', None)
    payhero_configured = payhero_is_configured()
    mpesa_configured = MpesaBusinessSettings.objects.filter(
        business=business, encrypted_passkey__gt=""
    ).exists()
    if payhero_configured:
        payment_start_url = reverse("sales:payhero_stk_start", kwargs={"sale_id": sale.id})
    elif mpesa_configured:
        payment_start_url = reverse("sales:mpesa_stk_start", kwargs={"sale_id": sale.id})
    else:
        payment_start_url = ""
    offline_sync = sale.metadata.get('offline_sync', {})
    invoice_number = sale.sale_number if offline_sync else f"{invoice_settings.invoice_prefix if invoice_settings else 'INV-'}{sale.sale_number.split('-')[-1]}"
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
    
    return render(request, 'sales/detail.html', {
        'sale': sale,
        'items': items,
        'payments': payments,
        'return_obj': return_obj,
        'customer_summary': customer_summary,
        'business': business,
        'settings': invoice_settings,
        'invoice_number': invoice_number,
        'transaction_code': sale.metadata.get('transaction_code', ''),
        'receipt_payment': payments.filter(payment_status='COMPLETED').first(),
        'currency': business.currency or 'KES',
        'mpesa_configured': mpesa_configured,
        'payhero_configured': payhero_configured,
        'payment_start_url': payment_start_url,
        'mpesa_transaction': latest_mpesa_transaction,
        'manual_mpesa_unverified': sale.metadata.get("manual_mpesa_status") == "unverified",
        'pos_success': pos_success,
        'drawer_mode': request.GET.get("drawer") == "1",
        'accountant_readonly': request.user.role == "ACCOUNTANT",
        'can_manage_sale': request.user.has_permission("record_sales") and request.user.role != "ACCOUNTANT",
        'can_cancel_sale': request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "ADMIN"},
        'can_view_profit': request.user.role in {"OWNER", "MANAGER", "ACCOUNTANT"},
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
    styles.add(ParagraphStyle(name='InvoiceProduct', parent=styles['Normal'], fontSize=8.5, leading=11, wordWrap='CJK', splitLongWords=1))
    story = []

    logo_path = finders.find('images/logo.png')
    if not logo_path:
        raise FileNotFoundError('SmartBiz invoice logo is unavailable.')
    logo_width, logo_height = ImageReader(logo_path).getSize()
    logo_scale = min((23 * mm) / logo_width, (23 * mm) / logo_height)
    brand_logo = Image(logo_path, width=logo_width * logo_scale, height=logo_height * logo_scale)
    brand_logo.hAlign = 'LEFT'
    business_lines = [brand_logo, Paragraph(f'<b><font color="#17211e" size="16">{escape(business.name)}</font></b>', styles['Normal'])]
    if business.address or business.city:
        business_lines.append(Paragraph(f'{escape(business.address or "")}{", " if business.address and business.city else ""}{escape(business.city or "")}', styles['InvoiceSmall']))
    business_lines.append(Paragraph(f'{escape(business.phone_number or "")} {"·" if business.phone_number and business.email else ""} {escape(business.email or "")}', styles['InvoiceSmall']))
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

    table_data = [[Paragraph('<b>Product</b>', styles['InvoiceSmall']), Paragraph('<b>Qty</b>', styles['InvoiceSmall']), Paragraph(f'<b>Unit Price ({escape(currency)})</b>', styles['InvoiceSmall']), Paragraph(f'<b>Amount ({escape(currency)})</b>', styles['InvoiceSmall'])]]
    for item in items:
        table_data.append([Paragraph(escape(item.product_name), styles['InvoiceProduct']), Paragraph(str(item.quantity), styles['InvoiceRight']), Paragraph(f'{item.unit_price:,.2f}', styles['InvoiceRight']), Paragraph(f'{item.total:,.2f}', styles['InvoiceRight'])])
    invoice_table = Table(table_data, colWidths=[75 * mm, 20 * mm, 35 * mm, 40 * mm], repeatRows=1)
    invoice_table.setStyle(TableStyle([('GRID', (0, 0), (-1, -1), 0.35, colors.HexColor('#dfe7e3')), ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f4f8f6')), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('ALIGN', (1, 1), (-1, -1), 'RIGHT'), ('TOPPADDING', (0, 0), (-1, -1), 8), ('BOTTOMPADDING', (0, 0), (-1, -1), 8)]))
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
            if product is None:
                continue
            product.current_stock += item.quantity
            product.save()
        
        sale_number = sale.sale_number
        sale.delete()
        
        messages.success(request, f'Sale #{sale_number} deleted successfully!')
        return redirect('sales:list')


@login_required
@business_required
@require_POST
def sale_cancel_view(request, sale_id):
    """Cancel a sale with manager approval and restore stock."""
    if not (request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "ADMIN"}):
        return JsonResponse({"error": "A manager or owner must approve cancellation."}, status=403)
    sale = get_object_or_404(Sale.objects.select_for_update(), id=sale_id, business=request.user.business)
    reason = request.POST.get("reason", "").strip()
    if not reason:
        return JsonResponse({"error": "Cancellation reason is required."}, status=400)
    if sale.order_status == "CANCELLED":
        return JsonResponse({"error": "This sale is already cancelled."}, status=409)

    with transaction.atomic():
        restock = request.POST.get("restock", "yes") == "yes"
        if restock:
            for item in sale.sale_items.select_related("product"):
                if item.product_id is None:
                    continue
                product = Product.objects.select_for_update().get(
                    id=item.product_id,
                    business=request.user.business,
                )
                InventoryTransaction.objects.create(
                    business=request.user.business,
                    product=product,
                    transaction_type="RETURN",
                    quantity=item.quantity,
                    unit_cost=item.cost_price,
                    reference_type="SALE_CANCEL",
                    reference_id=str(sale.pk),
                    reference_number=sale.sale_number,
                    notes=f"Stock restored by sale cancellation: {reason}",
                    status="COMPLETED",
                    created_by=request.user,
                )
        sale.order_status = "CANCELLED"
        sale.payment_status = "REFUNDED"
        sale.amount_paid = Decimal("0")
        sale.balance_due = Decimal("0")
        metadata = dict(sale.metadata or {})
        metadata["cancellation"] = {
            "reason": reason,
            "approved_by": str(request.user.pk),
            "restock": restock,
            "cancelled_at": timezone.now().isoformat(),
        }
        sale.metadata = metadata
        sale.save(update_fields=[
            "order_status", "payment_status", "amount_paid", "balance_due",
            "metadata", "updated_at",
        ])
        Payment.objects.filter(sale=sale, business=request.user.business).update(
            payment_status="REFUNDED",
            notes=f"Refunded due to manager-approved cancellation: {reason}",
        )
        UserActivity.objects.create(
            user=request.user,
            action="UPDATE",
            model_name="Sale",
            object_id=str(sale.id),
            changes={
                "action": "cancel",
                "reason": reason,
                "restock": restock,
                "approved_by": request.user.email,
            },
            business=request.user.business,
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
    return JsonResponse({"success": True, "message": "Sale cancelled and stock handled."})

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
        return redirect(f"{reverse('businesses:settings')}?section=payments")
    if shortcode_type not in {"TILL", "PAYBILL"} or environment not in {"sandbox", "production"}:
        messages.error(request, "Choose a valid shortcode type and Daraja environment.")
        return redirect(f"{reverse('businesses:settings')}?section=payments")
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
            return redirect(f"{reverse('businesses:settings')}?section=payments")
    configuration.save()
    messages.success(request, "M-Pesa settings saved. The passkey is encrypted and will not be shown again.")
    return redirect(f"{reverse('businesses:settings')}?section=payments")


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
    if sale.order_status != "PENDING":
        sale.order_status = "PENDING"
        sale.save(update_fields=["order_status", "updated_at"])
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
@require_POST
def payhero_stk_start_view(request, sale_id):
    if not payhero_is_configured():
        return JsonResponse(
            {"error": "Automatic payment requests are not configured. Contact your business administrator."},
            status=503,
        )
    try:
        phone = normalize_phone(request.POST.get("phone"))
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)

    with transaction.atomic():
        sale = get_object_or_404(
            Sale.objects.select_for_update(),
            pk=sale_id,
            business=request.user.business,
        )
        amount_due = sale.total - sale.amount_paid
        if sale.payment_status == "PAID" or amount_due <= 0:
            return JsonResponse({"error": "This sale is already paid."}, status=409)
        if amount_due != amount_due.to_integral_value():
            return JsonResponse({
                "error": "STK Push supports whole Kenyan shillings. Use manual entry for this amount."
            }, status=400)
        if MpesaTransaction.objects.filter(
            sale=sale,
            transaction_type="STK",
            status__in=["initiated", "pending"],
            created_at__gte=timezone.now() - timedelta(seconds=90),
        ).exists():
            return JsonResponse({
                "error": "An M-Pesa request is already waiting for confirmation."
            }, status=409)

        if sale.order_status != "PENDING":
            sale.order_status = "PENDING"
            sale.save(update_fields=["order_status", "updated_at"])
        mpesa_transaction = MpesaTransaction.objects.create(
            business=sale.business,
            sale=sale,
            transaction_type="STK",
            provider="PAYHERO",
            phone=phone,
            amount=amount_due,
            status="initiated",
        )
        mpesa_transaction.external_reference = f"SB-{mpesa_transaction.pk.hex}"
        mpesa_transaction.save(update_fields=["external_reference"])

    try:
        initiate_payhero_stk_push(
            amount=int(amount_due),
            phone=phone,
            external_reference=mpesa_transaction.external_reference,
        )
    except PayHeroError as error:
        mpesa_transaction.status = "pending" if error.outcome_uncertain else "failed"
        mpesa_transaction.result_description = str(error)[:1000]
        mpesa_transaction.result_code = error.result_code
        mpesa_transaction.save(update_fields=[
            "status", "result_code", "result_description", "updated_at",
        ])
        queue_business_event(sale.business_id, "mpesa_transaction", "CREATE", mpesa_transaction.pk)
        response_data = {
            "transaction_id": str(mpesa_transaction.pk),
            "status": mpesa_transaction.status,
            "error": str(error),
            "message": mpesa_transaction.result_description,
            "status_url": reverse(
                "sales:mpesa_stk_status",
                kwargs={"transaction_id": mpesa_transaction.pk},
            ),
            "cancel_url": reverse(
                "sales:mpesa_stk_cancel",
                kwargs={"transaction_id": mpesa_transaction.pk},
            ),
        }
        return JsonResponse(response_data, status=202 if error.outcome_uncertain else 502)

    mpesa_transaction.status = "pending"
    mpesa_transaction.result_description = "PayHero STK request sent."
    mpesa_transaction.save(update_fields=[
        "status", "result_description", "updated_at",
    ])
    queue_business_event(sale.business_id, "mpesa_transaction", "CREATE", mpesa_transaction.pk)
    return JsonResponse({
        "transaction_id": str(mpesa_transaction.pk),
        "status": mpesa_transaction.status,
        "message": mpesa_transaction.result_description,
        "status_url": reverse(
            "sales:mpesa_stk_status",
            kwargs={"transaction_id": mpesa_transaction.pk},
        ),
        "cancel_url": reverse(
            "sales:mpesa_stk_cancel",
            kwargs={"transaction_id": mpesa_transaction.pk},
        ),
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
def payhero_callback_view(request, callback_secret):
    if not callback_secret_matches(callback_secret):
        return JsonResponse({"error": "Not found."}, status=404)
    content_length = request.META.get("CONTENT_LENGTH")
    if content_length:
        try:
            if int(content_length) > 64_000:
                return JsonResponse({"error": "Callback body is too large."}, status=413)
        except ValueError:
            return JsonResponse({"error": "Invalid content length."}, status=400)
    body = request.body
    if len(body) > 64_000:
        return JsonResponse({"error": "Callback body is too large."}, status=413)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid JSON."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "Callback must be a JSON object."}, status=400)
    outcome = process_payhero_callback(payload)
    return JsonResponse({"status": "ok" if outcome in {"applied", "duplicate", "failed"} else "ignored"})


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
            if sale.amount_paid >= sale.total:
                sale.order_status = "COMPLETED"
            sale.save(update_fields=[
                "amount_paid", "payment_status", "balance_due", "total", "metadata",
                "order_status", "updated_at",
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
        'settings': getattr(request.user.business, 'settings', None),
        'currency': request.user.business.currency or 'KES',
        'title': f'Receipt - {payment.payment_number}',
    })

# === Return Views ===

@login_required
@business_required
@permission_required('record_sales')
def return_create_view(request, sale_id):
    """Process a return for a sale."""
    sale = get_object_or_404(Sale, id=sale_id, business=request.user.business)
    if request.user.role == "ACCOUNTANT":
        return redirect("sales:detail", sale_id=sale.id)
    
    if request.method == 'POST':
        form = ReturnForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                return_obj = form.save(commit=False)
                return_obj.sale = sale
                return_obj.business = request.user.business
                return_obj.created_by = request.user
                return_obj.status = "PROCESSED"
                return_obj.save()
                
                # Update stock
                restock = request.POST.get("restock", "yes") == "yes"
                items_data = return_obj.items if isinstance(return_obj.items, dict) else {}
                for product_id, quantity in items_data.items():
                    try:
                        quantity = int(quantity)
                        item = sale.sale_items.select_related("product").get(product_id=product_id)
                        quantity = min(max(quantity, 0), item.quantity)
                        if quantity and restock:
                            product = Product.objects.select_for_update().get(
                                id=product_id,
                                business=request.user.business,
                            )
                            InventoryTransaction.objects.create(
                                business=request.user.business,
                                product=product,
                                transaction_type="RETURN",
                                quantity=quantity,
                                unit_cost=item.cost_price,
                                reference_type="SALE_RETURN",
                                reference_id=str(sale.pk),
                                reference_number=sale.sale_number,
                                notes=f"Returned by sale return: {return_obj.reason}",
                                status="COMPLETED",
                                created_by=request.user,
                            )
                    except (Product.DoesNotExist, SaleItem.DoesNotExist, TypeError, ValueError):
                        pass
                
                # Update sale total
                refund_amount = min(return_obj.refund_amount, sale.total)
                sale.total = max(Decimal("0"), sale.total - refund_amount)
                sale.amount_paid = min(sale.amount_paid, sale.total)
                sale.balance_due = max(Decimal("0"), sale.total - sale.amount_paid)
                sale.payment_status = "REFUNDED" if sale.total == 0 else ("PARTIAL" if sale.amount_paid else "PENDING")
                if refund_amount == return_obj.refund_amount:
                    sale.order_status = "RETURNED" if sale.total == 0 else sale.order_status
                sale.save()
                Payment.objects.create(
                    sale=sale,
                    business=request.user.business,
                    amount=refund_amount,
                    payment_method=sale.payment_method,
                    payment_status="REFUNDED",
                    is_verified=True,
                    verification_source="CASHIER",
                    receipt_number=sale.sale_number,
                    notes=f"Refund processed: {return_obj.reason}",
                    created_by=request.user,
                )
                UserActivity.objects.create(
                    user=request.user,
                    action="UPDATE",
                    model_name="Sale",
                    object_id=str(sale.id),
                    changes={
                        "action": "refund_or_return",
                        "refund_amount": float(refund_amount),
                        "restock": restock,
                        "reason": return_obj.reason,
                    },
                    business=request.user.business,
                    ip_address=request.META.get("REMOTE_ADDR"),
                    user_agent=request.META.get("HTTP_USER_AGENT", ""),
                )
                
                messages.success(request, f'Return #{return_obj.return_number} processed successfully!')
                return redirect('sales:detail', sale_id=sale.id)
    else:
        # Pre-populate with sale items
        initial_items = {}
        for item in sale.sale_items.all():
            if item.product_id:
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
@require_POST
@permission_required('record_sales')
def pos_quick_customer_view(request):
    name = request.POST.get('name', '').strip()
    phone = request.POST.get('phone', '').strip()
    if not name:
        return JsonResponse({'error': 'Customer name is required.'}, status=400)
    business_settings = BusinessSettings.objects.filter(business=request.user.business).first()
    customer, _ = Customer.objects.get_or_create(
        business=request.user.business,
        name=name,
        phone=phone,
        defaults={
            'is_active': True,
            'credit_limit': business_settings.default_credit_limit if business_settings else Decimal('0'),
        },
    )
    return JsonResponse({
        'id': str(customer.pk),
        'name': customer.name,
        'phone': customer.phone,
        'credit_limit': str(customer.credit_limit),
    })


@login_required
@business_required
@require_GET
@permission_required('record_sales')
def pos_repeat_last_sale_view(request):
    customer_id = request.GET.get('customer')
    sales = Sale.objects.filter(
        business=request.user.business,
        customer_id=customer_id,
    ) if customer_id else Sale.objects.filter(
        business=request.user.business,
        customer__isnull=True,
    )
    sale = sales.order_by('-sale_date').first()
    if not sale:
        return JsonResponse({'error': 'No previous sale found.'}, status=404)
    return JsonResponse({
        'customer_id': str(sale.customer_id) if sale.customer_id else '',
        'customer_name': sale.customer_name,
        'customer_phone': sale.customer_phone,
        'discount': str(sale.discount),
        'lines': [
            {
                'product_id': str(item.product_id),
                'name': item.product_name,
                'quantity': item.quantity,
                'unit_price': str(item.unit_price),
                'taxable': item.product.is_taxable if item.product_id else True,
                'custom': item.product_id is None,
                'barcode': item.product_sku if item.product_id is None else '',
            }
            for item in sale.sale_items.select_related('product')
        ],
    })


@login_required
@business_required
@require_GET
def offline_catalog_view(request):
    business = request.user.business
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
        product["barcode_variants"] = (
            barcode_lookup_values(product["barcode"])
            if product["barcode"] else []
        )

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

    tax = {"enabled": False, "rate": "0", "inclusive": False}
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
def export_sales_csv(request):
    """Export sales to CSV."""
    business = request.user.business
    if not (request.user.has_permission("record_sales") or request.user.role == "ACCOUNTANT"):
        return HttpResponse("Forbidden", status=403)
    date_from = request.GET.get('date_from')
    date_to = request.GET.get('date_to')
    
    sales = Sale.objects.filter(business=business)
    if request.user.role == "STAFF":
        sales = sales.filter(created_by=request.user)
    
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