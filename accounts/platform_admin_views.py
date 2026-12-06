from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from ai_engine.models import AIInsight
from businesses.models import Business
from expenses.models import Expense
from sales.models import Sale

from .decorators import role_required
from .models import UserActivity, UserSession

User = get_user_model()

VALID_TABS = {"overview", "roles", "businesses", "users", "sessions", "audit"}

PLATFORM_ROLES_MATRIX = [
    {
        "code": "SUPER_ADMIN + ADMIN",
        "name": "Super Admin & Platform Admin",
        "scope": "Platform-Wide",
        "scope_type": "platform",
        "role_codes": ["SUPER_ADMIN", "ADMIN"],
        "summary": (
            "Combined platform-wide governance, security, tenant onboarding, "
            "verification, and day-to-day platform operations."
        ),
        "responsibilities": [
            "Manage all business tenants (activate, suspend, verify, subscription tiers)",
            "Assign and revoke roles across the platform (including Platform Admin & Super Admin)",
            "Monitor logged-in users, audit platform-wide activity logs, and revoke active sessions",
            "Activate, suspend, or deactivate user accounts and support business workspaces",
            "Access Django admin internals and system-wide configuration",
        ],
    },
    {
        "code": "OWNER",
        "name": "Business Owner",
        "scope": "Business Workspace",
        "scope_type": "business",
        "role_codes": ["OWNER"],
        "summary": "Full administrative control over their own business workspace and branches.",
        "responsibilities": [
            "Configure business profile, branches, and workspace settings",
            "Invite and manage Managers, Staff, and Accountants",
            "Full access to POS, inventory, expenses, reports, and AI insights",
            "Approve expenses and oversee daily gross margins",
        ],
    },
    {
        "code": "MANAGER",
        "name": "Business Manager",
        "scope": "Business Workspace",
        "scope_type": "business",
        "role_codes": ["MANAGER"],
        "summary": "Operational leadership across sales, inventory, and expense approvals.",
        "responsibilities": [
            "View dashboard, analytics, and AI business insights",
            "Record sales, manage products, and oversee inventory",
            "Submit and approve operational expenses",
            "Use the AI assistant (without changing team roles)",
        ],
    },
    {
        "code": "STAFF",
        "name": "Staff Member",
        "scope": "Frontline Operations",
        "scope_type": "operations",
        "role_codes": ["STAFF"],
        "summary": "Frontline point-of-sale and stock count execution.",
        "responsibilities": [
            "Record cash, mobile money, and credit sales at POS",
            "Update physical stock counts",
            "Submit daily operational expenses for approval",
            "Access limited AI assistant guidance",
        ],
    },
    {
        "code": "ACCOUNTANT",
        "name": "Accountant / Bookkeeper",
        "scope": "Financial Oversight",
        "scope_type": "finance",
        "role_codes": ["ACCOUNTANT"],
        "summary": "Financial auditing, expense review, and report exports.",
        "responsibilities": [
            "View financial dashboard and financial AI insights",
            "Review submitted business expenses",
            "Export financial and tax-ready reports",
            "Read-only financial oversight without POS or stock edits",
        ],
    },
]


def _log_admin_action(request, action, model_name, object_id, changes):
    UserActivity.objects.create(
        user=request.user,
        action=action,
        model_name=model_name,
        object_id=str(object_id),
        changes=changes,
        ip_address=request.META.get("REMOTE_ADDR"),
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
    )


def _handle_admin_post(request):
    action = request.POST.get("action", "")
    is_super = request.user.is_superuser or request.user.role == "SUPER_ADMIN"

    if action == "toggle_business_active":
        biz = get_object_or_404(Business, id=request.POST.get("business_id"))
        biz.is_active = not biz.is_active
        biz.save(update_fields=["is_active", "updated_at"])
        _log_admin_action(
            request, "UPDATE", "Business", biz.id, {"is_active": biz.is_active}
        )
        state = "activated" if biz.is_active else "suspended"
        messages.success(request, f"Business '{biz.name}' has been {state}.")

    elif action == "toggle_business_verified":
        biz = get_object_or_404(Business, id=request.POST.get("business_id"))
        biz.is_verified = not biz.is_verified
        biz.save(update_fields=["is_verified", "updated_at"])
        _log_admin_action(
            request, "UPDATE", "Business", biz.id, {"is_verified": biz.is_verified}
        )
        state = "verified" if biz.is_verified else "unverified"
        messages.success(request, f"Business '{biz.name}' marked as {state}.")

    elif action == "update_business_tier":
        biz = get_object_or_404(Business, id=request.POST.get("business_id"))
        tier = request.POST.get("subscription_tier")
        valid_tiers = {code for code, _ in Business._meta.get_field("subscription_tier").choices}
        if tier in valid_tiers:
            old_tier = biz.subscription_tier
            biz.subscription_tier = tier
            biz.save(update_fields=["subscription_tier", "updated_at"])
            _log_admin_action(
                request,
                "UPDATE",
                "Business",
                biz.id,
                {"subscription_tier": f"{old_tier} -> {tier}"},
            )
            messages.success(request, f"Updated '{biz.name}' plan to {tier}.")
        else:
            messages.error(request, "Invalid subscription tier selected.")

    elif action == "update_user_role":
        target = get_object_or_404(User, id=request.POST.get("user_id"))
        new_role = request.POST.get("role")
        valid_roles = {code for code, _ in User.ROLE_CHOICES}
        admin_roles = {"SUPER_ADMIN", "ADMIN"}

        if new_role not in valid_roles:
            messages.error(request, "Invalid role selected.")
        elif (new_role == "SUPER_ADMIN" or target.role == "SUPER_ADMIN") and not is_super:
            messages.error(
                request,
                "Only a Super Admin can assign or modify the Super Admin role.",
            )
        elif target.id == request.user.id and new_role not in admin_roles:
            messages.error(request, "You cannot remove your own platform admin role.")
        else:
            old_role = target.role
            target.role = new_role
            target.save(update_fields=["role", "updated_at"])
            _log_admin_action(
                request,
                "UPDATE",
                "User",
                target.id,
                {"role": f"{old_role} -> {new_role}"},
            )
            messages.success(
                request,
                f"Updated role for {target.get_full_name() or target.email} to {target.get_role_display()}.",
            )

    elif action in {"toggle_user_active", "suspend_user", "activate_user"}:
        target = get_object_or_404(User, id=request.POST.get("user_id"))
        if target.id == request.user.id:
            messages.error(request, "You cannot suspend or deactivate your own account.")
        elif target.role == "SUPER_ADMIN" and not is_super:
            messages.error(request, "Only a Super Admin can modify Super Admin accounts.")
        else:
            if action == "suspend_user":
                target.is_active = False
            elif action == "activate_user":
                target.is_active = True
            else:
                target.is_active = not target.is_active
            target.save(update_fields=["is_active", "updated_at"])

            # Revoke active sessions when suspending/deactivating a user
            if not target.is_active:
                UserSession.objects.filter(user=target, is_active=True).update(is_active=False)

            _log_admin_action(
                request, "UPDATE", "User", target.id, {"is_active": target.is_active}
            )
            state = "activated" if target.is_active else "suspended / deactivated"
            messages.success(
                request,
                f"User {target.get_full_name() or target.email} has been {state}.",
            )

    elif action == "revoke_session":
        session = get_object_or_404(UserSession, id=request.POST.get("session_id"))
        session.is_active = False
        session.save(update_fields=["is_active"])
        _log_admin_action(
            request,
            "DELETE",
            "UserSession",
            session.id,
            {"user": session.user.email, "revoked": True},
        )
        messages.success(request, f"Revoked active session for {session.user.email}.")

    elif action == "populate_live_data":
        biz = get_object_or_404(Business, id=request.POST.get("business_id"))
        from ai_engine.services import run_sales_forecast
        from ai_engine.signals import _invalidate_notification_cache
        from realtime.events import queue_business_event
        from retail.demo_seed import seed_retail_demo

        try:
            summary = seed_retail_demo(str(biz.id), days=61, force=True)
            run_sales_forecast(biz)
            _invalidate_notification_cache(biz.id)
            queue_business_event(biz.id, "sales", "updated", biz.id)
            _log_admin_action(
                request,
                "CREATE",
                "BusinessDataset",
                biz.id,
                {"sales": summary["sales"], "products": summary["products"]},
            )
            messages.success(
                request,
                f"Populated live dataset for '{biz.name}' ({summary['products']} products, {summary['sales']} sales, {summary['insights_created']} AI insights).",
            )
        except Exception as exc:
            messages.error(request, f"Could not populate data for '{biz.name}': {exc}")

    elif action == "clean_seeded_data":
        biz = get_object_or_404(Business, id=request.POST.get("business_id"))
        from ai_engine.signals import _invalidate_notification_cache
        from realtime.events import queue_business_event
        from retail.demo_data import clear_demo_data

        try:
            clear_demo_data(biz)
            _invalidate_notification_cache(biz.id)
            queue_business_event(biz.id, "sales", "deleted", biz.id)
            _log_admin_action(
                request,
                "DELETE",
                "BusinessDataset",
                biz.id,
                {"cleaned": True},
            )
            messages.success(request, f"Cleaned seeded dataset for '{biz.name}'.")
        except Exception as exc:
            messages.error(request, f"Could not clean data for '{biz.name}': {exc}")

    elif action == "revoke_other_sessions":
        current_key = request.session.session_key
        qs = UserSession.objects.filter(is_active=True)
        if current_key:
            qs = qs.exclude(session_key=current_key)
        count = qs.update(is_active=False)
        _log_admin_action(
            request,
            "DELETE",
            "UserSession",
            "bulk",
            {"revoked_count": count},
        )
        messages.success(request, f"Revoked {count} other active session(s).")

    elif action == "create_user":
        email = request.POST.get("email", "").strip().lower()
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        password = request.POST.get("password", "")
        role = request.POST.get("role", "STAFF")
        business_id = request.POST.get("business_id", "").strip()
        valid_roles = {code for code, _ in User.ROLE_CHOICES}

        if not email or not password or not first_name or not last_name:
            messages.error(request, "First name, last name, email, and password are required.")
        elif len(password) < 8:
            messages.error(request, "Password must be at least 8 characters.")
        elif role not in valid_roles:
            messages.error(request, "Invalid role selected.")
        elif role == "SUPER_ADMIN" and not is_super:
            messages.error(request, "Only a Super Admin can create a Super Admin account.")
        elif User.objects.filter(email=email).exists():
            messages.error(request, "A user with this email already exists.")
        else:
            biz = None
            if business_id:
                biz = Business.objects.filter(id=business_id).first()
            new_user = User.objects.create_user(
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
                role=role,
                business=biz,
                is_active=True,
                is_email_verified=True,
                is_staff=role in {"SUPER_ADMIN", "ADMIN"},
                is_superuser=role == "SUPER_ADMIN",
            )
            _log_admin_action(
                request,
                "CREATE",
                "User",
                new_user.id,
                {"email": new_user.email, "role": new_user.role},
            )
            messages.success(request, f"Created user {new_user.get_full_name()} ({new_user.get_role_display()}).")


@login_required
@role_required(["SUPER_ADMIN", "ADMIN"])
def platform_admin_dashboard_view(request):
    """Overall platform administration dashboard with multi-page sidebar views."""
    if request.method == "POST":
        _handle_admin_post(request)
        cache.delete("platform_admin:sidebar_counts")
        query_string = request.META.get("QUERY_STRING", "")
        redirect_url = request.path + (f"?{query_string}" if query_string else "")
        return redirect(redirect_url)

    active_tab = request.GET.get("tab", "overview").strip()
    if active_tab not in VALID_TABS:
        active_tab = "overview"

    search_query = request.GET.get("q", "").strip()
    role_filter = request.GET.get("role", "").strip()
    tier_filter = request.GET.get("tier", "").strip()
    status_filter = request.GET.get("status", "").strip()

    now = timezone.now()

    sidebar_counts = cache.get("platform_admin:sidebar_counts")
    if sidebar_counts is None:
        sidebar_counts = {
            "total_businesses": Business.objects.count(),
            "total_users": User.objects.count(),
            "active_sessions": UserSession.objects.filter(
                is_active=True, expires_at__gt=now
            ).count(),
        }
        cache.set("platform_admin:sidebar_counts", sidebar_counts, 30)

    kpis = {
        "total_businesses": sidebar_counts["total_businesses"],
        "total_users": sidebar_counts["total_users"],
        "active_sessions": sidebar_counts["active_sessions"],
        "active_businesses": 0,
        "verified_businesses": 0,
        "active_users": 0,
        "suspended_users": 0,
        "platform_admins": 0,
        "total_sales": 0,
        "platform_revenue": 0,
        "platform_expenses": 0,
        "ai_insights": 0,
        "logged_in_users": 0,
    }

    businesses = []
    all_businesses = []
    users = []
    logged_in_user_ids = set()
    roles_matrix = []
    active_sessions = []
    recent_activities = []

    if active_tab == "overview":
        completed_sales = Sale.objects.filter(order_status="COMPLETED")
        active_sessions = list(
            UserSession.objects.select_related("user", "user__business")
            .filter(is_active=True, expires_at__gt=now)
            .order_by("-created_at")[:6]
        )
        businesses = list(
            Business.objects.annotate(user_count=Count("users")).order_by("-created_at")[:6]
        )
        role_counts_map = {
            row["role"]: row["total"]
            for row in User.objects.values("role").annotate(total=Count("id"))
        }
        for role_info in PLATFORM_ROLES_MATRIX:
            count = sum(role_counts_map.get(code, 0) for code in role_info["role_codes"])
            roles_matrix.append({**role_info, "count": count})

        kpis.update({
            "active_businesses": Business.objects.filter(is_active=True).count(),
            "verified_businesses": Business.objects.filter(is_verified=True).count(),
            "active_users": User.objects.filter(is_active=True).count(),
            "suspended_users": User.objects.filter(is_active=False).count(),
            "platform_admins": User.objects.filter(role__in=["SUPER_ADMIN", "ADMIN"]).count(),
            "total_sales": completed_sales.count(),
            "platform_revenue": completed_sales.aggregate(total=Sum("total"))["total"] or 0,
            "platform_expenses": Expense.objects.aggregate(total=Sum("amount"))["total"] or 0,
            "ai_insights": AIInsight.objects.count(),
            "logged_in_users": (
                UserSession.objects.filter(is_active=True, expires_at__gt=now)
                .values("user_id")
                .distinct()
                .count()
            ),
        })

    elif active_tab == "roles":
        role_counts_map = {
            row["role"]: row["total"]
            for row in User.objects.values("role").annotate(total=Count("id"))
        }
        for role_info in PLATFORM_ROLES_MATRIX:
            count = sum(role_counts_map.get(code, 0) for code in role_info["role_codes"])
            roles_matrix.append({**role_info, "count": count})

    elif active_tab == "businesses":
        from retail.models import DemoRecord

        businesses_qs = Business.objects.annotate(
            user_count=Count("users"),
            has_seeded_data=Exists(DemoRecord.objects.filter(business_id=OuterRef("pk"))),
        ).order_by("-created_at")
        if search_query:
            businesses_qs = businesses_qs.filter(
                Q(name__icontains=search_query)
                | Q(email__icontains=search_query)
                | Q(city__icontains=search_query)
            )
        if tier_filter:
            businesses_qs = businesses_qs.filter(subscription_tier=tier_filter)
        businesses = businesses_qs[:100]

    elif active_tab == "users":
        users_qs = User.objects.select_related("business").order_by("-created_at")
        if search_query:
            users_qs = users_qs.filter(
                Q(first_name__icontains=search_query)
                | Q(last_name__icontains=search_query)
                | Q(email__icontains=search_query)
                | Q(business__name__icontains=search_query)
            )
        if role_filter:
            users_qs = users_qs.filter(role=role_filter)
        if status_filter == "active":
            users_qs = users_qs.filter(is_active=True)
        elif status_filter == "suspended":
            users_qs = users_qs.filter(is_active=False)
        users = list(users_qs[:100])
        user_ids = [u.id for u in users]
        if user_ids:
            logged_in_user_ids = set(
                UserSession.objects.filter(
                    user_id__in=user_ids, is_active=True, expires_at__gt=now
                ).values_list("user_id", flat=True)
            )
        all_businesses = Business.objects.only("id", "name").order_by("name")

    elif active_tab == "sessions":
        active_sessions_qs = (
            UserSession.objects.select_related("user", "user__business")
            .filter(is_active=True, expires_at__gt=now)
            .order_by("-created_at")
        )
        if search_query:
            active_sessions_qs = active_sessions_qs.filter(
                Q(user__email__icontains=search_query)
                | Q(user__first_name__icontains=search_query)
                | Q(user__last_name__icontains=search_query)
                | Q(ip_address__icontains=search_query)
            )
        active_sessions = active_sessions_qs[:50]

    elif active_tab == "audit":
        recent_activities_qs = UserActivity.objects.select_related(
            "user", "business"
        ).order_by("-timestamp")
        if search_query:
            recent_activities_qs = recent_activities_qs.filter(
                Q(user__email__icontains=search_query)
                | Q(action__icontains=search_query)
                | Q(model_name__icontains=search_query)
            )
        recent_activities = recent_activities_qs[:50]

    context = {
        "active_tab": active_tab,
        "search_query": search_query,
        "role_filter": role_filter,
        "tier_filter": tier_filter,
        "status_filter": status_filter,
        "kpis": kpis,
        "roles_matrix": roles_matrix,
        "businesses": businesses,
        "all_businesses": all_businesses,
        "users": users,
        "logged_in_user_ids": logged_in_user_ids,
        "role_choices": User.ROLE_CHOICES,
        "tier_choices": Business._meta.get_field("subscription_tier").choices,
        "active_sessions": active_sessions,
        "recent_activities": recent_activities,
        "is_super_admin": request.user.is_superuser or request.user.role == "SUPER_ADMIN",
    }
    return render(request, "platform_admin/dashboard.html", context)
