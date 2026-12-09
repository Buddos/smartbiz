from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from datetime import timedelta

from accounts.models import User
from businesses.models import Business
from products.models import Product
from retail.models import RetailCreditDue
from sales.models import Sale, Payment

from .models import Customer


class CustomerExperienceTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Customer Retail",
            business_type="RETAIL",
            email="customer-retail@example.com",
        )
        self.owner = User.objects.create_user(
            email="customer-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.staff = User.objects.create_user(
            email="customer-staff@example.com",
            password="test-password",
            role="STAFF",
            business=self.business,
        )
        self.amina = Customer.objects.create(
            business=self.business,
            name="Amina Hassan",
            phone="0700000003",
            credit_limit=Decimal("8000"),
        )
        self.mercy = Customer.objects.create(
            business=self.business,
            name="Mercy Wambui",
            phone="0700000004",
            credit_limit=Decimal("10000"),
        )
        self.kiprono = Customer.objects.create(
            business=self.business,
            name="Kiprono Cheruiyot",
            phone="0700000005",
            credit_limit=Decimal("0"),
        )
        self.amina_sale = Sale.objects.create(
            business=self.business,
            sale_number="AMINA-CUSTOMER-TEST",
            customer=self.amina,
            customer_name=self.amina.name,
            customer_phone=self.amina.phone,
            subtotal=4850,
            tax=0,
            discount=0,
            total=4850,
            amount_paid=0,
            balance_due=4850,
            payment_method="CREDIT",
            payment_status="PENDING",
            order_status="COMPLETED",
            created_by=self.owner,
            sale_date=timezone.now() - timedelta(days=12),
        )
        RetailCreditDue.objects.create(
            business=self.business,
            sale=self.amina_sale,
            due_date=timezone.localdate() - timedelta(days=12),
        )
        self.mercy_sale = Sale.objects.create(
            business=self.business,
            sale_number="MERCY-CUSTOMER-TEST",
            customer=self.mercy,
            customer_name=self.mercy.name,
            customer_phone=self.mercy.phone,
            subtotal=6200,
            tax=0,
            discount=0,
            total=6200,
            amount_paid=0,
            balance_due=6200,
            payment_method="CREDIT",
            payment_status="PENDING",
            order_status="COMPLETED",
            created_by=self.owner,
            sale_date=timezone.now() - timedelta(days=35),
        )
        RetailCreditDue.objects.create(
            business=self.business,
            sale=self.mercy_sale,
            due_date=timezone.localdate() - timedelta(days=35),
        )

    def test_segments_show_overdue_and_inactive_customers(self):
        self.client.force_login(self.owner)
        overdue = self.client.get(reverse("customers:list"), {"segment": "overdue"})
        self.assertContains(overdue, "Amina Hassan")
        self.assertContains(overdue, "Mercy Wambui")
        self.assertNotContains(overdue, "Kiprono Cheruiyot")

        inactive = self.client.get(reverse("customers:list"), {"segment": "inactive"})
        self.assertContains(inactive, "Kiprono Cheruiyot")

    def test_mercy_detail_shows_6200_balance_and_35_day_purchase(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("customers:detail", args=[self.mercy.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "KES 6200.00")
        self.assertContains(response, "35 days ago")

    def test_customer_credit_action_prefills_pos_and_records_promised_date(self):
        self.client.force_login(self.owner)
        detail = self.client.get(reverse("customers:detail", args=[self.amina.id]))
        self.assertContains(
            detail,
            f'{reverse("sales:create")}?customer={self.amina.id}&amp;credit=1',
        )

        pos = self.client.get(
            reverse("sales:create"),
            {"customer": str(self.amina.id), "credit": "1"},
        )
        self.assertEqual(pos.status_code, 200)
        self.assertEqual(pos.context["selected_customer_id"], str(self.amina.id))
        self.assertEqual(pos.context["pos_initial_payment_method"], "CREDIT")
        self.assertContains(pos, 'id="pos-payment-method" value="CREDIT"')
        self.assertContains(pos, "Camera setup and troubleshooting")
        self.assertNotContains(pos, "Product photos are resized")

        product = Product.objects.create(
            business=self.business,
            name="Tea",
            sku="CREDIT-TEA",
            purchase_price=Decimal("30.00"),
            selling_price=Decimal("60.00"),
            current_stock=5,
        )
        promised_date = timezone.localdate() + timedelta(days=14)
        response = self.client.post(reverse("sales:create"), {
            "customer": str(self.amina.id),
            "customer_name": self.amina.name,
            "customer_phone": self.amina.phone,
            "customer_email": "",
            "payment_method": "CREDIT",
            "discount": "0",
            "notes": "",
            "transaction_code": "",
            "credit_due_days": "14",
            "promised_to_pay_date": promised_date.isoformat(),
            "sale_items-TOTAL_FORMS": "1",
            "sale_items-INITIAL_FORMS": "0",
            "sale_items-MIN_NUM_FORMS": "1",
            "sale_items-MAX_NUM_FORMS": "1000",
            "sale_items-0-product": product.name,
            "sale_items-0-quantity": "1",
            "sale_items-0-unit_price": "60.00",
        })
        self.assertEqual(response.status_code, 302)
        sale = Sale.objects.filter(customer=self.amina).exclude(
            pk__in=[self.amina_sale.pk]
        ).get()
        self.assertEqual(sale.payment_method, "CREDIT")
        self.assertEqual(
            sale.retail_credit_due.promised_to_pay_date,
            promised_date,
        )

    def test_owner_can_review_on_time_credit_repayment_history(self):
        paid_date = timezone.now() - timedelta(days=2)
        sale = Sale.objects.create(
            business=self.business,
            sale_number="AMINA-PAID-ON-TIME",
            customer=self.amina,
            customer_name=self.amina.name,
            customer_phone=self.amina.phone,
            subtotal=Decimal("500.00"),
            total=Decimal("500.00"),
            amount_paid=Decimal("500.00"),
            balance_due=Decimal("0.00"),
            payment_method="CREDIT",
            payment_status="PAID",
            order_status="COMPLETED",
            created_by=self.owner,
        )
        RetailCreditDue.objects.create(
            business=self.business,
            sale=sale,
            due_date=timezone.localdate() - timedelta(days=1),
            promised_to_pay_date=timezone.localdate() - timedelta(days=1),
        )
        Payment.objects.create(
            sale=sale,
            business=self.business,
            amount=Decimal("500.00"),
            payment_method="CASH",
            payment_status="COMPLETED",
            payment_date=paid_date,
        )

        self.client.force_login(self.owner)
        response = self.client.get(reverse("customers:detail", args=[self.amina.id]))
        self.assertContains(response, "Credit limit review")
        self.assertContains(response, "Review customer credit limit")
        self.assertEqual(response.context["on_time_credit_sales"], 1)

    def test_record_payment_allocates_oldest_credit_and_updates_balance(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("customers:record_payment", args=[self.mercy.id]),
            {
                "amount": "2000",
                "method": "M-PESA",
                "reference": "MERCY-TEST-001",
                "date": timezone.localdate().isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["new_balance"], "4200.00")
        self.mercy_sale.refresh_from_db()
        self.assertEqual(self.mercy_sale.amount_paid, Decimal("2000.00"))
        self.assertEqual(self.mercy_sale.balance_due, Decimal("4200.00"))
        self.assertTrue(Payment.objects.filter(
            sale=self.mercy_sale,
            mpesa_receipt="MERCY-TEST-001",
        ).exists())

    def test_staff_can_record_payment_but_cannot_change_credit_limit(self):
        self.client.force_login(self.staff)
        payment = self.client.post(
            reverse("customers:record_payment", args=[self.amina.id]),
            {"amount": "850", "method": "CASH", "reference": "", "date": timezone.localdate().isoformat()},
        )
        self.assertEqual(payment.status_code, 200)

        response = self.client.post(
            reverse("customers:update", args=[self.amina.id]),
            {
                "name": self.amina.name,
                "phone": self.amina.phone,
                "credit_limit": "1",
            },
        )
        self.amina.refresh_from_db()
        self.assertEqual(self.amina.credit_limit, Decimal("8000"))

    def test_customer_tenant_isolation(self):
        other_business = Business.objects.create(
            name="Private Customer Shop",
            business_type="RETAIL",
            email="private-customers@example.com",
        )
        other_owner = User.objects.create_user(
            email="private-customer-owner@example.com",
            password="test-password",
            role="OWNER",
            business=other_business,
        )
        private_customer = Customer.objects.create(
            business=other_business,
            name="Private Customer",
            phone="0799999999",
        )
        self.client.force_login(self.owner)
        detail = self.client.get(
            reverse("customers:detail", args=[private_customer.id])
        )
        self.assertEqual(detail.status_code, 404)
        payment = self.client.post(
            reverse("customers:record_payment", args=[private_customer.id]),
            {"amount": "100", "method": "CASH"},
        )
        self.assertEqual(payment.status_code, 404)
