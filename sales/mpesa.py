import base64
import json
import logging
import os
import re
import urllib.error
import urllib.request
from decimal import Decimal

from cryptography.fernet import Fernet, InvalidToken
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

KENYAN_PHONE_RE = re.compile(r"^(?:254)?([17]\d{8})$")


class DarajaError(Exception):
    pass


def normalize_phone(value):
    digits = re.sub(r"[\s()+.-]", "", str(value or ""))
    if digits.startswith("0"):
        digits = digits[1:]
    match = KENYAN_PHONE_RE.fullmatch(digits)
    if not match:
        raise ValueError("Enter a Kenyan mobile number starting 07, 01, or +254.")
    return f"254{match.group(1)}"


def _fernet():
    key = os.environ.get("MPESA_ENCRYPTION_KEY", "").strip()
    if not key:
        raise DarajaError("MPESA_ENCRYPTION_KEY is not configured.")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as error:
        raise DarajaError("MPESA_ENCRYPTION_KEY must be a valid Fernet key.") from error


def encrypt_passkey(value):
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_passkey(ciphertext):
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeEncodeError) as error:
        raise DarajaError("Stored M-Pesa passkey cannot be decrypted; check MPESA_ENCRYPTION_KEY.") from error


def _environment(settings_obj):
    if settings_obj.environment == "production":
        return "https://api.safaricom.co.ke"
    return "https://sandbox.safaricom.co.ke"


def _request(url, *, method="GET", data=None, headers=None, timeout=20):
    request = urllib.request.Request(
        url,
        data=data,
        headers=headers or {},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_body = response.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError) as error:
        raise DarajaError("Could not reach Safaricom Daraja. Check the connection and try again.") from error
    try:
        payload = json.loads(response_body)
    except json.JSONDecodeError as error:
        raise DarajaError("Safaricom returned an unreadable response.") from error
    if not isinstance(payload, dict):
        raise DarajaError("Safaricom returned an invalid response.")
    return payload


def access_token(environment):
    consumer_key = os.environ.get("MPESA_CONSUMER_KEY", "").strip()
    consumer_secret = os.environ.get("MPESA_CONSUMER_SECRET", "").strip()
    if not consumer_key or not consumer_secret:
        raise DarajaError("Daraja consumer credentials are not configured on the server.")
    cache_key = f"daraja-token:{environment}:{consumer_key[:8]}"
    cached = cache.get(cache_key)
    if cached:
        return cached
    root = "https://api.safaricom.co.ke" if environment == "production" else "https://sandbox.safaricom.co.ke"
    basic = base64.b64encode(f"{consumer_key}:{consumer_secret}".encode("utf-8")).decode("ascii")
    response = _request(
        f"{root}/oauth/v1/generate?grant_type=client_credentials",
        headers={"Authorization": f"Basic {basic}", "Accept": "application/json"},
    )
    token = response.get("access_token")
    if not token:
        raise DarajaError("Daraja did not return an access token.")
    cache.set(cache_key, token, timeout=3000)
    return token


def callback_url(request, callback_token, endpoint):
    configured_base = os.environ.get("MPESA_CALLBACK_BASE_URL", "").strip().rstrip("/")
    if configured_base:
        base = configured_base
    else:
        base = request.build_absolute_uri("/").rstrip("/")
    if not base.lower().startswith("https://"):
        raise DarajaError("Configure MPESA_CALLBACK_BASE_URL with the public HTTPS site URL.")
    return f"{base}/sales/mpesa/callback/{callback_token}/{endpoint}/"


def daraja_json(settings_obj, path, body):
    token = access_token(settings_obj.environment)
    return _request(
        f"{_environment(settings_obj)}{path}",
        method="POST",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )


def test_connection(settings_obj):
    access_token(settings_obj.environment)
    return True


def initiate_stk_push(*, settings_obj, request, transaction, phone):
    passkey = settings_obj.get_passkey()
    if not settings_obj.shortcode or not passkey:
        raise DarajaError("Complete the M-Pesa shortcode and passkey settings first.")
    timestamp = timezone.localtime().strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(
        f"{settings_obj.shortcode}{passkey}{timestamp}".encode("utf-8")
    ).decode("ascii")
    transaction_type = (
        "CustomerBuyGoodsOnline"
        if settings_obj.shortcode_type == "TILL"
        else "CustomerPayBillOnline"
    )
    payload = {
        "BusinessShortCode": settings_obj.shortcode,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": transaction_type,
        "Amount": int(Decimal(transaction.amount)),
        "PartyA": phone,
        "PartyB": settings_obj.shortcode,
        "PhoneNumber": phone,
        "CallBackURL": callback_url(request, settings_obj.callback_token, "stk"),
        "AccountReference": transaction.sale.sale_number[:12],
        "TransactionDesc": f"Sale {transaction.sale.sale_number}"[:20],
    }
    return daraja_json(settings_obj, "/mpesa/stkpush/v1/processrequest", payload)


def register_c2b_urls(*, settings_obj, request):
    payload = {
        "ShortCode": settings_obj.shortcode,
        "ResponseType": "Completed",
        "ConfirmationURL": callback_url(request, settings_obj.callback_token, "confirmation"),
        "ValidationURL": callback_url(request, settings_obj.callback_token, "validation"),
    }
    return daraja_json(settings_obj, "/mpesa/c2b/v1/registerurl", payload)
