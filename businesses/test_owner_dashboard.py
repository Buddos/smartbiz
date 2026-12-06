from django.test import TestCase

from accounts.models import User
from businesses.models import Business


class BusinessOwnerDashboardTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="owner@shop.test",
            password="StrongPassword1!",
            first_name="Shop",
            last_name="Owner",
            role="OWNER",
        )
        self.business = Business.objects.create(
            name="Mombasa Hardware",
            email="info@mombasahardware.test",
            phone_number="+254711000111",
            created_by=self.owner,
        )
        self.owner.business = self.business
        self.owner.save(update_fields=["business"])

        self.manager = User.objects.create_user(
            email="manager@shop.test",
            password="StrongPassword1!",
            first_name="Branch",
            last_name="Manager",
            role="MANAGER",
            business=self.business,
        )

    def test_topbar_dropdown_shows_owner_dashboard_only_to_owner(self):
        self.client.force_login(self.owner)
        owner_dash_resp = self.client.get("/dashboard/")
        self.assertEqual(owner_dash_resp.status_code, 200)
        self.assertContains(owner_dash_resp, "Business Owner Dashboard")

        self.client.force_login(self.manager)
        manager_dash_resp = self.client.get("/dashboard/")
        self.assertEqual(manager_dash_resp.status_code, 200)
        self.assertNotContains(manager_dash_resp, "Business Owner Dashboard")

    def test_only_owner_can_access_owner_dashboard(self):
        self.client.force_login(self.manager)
        resp = self.client.get("/businesses/owner-dashboard/")
        self.assertEqual(resp.status_code, 302)

        self.client.force_login(self.owner)
        resp = self.client.get("/businesses/owner-dashboard/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "owner-sidebar")
        self.assertContains(resp, "Back to Dashboard")
        self.assertNotContains(resp, "retail-app-shell")
        self.assertNotContains(resp, "retailSidebar")
        self.assertNotContains(resp, "Role Guardrails — Rules Not to Breach")

        for tab in ("overview", "rules", "team", "branches", "settings"):
            tab_resp = self.client.get(f"/businesses/owner-dashboard/?tab={tab}")
            self.assertEqual(tab_resp.status_code, 200)
            self.assertContains(tab_resp, "owner-sidebar")
            self.assertNotContains(tab_resp, "retail-app-shell")
            self.assertNotContains(tab_resp, "retailSidebar")

        rules_resp = self.client.get("/businesses/owner-dashboard/?tab=rules")
        self.assertEqual(rules_resp.status_code, 200)
        self.assertContains(rules_resp, "Role Guardrails")
        self.assertContains(rules_resp, "Must NOT")
        self.assertContains(rules_resp, "Business Owner")
        self.assertContains(rules_resp, "Business Manager")
        self.assertContains(rules_resp, "Staff Member")
        self.assertContains(rules_resp, "Accountant / Bookkeeper")

    def test_owner_created_users_maintain_their_defined_roles(self):
        self.client.force_login(self.owner)
        for role_code in ("MANAGER", "STAFF", "ACCOUNTANT"):
            email = f"{role_code.lower()}_new@shop.test"
            self.client.post(
                "/businesses/owner-dashboard/",
                {
                    "action": "create_team_member",
                    "first_name": "Test",
                    "last_name": role_code.title(),
                    "email": email,
                    "phone_number": "",
                    "password": "StrongPassword1!",
                    "role": role_code,
                },
            )
            created = User.objects.get(email=email)
            self.assertEqual(created.role, role_code)
            self.assertEqual(created.business, self.business)
