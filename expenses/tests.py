from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserActivity
from businesses.models import Business

from .models import Expense, ExpenseCategory, RecurringExpense
from .views import _next_recurring_date


class ExpenseWorkspaceTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Expense Shop",
            email="expenses@example.com",
            phone_number="0712345678",
            business_type="RETAIL",
        )
        self.owner = User.objects.create_user(
            email="expense-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.rent = ExpenseCategory.objects.create(business=self.business, name="Rent")
        self.salary = ExpenseCategory.objects.create(business=self.business, name="Salary")
        self.utilities = ExpenseCategory.objects.create(business=self.business, name="Utilities")
        self.today = timezone.localdate()
        Expense.objects.create(
            business=self.business,
            category=self.utilities,
            title="Electricity bill - previous period",
            amount=Decimal("2600.00"),
            expense_date=self.today - timedelta(days=35),
            payment_method="BANK",
        )
        Expense.objects.create(
            business=self.business,
            category=self.utilities,
            title="Electricity bill - current period",
            amount=Decimal("3500.00"),
            expense_date=self.today,
            payment_method="M-PESA",
        )
        Expense.objects.create(
            business=self.business,
            category=self.rent,
            title="Shop rent",
            amount=Decimal("15000.00"),
            expense_date=self.today,
        )
        Expense.objects.create(
            business=self.business,
            category=self.salary,
            title="Staff salary",
            amount=Decimal("12000.00"),
            expense_date=self.today,
        )
        self.client.force_login(self.owner)

    def test_summary_category_breakdown_and_electricity_insight(self):
        response = self.client.get(reverse("expenses:list"), {"period": "this_month"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["month_total"], Decimal("30500.00"))
        self.assertEqual(response.context["biggest_category"]["category__name"], "Rent")
        self.assertContains(response, "Electricity is 35% higher than last month.")
        category_amounts = {
            row["category__name"]: row["amount"]
            for row in response.context["expense_breakdown"]
        }
        self.assertEqual(category_amounts["Rent"], Decimal("15000.00"))
        self.assertEqual(category_amounts["Salary"], Decimal("12000.00"))

    def test_expense_filters_and_csv_export_are_tenant_scoped(self):
        response = self.client.get(reverse("expenses:list"), {
            "period": "this_month",
            "category": str(self.rent.pk),
            "payment_method": "CASH",
        })
        self.assertEqual(response.context["expense_count"], 1)
        self.assertEqual(response.context["total"], Decimal("15000.00"))

        other_business = Business.objects.create(
            name="Another Shop",
            email="another-expenses@example.com",
            phone_number="0798765432",
            business_type="RETAIL",
        )
        other_owner = User.objects.create_user(
            email="another-expense-owner@example.com",
            password="test-password",
            role="OWNER",
            business=other_business,
        )
        other_category = ExpenseCategory.objects.create(
            business=other_business,
            name="Private",
        )
        Expense.objects.create(
            business=other_business,
            category=other_category,
            title="Private expense",
            amount=Decimal("999.00"),
        )
        self.client.force_login(other_owner)
        export = self.client.get(reverse("expenses:export"))
        self.assertNotContains(export, "Electricity")
        self.assertNotContains(export, "Shop rent")
        self.assertContains(export, "Private expense")

    def test_recurring_due_banner_and_confirmation_advances_schedule(self):
        schedule = RecurringExpense.objects.create(
            business=self.business,
            category=self.rent,
            title="Rent",
            amount=Decimal("15000.00"),
            frequency="MONTHLY",
            next_due_date=self.today + timedelta(days=4),
            created_by=self.owner,
        )
        expected_next_due = _next_recurring_date(schedule, schedule.next_due_date)
        page = self.client.get(reverse("expenses:list"))
        self.assertContains(page, "Rent · due in 4 days")

        response = self.client.post(reverse("expenses:recurring_confirm", args=[schedule.pk]))
        self.assertRedirects(response, reverse("expenses:list") + "?tab=recurring")
        expense = Expense.objects.get(recurring_schedule=schedule)
        self.assertEqual(expense.expense_date, self.today)
        self.assertEqual(expense.recurring_due_date, self.today + timedelta(days=4))
        schedule.refresh_from_db()
        self.assertEqual(schedule.next_due_date, expected_next_due)
        self.assertTrue(UserActivity.objects.filter(
            business=self.business,
            model_name="Expense",
            object_id=str(expense.pk),
        ).exists())

    def test_quick_expense_and_audited_delete_reason(self):
        response = self.client.post(reverse("expenses:list"), {
            "form_type": "expense",
            "amount": "125.50",
            "category": str(self.utilities.pk),
            "title": "Replacement bulb",
            "payment_method": "CASH",
            "expense_date": self.today.isoformat(),
            "notes": "",
            "save_and_add_another": "1",
        })
        self.assertRedirects(response, reverse("expenses:list") + "?tab=all&add=1")
        created = Expense.objects.get(title="Replacement bulb")

        delete_url = reverse("expenses:delete", args=[created.pk])
        self.client.post(delete_url, {"reason": ""})
        self.assertTrue(Expense.objects.filter(pk=created.pk).exists())
        self.client.post(delete_url, {"reason": "Duplicate entry"})
        self.assertFalse(Expense.objects.filter(pk=created.pk).exists())
        self.assertTrue(UserActivity.objects.filter(
            business=self.business,
            action="DELETE",
            model_name="Expense",
            object_id=str(created.pk),
            changes__reason="Duplicate entry",
        ).exists())

    def test_staff_are_denied_and_accountants_can_manage_expenses(self):
        staff = User.objects.create_user(
            email="expense-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        self.client.force_login(staff)
        self.assertRedirects(
            self.client.get(reverse("expenses:list")),
            reverse("dashboard"),
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get(reverse("expenses:create")),
            reverse("dashboard"),
            fetch_redirect_response=False,
        )

        accountant = User.objects.create_user(
            email="expense-accountant@example.com",
            password="test-password",
            role="ACCOUNTANT",
            business=self.business,
        )
        self.client.force_login(accountant)
        self.assertEqual(self.client.get(reverse("expenses:list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("expenses:create")).status_code, 200)
        self.assertEqual(self.client.get(reverse("expenses:update", args=[Expense.objects.first().pk])).status_code, 200)
        response = self.client.post(reverse("expenses:list"), {
            "form_type": "recurring",
            "title": "Internet",
            "category": str(self.utilities.pk),
            "amount": "2500.00",
            "payment_method": "M-PESA",
            "vendor": "ISP",
            "frequency": "MONTHLY",
            "next_due_date": (self.today + timedelta(days=10)).isoformat(),
            "notes": "",
        })
        self.assertRedirects(response, reverse("expenses:list") + "?tab=recurring")
        self.assertTrue(RecurringExpense.objects.filter(
            business=self.business,
            title="Internet",
        ).exists())
