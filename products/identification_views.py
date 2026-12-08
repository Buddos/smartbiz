import base64
import csv
import hashlib
import io
import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from PIL import Image, UnidentifiedImageError

from accounts.decorators import business_required, role_required
from accounts.models import UserActivity
from ai_engine.assistant_tools import ModelUnavailable, identify_product_from_image
from businesses.models import BusinessSettings

from .barcodes import barcode_lookup_values, canonical_gtin
from .identification import (
    VisionIdentificationError,
    business_directory_key,
    fuzzy_product_suggestions,
    identify_gtin,
    normalize_product_name,
    remove_business_directory_contributions,
)
from .models import (
    Product,
    ProductDirectoryContribution,
    ProductDirectoryEntry,
    ProductIdentificationUsage,
)


logger = logging.getLogger(__name__)
IDENTIFY_RATE_LIMIT = 120
PHOTO_RATE_LIMIT = 10
RATE_WINDOW_SECONDS = 60
MAX_PHOTO_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_PHOTO_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_PHOTO_PIXELS = 40_000_000
VISION_FIELDS = ("printed_digits", "brand", "name", "size", "unit", "category")
VISION_RESULT_TTL = 24 * 60 * 60


def _private_json(data, status=200):
    response = JsonResponse(data, status=status)
    response["Cache-Control"] = "private, no-store"
    response["Vary"] = "Cookie"
    return response


def _rate_limited(key, limit):
    if cache.add(key, 1, timeout=RATE_WINDOW_SECONDS):
        return False
    try:
        return cache.incr(key) > limit
    except ValueError:
        cache.add(key, 1, timeout=RATE_WINDOW_SECONDS)
        return False


def _rate_key(action, request):
    return f"product-identification-rate:{action}:{request.user.business_id}:{request.user.pk}"


@login_required
@business_required
@require_GET
def identify_product_view(request):
    if not request.user.business_id:
        return _private_json({"error": "A business workspace is required."}, 403)
    if _rate_limited(_rate_key("lookup", request), IDENTIFY_RATE_LIMIT):
        return _private_json({"error": "Too many identification requests. Try again shortly."}, 429)

    raw_gtin = request.GET.get("gtin", "").strip()
    canonical = canonical_gtin(raw_gtin)
    if not canonical:
        return _private_json({"error": "Enter a valid EAN/UPC/GTIN barcode."}, 400)
    result = identify_gtin(request.user.business, raw_gtin)
    return _private_json(result)


def _compress_photo(upload):
    if upload.size > MAX_PHOTO_UPLOAD_BYTES:
        raise VisionIdentificationError("The photo must be smaller than 8 MB.")
    try:
        with Image.open(upload) as source:
            if source.format not in {"JPEG", "PNG", "WEBP"}:
                raise VisionIdentificationError("Choose a JPEG, PNG, or WebP product photo.")
            if getattr(source, "is_animated", False):
                raise VisionIdentificationError("Animated images are not supported.")
            if source.width * source.height > MAX_PHOTO_PIXELS:
                raise VisionIdentificationError("The image dimensions are too large.")
            source.verify()
        upload.seek(0)
        with Image.open(upload) as source:
            source.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
            image = source.convert("RGB")
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=82, optimize=True)
    except VisionIdentificationError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise VisionIdentificationError("This image is too large to process safely.") from error
    except (OSError, UnidentifiedImageError) as error:
        raise VisionIdentificationError("The uploaded file is not a readable product photo.") from error

    compressed = output.getvalue()
    if len(compressed) > MAX_PHOTO_OUTPUT_BYTES:
        raise VisionIdentificationError("The compressed photo is too large. Try a smaller image.")
    return compressed


def _reserve_vision_usage(business, image_bytes):
    today = timezone.localdate()
    with transaction.atomic():
        business_settings, _ = BusinessSettings.objects.select_for_update().get_or_create(
            business=business,
        )
        usage, _ = ProductIdentificationUsage.objects.get_or_create(
            business=business,
            usage_date=today,
        )
        usage = ProductIdentificationUsage.objects.select_for_update().get(pk=usage.pk)
        limit = business_settings.product_identification_photo_daily_limit
        if usage.vision_calls >= limit:
            return False
        usage.vision_calls += 1
        usage.image_bytes += image_bytes
        usage.save(update_fields=["vision_calls", "image_bytes"])
    return True


def _add_model_usage(business, model_usage):
    input_tokens = model_usage.get("prompt_tokens", 0)
    output_tokens = model_usage.get("completion_tokens", 0)
    if not isinstance(input_tokens, int) or input_tokens < 0:
        input_tokens = 0
    if not isinstance(output_tokens, int) or output_tokens < 0:
        output_tokens = 0
    ProductIdentificationUsage.objects.filter(
        business=business,
        usage_date=timezone.localdate(),
    ).update(
        input_tokens=F("input_tokens") + input_tokens,
        output_tokens=F("output_tokens") + output_tokens,
    )


def _parse_vision_response(message):
    content = message.get("content")
    if not isinstance(content, str):
        raise VisionIdentificationError("The product photo could not be read.")
    try:
        data = json.loads(content)
    except json.JSONDecodeError as error:
        raise VisionIdentificationError("The product photo could not be read.") from error
    if not isinstance(data, dict):
        raise VisionIdentificationError("The product photo could not be read.")

    fields = {}
    for key in VISION_FIELDS:
        raw = data.get(key, {})
        if isinstance(raw, str):
            raw = {"value": raw, "confidence": 0}
        if not isinstance(raw, dict):
            raise VisionIdentificationError("The vision model returned invalid product details.")
        value = raw.get("value", "")
        confidence = raw.get("confidence", 0)
        if not isinstance(value, str) or not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
            raise VisionIdentificationError("The vision model returned invalid product details.")
        fields[key] = {
            "value": value.strip()[:200],
            "confidence": round(max(0.0, min(1.0, float(confidence))), 3),
        }

    printed_digits = fields["printed_digits"]["value"]
    valid_gtin = canonical_gtin(printed_digits) if printed_digits.isdigit() else None
    fields["verified_gtin"] = valid_gtin
    if not valid_gtin:
        fields["printed_digits"]["value"] = ""
    return fields


@login_required
@business_required
@require_POST
def identify_product_photo_view(request):
    if not request.user.business_id:
        return _private_json({"error": "A business workspace is required."}, 403)
    if not (
        request.user.has_permission("record_sales")
        or request.user.has_permission("manage_products")
    ):
        return _private_json({"error": "You do not have permission to identify products."}, 403)
    if _rate_limited(_rate_key("photo", request), PHOTO_RATE_LIMIT):
        return _private_json({"error": "Too many photo requests. Try again shortly."}, 429)
    if not getattr(settings, "PRODUCT_IDENTIFICATION_VISION_ENABLED", False):
        return _private_json({"error": "Photo identification is not enabled."}, 503)

    upload = request.FILES.get("photo")
    if upload is None:
        return _private_json({"error": "Upload one product photo."}, 400)
    try:
        compressed = _compress_photo(upload)
    except VisionIdentificationError as error:
        return _private_json({"error": str(error)}, 400)

    image_hash = hashlib.sha256(compressed).hexdigest()
    result_key = f"product-identification:vision:v1:{image_hash}"
    fields = cache.get(result_key)
    model_usage = {}
    if fields is None:
        if not _reserve_vision_usage(request.user.business, len(compressed)):
            return _private_json({
                "error": "This shop has reached today's photo-identification limit.",
                "daily_limit": True,
            }, 429)
        encoded = base64.b64encode(compressed).decode("ascii")
        try:
            model_message = identify_product_from_image(encoded)
            model_usage = model_message.get("_usage", {})
            fields = _parse_vision_response(model_message)
        except ModelUnavailable as error:
            logger.info("Local product vision model unavailable: %s", error)
            return _private_json({"error": "Photo identification is temporarily unavailable."}, 503)
        except VisionIdentificationError as error:
            return _private_json({
                "status": "unknown",
                "reason": "unreadable_image",
                "message": "The package details could not be read. Try another photo or type the barcode.",
                "suggestions": [],
            })
        except Exception:
            logger.exception("Unexpected product vision identification failure.")
            return _private_json({"error": "Photo identification failed. Try again or enter the barcode."}, 503)
        _add_model_usage(request.user.business, model_usage)
        cache.set(result_key, fields, VISION_RESULT_TTL)

    verified_gtin = fields.get("verified_gtin")
    if verified_gtin:
        result = identify_gtin(request.user.business, verified_gtin)
        result["vision"] = fields
        if result["status"] == "unknown":
            result["suggestions"] = fuzzy_product_suggestions(request.user.business, fields)
        return _private_json(result)

    suggestions = fuzzy_product_suggestions(request.user.business, fields)
    return _private_json({
        "status": "unknown",
        "reason": "no_verified_barcode",
        "message": (
            "No valid barcode digits could be verified. These are possible matches, "
            "not confirmed products."
        ),
        "vision": fields,
        "suggestions": suggestions,
    })


@login_required
@business_required
@require_POST
def confirm_product_identity_view(request):
    if not request.user.business_id:
        return _private_json({"error": "A business workspace is required."}, 403)
    if not request.user.has_permission("manage_products"):
        return _private_json({"error": "Only users who manage products can confirm shared details."}, 403)
    try:
        body = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _private_json({"error": "Request must contain valid JSON."}, 400)
    gtin = canonical_gtin(body.get("gtin", "")) if isinstance(body, dict) else None
    if not gtin:
        return _private_json({"error": "Enter a valid GTIN."}, 400)

    from .identification import record_product_confirmation

    product = Product.objects.filter(
        business=request.user.business,
        barcode__in=barcode_lookup_values(gtin),
        is_active=True,
    ).select_related("category").first()
    if not product:
        return _private_json({"error": "Add the product to this shop before confirming it."}, 404)
    entry = record_product_confirmation(product, request.user)
    if entry is None:
        return _private_json({
            "error": "Product-list sharing is turned off in this business's Data settings.",
        }, 409)
    return _private_json({
        "confirmed": True,
        "confirmations": entry.confirmations_count,
        "status": entry.status.lower(),
    })


@login_required
@role_required(["ADMIN", "SUPER_ADMIN"])
def product_directory_admin_view(request):
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "import":
            uploaded = request.FILES.get("file")
            if uploaded is None or uploaded.size > 5 * 1024 * 1024:
                messages.error(request, "Choose a CSV file smaller than 5 MB.")
                return redirect("product_directory_admin")
            if not uploaded.name.lower().endswith(".csv"):
                messages.error(request, "Upload a .csv file.")
                return redirect("product_directory_admin")
            try:
                content = uploaded.read().decode("utf-8-sig")
                rows = list(csv.DictReader(io.StringIO(content)))
            except (UnicodeDecodeError, csv.Error):
                messages.error(request, "The CSV file could not be read as UTF-8.")
                return redirect("product_directory_admin")
            if len(rows) > 20_000:
                messages.error(request, "Import no more than 20,000 rows at once.")
                return redirect("product_directory_admin")
            imported = 0
            errors = []
            with transaction.atomic():
                for row_number, row in enumerate(rows, start=2):
                    gtin = canonical_gtin(row.get("gtin", ""))
                    name = str(row.get("name", "")).strip()[:200]
                    if not gtin or not name:
                        errors.append(f"Row {row_number}: valid GTIN and name are required.")
                        continue
                    ProductDirectoryEntry.objects.update_or_create(
                        gtin=gtin,
                        defaults={
                            "name": name,
                            "brand": str(row.get("brand", "")).strip()[:120],
                            "size": str(row.get("size", "")).strip()[:80],
                            "unit": str(row.get("unit", "")).strip()[:20],
                            "suggested_category": str(row.get("category", "")).strip()[:100],
                            "source": "PLATFORM_CSV",
                            "status": "APPROVED",
                            "review_required": False,
                            "approved_at": timezone.now(),
                        },
                    )
                    imported += 1
                UserActivity.objects.create(
                    user=request.user,
                    action="IMPORT",
                    model_name="ProductDirectoryEntry",
                    changes={"rows_imported": imported, "rows_rejected": len(errors)},
                    ip_address=request.META.get("REMOTE_ADDR"),
                    user_agent=request.META.get("HTTP_USER_AGENT", ""),
                )
            messages.success(request, f"Imported or updated {imported} product-directory entries.")
            for error in errors[:5]:
                messages.warning(request, error)
            return redirect("product_directory_admin")
        if action == "approve":
            entry = get_object_or_404(
                ProductDirectoryEntry,
                pk=request.POST.get("entry_id"),
            )
            name = request.POST.get("name", entry.name).strip()[:200]
            normalized_name = normalize_product_name(name)
            if not name or not normalized_name:
                messages.error(request, "Enter a product name before approving.")
                return redirect("product_directory_admin")
            matching_confirmations = ProductDirectoryContribution.objects.filter(
                entry=entry,
                normalized_name=normalized_name,
            ).count()
            entry.name = name
            entry.confirmations_count = matching_confirmations
            entry.review_required = False
            entry.status = "APPROVED"
            entry.approved_at = timezone.now()
            entry.save(update_fields=[
                "name", "confirmations_count", "review_required", "status",
                "approved_at", "updated_at",
            ])
            UserActivity.objects.create(
                user=request.user,
                action="UPDATE",
                model_name="ProductDirectoryEntry",
                object_id=str(entry.pk),
                changes={"status": "APPROVED", "gtin": entry.gtin},
                ip_address=request.META.get("REMOTE_ADDR"),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )
            messages.success(request, f"Approved {entry.name}.")
            return redirect("product_directory_admin")
        return JsonResponse({"error": "Unsupported directory action."}, status=400)

    entries = ProductDirectoryEntry.objects.filter(
        Q(status="PENDING") | Q(review_required=True),
    ).order_by("-review_required", "-confirmations_count", "name")[:200]
    return render(request, "platform_admin/product_directory_import.html", {
        "entries": entries,
        "title": "Product Directory",
    })
