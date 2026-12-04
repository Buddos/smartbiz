import csv

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse
from django.db import models, transaction
from django.db.models import Q, Sum, Count, Avg, F, Max
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.http import require_POST
from datetime import datetime, timedelta
import json

from .models import InventoryTransaction, StockCount, StockCountItem, InventoryAlert
from .forms import (
    InventoryTransactionForm, StockCountForm, StockCountItemForm,
    StockAdjustmentForm, InventorySearchForm
)
from products.models import Category, Product
from accounts.models import UserActivity
from accounts.decorators import business_required, permission_required, role_required
from .services import generate_stock_alerts
from sales.models import SaleItem

# === Inventory Dashboard ===

@login_required
@business_required
def inventory_dashboard_view(request):
    """Inventory management dashboard."""
    business = request.user.business
    if not (
        request.user.is_superuser
        or request.user.role in {"OWNER", "MANAGER", "STAFF", "ACCOUNTANT"}
        or request.user.has_permission("manage_inventory")
    ):
        return redirect("dashboard")
    tab = request.GET.get("tab", "levels")
    
    # Stock summary
    active_products = Product.objects.filter(business=business, is_active=True)
    total_products = active_products.count()
    low_stock_count = Product.objects.filter(
        business=business,
        current_stock__lte=F('reorder_level'),
        current_stock__gt=0,
        is_active=True
    ).count()
    out_of_stock_count = Product.objects.filter(
        business=business,
        current_stock=0,
        is_active=True
    ).count()
    slow_moving_count = 0
    
    # Recent transactions
    recent_transactions = InventoryTransaction.objects.filter(
        business=business
    ).order_by('-transaction_date')[:10]
    
    # Stock value
    stock_value = active_products.aggregate(
        total=Sum(F('current_stock') * F('purchase_price'))
    )['total'] or 0
    total_units = active_products.aggregate(total=Sum("current_stock"))["total"] or 0
    healthy_count = active_products.filter(current_stock__gt=F("reorder_level")).count()
    overstocked_count = active_products.filter(
        maximum_stock__isnull=False, current_stock__gt=F("maximum_stock")
    ).count()

    stock_products = active_products.select_related("category").annotate(
        last_restock=Max(
            "inventory_transactions__transaction_date",
            filter=Q(inventory_transactions__transaction_type__in=["PURCHASE", "RECEIVED"]),
        )
    )
    search = request.GET.get("q", "").strip()
    category_id = request.GET.get("category", "")
    supplier_name = request.GET.get("supplier", "").strip()
    status_filter = request.GET.get("status", "")
    if search:
        stock_products = stock_products.filter(
            Q(name__icontains=search) | Q(sku__icontains=search) | Q(barcode__icontains=search)
        )
    if category_id:
        stock_products = stock_products.filter(category_id=category_id, category__business=business)
    if supplier_name:
        stock_products = stock_products.filter(supplier_name=supplier_name)
    if status_filter == "LOW":
        stock_products = stock_products.filter(current_stock__gt=0, current_stock__lte=F("reorder_level"))
    elif status_filter == "OUT":
        stock_products = stock_products.filter(current_stock=0)
    elif status_filter == "HEALTHY":
        stock_products = stock_products.filter(current_stock__gt=F("reorder_level"))
    elif status_filter == "SLOW":
        pass
    elif status_filter == "OVERSTOCKED":
        stock_products = stock_products.filter(
            maximum_stock__isnull=False, current_stock__gt=F("maximum_stock")
        )
    
    # Top moving products (based on sales)
    from sales.models import SaleItem
    top_products = SaleItem.objects.filter(
        sale__business=business,
        sale__sale_date__date__gte=timezone.now() - timedelta(days=30)
    ).values('product__name').annotate(
        total_sold=Sum('quantity')
    ).order_by('-total_sold')[:10]
    sold_by_product = {
        row["product_id"]: row["units"]
        for row in SaleItem.objects.filter(
            sale__business=business,
            sale__sale_date__date__gte=timezone.localdate() - timedelta(days=30),
        ).values("product_id").annotate(units=Sum("quantity"))
    }
    slow_moving_count = sum(
        1 for product in active_products
        if product.current_stock > 0
        and sold_by_product.get(product.pk, 0) <= 1
    )
    stock_rows = []
    for product in stock_products.order_by("current_stock", "name"):
        units_sold = sold_by_product.get(product.pk, 0)
        if status_filter == "SLOW" and not (product.current_stock > 0 and units_sold <= 1):
            continue
        daily_sales = units_sold / 30
        days_cover = (
            int((product.current_stock / daily_sales) + 0.999)
            if daily_sales > 0 else None
        )
        stock_rows.append({
            "product": product,
            "days_cover": days_cover,
            "daily_sales": round(daily_sales, 2),
            "slow": product.current_stock > 0 and units_sold <= 1,
        })
    
    # Alerts
    alerts = InventoryAlert.objects.filter(
        business=business,
        status='ACTIVE'
    ).order_by('-severity', 'created_at')[:10]
    alert_rows = []
    for alert in alerts:
        sold = sold_by_product.get(alert.product_id, 0)
        daily = sold / 30
        days_left = 0 if alert.product.current_stock == 0 else (
            int((alert.product.current_stock / daily) + 0.999) if daily > 0 else None
        )
        suggested = max(
            alert.product.reorder_quantity,
            alert.product.reorder_quantity + max(alert.product.reorder_level - alert.product.current_stock, 0),
        )
        alert_rows.append({
            "alert": alert,
            "daily": round(daily, 2),
            "days_left": days_left,
            "suggested": suggested,
        })
    count_id = request.GET.get("count", "")
    active_count = None
    count_items = []
    if count_id:
        active_count = StockCount.objects.filter(
            business=business,
            pk=count_id,
        ).first()
        if active_count:
            count_items = active_count.items.select_related("product").order_by("product__name")
    
    context = {
        'total_products': total_products,
        'low_stock_count': low_stock_count,
        'out_of_stock_count': out_of_stock_count,
        'slow_moving_count': slow_moving_count,
        'stock_value': stock_value,
        'total_units': total_units,
        'healthy_count': healthy_count,
        'overstocked_count': overstocked_count,
        'attention_products': active_products.filter(
            Q(current_stock=0) | Q(current_stock__gt=0, current_stock__lte=F("reorder_level"))
        ).order_by("current_stock", "name")[:10],
        'stock_products': Paginator(
            stock_products.order_by("current_stock", "name"), 25
        ).get_page(request.GET.get("page")),
        'categories': Category.objects.filter(business=business, is_active=True),
        'suppliers': active_products.exclude(supplier_name="").values_list(
            "supplier_name", flat=True
        ).distinct().order_by("supplier_name"),
        'search': search,
        'category_filter': category_id,
        'supplier_filter': supplier_name,
        'status_filter': status_filter,
        'recent_transactions': recent_transactions,
        'top_products': top_products,
        'alerts': alerts,
        'alert_rows': alert_rows,
        'tab': tab,
        'stock_rows': Paginator(stock_rows, 25).get_page(request.GET.get("page")),
        'movements': Paginator(
            InventoryTransaction.objects.filter(business=business).select_related(
                "product", "created_by"
            ).order_by("-transaction_date"),
            25,
        ).get_page(request.GET.get("page")),
        'stock_counts': Paginator(
            StockCount.objects.filter(business=business).order_by("-count_date"),
            20,
        ).get_page(request.GET.get("page")),
        'adjustment_form': StockAdjustmentForm(
            business=business,
            initial={"product": get_object_or_404(Product, id=request.GET["product"], business=business)}
            if request.GET.get("product") else None,
        ),
        'can_view_values': request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "ACCOUNTANT"},
        'can_approve': request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "ADMIN"},
        'can_adjust': request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "STAFF"},
        'active_count': active_count,
        'count_items': count_items,
        'title': 'Inventory Dashboard'
    }
    
    return render(request, "inventory/dashboard.html", context)

# === Inventory Transactions ===

@login_required
@business_required
def transaction_list_view(request):
    """List all inventory transactions."""
    query = request.GET.urlencode()
    url = f"{reverse('inventory:dashboard')}?tab=movements"
    if query:
        url += "&" + query
    return redirect(url)
    business = request.user.business
    transactions = InventoryTransaction.objects.filter(business=business)
    
    form = InventorySearchForm(request.GET or None)
    
    if form.is_valid():
        search = form.cleaned_data.get('search')
        if search:
            transactions = transactions.filter(
                Q(product__name__icontains=search) |
                Q(reference_number__icontains=search) |
                Q(reference_type__icontains=search)
            )
        
        transaction_type = form.cleaned_data.get('transaction_type')
        if transaction_type:
            transactions = transactions.filter(transaction_type=transaction_type)
        
        date_from = form.cleaned_data.get('date_from')
        if date_from:
            transactions = transactions.filter(transaction_date__date__gte=date_from)
        
        date_to = form.cleaned_data.get('date_to')
        if date_to:
            transactions = transactions.filter(transaction_date__date__lte=date_to)
        
        status = form.cleaned_data.get('status')
        if status:
            transactions = transactions.filter(status=status)
    
    transactions = transactions.order_by('-transaction_date')
    
    paginator = Paginator(transactions, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Summary stats
    stats = {
        'total_transactions': transactions.count(),
        'total_purchases': transactions.filter(transaction_type='PURCHASE').count(),
        'total_sales': transactions.filter(transaction_type='SALE').count(),
        'total_adjustments': transactions.filter(transaction_type='ADJUSTMENT').count(),
    }
    
    return render(request, "inventory/transactions.html", {
        'page_obj': page_obj,
        'form': form,
        'stats': stats,
        'title': 'Inventory Transactions'
    })


@login_required
@business_required
@permission_required("manage_inventory")
def inventory_export_view(request):
    if not (
        request.user.is_superuser
        or request.user.role in {"OWNER", "MANAGER", "ACCOUNTANT", "STAFF"}
    ):
        return HttpResponse("Forbidden", status=403)
    if request.GET.get("movements") == "1":
        transactions = InventoryTransaction.objects.filter(
            business=request.user.business,
        ).select_related("product", "created_by").order_by("-transaction_date")
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="inventory_movements.csv"'
        writer = csv.writer(response)
        writer.writerow([
            "Date", "Product", "Type", "Change", "Reason", "User", "Reference",
        ])
        for movement in transactions.iterator():
            writer.writerow([
                movement.transaction_date.strftime("%Y-%m-%d %H:%M"),
                movement.product.name,
                movement.get_transaction_type_display(),
                movement.quantity,
                movement.notes,
                movement.created_by.email if movement.created_by else "",
                movement.reference_number or movement.reference_type,
            ])
        return response
    products = Product.objects.filter(
        business=request.user.business,
        is_active=True,
    ).select_related("category").order_by("name")
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="inventory.csv"'
    writer = csv.writer(response)
    can_view_values = request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "ACCOUNTANT"}
    header = [
        "Product", "SKU", "Category", "Units in stock", "Reorder level", "Supplier",
    ]
    if can_view_values:
        header += ["Unit cost", "Stock value"]
    writer.writerow(header)
    for product in products.iterator():
        row = [
            product.name,
            product.sku,
            product.category.name if product.category else "Uncategorized",
            product.current_stock,
            product.reorder_level,
            product.supplier_name,
        ]
        if can_view_values:
            row += [product.purchase_price, product.current_stock * product.purchase_price]
        writer.writerow(row)
    return response

@login_required
@business_required
def transaction_create_view(request):
    """Create a new inventory transaction."""
    business = request.user.business
    
    if request.method == 'POST':
        form = InventoryTransactionForm(request.POST, business=business)
        if form.is_valid():
            with transaction.atomic():
                transaction_obj = form.save(commit=False)
                transaction_obj.business = business
                transaction_obj.created_by = request.user
                transaction_obj.save()
                
                # Log activity
                UserActivity.objects.create(
                    user=request.user,
                    action='CREATE',
                    model_name='InventoryTransaction',
                    object_id=str(transaction_obj.id),
                    changes={
                        'product': transaction_obj.product.name,
                        'type': transaction_obj.get_transaction_type_display(),
                        'quantity': transaction_obj.quantity
                    },
                    business=business,
                    ip_address=request.META.get('REMOTE_ADDR'),
                    user_agent=request.META.get('HTTP_USER_AGENT', '')
                )
                
                messages.success(
                    request,
                    f'Inventory transaction for {transaction_obj.product.name} created successfully!'
                )
                return redirect('inventory:transactions')
    else:
        initial = {}
        product_id = request.GET.get("product")
        if product_id:
            initial["product"] = get_object_or_404(Product, id=product_id, business=business)
        form = InventoryTransactionForm(business=business, initial=initial)
    
    return render(request, 'inventory/transaction_form.html', {
        'form': form,
        'title': 'New Inventory Transaction'
    })

@login_required
@business_required
@require_POST
@permission_required('manage_inventory')
def transaction_delete_view(request, transaction_id):
    """Delete an inventory transaction."""
    transaction_obj = get_object_or_404(
        InventoryTransaction,
        id=transaction_id,
        business=request.user.business
    )
    
    if transaction_obj.status == 'COMPLETED':
        messages.error(request, 'Cannot delete a completed transaction.')
        return redirect('inventory:transactions')
    
    transaction_obj.delete()
    messages.success(request, 'Transaction deleted successfully.')
    return redirect('inventory:transactions')

# === Stock Counts ===

@login_required
@business_required
def stock_count_list_view(request):
    """List all stock counts."""
    request.GET = request.GET.copy()
    request.GET["tab"] = "counts"
    return inventory_dashboard_view(request)
    business = request.user.business
    stock_counts = StockCount.objects.filter(business=business).order_by('-count_date')
    
    paginator = Paginator(stock_counts, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    return render(request, 'inventory/stock_counts.html', {
        'page_obj': page_obj,
        'title': 'Stock Counts'
    })

@login_required
@business_required
def stock_count_create_view(request):
    """Create a new stock count."""
    business = request.user.business
    
    if request.method == 'POST':
        form = StockCountForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                stock_count = form.save(commit=False)
                stock_count.business = business
                stock_count.created_by = request.user
                stock_count.status = "IN_PROGRESS"
                stock_count.save()
                scope = request.POST.get("scope", "all")
                category_id = request.POST.get("category", "")
                products = Product.objects.filter(business=business, is_active=True)
                if scope == "category" and category_id:
                    products = products.filter(category_id=category_id, category__business=business)
                for product in products:
                    StockCountItem.objects.create(
                        stock_count=stock_count,
                        product=product,
                        expected_quantity=product.current_stock,
                        counted_quantity=product.current_stock,
                        unit_cost=product.purchase_price,
                    )
                
                messages.success(request, f'Stock count {stock_count.count_number} created successfully!')
                return redirect('inventory:stock_count_detail', stock_count_id=stock_count.id)
    else:
        form = StockCountForm()
    
    return render(request, 'inventory/stock_count_form.html', {
        'form': form,
        'title': 'New Stock Count'
    })

@login_required
@business_required
def stock_count_detail_view(request, stock_count_id):
    """View stock count details."""
    if request.method == "POST" and not (
        request.user.is_superuser
        or request.user.role in {"OWNER", "MANAGER", "STAFF", "ADMIN"}
    ):
        return redirect("inventory:dashboard")
    stock_count = get_object_or_404(
        StockCount,
        id=stock_count_id,
        business=request.user.business
    )
    items = stock_count.items.all()
    
    if request.method == 'POST' and stock_count.status in {'DRAFT', 'IN_PROGRESS'}:
        if stock_count.status == "DRAFT":
            stock_count.status = "IN_PROGRESS"
            stock_count.save(update_fields=["status", "updated_at"])
        for key, value in request.POST.items():
            if not key.startswith("counted_"):
                continue
            product_id = key.removeprefix("counted_")
            try:
                counted_quantity = int(value)
            except (TypeError, ValueError):
                continue
            item = stock_count.items.filter(product_id=product_id).first()
            if item:
                item.counted_quantity = counted_quantity
                item.save()
        # Handle adding items
        product_id = request.POST.get('product')
        counted_quantity = request.POST.get('counted_quantity')
        
        if product_id and counted_quantity:
            try:
                product = Product.objects.get(id=product_id, business=request.user.business)
                item, created = StockCountItem.objects.get_or_create(
                    stock_count=stock_count,
                    product=product,
                    defaults={
                        'expected_quantity': product.current_stock,
                        'counted_quantity': int(counted_quantity),
                        'unit_cost': product.purchase_price,
                    }
                )
                if not created:
                    item.counted_quantity = int(counted_quantity)
                    item.save()
                
                messages.success(request, f'Added {product.name} to stock count')
            except Product.DoesNotExist:
                messages.error(request, 'Product not found')
        
        return redirect('inventory:stock_count_detail', stock_count_id=stock_count.id)
    
    available_products = Product.objects.filter(
        business=request.user.business,
        is_active=True
    )
    
    return redirect(
        reverse("inventory:dashboard")
        + f"?tab=counts&count={stock_count.pk}"
    )

@login_required
@business_required
@require_POST
def stock_count_complete_view(request, stock_count_id):
    """Complete a stock count and apply adjustments."""
    if not (
        request.user.is_superuser
        or request.user.role in {"OWNER", "MANAGER", "ADMIN"}
    ):
        return JsonResponse(
            {"error": "A manager or owner must approve stock count adjustments."},
            status=403,
        )
    stock_count = get_object_or_404(
        StockCount,
        id=stock_count_id,
        business=request.user.business
    )
    
    if stock_count.status not in {'DRAFT', 'IN_PROGRESS'}:
        messages.error(request, 'This stock count is already completed.')
        return redirect('inventory:stock_count_detail', stock_count_id=stock_count.id)
    
    with transaction.atomic():
        # Calculate totals
        total_expected = 0
        total_actual = 0
        
        for item in stock_count.items.all():
            total_expected += item.expected_value
            total_actual += item.counted_value
            
            # Update product stock if there's a difference
            if item.difference != 0:
                product = item.product
                # Create adjustment transaction
                adjustment = InventoryTransaction(
                    business=request.user.business,
                    product=product,
                    transaction_type='ADJUSTMENT',
                    quantity=item.difference,
                    unit_cost=item.unit_cost,
                    reference_number=stock_count.count_number,
                    notes=f"Stock count adjustment - Expected: {item.expected_quantity}, Counted: {item.counted_quantity}",
                    created_by=request.user,
                    status='COMPLETED'
                )
                adjustment.save()
        
        # Update stock count
        stock_count.expected_total = total_expected
        stock_count.actual_total = total_actual
        stock_count.difference_total = total_actual - total_expected
        stock_count.status = 'COMPLETED'
        stock_count.approved_by = request.user
        stock_count.approved_at = timezone.now()
        stock_count.save()
        
        messages.success(request, f'Stock count {stock_count.count_number} completed successfully!')
    
    return redirect('inventory:stock_count_detail', stock_count_id=stock_count.id)

# === Stock Adjustments ===

@login_required
@business_required
def stock_adjustment_view(request):
    """Quick stock adjustment."""
    business = request.user.business
    if not (
        request.user.is_superuser
        or request.user.role in {"OWNER", "MANAGER", "STAFF", "ADMIN"}
    ):
        return redirect("inventory:dashboard")
    
    if request.method == 'POST':
        form = StockAdjustmentForm(request.POST, business=business)
        if form.is_valid():
            with transaction.atomic():
                product = form.cleaned_data['product']
                adjustment_type = form.cleaned_data['adjustment_type']
                quantity = form.cleaned_data['quantity']
                reason = form.cleaned_data['reason']
                manager = request.user.is_superuser or request.user.role in {"OWNER", "MANAGER", "ADMIN"}
                requires_approval = (
                    not manager
                    and (
                        adjustment_type != "add"
                        or quantity > 20
                        or quantity > product.current_stock * 0.20
                    )
                )
                
                if adjustment_type == 'add':
                    final_quantity = quantity
                    transaction_type = 'ADJUSTMENT'
                elif adjustment_type == 'subtract':
                    final_quantity = -quantity
                    transaction_type = 'WASTE'
                else:  # set
                    final_quantity = quantity - product.current_stock
                    transaction_type = 'ADJUSTMENT'
                
                # Create transaction
                transaction_obj = InventoryTransaction(
                    business=business,
                    product=product,
                    transaction_type=transaction_type,
                    quantity=abs(final_quantity),
                    unit_cost=product.purchase_price,
                    notes=f"Stock adjustment: {reason}",
                    created_by=request.user,
                    status='PENDING' if requires_approval else 'COMPLETED'
                )
                
                # For 'set' adjustment, we need to handle differently
                if adjustment_type == 'set' and not requires_approval:
                    # We'll use the product's current stock as reference
                    transaction_obj.previous_stock = product.current_stock
                    transaction_obj.new_stock = quantity
                    product.current_stock = quantity
                    product.save()
                else:
                    transaction_obj.save()
                
                if requires_approval:
                    messages.warning(
                        request,
                        f'Large adjustment for {product.name} is pending manager approval. Stock has not changed.'
                    )
                else:
                    messages.success(
                        request,
                        f'Stock adjusted for {product.name}. New stock: {product.current_stock}'
                    )
                return redirect(reverse("inventory:dashboard") + "?tab=adjust")
    else:
        initial = {}
        product_id = request.GET.get("product")
        if product_id:
            initial["product"] = get_object_or_404(Product, id=product_id, business=business)
        form = StockAdjustmentForm(business=business, initial=initial)
    
    return redirect(reverse("inventory:dashboard") + "?tab=adjust")

# === Inventory Alerts ===

@login_required
@business_required
def alert_list_view(request):
    """List inventory alerts."""
    business = request.user.business
    if not (
        request.user.is_superuser
        or request.user.role in {"OWNER", "MANAGER", "STAFF", "ACCOUNTANT"}
    ):
        return redirect("dashboard")
    alerts = InventoryAlert.objects.filter(business=business)
    
    # Filter
    status_filter = request.GET.get('status', 'ACTIVE')
    if status_filter:
        alerts = alerts.filter(status=status_filter)
    
    alerts = alerts.order_by('-severity', '-created_at')
    
    generated = generate_stock_alerts(business)
    active_alerts = InventoryAlert.objects.filter(
        business=business,
        status="ACTIVE",
    ).select_related("product").order_by("-severity", "-created_at")
    alert_rows = []
    for alert in active_alerts:
        sold = SaleItem.objects.filter(
            sale__business=business,
            sale__order_status="COMPLETED",
            sale__sale_date__date__gte=timezone.localdate() - timedelta(days=30),
            product=alert.product,
        ).aggregate(total=Sum("quantity"))["total"] or 0
        daily = sold / 30
        days_left = int((alert.product.current_stock / daily) + 0.999) if daily > 0 else None
        if alert.product.current_stock == 0:
            days_left = 0
        suggested = max(
            alert.product.reorder_quantity,
            int((daily * max(alert.product.lead_time if hasattr(alert.product, "lead_time") else 7, 7)) + 0.999)
            - alert.product.current_stock,
        ) if alert.product.current_stock <= alert.product.reorder_level else alert.product.reorder_quantity
        alert_rows.append({
            "alert": alert,
            "daily": round(daily, 2),
            "days_left": days_left,
            "suggested": max(0, suggested),
        })
    request.GET = request.GET.copy()
    request.GET["tab"] = "alerts"
    response = inventory_dashboard_view(request)
    return response

@login_required
@business_required
@require_POST
@permission_required('manage_inventory')
def alert_resolve_view(request, alert_id):
    """Resolve an inventory alert."""
    alert = get_object_or_404(
        InventoryAlert,
        id=alert_id,
        business=request.user.business
    )
    
    alert.status = 'RESOLVED'
    alert.resolved_at = timezone.now()
    alert.resolved_by = request.user
    alert.resolution_notes = request.POST.get('notes', '')
    alert.save()
    
    messages.success(request, f'Alert for {alert.product.name} resolved.')
    return redirect('inventory:alerts')


@login_required
@business_required
@require_POST
@permission_required('manage_inventory')
def alert_snooze_view(request, alert_id):
    alert = get_object_or_404(
        InventoryAlert,
        id=alert_id,
        business=request.user.business,
    )
    alert.status = "DISMISSED"
    alert.resolution_notes = request.POST.get("notes", "Snoozed")
    alert.resolved_at = timezone.now()
    alert.resolved_by = request.user
    alert.save(update_fields=[
        "status", "resolution_notes", "resolved_at", "resolved_by", "updated_at",
    ])
    return JsonResponse({"success": True})

# === API Views ===

@login_required
@business_required
@permission_required('manage_inventory')
def get_inventory_stats(request):
    """Get inventory statistics for dashboard."""
    business = request.user.business
    
    # Stock summary
    total_products = Product.objects.filter(business=business, is_active=True).count()
    low_stock = Product.objects.filter(
        business=business,
        current_stock__lte=F('reorder_level'),
        current_stock__gt=0,
        is_active=True
    ).count()
    out_of_stock = Product.objects.filter(
        business=business,
        current_stock=0,
        is_active=True
    ).count()
    
    # Stock value
    stock_value = Product.objects.filter(business=business).aggregate(
        total=Sum(F('current_stock') * F('purchase_price'))
    )['total'] or 0
    
    # Recent activity
    recent = InventoryTransaction.objects.filter(
        business=business
    ).order_by('-transaction_date')[:5].values(
        'product__name', 'transaction_type', 'quantity', 'transaction_date'
    )
    
    # Low stock products
    low_stock_products = Product.objects.filter(
        business=business,
        current_stock__lte=F('reorder_level'),
        current_stock__gt=0,
        is_active=True
    ).values('name', 'current_stock', 'reorder_level')[:10]
    
    return JsonResponse({
        'total_products': total_products,
        'low_stock': low_stock,
        'out_of_stock': out_of_stock,
        'stock_value': float(stock_value),
        'recent': list(recent),
        'low_stock_products': list(low_stock_products),
    })

@login_required
@business_required
@permission_required('manage_inventory')
def check_stock_alerts(request):
    """Check and generate stock alerts."""
    business = request.user.business
    counts = generate_stock_alerts(business)
    return JsonResponse({
        'success': True,
        **counts,
    })