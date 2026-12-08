import json
import logging
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from realtime.events import queue_business_event
from .models import MpesaTransaction, Payment, Sale

logger = logging.getLogger(__name__)


def _callback_metadata(callback):
    callback_data = callback.get("Body", {}).get("stkCallback", {})
    metadata = callback_data.get("CallbackMetadata", {}).get("Item", [])
    return callback_data, {
        item.get("Name"): item.get("Value")
        for item in metadata
        if isinstance(item, dict) and item.get("Name")
    }


@transaction.atomic
def process_stk_callback(*, callback_token, payload):
    checkout_id = ""
    try:
        callback, metadata = _callback_metadata(payload)
        checkout_id = str(callback.get("CheckoutRequestID", ""))
        record = MpesaTransaction.objects.select_for_update().select_related(
            "business", "sale"
        ).filter(
            checkout_request_id=checkout_id,
            transaction_type="STK",
            business__mpesa_settings__callback_token=callback_token,
        ).first()
        if not record:
            logger.warning("Daraja STK callback did not match a registered request.")
            return
        if record.status == "success":
            return
        record.raw_callback = payload
        record.result_code = str(callback.get("ResultCode", ""))[:20]
        record.result_description = str(callback.get("ResultDesc", ""))[:1000]
        if record.result_code != "0":
            record.status = "failed"
            record.save(update_fields=[
                "status", "raw_callback", "result_code", "result_description", "updated_at",
            ])
            queue_business_event(record.business_id, "mpesa_transaction", "UPDATE", record.pk)
            return

        try:
            callback_amount = Decimal(str(metadata.get("Amount")))
        except (InvalidOperation, TypeError, ValueError):
            callback_amount = None
        if callback_amount != record.amount:
            record.status = "failed"
            record.result_description = "Safaricom callback amount did not match the requested amount."
            record.save(update_fields=[
                "status", "raw_callback", "result_code", "result_description", "updated_at",
            ])
            queue_business_event(record.business_id, "mpesa_transaction", "UPDATE", record.pk)
            return

        receipt = str(metadata.get("MpesaReceiptNumber", "")).strip().upper()
        if not receipt or Payment.objects.filter(
            business=record.business, mpesa_receipt=receipt
        ).exists() or MpesaTransaction.objects.filter(
            business=record.business, mpesa_receipt=receipt
        ).exclude(pk=record.pk).exists():
            record.status = "failed"
            record.result_description = "Receipt is missing or has already been used by this business."
            record.save(update_fields=[
                "status", "raw_callback", "result_code", "result_description", "updated_at",
            ])
            queue_business_event(record.business_id, "mpesa_transaction", "UPDATE", record.pk)
            return

        record.status = "success"
        record.mpesa_receipt = receipt
        phone_value = metadata.get("PhoneNumber")
        if phone_value:
            record.phone = str(phone_value)[:12]
        record.save(update_fields=[
            "status", "raw_callback", "result_code", "result_description",
            "mpesa_receipt", "phone", "updated_at",
        ])

        sale = Sale.objects.select_for_update().filter(
            pk=record.sale_id, business=record.business
        ).first()
        if sale and sale.total - sale.amount_paid >= record.amount:
            Payment.objects.create(
                sale=sale,
                business=record.business,
                amount=record.amount,
                payment_method="M-PESA",
                payment_status="COMPLETED",
                mpesa_transaction_id=record.checkout_request_id,
                mpesa_phone=record.phone,
                mpesa_receipt=receipt,
                reference_number=receipt,
                receipt_number=sale.sale_number,
                notes="Verified by Safaricom Daraja STK callback.",
                payment_date=timezone.now(),
                is_verified=True,
                verification_source="DARAJA",
                metadata={"mpesa_transaction_id": str(record.pk)},
            )
            sale.amount_paid += record.amount
            sale.payment_method = "M-PESA"
            if sale.amount_paid >= sale.total:
                sale.order_status = "COMPLETED"
            sale.save(update_fields=[
                "amount_paid", "payment_method", "payment_status", "balance_due",
                "total", "order_status", "updated_at",
            ])
        else:
            record.result_description = (
                "Payment received and verified, but could not be applied automatically; "
                "reconcile it from unmatched M-Pesa payments."
            )
            record.customer = sale.customer if sale else None
            record.sale = None
            record.save(update_fields=["sale", "customer", "result_description", "updated_at"])
        queue_business_event(record.business_id, "mpesa_transaction", "UPDATE", record.pk)
    except IntegrityError:
        logger.exception("Could not safely apply the Daraja STK callback %s.", checkout_id)


@transaction.atomic
def process_c2b_confirmation(*, callback_token, payload):
    from .models import MpesaBusinessSettings

    configuration = MpesaBusinessSettings.objects.select_related("business").filter(
        callback_token=callback_token
    ).first()
    if not configuration:
        logger.warning("C2B confirmation used an unknown callback token.")
        return
    receipt = str(payload.get("TransID", "")).strip().upper()
    if not receipt:
        return
    if MpesaTransaction.objects.filter(
        business=configuration.business, mpesa_receipt=receipt
    ).exists() or Payment.objects.filter(
        business=configuration.business, mpesa_receipt=receipt
    ).exists():
        return
    try:
        amount = Decimal(str(payload.get("TransAmount")))
    except (InvalidOperation, TypeError, ValueError):
        logger.warning("C2B callback had an invalid amount for receipt %s.", receipt)
        return
    if amount <= 0:
        logger.warning("C2B callback had a non-positive amount for receipt %s.", receipt)
        return
    phone = "".join(character for character in str(payload.get("MSISDN", "")) if character.isdigit())
    if len(phone) > 12:
        phone = phone[-12:]
    try:
        record = MpesaTransaction.objects.create(
            business=configuration.business,
            transaction_type="C2B",
            phone=phone,
            amount=amount,
            status="success",
            mpesa_receipt=receipt,
            result_code="0",
            result_description="Received through Daraja C2B confirmation.",
            raw_callback=payload,
        )
    except IntegrityError:
        return
    queue_business_event(record.business_id, "mpesa_transaction", "CREATE", record.pk)
