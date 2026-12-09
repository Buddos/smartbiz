import base64
import io
import json
from decimal import Decimal
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from businesses.models import Business, BusinessSettings
from products.models import Product
from sales.models import MpesaTransaction, Payment, Sale
from sales.payhero import (
    CALLBACK_SECRET_PLACEHOLDER,
    PayHeroError,
    initiate_stk_push,
    payhero_is_configured,
)

CALLBACK_SECRET = "test-payhero-callback-secret-1234"


@override_settings(
    PAYHERO_API_USERNAME="test-user",
    PAYHERO_API_PASSWORD="test-password",
    PAYHERO_CHANNEL_ID="123",
    PAYHERO_CALLBACK_URL="https://shop.example.test/api/payments/payhero/callback",
    PAYHERO_CALLBACK_SECRET=CALLBACK_SECRET,
)
class PayHeroTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="PayHero Test Shop",
            business_type="RETAIL",
            email="payhero@example.test",
            phone_number="0700000000",
        )
        self.user = User.objects.create_user(
            email="payhero-owner@example.test",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.sale = Sale.objects.create(
            business=self.business,
            sale_number=f"PAYHERO-{uuid4().hex[:8]}",
            created_by=self.user,
            payment_method="M-PESA",
            subtotal=Decimal("100.00"),
        )

    @patch("sales.views.initiate_payhero_stk_push")
    def test_stk_start_uses_sale_balance_and_persists_provider_reference(self, initiate):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("sales:payhero_stk_start", kwargs={"sale_id": self.sale.pk}),
            {"phone": "0712345678", "amount": "1"},
        )

        self.assertEqual(response.status_code, 200)
        transaction = MpesaTransaction.objects.get(
            business=self.business,
            provider="PAYHERO",
        )
        self.assertEqual(transaction.amount, Decimal("100.00"))
        self.assertTrue(transaction.external_reference.startswith("SB-"))
        self.assertEqual(response.json()["status"], "pending")
        initiate.assert_called_once_with(
            amount=100,
            phone="254712345678",
            external_reference=transaction.external_reference,
        )
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).order_status, "PENDING")

    def test_pos_mpesa_sale_waits_for_stk_and_redirects_to_autostart(self):
        BusinessSettings.objects.create(
            business=self.business,
            accepted_payment_methods=["CASH", "M-PESA"],
        )
        product = Product.objects.create(
            business=self.business,
            name="Sugar",
            sku="SUGAR-001",
            selling_price=100,
            current_stock=5,
            created_by=self.user,
        )
        self.client.force_login(self.user)

        response = self.client.post(reverse("sales:create"), {
            "customer": "",
            "customer_name": "Walk-in Customer",
            "customer_phone": "0712345678",
            "customer_email": "",
            "payment_method": "M-PESA",
            "discount": "0",
            "transaction_code": "",
            "notes": "",
            "split_payments": "[]",
            "sale_items-TOTAL_FORMS": "1",
            "sale_items-INITIAL_FORMS": "0",
            "sale_items-MIN_NUM_FORMS": "1",
            "sale_items-MAX_NUM_FORMS": "1000",
            "sale_items-0-product": product.name,
            "sale_items-0-quantity": "1",
            "sale_items-0-unit_price": "100",
        })

        sale = Sale.objects.filter(business=self.business).exclude(pk=self.sale.pk).get()
        detail_url = f"{reverse('sales:detail', kwargs={'sale_id': sale.pk})}?start_stk=1"
        self.assertRedirects(response, detail_url, fetch_redirect_response=False)
        self.assertEqual(sale.amount_paid, Decimal("0.00"))
        self.assertEqual(sale.payment_status, "PENDING")
        self.assertEqual(sale.order_status, "PENDING")
        self.assertFalse(Payment.objects.filter(sale=sale).exists())
        self.assertContains(self.client.get(detail_url), 'data-autostart="true"')

        start_url = reverse("sales:payhero_stk_start", kwargs={"sale_id": sale.pk})
        with patch("sales.views.initiate_payhero_stk_push") as initiate:
            response = self.client.post(start_url, {"phone": sale.customer_phone})

        self.assertEqual(response.status_code, 200)
        initiate.assert_called_once_with(
            amount=100,
            phone="254712345678",
            external_reference=MpesaTransaction.objects.get(
                sale=sale,
                provider="PAYHERO",
            ).external_reference,
        )
        sale.refresh_from_db()
        self.assertEqual(sale.amount_paid, Decimal("0.00"))
        self.assertEqual(sale.order_status, "PENDING")

    def test_pos_split_sale_only_counts_settled_amount_before_stk(self):
        BusinessSettings.objects.create(
            business=self.business,
            accepted_payment_methods=["CASH", "M-PESA"],
        )
        product = Product.objects.create(
            business=self.business,
            name="Cooking oil",
            sku="OIL-001",
            selling_price=100,
            current_stock=5,
            created_by=self.user,
        )
        self.client.force_login(self.user)

        response = self.client.post(reverse("sales:create"), {
            "customer": "",
            "customer_name": "Walk-in Customer",
            "customer_phone": "",
            "customer_email": "",
            "payment_method": "M-PESA",
            "discount": "0",
            "transaction_code": "",
            "notes": "",
            "split_payments": json.dumps([
                {"method": "CASH", "amount": 40},
                {"method": "M-PESA", "amount": 60, "phone": "0712345678"},
            ]),
            "sale_items-TOTAL_FORMS": "1",
            "sale_items-INITIAL_FORMS": "0",
            "sale_items-MIN_NUM_FORMS": "1",
            "sale_items-MAX_NUM_FORMS": "1000",
            "sale_items-0-product": product.name,
            "sale_items-0-quantity": "1",
            "sale_items-0-unit_price": "100",
        })

        sale = Sale.objects.filter(business=self.business).exclude(pk=self.sale.pk).get()
        self.assertIn("start_stk=1", response.url)
        self.assertEqual(sale.amount_paid, Decimal("40.00"))
        self.assertEqual(sale.payment_status, "PARTIAL")
        self.assertEqual(sale.order_status, "PENDING")
        self.assertEqual(Payment.objects.filter(sale=sale).count(), 1)
        self.assertEqual(Payment.objects.get(sale=sale).payment_method, "CASH")

        with patch("sales.views.initiate_payhero_stk_push") as initiate:
            response = self.client.post(
                reverse("sales:payhero_stk_start", kwargs={"sale_id": sale.pk}),
                {"phone": "0712345678"},
            )

        self.assertEqual(response.status_code, 200)
        initiate.assert_called_once_with(
            amount=60,
            phone="254712345678",
            external_reference=MpesaTransaction.objects.get(
                sale=sale,
                provider="PAYHERO",
            ).external_reference,
        )

    @patch(
        "sales.views.initiate_payhero_stk_push",
        side_effect=PayHeroError("connection lost", outcome_uncertain=True),
    )
    def test_uncertain_provider_response_stays_pending_and_prevents_duplicate_push(self, initiate):
        self.client.force_login(self.user)
        start_url = reverse("sales:payhero_stk_start", kwargs={"sale_id": self.sale.pk})

        response = self.client.post(start_url, {"phone": "0712345678"})
        repeated = self.client.post(start_url, {"phone": "0712345678"})

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "pending")
        self.assertEqual(repeated.status_code, 409)
        self.assertEqual(initiate.call_count, 1)

    @patch(
        "sales.views.initiate_payhero_stk_push",
        side_effect=PayHeroError(
            "The payment request was rejected. Channel is not enabled.",
            result_code="CHANNEL_DISABLED",
            provider_status=400,
        ),
    )
    def test_provider_rejection_diagnostic_is_persisted(self, initiate):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("sales:payhero_stk_start", kwargs={"sale_id": self.sale.pk}),
            {"phone": "0712345678"},
        )

        self.assertEqual(response.status_code, 502)
        transaction = MpesaTransaction.objects.get(sale=self.sale)
        self.assertEqual(transaction.status, "failed")
        self.assertEqual(transaction.result_code, "CHANNEL_DISABLED")
        self.assertIn("Channel is not enabled", response.json()["error"])
        initiate.assert_called_once()

    def test_start_is_tenant_scoped(self):
        other_business = Business.objects.create(
            name="Other Shop",
            business_type="RETAIL",
            email="other@example.test",
            phone_number="0711111111",
        )
        other_user = User.objects.create_user(
            email="other-owner@example.test",
            password="test-password",
            role="OWNER",
            business=other_business,
        )
        self.client.force_login(other_user)

        response = self.client.post(
            reverse("sales:payhero_stk_start", kwargs={"sale_id": self.sale.pk}),
            {"phone": "0712345678"},
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(MpesaTransaction.objects.filter(provider="PAYHERO").exists())

    def test_literal_callback_secret_placeholder_is_not_accepted(self):
        with override_settings(PAYHERO_CALLBACK_SECRET=CALLBACK_SECRET_PLACEHOLDER):
            self.assertFalse(payhero_is_configured())

    @patch("sales.payhero.urllib.request.urlopen")
    def test_service_sends_payhero_payload_and_secret_callback_path(self, urlopen):
        response = Mock()
        response.status = 200
        response.read.return_value = b'{"success": true}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        urlopen.return_value = response

        result = initiate_stk_push(
            amount=100,
            phone="0712345678",
            external_reference="SB-test-reference",
        )

        self.assertTrue(result["success"])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://backend.payhero.co.ke/api/v2/payments")
        self.assertEqual(
            request.headers["Authorization"],
            "Basic " + base64.b64encode(b"test-user:test-password").decode("ascii"),
        )
        payload = json.loads(request.data)
        self.assertEqual(payload["amount"], 100)
        self.assertEqual(payload["phone_number"], "0712345678")
        self.assertEqual(payload["channel_id"], 123)
        self.assertEqual(payload["provider"], "m-pesa")
        self.assertEqual(payload["external_reference"], "SB-test-reference")
        self.assertEqual(
            payload["callback_url"],
            f"https://shop.example.test/api/payments/payhero/callback/{CALLBACK_SECRET}/",
        )

    @patch("sales.payhero.urllib.request.urlopen")
    def test_service_formats_international_phone_as_local_number(self, urlopen):
        response = Mock()
        response.status = 201
        response.read.return_value = b'{"success": true, "status": "QUEUED"}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        urlopen.return_value = response

        initiate_stk_push(
            amount=1,
            phone="+254 705 123 736",
            external_reference="SB-test-reference",
        )

        payload = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(payload["amount"], 1)
        self.assertEqual(payload["phone_number"], "0705123736")

    @patch("sales.payhero.urllib.request.urlopen")
    def test_service_preserves_safe_provider_rejection_details(self, urlopen):
        body = (
            b'{"error_code":"CHANNEL_DISABLED","message":'
            b'"Channel is disabled for 0705123736 reference SB-private-ref"}'
        )
        urlopen.side_effect = HTTPError(
            "https://backend.payhero.co.ke/api/v2/payments",
            400,
            "Bad Request",
            {},
            io.BytesIO(body),
        )

        with self.assertRaises(PayHeroError) as raised:
            initiate_stk_push(
                amount=1,
                phone="0712345678",
                external_reference="SB-private-ref",
            )

        self.assertEqual(raised.exception.provider_status, 400)
        self.assertEqual(raised.exception.result_code, "CHANNEL_DISABLED")
        self.assertIn("Channel is disabled", str(raised.exception))
        self.assertNotIn("0705123736", str(raised.exception))
        self.assertNotIn("SB-private-ref", str(raised.exception))

    def test_callback_authenticates_secret_and_applies_payment_once(self):
        transaction = MpesaTransaction.objects.create(
            business=self.business,
            sale=self.sale,
            transaction_type="STK",
            provider="PAYHERO",
            phone="254712345678",
            amount=Decimal("100.00"),
            status="pending",
            external_reference="SB-callback-test",
        )
        callback_url = reverse(
            "api:payhero_callback",
            kwargs={"callback_secret": CALLBACK_SECRET},
        )
        payload = {
            "status": True,
            "response": {
                "Amount": 100,
                "MPESA_Reference": "PAYHERO123",
                "Source": "0712345678",
                "User_Reference": transaction.external_reference,
            },
        }

        rejected = self.client.post(
            reverse("api:payhero_callback", kwargs={"callback_secret": "wrong-secret"}),
            data=json.dumps(payload),
            content_type="application/json",
        )
        accepted = self.client.post(
            callback_url,
            data=json.dumps(payload),
            content_type="application/json",
        )
        duplicate = self.client.post(
            callback_url,
            data=json.dumps(payload),
            content_type="application/json",
        )

        self.assertEqual(rejected.status_code, 404)
        self.assertEqual(accepted.json()["status"], "ok")
        self.assertEqual(duplicate.json()["status"], "ok")
        self.assertEqual(Payment.objects.filter(sale=self.sale).count(), 1)
        self.assertEqual(Payment.objects.get(sale=self.sale).mpesa_receipt, "PAYHERO123")
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).payment_status, "PAID")
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).order_status, "COMPLETED")
        self.assertEqual(
            MpesaTransaction.objects.get(pk=transaction.pk).status,
            "success",
        )

    def test_callback_completes_precounted_pos_payment_without_double_count(self):
        self.sale.customer_phone = "254712345678"
        self.sale.amount_paid = self.sale.total
        self.sale.save()
        pending_payment = Payment.objects.create(
            sale=self.sale,
            business=self.business,
            amount=self.sale.total,
            payment_method="M-PESA",
            payment_status="PENDING",
            mpesa_phone="0712345678",
            notes="Payment recorded during POS checkout.",
        )
        transaction = MpesaTransaction.objects.create(
            business=self.business,
            sale=self.sale,
            transaction_type="STK",
            provider="PAYHERO",
            phone="254712345678",
            amount=self.sale.total,
            status="pending",
            external_reference="SB-precounted-payment",
        )
        response = self.client.post(
            reverse("api:payhero_callback", kwargs={"callback_secret": CALLBACK_SECRET}),
            data=json.dumps({
                "status": True,
                "response": {
                    "Amount": str(self.sale.total),
                    "MPESA_Reference": "PAYHERO456",
                    "Source": "0712345678",
                    "User_Reference": transaction.external_reference,
                },
            }),
            content_type="application/json",
        )

        self.assertEqual(response.json()["status"], "ok")
        pending_payment.refresh_from_db()
        self.sale.refresh_from_db()
        self.assertEqual(Payment.objects.filter(sale=self.sale).count(), 1)
        self.assertEqual(pending_payment.payment_status, "COMPLETED")
        self.assertTrue(pending_payment.is_verified)
        self.assertEqual(pending_payment.mpesa_receipt, "PAYHERO456")
        self.assertEqual(self.sale.amount_paid, self.sale.total)
        self.assertEqual(self.sale.payment_status, "PAID")
        self.assertEqual(self.sale.order_status, "COMPLETED")
        self.assertEqual(
            MpesaTransaction.objects.get(pk=transaction.pk).sale_id,
            self.sale.pk,
        )

    def test_callback_verifies_unpaid_existing_pos_payment_and_counts_it_once(self):
        pending_payment = Payment.objects.create(
            sale=self.sale,
            business=self.business,
            amount=self.sale.total,
            payment_method="M-PESA",
            payment_status="PENDING",
            mpesa_phone="0712345678",
        )
        transaction = MpesaTransaction.objects.create(
            business=self.business,
            sale=self.sale,
            transaction_type="STK",
            provider="PAYHERO",
            phone="254712345678",
            amount=self.sale.total,
            status="pending",
            external_reference="SB-unpaid-pos-payment",
        )
        response = self.client.post(
            reverse("api:payhero_callback", kwargs={"callback_secret": CALLBACK_SECRET}),
            data=json.dumps({
                "status": True,
                "response": {
                    "Amount": str(self.sale.total),
                    "MPESA_Reference": "PAYHERO789",
                    "Source": "0712345678",
                    "User_Reference": transaction.external_reference,
                },
            }),
            content_type="application/json",
        )

        self.assertEqual(response.json()["status"], "ok")
        pending_payment.refresh_from_db()
        self.sale.refresh_from_db()
        self.assertEqual(Payment.objects.filter(sale=self.sale).count(), 1)
        self.assertEqual(pending_payment.payment_status, "COMPLETED")
        self.assertEqual(self.sale.amount_paid, self.sale.total)
        self.assertEqual(self.sale.order_status, "COMPLETED")

    def test_documented_failed_callback_marks_transaction_failed(self):
        transaction = MpesaTransaction.objects.create(
            business=self.business,
            sale=self.sale,
            transaction_type="STK",
            provider="PAYHERO",
            amount=Decimal("100.00"),
            status="pending",
            external_reference="SB-failed-payment",
        )
        response = self.client.post(
            reverse("api:payhero_callback", kwargs={"callback_secret": CALLBACK_SECRET}),
            data=json.dumps({
                "status": False,
                "response": {
                    "Amount": 100,
                    "MPESA_Reference": "",
                    "User_Reference": transaction.external_reference,
                },
            }),
            content_type="application/json",
        )

        self.assertEqual(response.json()["status"], "ok")
        transaction.refresh_from_db()
        self.assertEqual(transaction.status, "failed")
        self.assertFalse(Payment.objects.filter(sale=self.sale).exists())

    def test_callback_rejects_amount_mismatch_and_preserves_sale_balance(self):
        transaction = MpesaTransaction.objects.create(
            business=self.business,
            sale=self.sale,
            transaction_type="STK",
            provider="PAYHERO",
            amount=Decimal("100.00"),
            status="pending",
            external_reference="SB-wrong-amount",
        )
        response = self.client.post(
            reverse("api:payhero_callback", kwargs={"callback_secret": CALLBACK_SECRET}),
            data=json.dumps({
                "Status": "Success",
                "ExternalReference": transaction.external_reference,
                "Amount": 10,
                "MpesaReceiptNumber": "WRONGAMOUNT",
            }),
            content_type="application/json",
        )

        self.assertEqual(response.json()["status"], "ignored")
        self.assertFalse(Payment.objects.filter(sale=self.sale).exists())
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).amount_paid, Decimal("0.00"))
        self.assertEqual(
            MpesaTransaction.objects.get(pk=transaction.pk).status,
            "pending",
        )

    def test_sale_page_uses_gateway_neutral_payment_controls(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("sales:detail", kwargs={"sale_id": self.sale.pk}))

        self.assertContains(response, "Send payment request")
        self.assertContains(response, "data-start-url")
        self.assertNotContains(response, "Send with PayHero")
        self.assertNotContains(response, "Send with Daraja")
        self.assertNotContains(response, CALLBACK_SECRET)

    def test_pos_success_banner_does_not_claim_unpaid_mpesa_sale_is_complete(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["pos_success_sale_id"] = str(self.sale.pk)
        session.save()

        response = self.client.get(reverse("sales:detail", kwargs={"sale_id": self.sale.pk}))

        self.assertContains(response, "Sale recorded · payment pending")
        self.assertContains(response, "The sale will be complete after payment is confirmed.")
        self.assertNotContains(response, ">Sale complete</h1>")

    @patch(
        "sales.views.initiate_payhero_stk_push",
        side_effect=PayHeroError(
            "The payment request was not accepted. Check the phone number and try again."
        ),
    )
    def test_failed_stk_start_returns_actionable_provider_neutral_error(self, initiate):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("sales:payhero_stk_start", kwargs={"sale_id": self.sale.pk}),
            {"phone": "0712345678"},
        )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.json()["error"],
            "The payment request was not accepted. Check the phone number and try again.",
        )
        self.assertEqual(
            MpesaTransaction.objects.get(sale=self.sale).status,
            "failed",
        )
        initiate.assert_called_once()
