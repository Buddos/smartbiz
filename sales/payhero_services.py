import logging
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from realtime.events import queue_business_event
from .models import MpesaTransaction, Payment, Sale
from .mpesa import normalize_phone

logger = logging.getLogger(__name__)


def _matching_pending_payment(record, sale):
    candidates = list(Payment.objects.select_for_update().filter(
        business=record.business,
        sale=sale,
        payment_method="M-PESA",
        payment_status="PENDING",
        amount=record.amount,
        mpesa_receipt="",
        reference_number="",
    ))
    referenced = [
        payment for payment in candidates
        if isinstance(payment.metadata, dict)
        and payment.metadata.get("external_reference") == record.external_reference
    ]
    if len(referenced) == 1:
        return referenced[0]
    if referenced:
        return None

    matches = []
    for payment in candidates:
        if not record.phone:
            continue
        payment_phone = payment.mpesa_phone or sale.customer_phone
        if not payment_phone:
            continue
        try:
            if normalize_phone(payment_phone) != normalize_phone(record.phone):
                continue
        except ValueError:
            continue
        age_seconds = (record.created_at - payment.created_at).total_seconds()
        if -60 <= age_seconds <= 3600:
            matches.append(payment)
    return matches[0] if len(matches) == 1 else None


@transaction.atomic
def _apply_payhero_callback(payload):
    details = payload.get("response")
    if not isinstance(details, dict):
        details = {}

    external_reference = str(
        payload.get("ExternalReference")
        or payload.get("external_reference")
        or details.get("User_Reference")
        or details.get("ExternalReference")
        or ""
    ).strip()
    if not external_reference or len(external_reference) > 100:
        logger.warning("PayHero callback did not include an external reference.")
        return "ignored"

    record = MpesaTransaction.objects.select_for_update().select_related(
        "business"
    ).filter(
        provider="PAYHERO",
        transaction_type="STK",
        external_reference=external_reference,
    ).first()
    if not record:
        logger.warning("PayHero callback did not match a local STK request.")
        return "ignored"
    if record.status == "success":
        return "duplicate"

    raw_status = payload.get("status")
    if raw_status is None or raw_status == "":
        raw_status = payload.get("Status", "")
    if isinstance(raw_status, bool):
        status = "success" if raw_status else "failed"
    else:
        status = str(raw_status).strip().lower()
    if status in {"failed", "failure"}:
        record.status = "failed"
        record.result_description = str(
            payload.get("Description")
            or payload.get("Message")
            or details.get("Description")
            or details.get("Message")
            or "PayHero payment failed."
        )[:1000]
        record.raw_callback = payload
        record.save(update_fields=[
            "status", "result_description", "raw_callback", "updated_at",
        ])
        queue_business_event(record.business_id, "mpesa_transaction", "UPDATE", record.pk)
        return "failed"
    if status not in {"success", "successful"}:
        logger.warning("PayHero callback had an unrecognized payment status.")
        return "ignored"

    callback_amount_value = payload.get("Amount")
    if callback_amount_value is None:
        callback_amount_value = payload.get("amount")
    if callback_amount_value is None:
        callback_amount_value = details.get("Amount")
    try:
        callback_amount = Decimal(str(callback_amount_value))
    except (InvalidOperation, TypeError, ValueError):
        callback_amount = None
    receipt = str(
        payload.get("MpesaReceiptNumber")
        or payload.get("mpesa_receipt")
        or details.get("MPESA_Reference")
        or details.get("MpesaReceiptNumber")
        or ""
    ).strip().upper()
    if callback_amount != record.amount or not receipt or len(receipt) > 50:
        record.result_description = (
            "PayHero callback amount or receipt did not match the pending payment."
        )
        record.raw_callback = payload
        record.save(update_fields=["result_description", "raw_callback", "updated_at"])
        logger.warning("PayHero callback failed amount or receipt validation.")
        return "rejected"

    if Payment.objects.filter(
        business=record.business, mpesa_receipt=receipt
    ).exists() or MpesaTransaction.objects.filter(
        business=record.business, mpesa_receipt=receipt
    ).exclude(pk=record.pk).exists():
        record.status = "failed"
        record.result_description = "PayHero receipt has already been used by this business."
        record.raw_callback = payload
        record.save(update_fields=[
            "status", "result_description", "raw_callback", "updated_at",
        ])
        logger.warning("PayHero callback used a duplicate M-Pesa receipt.")
        return "rejected"

    record.status = "success"
    record.mpesa_receipt = receipt
    record.result_code = "0"
    record.result_description = "Payment verified by PayHero callback."
    record.raw_callback = payload
    phone_value = (
        payload.get("PhoneNumber")
        or payload.get("phone_number")
        or details.get("Source")
    )
    if phone_value:
        try:
            record.phone = normalize_phone(phone_value)
        except ValueError:
            logger.warning("PayHero callback included an invalid phone number.")
    record.save(update_fields=[
        "status", "mpesa_receipt", "result_code", "result_description",
        "raw_callback", "phone", "updated_at",
    ])

    sale = Sale.objects.select_for_update().filter(
        pk=record.sale_id,
        business=record.business,
    ).first()
    pending_payment = _matching_pending_payment(record, sale) if sale else None
    can_apply_to_balance = bool(
        sale and sale.total - sale.amount_paid >= record.amount
    )
    verified_total = Decimal("0")
    if sale:
        verified_total = Payment.objects.filter(
            sale=sale,
            payment_status="COMPLETED",
            is_verified=True,
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
    previously_counted = bool(
        pending_payment
        and sale.amount_paid - verified_total >= pending_payment.amount
    )
    if sale and (
        (pending_payment and (previously_counted or can_apply_to_balance))
        or (not pending_payment and can_apply_to_balance)
    ):
        if pending_payment:
            pending_payment.payment_status = "COMPLETED"
            pending_payment.is_verified = True
            pending_payment.verification_source = "PAYHERO"
            pending_payment.mpesa_phone = record.phone or pending_payment.mpesa_phone
            pending_payment.mpesa_receipt = receipt
            pending_payment.reference_number = receipt
            pending_payment.payment_date = timezone.now()
            pending_payment.notes = (
                f"{pending_payment.notes.rstrip()} Verified by payment callback."
                if pending_payment.notes
                else "Verified by payment callback."
            )
            metadata = pending_payment.metadata if isinstance(pending_payment.metadata, dict) else {}
            pending_payment.metadata = {
                **metadata,
                "provider": "PAYHERO",
                "external_reference": record.external_reference,
                "mpesa_transaction_id": str(record.pk),
            }
            pending_payment.save(update_fields=[
                "payment_status", "is_verified", "verification_source",
                "mpesa_phone", "mpesa_receipt", "reference_number",
                "payment_date", "notes", "metadata", "updated_at",
            ])
        else:
            Payment.objects.create(
                sale=sale,
                business=record.business,
                amount=record.amount,
                payment_method="M-PESA",
                payment_status="COMPLETED",
                mpesa_phone=record.phone,
                mpesa_receipt=receipt,
                reference_number=receipt,
                receipt_number=sale.sale_number,
                notes="Verified by PayHero callback.",
                payment_date=timezone.now(),
                is_verified=True,
                verification_source="PAYHERO",
                metadata={
                    "provider": "PAYHERO",
                    "external_reference": record.external_reference,
                    "mpesa_transaction_id": str(record.pk),
                },
            )
        if not previously_counted:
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
            "Payment was verified but could not be applied to the sale; "
            "reconcile it from unmatched M-Pesa payments."
        )
        record.customer = sale.customer if sale else None
        record.sale = None
        record.save(update_fields=["sale", "customer", "result_description", "updated_at"])
    queue_business_event(record.business_id, "mpesa_transaction", "UPDATE", record.pk)
    return "applied"


def process_payhero_callback(payload):
    try:
        return _apply_payhero_callback(payload)
    except IntegrityError:
        logger.exception("Could not safely apply the PayHero callback.")
        return "rejected"
