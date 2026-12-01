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
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum, Count, Avg
from django.utils import timezone
from django.urls import reverse
from django.contrib.staticfiles import finders
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.csrf import csrf_exempt
import csv
import json
from datetime import timedelta
from decimal import Decimal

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
from products.models import Product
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
from realtime.events import queue_business_event


def _sale_metadata_from_form(form, existing=None):
    metadata = dict(existing or {})
    transaction_code = form.cleaned_data.get('transaction_code')
    if transaction_code:
        metadata['transaction_code'] = transaction_code
    return metadata

# === Sale Views ===

@login_required
@business_required
@permission_required('record_sales')
def sale_list_view(request):
    """List sales for the current business with search and filters."""
    business = request.user.business
    sales = Sale.objects.filter(business=business)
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
    order_status = request.GET.get('order_status', '')
    if order_status:
        sales = sales.filter(order_status=order_status)

    sales = sales.select_related('customer', 'created_by').prefetch_related(
        'sale_items'
    ).order_by('-sale_date')
    page_obj = Paginator(sales, 20).get_page(request.GET.get('page'))
    today_sales = sales.filter(sale_date__date=timezone.localdate())
    stats = {
        'total_sales': sales.count(),
        'today_sales': today_sales.count(),
        'today_revenue': today_sales.aggregate(total=Sum('total'))['total'] or 0,
        'total_revenue': sales.aggregate(total=Sum('total'))['total'] or 0,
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
        'title': 'Sales',
    })

@login_required
@business_required
@permission_required('record_sales')
def sale_create_view(request):
    """Create a retail sale from the business product catalog."""
    business = request.user.business
    invoice_mode = request.GET.get('mode') == 'invoice' or request.POST.get('mode') == 'invoice'

    if request.method == 'POST':
        form = SaleForm(request.POST, business=business)
        formset = SaleItemFormSet(request.POST, business=business)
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
        if manual_mpesa_duplicate:
            form.add_error(
                'transaction_code',
                'This M-Pesa receipt has already been used for this business.',
            )

        if form.is_valid() and formset.is_valid() and not manual_mpesa_duplicate:
            with transaction.atomic():
                requested_quantities = {}
                for item_form in formset.forms:
                    if not item_form.cleaned_data or item_form.cleaned_data.get('DELETE', False):
                        continue
                    product = item_form.cleaned_data['product']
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
                    elif quantity > product.current_stock:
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

                if not form.errors and not any(formset.errors):
                    sale = form.save(commit=False)
                    sale.business = business
                    sale.created_by = request.user
                    sale.metadata = _sale_metadata_from_form(form, sale.metadata)
                    sale.save()
                    formset.instance = sale
                    formset.save()
                    sale.recalculate()

                    if sale.payment_method in {'CASH', 'CARD', 'BANK'} and sale.amount_paid == 0:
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
                    messages.success(request, message)
                    return redirect('sales:detail', sale_id=sale.id)
    else:
        initial = {}
        customer_id = request.GET.get('customer')
        if customer_id:
            customer = get_object_or_404(
                Customer, id=customer_id, business=business, is_active=True
            )
            initial.update({
                'customer': customer,
                'customer_name': customer.name,
                'customer_phone': customer.phone,
                'customer_email': customer.email,
            })
        form = SaleForm(business=business, initial=initial)
        formset = SaleItemFormSet(business=business)

    sale_template = sale_template_for_business(business)
    quick_products = Product.objects.filter(
        business=business, is_active=True
    ).order_by('name')[:24]
    return render(request, sale_template['entry_template'], {
        'form': form,
        'formset': formset,
        'title': 'Create Invoice' if invoice_mode else sale_template['title'],
        'invoice_mode': invoice_mode,
        'sale_template': sale_template,
        'quick_products': quick_products,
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

    table_data = [[Paragraph('<b>Product</b>', styles['InvoiceSmall']), Paragraph('<b>Qty</b>', styles['InvoiceSmall']), Paragraph(f'<b>Unit Price ({escape(currency)})</b>', styles['InvoiceSmall']), Paragraph(f'<b>Amount ({escape(currency)})</b>', styles['InvoiceSmall'])]]
    for item in items:
        table_data.append([Paragraph(escape(item.product_name), styles['Normal']), str(item.quantity), f'{item.unit_price:,.2f}', f'{item.total:,.2f}'])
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