import base64
import http.client
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

from .mpesa import normalize_phone

PAYHERO_API_URL = "https://backend.payhero.co.ke/api/v2/payments"
MAX_RESPONSE_BYTES = 64_000
CALLBACK_SECRET_PLACEHOLDER = "generate-with-python-secrets-token_urlsafe-24"


class PayHeroError(Exception):
    def __init__(self, message, *, outcome_uncertain=False):
        super().__init__(message)
        self.outcome_uncertain = outcome_uncertain


def payhero_is_configured():
    callback_secret = settings.PAYHERO_CALLBACK_SECRET
    if not all((
        settings.PAYHERO_API_USERNAME,
        settings.PAYHERO_API_PASSWORD,
        settings.PAYHERO_CHANNEL_ID,
        settings.PAYHERO_CALLBACK_URL,
        len(callback_secret) >= 32,
        callback_secret != CALLBACK_SECRET_PLACEHOLDER,
    )):
        return False
    try:
        if int(settings.PAYHERO_CHANNEL_ID) <= 0:
            return False
        _callback_url()
    except (TypeError, ValueError, PayHeroError):
        return False
    return True


def callback_secret_matches(provided_secret):
    expected_secret = settings.PAYHERO_CALLBACK_SECRET
    return (
        len(expected_secret) >= 32
        and expected_secret != CALLBACK_SECRET_PLACEHOLDER
        and secrets.compare_digest(
            expected_secret.encode("utf-8"),
            str(provided_secret).encode("utf-8"),
        )
    )


def _callback_url():
    configured_url = settings.PAYHERO_CALLBACK_URL
    secret = settings.PAYHERO_CALLBACK_SECRET
    parsed = urllib.parse.urlsplit(configured_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise PayHeroError("Configure PAYHERO_CALLBACK_URL as an HTTPS callback URL.")

    path = parsed.path.rstrip("/")
    last_segment = path.rsplit("/", 1)[-1]
    if secrets.compare_digest(last_segment.encode("utf-8"), secret.encode("utf-8")):
        callback_path = path
    elif last_segment.lower() == "callback":
        callback_path = f"{path}/{urllib.parse.quote(secret, safe='')}"
    else:
        raise PayHeroError(
            "PAYHERO_CALLBACK_URL must end in /callback/ or the configured callback secret."
        )

    return urllib.parse.urlunsplit((
        parsed.scheme,
        parsed.netloc,
        f"{callback_path}/",
        "",
        "",
    ))


def initiate_stk_push(*, amount, phone, external_reference):
    if not payhero_is_configured():
        raise PayHeroError("Automatic payment requests are not configured. Contact your business administrator.")
    try:
        channel_id = int(settings.PAYHERO_CHANNEL_ID)
    except (TypeError, ValueError) as error:
        raise PayHeroError("PAYHERO_CHANNEL_ID must be a number.") from error
    try:
        normalized_phone = normalize_phone(phone)
    except ValueError as error:
        raise PayHeroError(str(error)) from error
    payhero_phone = f"0{normalized_phone[3:]}"
    if isinstance(amount, bool) or int(amount) <= 0:
        raise PayHeroError("The payment amount must be a positive whole number of Kenyan shillings.")
    if not external_reference or len(external_reference) > 100:
        raise PayHeroError("A valid payment reference is required.")

    credentials = f"{settings.PAYHERO_API_USERNAME}:{settings.PAYHERO_API_PASSWORD}"
    basic_token = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
    body = {
        "amount": int(amount),
        "phone_number": payhero_phone,
        "channel_id": channel_id,
        "provider": "m-pesa",
        "external_reference": external_reference,
        "callback_url": _callback_url(),
    }
    request = urllib.request.Request(
        PAYHERO_API_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Basic {basic_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            if response.status < 200 or response.status >= 300:
                raise PayHeroError(
                    "The payment request was not accepted. Check the phone number and try again.",
                    outcome_uncertain=response.status >= 500,
                )
            response_body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise PayHeroError(
            "The payment request was not accepted. Check the phone number and try again.",
            outcome_uncertain=error.code >= 500,
        ) from error
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
        raise PayHeroError(
            "We could not confirm whether the payment request was sent. Check the customer's phone before retrying.",
            outcome_uncertain=True,
        ) from error

    if len(response_body) > MAX_RESPONSE_BYTES:
        raise PayHeroError(
            "We could not confirm whether the payment request was sent. Check the customer's phone before retrying.",
            outcome_uncertain=True,
        )
    try:
        payload = json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PayHeroError(
            "We could not confirm whether the payment request was sent. Check the customer's phone before retrying.",
            outcome_uncertain=True,
        ) from error
    if not isinstance(payload, dict):
        raise PayHeroError(
            "We could not confirm whether the payment request was sent. Check the customer's phone before retrying.",
            outcome_uncertain=True,
        )
    if payload.get("success") is False or str(payload.get("status", "")).lower() in {
        "failed", "error", "rejected",
    }:
        raise PayHeroError("The payment request was not accepted. Check the phone number and try again.")
    return payload
