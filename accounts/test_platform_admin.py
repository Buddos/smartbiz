from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from businesses.models import Business

from .models import User, UserSession


class PlatformAdminDashboardTests(TestCase):
    def setUp(self):
        self.super_admin = User.objects.create_user(
            email="superadmin@smartbiz.test",
            password="StrongPassword1!",
            first_name="Super",
            last_name="Admin",
            role="SUPER_ADMIN",
        )
        self.platform_admin = User.objects.create_user(
            email="admin@smartbiz.test",
            password="StrongPassword1!",
            first_name="Platform",
            last_name="Admin",
            role="ADMIN",
        )
        self.owner = User.objects.create_user(
            email="owner@smartbiz.test",
            password="StrongPassword1!",
            first_name="Shop",
            last_name="Owner",
            role="OWNER",
        )
        self.business = Business.objects.create(
            name="Nairobi Retail Mart",
            email="shop@smartbiz.test",
            phone_number="+254700123456",
            created_by=self.owner,
        )
        self.owner.business = self.business
        self.owner.save(update_fields=["business"])

    def test_non_admin_cannot_access_platform_admin_dashboard(self):
        self.client.force_login(self.owner)
        response = self.client.get("/platform-admin/")
        self.assertEqual(response.status_code, 302)

    def test_platform_admin_requires_login_and_django_admin_route_is_unavailable(self):
        response = self.client.get("/platform-admin/")
        self.assertRedirects(response, "/accounts/login/?next=/platform-admin/")
        self.assertEqual(self.client.get("/admin/").status_code, 404)
        self.assertEqual(self.client.get("/admin").status_code, 404)

    def test_all_admin_sidebar_pages_work_and_no_retail_workspace_link(self):
        self.client.force_login(self.platform_admin)
        for tab in ("overview", "roles", "businesses", "users", "sessions", "audit"):
            response = self.client.get(f"/platform-admin/?tab={tab}")
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "Retail Workspace")

        roles_resp = self.client.get("/platform-admin/?tab=roles")
        self.assertContains(roles_resp, "Super Admin &amp; Platform Admin")

    def test_platform_admin_can_manage_businesses_users_and_sessions(self):
        self.client.force_login(self.platform_admin)

        session = UserSession.objects.create(
            user=self.owner,
            session_key="owner-session-123",
            ip_address="127.0.0.1",
            expires_at=timezone.now() + timedelta(days=1),
            is_active=True,
        )

        # Sees logged-in user on sessions tab
        sess_resp = self.client.get("/platform-admin/?tab=sessions")
        self.assertContains(sess_resp, self.owner.email)

        # Suspend user -> deactivates user and revokes active session
        self.client.post(
            "/platform-admin/?tab=users",
            {"action": "suspend_user", "user_id": str(self.owner.id)},
        )
        self.owner.refresh_from_db()
        session.refresh_from_db()
        self.assertFalse(self.owner.is_active)
        self.assertFalse(session.is_active)

        # Re-activate user
        self.client.post(
            "/platform-admin/?tab=users",
            {"action": "activate_user", "user_id": str(self.owner.id)},
        )
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.is_active)

        # Business management
        self.client.post(
            "/platform-admin/?tab=businesses",
            {"action": "toggle_business_verified", "business_id": str(self.business.id)},
        )
        self.business.refresh_from_db()
        self.assertTrue(self.business.is_verified)

    def test_admin_cannot_modify_super_admin_role_but_super_admin_can(self):
        self.client.force_login(self.platform_admin)
        self.client.post(
            "/platform-admin/?tab=users",
            {
                "action": "update_user_role",
                "user_id": str(self.owner.id),
                "role": "SUPER_ADMIN",
            },
        )
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.role, "OWNER")

        self.client.force_login(self.super_admin)
        self.client.post(
            "/platform-admin/?tab=users",
            {
                "action": "update_user_role",
                "user_id": str(self.owner.id),
                "role": "MANAGER",
            },
        )
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.role, "MANAGER")

    def test_superuser_login_via_normal_signin_redirects_to_platform_admin(self):
        superuser = User.objects.create_superuser(
            email="root@smartbiz.test",
            password="StrongPassword1!",
            first_name="Root",
            last_name="Admin",
        )
        response = self.client.post(
            "/accounts/login/",
            {"email": superuser.email, "password": "StrongPassword1!"},
        )
        self.assertRedirects(response, "/platform-admin/")

    def test_owner_login_via_normal_signin_does_not_redirect_to_platform_admin(self):
        response = self.client.post(
            "/accounts/login/",
            {"email": self.owner.email, "password": "StrongPassword1!"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/dashboard/")

    def test_platform_admin_never_renders_retail_sidebar_even_with_business(self):
        self.platform_admin.business = self.business
        self.platform_admin.save(update_fields=["business"])
        self.client.force_login(self.platform_admin)
        response = self.client.get("/platform-admin/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "retail-app-shell")
        self.assertNotContains(response, "retail.css")

    def test_platform_admin_can_create_user_from_dashboard(self):
        self.client.force_login(self.super_admin)
        self.client.post(
            "/platform-admin/?tab=users",
            {
                "action": "create_user",
                "first_name": "New",
                "last_name": "Admin",
                "email": "newadmin@smartbiz.test",
                "password": "StrongPassword1!",
                "role": "ADMIN",
                "business_id": "",
            },
        )
        created = User.objects.get(email="newadmin@smartbiz.test")
        self.assertEqual(created.role, "ADMIN")
        self.assertTrue(created.is_staff)

    def test_registration_redirects_to_shop_setup_and_then_dashboard(self):
        reg_resp = self.client.post(
            "/accounts/register/",
            {
                "first_name": "Jane",
                "last_name": "Kariuki",
                "email": "jane@newshop.test",
                "phone_number": "+254722000111",
                "password1": "StrongPassword1!",
                "password2": "StrongPassword1!",
            },
        )
        self.assertRedirects(reg_resp, "/businesses/setup/")

        setup_resp = self.client.post(
            "/businesses/setup/",
            {
                "name": "Jane Boutique",
                "business_size": "MICRO",
                "email": "jane@newshop.test",
                "phone_number": "+254722000111",
                "city": "Nairobi",
                "county": "Nairobi",
                "currency": "KES",
                "timezone": "Africa/Nairobi",
            },
        )
        self.assertRedirects(setup_resp, "/dashboard/")
