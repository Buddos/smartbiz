import json
import os
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserActivity
from businesses.models import Business
from customers.models import Customer
from sales.models import (
    CustomerMpesaCredit,
    MpesaBusinessSettings,
    MpesaTransaction,
    Payment,
    Sale,
)
from sales.mpesa import normalize_phone
from sales.mpesa_services import process_c2b_confirmation, process_stk_callback


class DarajaMpesaTests(TestCase):
    def setUp(self):
        self.encryption_key = "Wn9yPczQ32lbmblAYo7rIY8tGi7SmccRMLMwsZx6gME="
        self.key_patch = patch.dict(os.environ, {"MPESA_ENCRYPTION_KEY": self.encryption_key})
        self.key_patch.start()
        self.addCleanup(self.key_patch.stop)
        self.business = Business.objects.create(
            name="Daraja Test Shop",
            business_type="RETAIL",
            email="daraja@example.com",
            phone_number="0700000000",
        )
        self.user = User.objects.create_user(
            email="daraja-owner@example.com",
            password="test-password",
            role="OWNER",
            business=self.business,
        )
        self.settings = MpesaBusinessSettings.objects.create(
            business=self.business,
            shortcode="174379",
            environment="sandbox",
        )
        self.settings.set_passkey("test-passkey")
        self.settings.save(update_fields=["encrypted_passkey"])
        self.sale = Sale.objects.create(
            business=self.business,
            sale_number=f"TEST-{uuid4().hex[:8]}",
            created_by=self.user,
            payment_method="M-PESA",
            subtotal=Decimal("100.00"),
        )
        self.transaction = MpesaTransaction.objects.create(
            business=self.business,
            sale=self.sale,
            transaction_type="STK",
            phone="254712345678",
            amount=Decimal("100.00"),
            checkout_request_id=f"ws_CO_{uuid4().hex}",
            merchant_request_id=f"mr_{uuid4().hex}",
            status="pending",
        )

    def callback(self, *, amount="100", result_code="0", receipt="QWERTY12345"):
        items = [
            {"Name": "Amount", "Value": amount},
            {"Name": "MpesaReceiptNumber", "Value": receipt},
            {"Name": "PhoneNumber", "Value": 254712345678},
        ]
        return {
            "Body": {
                "stkCallback": {
                    "MerchantRequestID": self.transaction.merchant_request_id,
                    "CheckoutRequestID": self.transaction.checkout_request_id,
                    "ResultCode": result_code,
                    "ResultDesc": "The service request is processed successfully.",
                    "CallbackMetadata": {"Item": items},
                }
            }
        }

    def test_phone_normalization_accepts_local_and_country_formats(self):
        for value in ("0712345678", "0112345678", "254712345678", "+254 112345678"):
            with self.subTest(value=value):
                self.assertRegex(normalize_phone(value), r"^254[17]\d{8}$")
        with self.assertRaises(ValueError):
            normalize_phone("0201234567")

    def test_business_passkey_is_encrypted_at_rest(self):
        self.settings.refresh_from_db()

        self.assertNotIn("test-passkey", self.settings.encrypted_passkey)
        self.assertEqual(self.settings.get_passkey(), "test-passkey")

    @patch("sales.views.initiate_stk_push")
    def test_stk_start_normalizes_phone_and_starts_pending_request(self, initiate):
        self.transaction.status = "failed"
        self.transaction.save(update_fields=["status"])
        initiate.return_value = {
            "ResponseCode": "0",
            "CheckoutRequestID": "ws_CO_test_001",
            "MerchantRequestID": "mr_test_001",
            "CustomerMessage": "Request accepted.",
        }
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("sales:mpesa_stk_start", kwargs={"sale_id": self.sale.pk}),
            {"phone": "+254 712 345 678"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "pending")
        self.assertEqual(initiate.call_args.kwargs["phone"], "254712345678")
        self.assertEqual(self.sale.__class__.objects.get(pk=self.sale.pk).payment_status, "PENDING")

    def test_successful_callback_applies_payment_once_and_records_receipt(self):
        payload = self.callback()

        process_stk_callback(callback_token=self.settings.callback_token, payload=payload)
        process_stk_callback(callback_token=self.settings.callback_token, payload=payload)

        self.assertEqual(Payment.objects.filter(business=self.business).count(), 1)
        payment = Payment.objects.get(business=self.business)
        self.assertTrue(payment.is_verified)
        self.assertEqual(payment.mpesa_receipt, "QWERTY12345")
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).payment_status, "PAID")
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).order_status, "COMPLETED")
        self.assertEqual(MpesaTransaction.objects.get(pk=self.transaction.pk).status, "success")

    def test_failed_callback_does_not_settle_sale(self):
        process_stk_callback(
            callback_token=self.settings.callback_token,
            payload=self.callback(result_code="1032", receipt=""),
        )

        self.assertEqual(MpesaTransaction.objects.get(pk=self.transaction.pk).status, "failed")
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).amount_paid, 0)
        self.assertFalse(Payment.objects.filter(sale=self.sale).exists())

    def test_wrong_amount_does_not_settle_sale(self):
        process_stk_callback(
            callback_token=self.settings.callback_token,
            payload=self.callback(amount="99"),
        )

        record = MpesaTransaction.objects.get(pk=self.transaction.pk)
        self.assertEqual(record.status, "failed")
        self.assertIn("amount did not match", record.result_description)
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).amount_paid, 0)

    def test_callback_token_cannot_settle_another_business_request(self):
        other_business = Business.objects.create(
            name="Other Daraja Shop",
            business_type="RETAIL",
            email="other-daraja@example.com",
            phone_number="0700000001",
        )
        other_settings = MpesaBusinessSettings.objects.create(
            business=other_business, shortcode="123456"
        )

        process_stk_callback(
            callback_token=other_settings.callback_token,
            payload=self.callback(),
        )

        self.assertEqual(MpesaTransaction.objects.get(pk=self.transaction.pk).status, "pending")
        self.assertFalse(Payment.objects.filter(sale=self.sale).exists())

    def test_cashier_can_stop_waiting_without_settling_sale(self):
        self.client.force_login(self.user)

        response = self.client.post(reverse(
            "sales:mpesa_stk_cancel",
            kwargs={"transaction_id": self.transaction.pk},
        ))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "cancelled")
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).amount_paid, 0)

    def test_pending_request_times_out_after_ninety_seconds(self):
        MpesaTransaction.objects.filter(pk=self.transaction.pk).update(
            created_at=timezone.now() - timezone.timedelta(seconds=91)
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse(
            "sales:mpesa_stk_status",
            kwargs={"transaction_id": self.transaction.pk},
        ))

        self.assertEqual(response.json()["status"], "timeout")
        self.assertEqual(Sale.objects.get(pk=self.sale.pk).payment_status, "PENDING")

    def test_c2b_confirmation_is_saved_as_unmatched_and_duplicate_is_ignored(self):
        payload = {
            "TransID": "C2B123456",
            "TransAmount": "45.00",
            "MSISDN": "254712345678",
            "BillRefNumber": "WALKIN",
        }

        process_c2b_confirmation(callback_token=self.settings.callback_token, payload=payload)
        process_c2b_confirmation(callback_token=self.settings.callback_token, payload=payload)

        self.assertEqual(MpesaTransaction.objects.filter(
            business=self.business, transaction_type="C2B", mpesa_receipt="C2B123456",
        ).count(), 1)
        self.assertEqual(Payment.objects.count(), 0)

    def test_unmatched_c2b_can_be_allocated_to_customer_credit(self):
        customer = Customer.objects.create(business=self.business, name="C2B Customer")
        payload = {
            "TransID": "C2BCREDIT01",
            "TransAmount": "45.00",
            "MSISDN": "254712345678",
        }
        process_c2b_confirmation(callback_token=self.settings.callback_token, payload=payload)
        payment = MpesaTransaction.objects.get(mpesa_receipt="C2BCREDIT01")
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("sales:mpesa_attach_unmatched", kwargs={"transaction_id": payment.pk}),
            {"target_type": "customer", "target_id": str(customer.pk)},
        )

        self.assertRedirects(response, reverse("sales:mpesa_unmatched"))
        credit = CustomerMpesaCredit.objects.get(transaction=payment)
        self.assertEqual(credit.customer, customer)

    def test_public_callback_accepts_post_and_rejects_get(self):
        callback_url = reverse(
            "sales:mpesa_stk_callback",
            kwargs={"callback_token": self.settings.callback_token},
        )

        self.assertEqual(self.client.get(callback_url).status_code, 405)
        response = self.client.post(
            callback_url,
            data=json.dumps(self.callback()),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["ResultCode"], 0)

    def test_manual_receipt_reuse_is_rejected(self):
        Payment.objects.create(
            sale=self.sale,
            business=self.business,
            amount=Decimal("1.00"),
            payment_method="M-PESA",
            payment_status="PENDING",
            mpesa_receipt="USED123",
            reference_number="USED123",
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("sales:payment", kwargs={"sale_id": self.sale.pk}),
            {
                "amount": "10",
                "payment_method": "M-PESA",
                "mpesa_phone": "0712345678",
                "reference_number": "USED123",
                "notes": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already been used")
        self.assertEqual(Payment.objects.filter(business=self.business, mpesa_receipt="USED123").count(), 1)

    def test_manual_override_requires_manager_and_writes_audit_log(self):
        self.sale.metadata = {
            "transaction_code": "MANUAL123",
            "manual_mpesa_status": "unverified",
        }
        self.sale.save(update_fields=["metadata"])
        self.client.force_login(self.user)

        response = self.client.post(reverse(
            "sales:mpesa_approve_manual_sale",
            kwargs={"sale_id": self.sale.pk},
        ))

        self.assertEqual(response.status_code, 200)
        payment = Payment.objects.get(sale=self.sale)
        self.assertTrue(payment.is_verified)
        self.assertEqual(payment.verification_source, "MANUAL_OVERRIDE")
        self.assertTrue(UserActivity.objects.filter(
            model_name="Manual M-Pesa Override",
            object_id=str(payment.pk),
            user=self.user,
        ).exists())
