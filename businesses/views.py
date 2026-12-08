from urllib.parse import urlencode
import os

import json
from datetime import date
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib.sessions.models import Session
from django.contrib import messages
from django.core import serializers
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse, HttpResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from .models import Business, BusinessSettings, BusinessBranch
from .forms import (
    BusinessSetupForm,
    BusinessUpdateForm,
    BusinessProfileSettingsForm,
    SalesReceiptSettingsForm,
    PaymentSettingsForm,
    NotificationSettingsForm,
    BusinessBranchForm,
)
from accounts.models import UserActivity, UserSession
from accounts.decorators import role_required, business_required
from .capabilities import CAPABILITY_REGISTRY, CATEGORY_PRESETS, capabilities_for_business


def _business_admin_redirect(request, route_name, **kwargs):
    url = reverse(route_name, kwargs=kwargs or None)
    query = {}
    if request.GET.get("from") == "admin" or request.POST.get("from") == "admin":
        query["from"] = "admin"
    if request.GET.get("section"):
        query["section"] = request.GET["section"]
    if query:
        url = f"{url}?{urlencode(query)}"
    return redirect(url)


def _settings_section_redirect(request, section):
    query = {"section": section}
    if request.GET.get("from") == "admin" or request.POST.get("from") == "admin":
        query["from"] = "admin"
    return redirect(f"{reverse('businesses:settings')}?{urlencode(query)}")


def _dashboard_redirect_for(business):
    """Send a newly created business to its retail dashboard."""
    return redirect("dashboard")

@login_required
def business_setup(request):
    """Setup business for first-time owners."""
    
    # Check if user already has a business
    if request.user.business:
        messages.info(request, 'You already have a business set up.')
        return _dashboard_redirect_for(request.user.business)
    
    if request.method == 'POST':
        form = BusinessSetupForm(request.POST, request.FILES)
        if form.is_valid():
            with transaction.atomic():
                # Create the business
                business = form.save(commit=False)
                business.created_by = request.user
                business.business_type = "RETAIL"
                # Capabilities are derived from the selected business type at
                # signup. They are not an extra onboarding decision.
                business.enabled_capabilities = CATEGORY_PRESETS.get(business.business_type, [])
                business.save()
                
                # Create default settings
                BusinessSettings.objects.create(business=business)
                
                # Update user with business
                request.user.business = business
                request.user.save()
                
                # Log activity
                UserActivity.objects.create(
                    user=request.user,
                    action='CREATE',
                    model_name='Business',
                    object_id=str(business.id),
                    changes={'name': business.name, 'type': business.business_type},
                    business=business,
                    ip_address=request.META.get('REMOTE_ADDR'),
                    user_agent=request.META.get('HTTP_USER_AGENT', '')
                )
                
                messages.success(request, f'Business "{business.name}" created successfully!')
                return _dashboard_redirect_for(business)
    else:
        form = BusinessSetupForm()
    
    return render(request, 'businesses/setup.html', {
        'form': form,
        'title': 'Set Up Your Business'
    })

@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
def business_settings_view(request):
    """Render one role-appropriate business settings section."""
    business = request.user.business
    section = request.GET.get("section", "profile").lower()
    allowed_sections = {
        "profile", "branches", "sales", "payments", "notifications", "smart-automation",
        "security", "data", "language", "plan",
    }
    if section not in allowed_sections:
        section = "profile"
    if request.user.role == "MANAGER" and section not in {
        "branches", "sales", "notifications", "smart-automation",
    }:
        messages.error(request, "Managers can view branches, manage sales and notifications, and configure Smart automation.")
        section = "sales"

    settings, _ = BusinessSettings.objects.get_or_create(
        business=business,
        defaults={"accepted_payment_methods": ["CASH", "M-PESA", "CARD", "BANK", "CREDIT"]},
    )
    from sales.models import MpesaBusinessSettings

    mpesa_settings = MpesaBusinessSettings.objects.filter(business=business).first()
    branches = BusinessBranch.objects.filter(business=business).order_by("-is_main", "name")
    context = {
        'business': business,
        'section': section,
        'profile_form': BusinessProfileSettingsForm(instance=business),
        'sales_form': SalesReceiptSettingsForm(instance=settings),
        'payment_form': PaymentSettingsForm(
            instance=settings,
            initial={
                "accepted_payment_methods": settings.accepted_payment_methods
                or ["CASH", "M-PESA", "CARD", "BANK", "CREDIT"],
            },
        ),
        'notifications_form': NotificationSettingsForm(instance=settings),
        'mpesa_settings': mpesa_settings,
        'mpesa_callback_base': os.environ.get(
            "MPESA_CALLBACK_BASE_URL",
            request.build_absolute_uri("/").rstrip("/"),
        ).rstrip("/"),
        'branches': branches,
        'staff_count_not_tracked': True,
        'can_manage_settings': request.user.role != "MANAGER",
        'security_sessions': UserSession.objects.filter(
            user=request.user,
            is_active=True,
        ).exclude(session_key=request.session.session_key).order_by("-last_activity")[:10],
        'password_form': PasswordChangeForm(request.user),
        'language': (request.user.preferences or {}).get("language", "en"),
        'title': 'Business Settings',
    }
    if section == "smart-automation":
        from ai_engine.autopilot import automation_controls_context

        context.update(automation_controls_context(business))
        context["can_confirm_auto"] = request.user.role == "OWNER"
    return render(request, "businesses/settings_workspace.html", context)

@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
@require_POST
def business_settings_save(request):
    """Validate and save only the requested settings section."""
    business = request.user.business
    settings, created = BusinessSettings.objects.get_or_create(business=business)
    section = request.POST.get("section", "").lower()
    if request.user.role == "MANAGER" and section not in {"sales", "notifications"}:
        return JsonResponse({"success": False, "error": "You cannot change this settings section."}, status=403)

    if section == "data" and request.user.role != "MANAGER":
        share_enabled = request.POST.get("help_improve_product_directory") == "on"
        try:
            photo_limit = int(request.POST.get("product_identification_photo_daily_limit", "30"))
        except (TypeError, ValueError):
            messages.error(request, "Enter a whole number for the daily photo limit.")
            return _settings_section_redirect(request, "data")
        if not 0 <= photo_limit <= 250:
            messages.error(request, "The daily photo limit must be between 0 and 250.")
            return _settings_section_redirect(request, "data")

        was_enabled = settings.help_improve_product_directory
        with transaction.atomic():
            settings.help_improve_product_directory = share_enabled
            settings.product_identification_photo_daily_limit = photo_limit
            settings.save(update_fields=[
                "help_improve_product_directory",
                "product_identification_photo_daily_limit",
                "updated_at",
            ])
            if was_enabled and not share_enabled:
                from products.identification import remove_business_directory_contributions

                remove_business_directory_contributions(business)
            UserActivity.objects.create(
                user=request.user,
                business=business,
                action="UPDATE",
                model_name="BusinessSettings",
                object_id=str(settings.pk),
                changes={
                    "help_improve_product_directory": share_enabled,
                    "product_identification_photo_daily_limit": photo_limit,
                },
                ip_address=request.META.get("REMOTE_ADDR"),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )
        messages.success(request, "Data settings saved.")
        return _settings_section_redirect(request, "data")
    if section == "profile" and request.user.role != "MANAGER":
        form = BusinessProfileSettingsForm(request.POST, request.FILES, instance=business)
    elif section == "sales":
        form = SalesReceiptSettingsForm(request.POST, instance=settings)
    elif section == "payments" and request.user.role != "MANAGER":
        form = PaymentSettingsForm(request.POST, instance=settings)
    elif section == "notifications":
        form = NotificationSettingsForm(request.POST, instance=settings)
    elif section == "language" and request.user.role != "MANAGER":
        preferences = dict(request.user.preferences or {})
        if request.POST.get("language") != "en":
            messages.error(request, "Kiswahili is coming soon. English remains selected.")
        else:
            preferences["language"] = "en"
            request.user.preferences = preferences
            request.user.save(update_fields=["preferences", "updated_at"])
            messages.success(request, "Language preference saved.")
        return _settings_section_redirect(request, "language")
    elif section == "security" and request.user.role != "MANAGER":
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Password updated successfully.")
        else:
            messages.error(request, " ".join(
                error for errors in form.errors.values() for error in errors
            ))
        return _settings_section_redirect(request, "security")
    else:
        return JsonResponse({"success": False, "error": "Choose a settings section you can manage."}, status=400)

    if form.is_valid():
        form.save()
        UserActivity.objects.create(
            user=request.user,
            action="UPDATE",
            model_name="BusinessSettings" if section != "profile" else "Business",
            object_id=str(settings.pk if section != "profile" else business.pk),
            changes={"updated_section": section},
            business=business,
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
        messages.success(request, "Settings saved.")
    else:
        messages.error(request, " ".join(
            error for errors in form.errors.values() for error in errors
        ))
    return _settings_section_redirect(request, section)


@login_required
@business_required
@role_required(["OWNER", "ADMIN", "SUPER_ADMIN"])
@require_POST
def business_data_export_view(request):
    business = request.user.business
    from analytics.models import ExportLog
    from customers.models import Customer
    from expenses.models import Expense, ExpenseCategory
    from inventory.models import InventoryTransaction, StockCount, StockCountItem
    from products.models import Category, Product
    from retail.models import (
        CashDrawerAddition,
        CashDrawerPayout,
        CashDrawerSession,
        RetailCreditDue,
        RetailPurchaseOrder,
        RetailPurchaseOrderItem,
        RetailSupplier,
    )
    from sales.models import Payment, Sale, SaleItem

    datasets = {
        "branches": BusinessBranch.objects.filter(business=business),
        "categories": Category.objects.filter(business=business),
        "products": Product.objects.filter(business=business),
        "customers": Customer.objects.filter(business=business),
        "sales": Sale.objects.filter(business=business),
        "sale_items": SaleItem.objects.filter(sale__business=business),
        "payments": Payment.objects.filter(business=business),
        "expense_categories": ExpenseCategory.objects.filter(business=business),
        "expenses": Expense.objects.filter(business=business),
        "inventory_transactions": InventoryTransaction.objects.filter(business=business),
        "stock_counts": StockCount.objects.filter(business=business),
        "stock_count_items": StockCountItem.objects.filter(stock_count__business=business),
        "suppliers": RetailSupplier.objects.filter(business=business),
        "purchase_orders": RetailPurchaseOrder.objects.filter(business=business),
        "purchase_order_items": RetailPurchaseOrderItem.objects.filter(order__business=business),
        "credit_dues": RetailCreditDue.objects.filter(business=business),
        "cash_drawer_sessions": CashDrawerSession.objects.filter(business=business),
        "cash_drawer_payouts": CashDrawerPayout.objects.filter(session__business=business),
        "cash_drawer_additions": CashDrawerAddition.objects.filter(session__business=business),
    }
    export = {
        "business": {
            "id": str(business.pk),
            "name": business.name,
            "email": business.email,
            "phone_number": business.phone_number,
            "address": business.address,
            "city": business.city,
            "county": business.county,
            "tax_id": business.tax_id,
            "currency": business.currency,
            "fiscal_year_start": business.fiscal_year_start.isoformat(),
        },
        "generated_at": timezone.now().isoformat(),
        "datasets": {
            name: json.loads(serializers.serialize("json", queryset))
            for name, queryset in datasets.items()
        },
    }
    content = json.dumps(export, ensure_ascii=False, indent=2).encode("utf-8")
    filename = f"smartbiz_{business.pk}_{timezone.localdate().isoformat()}.json"
    ExportLog.objects.create(
        business=business,
        user=request.user,
        export_type="JSON",
        module="FINANCIAL",
        file_name=filename,
        file_size=len(content),
        parameters={"scope": "business_data_export"},
        filters={},
        date_range={},
        completed_at=timezone.now(),
    )
    response = HttpResponse(content, content_type="application/json; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@business_required
@role_required(["OWNER", "ADMIN", "SUPER_ADMIN"])
@require_POST
def business_deletion_request_view(request):
    reason = request.POST.get("reason", "").strip()
    UserActivity.objects.create(
        user=request.user,
        action="UPDATE",
        model_name="BusinessDeletionRequest",
        object_id=str(request.user.business_id),
        changes={"status": "REQUESTED", "reason": reason[:1000]},
        business=request.user.business,
        ip_address=request.META.get("REMOTE_ADDR"),
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
    )
    messages.success(request, "Your account deletion request was submitted for review.")
    return _settings_section_redirect(request, "data")


@login_required
@business_required
@require_POST
def revoke_security_session_view(request, session_id):
    session = get_object_or_404(
        UserSession,
        pk=session_id,
        user=request.user,
        is_active=True,
    )
    if session.session_key == request.session.session_key:
        messages.error(request, "You cannot revoke the session you are currently using.")
        return _settings_section_redirect(request, "security")
    Session.objects.filter(session_key=session.session_key).delete()
    session.is_active = False
    session.save(update_fields=["is_active"])
    messages.success(request, "The selected session was signed out.")
    return _settings_section_redirect(request, "security")


@login_required
@business_required
@role_required(["OWNER", "ADMIN", "SUPER_ADMIN"])
@require_POST
def capabilities_save(request):
    """Enable or disable capability modules without re-onboarding."""
    business = request.user.business
    requested = request.POST.getlist('capabilities')
    valid = set(CAPABILITY_REGISTRY)
    business.enabled_capabilities = [capability_id for capability_id in requested if capability_id in valid]
    business.save(update_fields=['enabled_capabilities', 'updated_at'])
    messages.success(request, 'Your business capabilities and navigation were updated.')
    return _business_admin_redirect(request, 'businesses:settings')

@login_required
@role_required(['SUPER_ADMIN', 'ADMIN'])
def business_list_view(request):
    """List all businesses (Admin only)."""
    businesses = Business.objects.all().order_by('-created_at')
    
    # Search
    search_query = request.GET.get('search', '')
    if search_query:
        businesses = businesses.filter(
            Q(name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(business_type__icontains=search_query)
        )
    
    # Filter by tier
    tier_filter = request.GET.get('tier', '')
    if tier_filter:
        businesses = businesses.filter(subscription_tier=tier_filter)
    
    paginator = Paginator(businesses, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    return render(request, 'businesses/list.html', {
        'page_obj': page_obj,
        'search_query': search_query,
        'tier_filter': tier_filter
    })

@login_required
@role_required(['SUPER_ADMIN', 'ADMIN'])
def business_detail_view(request, business_id):
    """View business details (Admin only)."""
    business = get_object_or_404(Business, id=business_id)
    settings = BusinessSettings.objects.get_or_create(business=business)[0]
    branches = BusinessBranch.objects.filter(business=business)
    users = business.users.all()
    
    return render(request, 'businesses/detail.html', {
        'business': business,
        'settings': settings,
        'branches': branches,
        'users': users
    })

@login_required
@business_required
@role_required(["OWNER", "MANAGER", "ADMIN", "SUPER_ADMIN"])
def branch_list_view(request):
    """List business branches."""
    branches = BusinessBranch.objects.filter(business=request.user.business)
    return render(request, 'businesses/branches.html', {'branches': branches})

@login_required
@business_required
@role_required(["OWNER", "ADMIN", "SUPER_ADMIN"])
def branch_create_view(request):
    """Create a new branch."""
    if request.method == 'POST':
        form = BusinessBranchForm(request.POST)
        if form.is_valid():
            branch = form.save(commit=False)
            branch.business = request.user.business
            branch.save()
            
            messages.success(request, f'Branch "{branch.name}" created successfully!')
            return _business_admin_redirect(request, 'businesses:settings') if (
                request.GET.get("from") == "admin" or request.POST.get("from") == "admin"
            ) else redirect('businesses:branches')
    else:
        form = BusinessBranchForm()
    
    return render(request, 'businesses/branch_form.html', {
        'form': form,
        'title': 'Add Branch'
    })

@login_required
@business_required
@role_required(["OWNER", "ADMIN", "SUPER_ADMIN"])
def branch_update_view(request, branch_id):
    """Update a branch."""
    branch = get_object_or_404(BusinessBranch, id=branch_id, business=request.user.business)
    
    if request.method == 'POST':
        form = BusinessBranchForm(request.POST, instance=branch)
        if form.is_valid():
            form.save()
            messages.success(request, f'Branch "{branch.name}" updated successfully!')
            return _business_admin_redirect(request, 'businesses:settings') if (
                request.GET.get("from") == "admin" or request.POST.get("from") == "admin"
            ) else redirect('businesses:branches')
    else:
        form = BusinessBranchForm(instance=branch)
    
    return render(request, 'businesses/branch_form.html', {
        'form': form,
        'branch': branch,
        'title': 'Edit Branch'
    })

@login_required
@business_required
@role_required(["OWNER", "ADMIN", "SUPER_ADMIN"])
@require_POST
def branch_delete_view(request, branch_id):
    """Delete a branch."""
    branch = get_object_or_404(BusinessBranch, id=branch_id, business=request.user.business)
    
    if branch.is_main:
        messages.error(request, 'Cannot delete the main branch.')
        return _business_admin_redirect(request, 'businesses:settings') if (
            request.GET.get("from") == "admin" or request.POST.get("from") == "admin"
        ) else redirect('businesses:branches')
    
    branch_name = branch.name
    branch.delete()
    messages.success(request, f'Branch "{branch_name}" deleted successfully!')
    return _business_admin_redirect(request, 'businesses:settings') if (
        request.GET.get("from") == "admin" or request.POST.get("from") == "admin"
    ) else redirect('businesses:branches')
