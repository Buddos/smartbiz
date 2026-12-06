from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.decorators import role_required
from accounts.models import UserActivity
from expenses.models import Expense
from sales.models import Sale

from .models import BusinessBranch

User = get_user_model()

ALLOWED_TEAM_ROLES = {"MANAGER", "STAFF", "ACCOUNTANT"}
VALID_OWNER_TABS = {"overview", "rules", "team", "branches", "settings"}

ROLE_GUARDRAILS_MATRIX = [
    {
        "code": "OWNER",
        "name": "Business Owner",
        "scope": "Business Workspace",
        "scope_type": "owner",
        "breach_rules": [
            "Must NOT access or modify Platform Admin / Super Admin governance",
            "Must NOT view or alter another business tenant's records",
            "Must NOT delete the primary (main) business branch",
            "Must NOT deactivate their own Business Owner account",
        ],
    },
    {
        "code": "MANAGER",
        "name": "Business Manager",
        "scope": "Business Workspace",
        "scope_type": "manager",
        "breach_rules": [
            "Must NOT create, modify, or assign user roles",
            "Must NOT change business profile, branches, M-Pesa/API keys, or workspace settings",
            "Must NOT export full business data or request workspace deletion",
        ],
    },
    {
        "code": "STAFF",
        "name": "Staff Member",
        "scope": "Frontline Operations",
        "scope_type": "staff",
        "breach_rules": [
            "Must NOT approve expenses, edit product prices/costs, or view profit/margin financials",
            "Must NOT export business reports or access Business Owner settings",
            "Must NOT exceed discount approval limits or bypass customer credit limits",
        ],
    },
    {
        "code": "ACCOUNTANT",
        "name": "Accountant / Bookkeeper",
        "scope": "Financial Oversight",
        "scope_type": "accountant",
        "breach_rules": [
            "Must NOT record POS sales, process refunds, or edit inventory/stock counts",
            "Must NOT alter product pricing, branches, or team user roles",
            "Must NOT delete operational transactions outside financial review & report exports",
        ],
    },
]


@login_required
@role_required(["OWNER"])
def owner_dashboard_view(request):
    """Standalone Business Owner Dashboard with its own sidebar, role guardrails, and team management."""
    business = request.user.business
    if not business:
        messages.warning(request, "Please set up your business first.")
        return redirect("businesses:setup")

    active_tab = request.GET.get("tab", "overview").strip()
    if active_tab not in VALID_OWNER_TABS:
        active_tab = "overview"

    if request.method == "POST":
        action = request.POST.get("action", "")

        if action == "create_team_member":
            first_name = request.POST.get("first_name", "").strip()
            last_name = request.POST.get("last_name", "").strip()
            email = request.POST.get("email", "").strip().lower()
            phone_number = request.POST.get("phone_number", "").strip()
            password = request.POST.get("password", "")
            role = request.POST.get("role", "STAFF").strip()

            if not first_name or not last_name or not email or not password:
                messages.error(request, "First name, last name, email, and password are required.")
            elif len(password) < 8:
                messages.error(request, "Password must be at least 8 characters.")
            elif role not in ALLOWED_TEAM_ROLES:
                messages.error(request, "Select a valid team role (Manager, Staff, or Accountant).")
            elif User.objects.filter(email=email).exists():
                messages.error(request, "A user with this email already exists.")
            else:
                member = User.objects.create_user(
                    email=email,
                    password=password,
                    first_name=first_name,
                    last_name=last_name,
                    phone_number=phone_number,
                    role=role,
                    business=business,
                    is_active=True,
                    is_email_verified=True,
                )
                UserActivity.objects.create(
                    user=request.user,
                    action="CREATE",
                    model_name="User",
                    object_id=str(member.id),
                    changes={"email": member.email, "role": member.role},
                    business=business,
                    ip_address=request.META.get("REMOTE_ADDR"),
                    user_agent=request.META.get("HTTP_USER_AGENT", ""),
                )
                messages.success(
                    request,
                    f"Created {member.get_full_name()} as {member.get_role_display()}.",
                )

        elif action == "update_team_role":
            member = get_object_or_404(User, id=request.POST.get("user_id"), business=business)
            new_role = request.POST.get("role", "").strip()
            if member.id == request.user.id:
                messages.error(request, "You cannot change your own Business Owner role.")
            elif new_role not in ALLOWED_TEAM_ROLES:
                messages.error(request, "Select a valid team role (Manager, Staff, or Accountant).")
            else:
                old_role = member.role
                member.role = new_role
                member.save(update_fields=["role", "updated_at"])
                UserActivity.objects.create(
                    user=request.user,
                    action="UPDATE",
                    model_name="User",
                    object_id=str(member.id),
                    changes={"role": f"{old_role} -> {new_role}"},
                    business=business,
                    ip_address=request.META.get("REMOTE_ADDR"),
                    user_agent=request.META.get("HTTP_USER_AGENT", ""),
                )
                messages.success(
                    request,
                    f"Updated {member.get_full_name() or member.email} to {member.get_role_display()}.",
                )

        elif action == "toggle_team_active":
            member = get_object_or_404(User, id=request.POST.get("user_id"), business=business)
            if member.id == request.user.id:
                messages.error(request, "You cannot deactivate your own account.")
            else:
                member.is_active = not member.is_active
                member.save(update_fields=["is_active", "updated_at"])
                state = "activated" if member.is_active else "deactivated"
                messages.success(
                    request,
                    f"{member.get_full_name() or member.email} has been {state}.",
                )

        elif action == "create_branch":
            branch_name = request.POST.get("branch_name", "").strip()
            branch_city = request.POST.get("branch_city", "").strip()
            branch_phone = request.POST.get("branch_phone", "").strip()
            branch_address = request.POST.get("branch_address", "").strip()
            if not branch_name:
                messages.error(request, "Branch name is required.")
            else:
                BusinessBranch.objects.create(
                    business=business,
                    name=branch_name,
                    city=branch_city,
                    phone_number=branch_phone,
                    address=branch_address,
                    is_active=True,
                )
                messages.success(request, f"Created branch '{branch_name}'.")

        elif action == "delete_branch":
            branch = get_object_or_404(
                BusinessBranch, id=request.POST.get("branch_id"), business=business
            )
            if branch.is_main:
                messages.error(request, "Cannot delete the main branch.")
            else:
                bname = branch.name
                branch.delete()
                messages.success(request, f"Deleted branch '{bname}'.")

        elif action == "save_workspace_settings":
            name = request.POST.get("name", "").strip()
            email = request.POST.get("email", "").strip()
            phone_number = request.POST.get("phone_number", "").strip()
            city = request.POST.get("city", "").strip()
            county = request.POST.get("county", "").strip()
            address = request.POST.get("address", "").strip()
            currency = request.POST.get("currency", "").strip() or business.currency
            tax_id = request.POST.get("tax_id", "").strip()

            if len(name) < 2:
                messages.error(request, "Business name must be at least 2 characters.")
            else:
                business.name = name
                if email:
                    business.email = email
                if phone_number:
                    business.phone_number = phone_number
                business.city = city
                business.county = county
                business.address = address
                business.currency = currency
                business.tax_id = tax_id
                business.save()
                messages.success(request, "Workspace settings saved.")

        return redirect(f"{request.path}?tab={active_tab}")

    today = timezone.localdate()
    today_sales = (
        Sale.objects.filter(
            business=business, order_status="COMPLETED", sale_date__date=today
        ).aggregate(total=Sum("total"))["total"]
        or 0
    )
    today_expenses = (
        Expense.objects.filter(business=business, expense_date=today).aggregate(
            total=Sum("amount")
        )["total"]
        or 0
    )
    branches = BusinessBranch.objects.filter(business=business).order_by("-is_main", "name")
    branches_count = branches.count()
    team_members = User.objects.filter(business=business).order_by("role", "first_name")

    role_counts = {
        row["role"]: row["total"]
        for row in User.objects.filter(business=business)
        .values("role")
        .annotate(total=Count("id"))
    }
    roles_matrix = [
        {**role_info, "count": role_counts.get(role_info["code"], 0)}
        for role_info in ROLE_GUARDRAILS_MATRIX
    ]

    team_role_choices = [
        (code, label) for code, label in User.ROLE_CHOICES if code in ALLOWED_TEAM_ROLES
    ]

    return render(
        request,
        "businesses/owner_dashboard.html",
        {
            "active_tab": active_tab,
            "business": business,
            "today_sales": today_sales,
            "today_expenses": today_expenses,
            "branches": branches,
            "branches_count": branches_count,
            "team_count": team_members.count(),
            "team_members": team_members,
            "roles_matrix": roles_matrix,
            "team_role_choices": team_role_choices,
        },
    )
