from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.db import models
from django.db.models import F, Q, Sum
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.db import transaction
import csv
import io
import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from .models import Product, Category, ProductIdentificationRequest
from .barcodes import barcode_lookup_values, canonical_gtin
from .identification import record_product_confirmation
from .forms import ProductForm, CategoryForm, ProductSearchForm, ProductBulkUploadForm
from accounts.models import UserActivity
from accounts.decorators import business_required, permission_required
from sales.models import SaleItem


FINANCIAL_ROLES = {"OWNER", "MANAGER", "ACCOUNTANT"}


def can_view_financials(user):
    return user.is_superuser or user.role in FINANCIAL_ROLES


def _resolve_matching_product_request(product, user):
    gtin = canonical_gtin(product.barcode)
    if not gtin:
        return
    ProductIdentificationRequest.objects.filter(
        business=product.business,
        gtin=gtin,
        status="PENDING",
    ).update(
        status="APPROVED",
        reviewed_by=user,
        updated_at=timezone.now(),
    )


# === Category Views ===

@login_required
@business_required
def category_list_view(request):
    """List all product categories."""
    can_manage = request.user.is_superuser or request.user.role in {"OWNER", "MANAGER"}
    categories = Category.objects.filter(
        business=request.user.business,
        is_active=True,
    ).select_related("parent").order_by("display_order", "name")
    categories = list(categories)
    for category in categories:
        category.product_count_cached = Product.objects.filter(
            business=request.user.business,
            category=category,
            is_active=True,
        ).count()
        category.stock_value_cached = Product.objects.filter(
            business=request.user.business,
            category=category,
            is_active=True,
        ).aggregate(total=Sum(F("current_stock") * F("purchase_price")))["total"] or Decimal("0")
    
    return render(request, 'products/categories.html', {
        'categories': categories,
        'can_manage': can_manage,
        'can_view_stock_value': can_view_financials(request.user),
        'retail_template': [
            "Food & Staples",
            "Beverages",
            "Household & Cleaning",
            "Personal Care",
            "Snacks & Confectionery",
        ],
        'title': 'Categories'
    })

@login_required
@business_required
@permission_required('manage_products')
def category_create_view(request):
    """Create a new category."""
    if request.method == 'POST':
        form = CategoryForm(request.POST, business=request.user.business)
        if form.is_valid():
            category = form.save(commit=False)
            category.business = request.user.business
            category.save()
            
            UserActivity.objects.create(
                user=request.user,
                action='CREATE',
                model_name='Category',
                object_id=str(category.id),
                changes={'name': category.name},
                business=request.user.business,
                ip_address=request.META.get('REMOTE_ADDR'),
                user_agent=request.META.get('HTTP_USER_AGENT', '')
            )
            
            messages.success(request, f'Category "{category.name}" created successfully!')
            return redirect('products:categories')
    else:
        form = CategoryForm(business=request.user.business)
    
    return render(request, 'products/category_form.html', {
        'form': form,
        'title': 'Create Category'
    })

@login_required
@business_required
@permission_required('manage_products')
def category_update_view(request, category_id):
    """Update a category."""
    category = get_object_or_404(Category, id=category_id, business=request.user.business)
    
    if request.method == 'POST':
        form = CategoryForm(request.POST, instance=category)
        if form.is_valid():
            form.save()
            messages.success(request, f'Category "{category.name}" updated successfully!')
            return redirect('products:categories')
    else:
        form = CategoryForm(instance=category)
    
    return render(request, 'products/category_form.html', {
        'form': form,
        'category': category,
        'title': 'Edit Category'
    })

@login_required
@business_required
@require_POST
@permission_required('manage_products')
def category_delete_view(request, category_id):
    """Delete a category."""
    category = get_object_or_404(Category, id=category_id, business=request.user.business)
    
    if category.products.filter(business=request.user.business).exists():
        message = (
            f'Cannot delete "{category.name}" because it has products. '
            "Merge or move the products to another category first."
        )
        if request.headers.get("Accept") == "application/json":
            return JsonResponse({"error": message}, status=409)
        messages.error(request, message)
        return redirect('products:categories')
    
    category_name = category.name
    category.delete()
    messages.success(request, f'Category "{category_name}" deleted successfully!')
    return redirect('products:categories')


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def category_quick_create_view(request):
    name = request.POST.get("name", "").strip()
    color = request.POST.get("color", "").strip()
    icon = request.POST.get("icon", "").strip()
    if not name:
        return JsonResponse({"error": "Category name is required."}, status=400)
    category, created = Category.objects.get_or_create(
        business=request.user.business,
        name=name,
        defaults={"is_active": True, "color": color, "icon": icon},
    )
    if not created:
        return JsonResponse({"id": str(category.id), "name": category.name, "created": False})
    return JsonResponse({"id": str(category.id), "name": category.name, "created": True})


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def category_merge_view(request):
    source_id = request.POST.get("source")
    target_id = request.POST.get("target")
    source = get_object_or_404(Category, id=source_id, business=request.user.business)
    target = get_object_or_404(Category, id=target_id, business=request.user.business)
    if source == target:
        return JsonResponse({"error": "Choose two different categories."}, status=400)
    with transaction.atomic():
        Product.objects.filter(business=request.user.business, category=source).update(category=target)
        source.delete()
    return JsonResponse({"success": True, "target": target.name})


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def category_reorder_view(request):
    ids = request.POST.getlist("category_ids")
    for display_order, category_id in enumerate(ids):
        Category.objects.filter(
            business=request.user.business,
            id=category_id,
        ).update(display_order=display_order)
    return JsonResponse({"success": True})


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def category_quick_update_view(request, category_id):
    category = get_object_or_404(Category, id=category_id, business=request.user.business)
    name = request.POST.get("name", "").strip()
    if not name:
        return JsonResponse({"error": "Category name is required."}, status=400)
    if Category.objects.filter(business=request.user.business, name=name).exclude(pk=category.pk).exists():
        return JsonResponse({"error": "A category with this name already exists."}, status=409)
    category.name = name
    category.save(update_fields=["name", "updated_at"])
    return JsonResponse({"success": True, "name": category.name})


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def category_template_view(request):
    names = [
        "Food & Staples",
        "Beverages",
        "Household & Cleaning",
        "Personal Care",
        "Snacks & Confectionery",
    ]
    created = 0
    with transaction.atomic():
        for display_order, name in enumerate(names):
            _, was_created = Category.objects.get_or_create(
                business=request.user.business,
                name=name,
                defaults={"display_order": display_order, "is_active": True},
            )
            created += 1 if was_created else 0
    return JsonResponse({"success": True, "created": created})

# === Product Views ===

@login_required
@business_required
def product_list_view(request):
    """List all products with search and filters."""
    products = Product.objects.filter(business=request.user.business).select_related("category")
    form = ProductSearchForm(request.GET or None, business=request.user.business)

    if form.is_valid():
        search = form.cleaned_data.get('search')
        if search:
            products = products.filter(
                Q(name__icontains=search)
                | Q(sku__icontains=search)
                | Q(barcode__icontains=search)
                | Q(supplier_name__icontains=search)
            )
        category = form.cleaned_data.get('category')
        if category:
            products = products.filter(category=category)
        status = form.cleaned_data.get('status')
        if status:
            products = products.filter(status=status)
        if form.cleaned_data.get('low_stock'):
            products = products.filter(current_stock__lte=F('reorder_level'))
        stock_status = form.cleaned_data.get("stock_status")
        if stock_status == "OUT":
            products = products.filter(current_stock=0)
        elif stock_status == "LOW":
            products = products.filter(current_stock__gt=0, current_stock__lte=F("reorder_level"))
        elif stock_status == "IN_STOCK":
            products = products.filter(current_stock__gt=F("reorder_level"))
        active = form.cleaned_data.get("active")
        if active == "ACTIVE":
            products = products.filter(is_active=True)
        elif active == "INACTIVE":
            products = products.filter(is_active=False)
        products = products.order_by(form.cleaned_data.get('sort_by') or 'name')

    page_obj = Paginator(products, 20).get_page(request.GET.get('page'))
    all_products = Product.objects.filter(business=request.user.business)
    total_products = all_products.count()
    low_stock_count = all_products.filter(current_stock__gt=0, current_stock__lte=F('reorder_level')).count()
    out_of_stock_count = all_products.filter(current_stock=0).count()
    total_stock_value = all_products.aggregate(
        total=Sum(F('current_stock') * F('purchase_price'))
    )['total'] or 0
    categories = Category.objects.filter(
        business=request.user.business,
        is_active=True,
    ).order_by("display_order", "name")
    can_manage = request.user.has_permission("manage_products")
    financial_visible = can_view_financials(request.user)
    held_product_requests = (
        ProductIdentificationRequest.objects.filter(
            business=request.user.business,
            status="PENDING",
        ).select_related("requested_by")
        if can_manage else []
    )

    return render(request, 'products/list.html', {
        'page_obj': page_obj,
        'form': form,
        'categories': categories,
        'total_products': total_products,
        'low_stock_count': low_stock_count,
        'out_of_stock_count': out_of_stock_count,
        'total_stock_value': total_stock_value,
        'can_manage': can_manage,
        'held_product_requests': held_product_requests,
        'can_view_financials': financial_visible,
        'title': 'Products',
    })







@login_required
@business_required
@permission_required('manage_products')
def product_create_view(request):
    """Create a new product."""
    if request.method == 'POST':
        form = ProductForm(request.POST, request.FILES, business=request.user.business)
        if form.is_valid():
            product = form.save(commit=False)
            product.business = request.user.business
            product.created_by = request.user
            lead_time_days = form.cleaned_data.get("lead_time_days")
            variants = form.cleaned_data.get("variants", "").strip()
            product.metadata = {
                **(product.metadata or {}),
                "lead_time_days": lead_time_days or 0,
                "variants": variants,
            }
            product.save()
            record_product_confirmation(product, request.user)
            _resolve_matching_product_request(product, request.user)
            
            # Handle additional images if any
            # (This would be handled by a separate view)
            
            UserActivity.objects.create(
                user=request.user,
                action='CREATE',
                model_name='Product',
                object_id=str(product.id),
                changes={'name': product.name, 'sku': product.sku},
                business=request.user.business,
                ip_address=request.META.get('REMOTE_ADDR'),
                user_agent=request.META.get('HTTP_USER_AGENT', '')
            )
            
            messages.success(request, f'Product "{product.name}" created successfully!')
            if request.POST.get("save_and_add_another"):
                return redirect("products:create")
            return redirect('products:detail', product_id=product.id)
    else:
        form = ProductForm(
            business=request.user.business,
            initial={
                "barcode": request.GET.get("barcode", "").strip(),
                "name": request.GET.get("name", "").strip(),
            },
        )
    
    return render(request, 'products/form.html', {
        'form': form,
        'duplicate_barcode_product': form.duplicate_barcode_product,
        'title': 'Add Product'
    })

@login_required
@business_required
def product_detail_view(request, product_id):
    """View product details."""
    product = get_object_or_404(Product, id=product_id, business=request.user.business)
    
    # Get variants
    variants = product.variants.filter(is_active=True)
    
    # Get images
    images = product.images.all()
    
    recent_sales = SaleItem.objects.filter(
        product=product,
        sale__business=request.user.business,
    ).select_related("sale", "sale__customer").order_by("-sale__sale_date")[:10]
    thirty_days_ago = timezone.now() - timedelta(days=30)
    sales_summary = SaleItem.objects.filter(
        product=product,
        sale__business=request.user.business,
        sale__sale_date__gte=thirty_days_ago,
    ).aggregate(units=Sum("quantity"), revenue=Sum("total"))

    return render(request, "products/detail.html", {
        'product': product,
        'variants': variants,
        'images': images,
        "recent_sales": recent_sales,
        "sales_summary": sales_summary,
        "unit_margin": product.selling_price - product.purchase_price,
        "margin_percent": (
            (product.selling_price - product.purchase_price) / product.selling_price * 100
            if product.selling_price else 0
        ),
        "can_view_financials": can_view_financials(request.user),
        'title': product.name
    })

@login_required
@business_required
@permission_required('manage_products')
def product_update_view(request, product_id):
    """Update a product."""
    product = get_object_or_404(Product, id=product_id, business=request.user.business)
    
    if request.method == 'POST':
        form = ProductForm(request.POST, request.FILES, instance=product, business=request.user.business)
        if form.is_valid():
            old_selling_price = product.selling_price
            requested_selling_price = form.cleaned_data['selling_price']
            product = form.save(commit=False)
            product.selling_price = old_selling_price
            product.save()
            form.save_m2m()
            if requested_selling_price != old_selling_price:
                from .services import update_selling_price

                product = update_selling_price(
                    business=request.user.business,
                    product_id=product.pk,
                    selling_price=requested_selling_price,
                    expected_price=old_selling_price,
                )
            lead_time_days = form.cleaned_data.get("lead_time_days")
            variants = form.cleaned_data.get("variants", "").strip()
            product.metadata = {
                **(product.metadata or {}),
                "lead_time_days": lead_time_days or 0,
                "variants": variants,
            }
            product.save(update_fields=["metadata", "updated_at"])
            record_product_confirmation(product, request.user)
            _resolve_matching_product_request(product, request.user)
            
            UserActivity.objects.create(
                user=request.user,
                action='UPDATE',
                model_name='Product',
                object_id=str(product.id),
                changes={'updated': product.name},
                business=request.user.business,
                ip_address=request.META.get('REMOTE_ADDR'),
                user_agent=request.META.get('HTTP_USER_AGENT', '')
            )
            
            messages.success(request, f'Product "{product.name}" updated successfully!')
            return redirect('products:detail', product_id=product.id)
    else:
        form = ProductForm(instance=product, business=request.user.business)
    
    return render(request, 'products/form.html', {
        'form': form,
        'product': product,
        'duplicate_barcode_product': form.duplicate_barcode_product,
        'title': 'Edit Product'
    })

@login_required
@business_required
@require_POST
@permission_required('manage_products')
def product_delete_view(request, product_id):
    """Delete a product."""
    product = get_object_or_404(Product, id=product_id, business=request.user.business)
    
    # Check if product has sales
    from sales.models import SaleItem
    if SaleItem.objects.filter(product=product).exists():
        messages.error(
            request,
            f'Cannot delete "{product.name}" because it has sales records. Consider marking it as discontinued instead.'
        )
        return redirect('products:detail', product_id=product.id)
    
    product_name = product.name
    product.delete()
    messages.success(request, f'Product "{product_name}" deleted successfully!')
    return redirect('products:list')


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def product_duplicate_view(request, product_id):
    product = get_object_or_404(Product, id=product_id, business=request.user.business)
    duplicate = Product(
        business=request.user.business,
        name=f"{product.name} (Copy)",
        barcode="",
        category=product.category,
        purchase_price=product.purchase_price,
        selling_price=product.selling_price,
        discount_price=product.discount_price,
        unit=product.unit,
        current_stock=0,
        minimum_stock=product.minimum_stock,
        maximum_stock=product.maximum_stock,
        reorder_level=product.reorder_level,
        reorder_quantity=product.reorder_quantity,
        supplier_name=product.supplier_name,
        supplier_contact=product.supplier_contact,
        supplier_notes=product.supplier_notes,
        description=product.description,
        is_active=False,
        is_taxable=product.is_taxable,
        created_by=request.user,
    )
    duplicate.save()
    messages.success(request, f'Duplicated "{product.name}" as "{duplicate.name}".')
    return redirect("products:update", product_id=duplicate.id)


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def product_bulk_action_view(request):
    action = request.POST.get("action", "")
    ids = request.POST.getlist("product_ids")
    products = Product.objects.filter(business=request.user.business, id__in=ids)

    if action == "category":
        category_id = request.POST.get("category")
        category = get_object_or_404(Category, id=category_id, business=request.user.business)
        updated = products.update(category=category)
        messages.success(request, f"Updated category for {updated} selected products.")
    elif action == "price":
        mode = request.POST.get("price_mode")
        try:
            amount = Decimal(request.POST.get("price_amount", "0") or "0")
        except (TypeError, ValueError, InvalidOperation):
            amount = Decimal("0")
        updated = 0
        for product in products:
            if mode == "percent":
                product.selling_price = product.selling_price * (Decimal("1") + amount / Decimal("100"))
            else:
                product.selling_price = product.selling_price + amount
            if product.selling_price < 0:
                product.selling_price = 0
            product.save(update_fields=["selling_price", "updated_at"])
            updated += 1
        messages.success(request, f"Updated selling prices for {updated} selected products.")
    elif action == "deactivate":
        updated = products.update(is_active=False, status="INACTIVE")
        messages.success(request, f"Deactivated {updated} selected products.")
    elif action == "export":
        return product_export_view(request)
    else:
        messages.error(request, "Please choose a valid bulk action.")
    return redirect("products:list")


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def product_load_demo_view(request):
    from retail.demo_seed import seed_retail_demo

    seed_retail_demo(request.user.business.id, force=False)
    messages.success(request, "Retail demo data loaded.")
    return redirect("products:list")

@login_required
@business_required
@permission_required('manage_products')
def product_bulk_upload_view(request):
    """Bulk upload products via CSV."""
    if request.method == 'POST':
        form = ProductBulkUploadForm(request.POST, request.FILES)
        if form.is_valid():
            csv_file = request.FILES['csv_file']
            csv_data = csv_file.read().decode('utf-8')
            io_string = io.StringIO(csv_data)
            
            created_count = 0
            errors = []
            
            for row_num, row in enumerate(csv.DictReader(io_string), start=2):
                try:
                    # Basic validation and cleanup
                    name = row.get('name', '').strip()
                    if not name:
                        errors.append(f"Row {row_num}: Product name is required")
                        continue
                    
                    # Check if product exists by SKU
                    sku = row.get('sku', '').strip()
                    if Product.objects.filter(business=request.user.business, sku=sku).exists():
                        errors.append(f"Row {row_num}: Product with SKU '{sku}' already exists")
                        continue
                    
                    # Get category
                    category_name = row.get('category', '').strip()
                    category = None
                    if category_name:
                        category, _ = Category.objects.get_or_create(
                            business=request.user.business,
                            name=category_name,
                        )
                    
                    # Create product
                    product = Product(
                        business=request.user.business,
                        name=name,
                        sku=sku or f"CSV{timezone.now().strftime('%Y%m%d%H%M%S')}{row_num}",
                        barcode=row.get('barcode', '').strip(),
                        category=category,
                        purchase_price=float(row.get('purchase_price', 0) or 0),
                        selling_price=float(row.get('selling_price', 0) or 0),
                        current_stock=int(row.get('current_stock', 0) or 0),
                        reorder_level=int(row.get('reorder_level', 5) or 5),
                        unit=row.get('unit', 'PCS').strip() or 'PCS',
                        supplier_name=row.get('supplier_name', '').strip(),
                        description=row.get('description', '').strip(),
                        created_by=request.user,
                    )
                    product.save()
                    record_product_confirmation(product, request.user)
                    created_count += 1
                    
                except Exception as e:
                    errors.append(f"Row {row_num}: {str(e)}")
            
            if created_count > 0:
                messages.success(request, f'Successfully imported {created_count} products!')
            
            if errors:
                for error in errors[:5]:  # Show first 5 errors
                    messages.warning(request, error)
                if len(errors) > 5:
                    messages.warning(request, f'And {len(errors) - 5} more errors...')
            
            return redirect('products:list')
    else:
        form = ProductBulkUploadForm()
    
    return render(request, 'products/bulk_upload.html', {
        'form': form,
        'title': 'Bulk Upload Products'
    })

@login_required
@business_required
@permission_required('manage_products')
def product_export_view(request):
    """Export products to CSV."""
    products = Product.objects.filter(business=request.user.business)
    selected_ids = request.GET.getlist("ids")
    if not selected_ids:
        selected_ids = request.POST.getlist("product_ids")
    if selected_ids:
        products = products.filter(id__in=selected_ids)

    include_cost = can_view_financials(request.user)
    
    # Create CSV response
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="products_{timezone.now().strftime("%Y%m%d")}.csv"'
    
    writer = csv.writer(response)
    header = ['name', 'sku', 'barcode', 'category', 'selling_price',
              'current_stock', 'unit', 'reorder_level', 'supplier_name', 'description']
    if include_cost:
        header.insert(4, 'purchase_price')
    writer.writerow(header)
    
    for product in products:
        row = [
            product.name,
            product.sku,
            product.barcode or '',
            product.category.name if product.category else '',
            product.selling_price,
            product.current_stock,
            product.unit,
            product.reorder_level,
            product.supplier_name,
            product.description
        ]
        if include_cost:
            row.insert(4, product.purchase_price)
        writer.writerow(row)
    
    return response

# === API Views (JSON responses for AJAX) ===

@login_required
@business_required
def get_product_by_barcode(request):
    """Get product details by barcode (for POS)."""
    barcode = request.GET.get('barcode', '').strip()
    if not barcode:
        return JsonResponse({'error': 'Barcode required'}, status=400)

    matches = list(Product.objects.filter(
            business=request.user.business,
            barcode__in=barcode_lookup_values(barcode),
            is_active=True
        ).order_by("created_at")[:2])
    if len(matches) > 1:
        return JsonResponse(
            {"error": "Barcode matches more than one product in this business."},
            status=409,
        )
    if not matches:
        return JsonResponse({'error': 'Product not found'}, status=404)

    product = matches[0]
    data = {
        'id': str(product.id),
        'name': product.name,
        'selling_price': float(product.selling_price),
        'current_stock': product.current_stock,
    }
    if can_view_financials(request.user):
        data.update({
            'purchase_price': float(product.purchase_price),
            'margin_percent': round(float(product.profit_margin), 2),
        })
    return JsonResponse(data)


@login_required
@business_required
@permission_required('manage_products')
def api_quick_create_by_barcode(request):
    """Create a product directly from a scanned barcode in real time."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    barcode = request.POST.get('barcode', '').strip()
    name = request.POST.get('name', '').strip()
    if not barcode:
        return JsonResponse({'error': 'Barcode is required.'}, status=400)
    if not name:
        return JsonResponse({'error': 'Product name is required.'}, status=400)

    existing = Product.objects.filter(
        business=request.user.business,
        barcode=barcode,
    ).first()
    if existing:
        return JsonResponse({
            'error': f'Barcode already belongs to {existing.name}.',
            'product': {
                'id': str(existing.id),
                'name': existing.name,
                'selling_price': float(existing.selling_price),
                'current_stock': existing.current_stock,
                'detail_url': reverse('products:detail', kwargs={'product_id': existing.id}),
            },
        }, status=409)

    try:
        selling_price = Decimal(request.POST.get('selling_price') or '0')
        purchase_price = Decimal(request.POST.get('purchase_price') or '0')
        current_stock = int(request.POST.get('current_stock') or '0')
    except (ValueError, TypeError, ArithmeticError):
        return JsonResponse({'error': 'Enter valid numbers for price and stock.'}, status=400)

    if selling_price < 0 or purchase_price < 0 or current_stock < 0:
        return JsonResponse({'error': 'Prices and stock cannot be negative.'}, status=400)

    category = None
    category_id = request.POST.get('category_id', '').strip()
    if category_id:
        category = Category.objects.filter(
            id=category_id,
            business=request.user.business,
        ).first()

    base_sku = f"BC-{barcode[-8:]}" if len(barcode) >= 4 else f"BC-{barcode}"
    sku = base_sku
    suffix = 1
    while Product.objects.filter(business=request.user.business, sku=sku).exists():
        sku = f"{base_sku}-{suffix}"
        suffix += 1

    product = Product.objects.create(
        business=request.user.business,
        category=category,
        name=name,
        sku=sku,
        barcode=barcode,
        purchase_price=purchase_price,
        selling_price=selling_price,
        current_stock=current_stock,
        is_active=True,
        status='ACTIVE',
        created_by=request.user,
    )
    record_product_confirmation(product, request.user)
    _resolve_matching_product_request(product, request.user)
    return JsonResponse({
        'id': str(product.id),
        'name': product.name,
        'sku': product.sku,
        'barcode': product.barcode,
        'category_name': product.category.name if product.category else 'Uncategorized',
        'selling_price': float(product.selling_price),
        'current_stock': product.current_stock,
        'detail_url': reverse('products:detail', kwargs={'product_id': product.id}),
        'update_url': reverse('products:update', kwargs={'product_id': product.id}),
    }, status=201)


@login_required
@business_required
@require_POST
@permission_required('record_sales')
def product_identification_request_view(request):
    barcode = request.POST.get("barcode", "").strip()
    gtin = canonical_gtin(barcode)
    name = request.POST.get("name", "").strip()
    if not gtin or not name:
        return JsonResponse({"error": "A valid barcode and product name are required."}, status=400)

    existing = Product.objects.filter(
        business=request.user.business,
        barcode__in=barcode_lookup_values(barcode),
    ).first()
    if existing:
        return JsonResponse({
            "error": f"This barcode already belongs to {existing.name}.",
            "product_id": str(existing.pk),
        }, status=409)

    identification_request, created = ProductIdentificationRequest.objects.get_or_create(
        business=request.user.business,
        gtin=gtin,
        status="PENDING",
        defaults={
            "requested_by": request.user,
            "name": name[:200],
            "brand": request.POST.get("brand", "").strip()[:120],
            "size": request.POST.get("size", "").strip()[:80],
            "unit": request.POST.get("unit", "").strip()[:20],
            "suggested_category": request.POST.get("category", "").strip()[:100],
            "source": request.POST.get("source", "").strip()[:40],
        },
    )
    return JsonResponse({
        "success": True,
        "created": created,
        "request_id": str(identification_request.pk),
        "message": "Product request saved for manager review.",
    }, status=201 if created else 200)


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def resolve_product_identification_request_view(request, request_id):
    identification_request = get_object_or_404(
        ProductIdentificationRequest,
        pk=request_id,
        business=request.user.business,
        status="PENDING",
    )
    decision = request.POST.get("decision")
    if decision not in {"APPROVED", "REJECTED"}:
        return JsonResponse({"error": "Choose approve or reject."}, status=400)
    identification_request.status = decision
    identification_request.reviewed_by = request.user
    identification_request.save(update_fields=["status", "reviewed_by", "updated_at"])
    return JsonResponse({"success": True, "status": decision})


@login_required
@business_required
@require_POST
@permission_required('manage_products')
def product_scan_quick_create_view(request):
    barcode = request.POST.get("barcode", "").strip()
    gtin = canonical_gtin(barcode)
    name = request.POST.get("name", "").strip()
    if not gtin or not name:
        return JsonResponse({"error": "A valid barcode and product name are required."}, status=400)

    existing = Product.objects.filter(
        business=request.user.business,
        barcode__in=barcode_lookup_values(barcode),
    ).first()
    if existing:
        return JsonResponse({"error": f"This barcode already belongs to {existing.name}."}, status=409)

    try:
        purchase_price = Decimal(request.POST.get("purchase_price", ""))
        selling_price = Decimal(request.POST.get("selling_price", ""))
        current_stock = int(request.POST.get("quantity", ""))
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({"error": "Enter valid buying price, selling price, and quantity."}, status=400)
    if purchase_price < 0 or selling_price < 0 or current_stock < 0:
        return JsonResponse({"error": "Prices and quantity cannot be negative."}, status=400)

    category = None
    category_id = request.POST.get("category_id", "").strip()
    if category_id:
        category = Category.objects.filter(
            id=category_id,
            business=request.user.business,
            is_active=True,
        ).first()
        if not category:
            return JsonResponse({"error": "Choose a category from this business."}, status=400)

    unit = request.POST.get("unit", "PCS").strip().upper()
    if unit not in dict(Product.UNIT_CHOICES):
        unit = "PCS"
    base_sku = f"BC-{barcode[-8:]}"
    sku = base_sku
    suffix = 1
    while Product.objects.filter(business=request.user.business, sku=sku).exists():
        sku = f"{base_sku}-{suffix}"
        suffix += 1

    product = Product.objects.create(
        business=request.user.business,
        category=category,
        name=name[:200],
        sku=sku,
        barcode=barcode,
        purchase_price=purchase_price,
        selling_price=selling_price,
        current_stock=current_stock,
        unit=unit,
        metadata={
            "brand": request.POST.get("brand", "").strip()[:120],
            "size": request.POST.get("size", "").strip()[:80],
            "identification_source": request.POST.get("source", "").strip()[:40],
        },
        is_active=True,
        status="ACTIVE",
        created_by=request.user,
    )
    record_product_confirmation(product, request.user)
    _resolve_matching_product_request(product, request.user)
    return JsonResponse({
        "id": str(product.pk),
        "name": product.name,
        "sku": product.sku,
        "barcode": product.barcode,
        "selling_price": str(product.selling_price),
        "purchase_price": str(product.purchase_price),
        "current_stock": product.current_stock,
        "category_name": category.name if category else "",
        "detail_url": reverse("products:detail", kwargs={"product_id": product.pk}),
    }, status=201)

@login_required
@business_required
@permission_required('manage_products')
def update_stock(request):
    """Update product stock via AJAX."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    product_id = request.POST.get('product_id')
    quantity = int(request.POST.get('quantity', 0))
    action = request.POST.get('action', 'set')  # 'set', 'add', 'subtract'
    
    if not product_id:
        return JsonResponse({'error': 'Product ID required'}, status=400)
    
    try:
        product = Product.objects.get(id=product_id, business=request.user.business)
        
        if action == 'set':
            product.current_stock = quantity
        elif action == 'add':
            product.current_stock += quantity
        elif action == 'subtract':
            product.current_stock = max(0, product.current_stock - quantity)
        else:
            return JsonResponse({'error': 'Invalid action'}, status=400)
        
        product.save()
        
        return JsonResponse({
            'success': True,
            'current_stock': product.current_stock,
            'is_low_stock': product.is_low_stock
        })
    except Product.DoesNotExist:
        return JsonResponse({'error': 'Product not found'}, status=404)


@login_required
@business_required
@permission_required('manage_products')
def api_quick_create_by_barcode(request):
    """Create a product directly from a scanned barcode in real time."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    barcode = request.POST.get('barcode', '').strip()
    name = request.POST.get('name', '').strip()
    if not barcode:
        return JsonResponse({'error': 'Barcode is required.'}, status=400)
    if not name:
        return JsonResponse({'error': 'Product name is required.'}, status=400)

    existing = Product.objects.filter(
        business=request.user.business,
        barcode=barcode,
    ).first()
    if existing:
        return JsonResponse({
            'error': f'Barcode already belongs to {existing.name}.',
            'product': {
                'id': str(existing.id),
                'name': existing.name,
                'selling_price': float(existing.selling_price),
                'current_stock': existing.current_stock,
                'detail_url': reverse('products:detail', kwargs={'product_id': existing.id}),
            },
        }, status=409)

    try:
        selling_price = Decimal(request.POST.get('selling_price') or '0')
        purchase_price = Decimal(request.POST.get('purchase_price') or '0')
        current_stock = int(request.POST.get('current_stock') or '0')
    except (ValueError, TypeError, ArithmeticError):
        return JsonResponse({'error': 'Enter valid numbers for price and stock.'}, status=400)

    if selling_price < 0 or purchase_price < 0 or current_stock < 0:
        return JsonResponse({'error': 'Prices and stock cannot be negative.'}, status=400)

    category = None
    category_id = request.POST.get('category_id', '').strip()
    if category_id:
        category = Category.objects.filter(
            id=category_id,
            business=request.user.business,
        ).first()

    base_sku = f"BC-{barcode[-8:]}" if len(barcode) >= 4 else f"BC-{barcode}"
    sku = base_sku
    suffix = 1
    while Product.objects.filter(business=request.user.business, sku=sku).exists():
        sku = f"{base_sku}-{suffix}"
        suffix += 1

    product = Product.objects.create(
        business=request.user.business,
        category=category,
        name=name,
        sku=sku,
        barcode=barcode,
        purchase_price=purchase_price,
        selling_price=selling_price,
        current_stock=current_stock,
        is_active=True,
        status='ACTIVE',
        created_by=request.user,
    )
    return JsonResponse({
        'id': str(product.id),
        'name': product.name,
        'sku': product.sku,
        'barcode': product.barcode,
        'category_name': product.category.name if product.category else 'Uncategorized',
        'selling_price': float(product.selling_price),
        'current_stock': product.current_stock,
        'detail_url': reverse('products:detail', kwargs={'product_id': product.id}),
        'update_url': reverse('products:update', kwargs={'product_id': product.id}),
    }, status=201)
