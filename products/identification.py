import hashlib
import hmac
import json
import logging
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from threading import Lock
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from accounts.models import UserActivity
from businesses.models import BusinessSettings
from .barcodes import barcode_lookup_values, canonical_gtin
from .models import (
    Product,
    ProductDirectoryContribution,
    ProductDirectoryEntry,
)


OPEN_FOOD_FACTS_TTL = 30 * 24 * 60 * 60
EXTERNAL_PENDING_TTL = 120
VISION_RESULT_TTL = 24 * 60 * 60
OPEN_FOOD_FACTS_TIMEOUT = 2
OPEN_FOOD_FACTS_USER_AGENT = "SmartBiz Product Identification/1.0"
_OPEN_FOOD_FACTS_EXECUTOR = ThreadPoolExecutor(max_workers=1)
_OPEN_FOOD_FACTS_LOCK = Lock()
_OPEN_FOOD_FACTS_LAST_REQUEST = 0.0
_NEGATIVE_RESULT = {"status": "not_found"}
logger = logging.getLogger(__name__)


class VisionIdentificationError(Exception):
    pass


def normalize_product_name(value):
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    normalized = "".join(
        character if character.isalnum() else " "
        for character in text
    )
    return " ".join(normalized.split())[:200]


def business_directory_key(business):
    message = str(business.pk).encode("utf-8")
    secret = settings.SECRET_KEY.encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


@transaction.atomic
def record_product_confirmation(product, actor):
    gtin = canonical_gtin(product.barcode)
    if not gtin or not product.name.strip():
        return None

    sharing_enabled = BusinessSettings.objects.filter(
        business_id=product.business_id,
    ).values_list("help_improve_product_directory", flat=True).first()
    if sharing_enabled is False:
        return None

    metadata = product.metadata if isinstance(product.metadata, dict) else {}
    brand = str(metadata.get("brand", "")).strip()[:120]
    size = str(metadata.get("size", "")).strip()[:80]
    if not size and product.weight:
        size = f"{product.weight.normalize()} kg"
    category = product.category.name if product.category_id else ""
    defaults = {
        "name": product.name.strip()[:200],
        "brand": brand,
        "size": size,
        "unit": product.unit[:20],
        "suggested_category": category[:100],
        "source": "SHOP_CONFIRMATION",
    }

    entry, _ = ProductDirectoryEntry.objects.get_or_create(gtin=gtin, defaults=defaults)
    contribution, created = ProductDirectoryContribution.objects.update_or_create(
        entry=entry,
        business_key=business_directory_key(product.business),
        defaults={
            "normalized_name": normalize_product_name(product.name),
            "name": defaults["name"],
            "brand": defaults["brand"],
            "size": defaults["size"],
            "unit": defaults["unit"],
            "suggested_category": defaults["suggested_category"],
        },
    )
    canonical_name = normalize_product_name(entry.name)
    conflict_exists = ProductDirectoryContribution.objects.filter(
        entry=entry,
    ).exclude(normalized_name=canonical_name).exists()
    confirmations = ProductDirectoryContribution.objects.filter(
        entry=entry,
        normalized_name=canonical_name,
    ).count()

    entry.confirmations_count = confirmations
    entry.review_required = conflict_exists
    update_fields = ["confirmations_count", "review_required", "updated_at"]
    if confirmations >= 3 and not conflict_exists and entry.status != "APPROVED":
        entry.status = "APPROVED"
        entry.approved_at = timezone.now()
        update_fields.extend(["status", "approved_at"])
    entry.save(update_fields=update_fields)

    if created and actor:
        UserActivity.objects.create(
            user=actor,
            business=product.business,
            action="CREATE",
            model_name="ProductDirectoryContribution",
            object_id=str(entry.pk),
            changes={"gtin": gtin, "confirmation": "product_identity"},
        )
    return entry


@transaction.atomic
def remove_business_directory_contributions(business):
    affected_entries = list(ProductDirectoryContribution.objects.filter(
        business_key=business_directory_key(business),
    ).values_list("entry_id", flat=True))
    ProductDirectoryContribution.objects.filter(
        business_key=business_directory_key(business),
    ).delete()
    for entry in ProductDirectoryEntry.objects.filter(pk__in=affected_entries):
        canonical_name = normalize_product_name(entry.name)
        contributions = ProductDirectoryContribution.objects.filter(entry=entry)
        same_name_count = contributions.filter(normalized_name=canonical_name).count()
        has_conflicts = contributions.exclude(normalized_name=canonical_name).exists()
        fields = ["confirmations_count", "review_required", "updated_at"]
        entry.confirmations_count = same_name_count
        entry.review_required = has_conflicts
        if same_name_count < 3 and entry.source == "SHOP_CONFIRMATION":
            entry.status = "PENDING"
            entry.approved_at = None
            fields.extend(["status", "approved_at"])
        entry.save(update_fields=fields)


def _shop_product_payload(product, gtin):
    metadata = product.metadata if isinstance(product.metadata, dict) else {}
    return {
        "id": str(product.pk),
        "gtin": gtin,
        "name": product.name,
        "brand": str(metadata.get("brand", ""))[:120],
        "size": str(metadata.get("size", ""))[:80],
        "unit": product.unit,
        "category": product.category.name if product.category_id else "",
        "selling_price": str(product.selling_price),
        "current_stock": product.current_stock,
        "barcode_variants": barcode_lookup_values(product.barcode),
        "source": "shop_catalogue",
        "confidence": 1.0,
    }


def _directory_payload(entry):
    return {
        "gtin": entry.gtin,
        "name": entry.name,
        "brand": entry.brand,
        "size": entry.size,
        "unit": entry.unit,
        "category": entry.suggested_category,
        "source": "SmartBiz Product Directory",
        "confidence": 0.9,
    }


def _external_cache_key(gtin):
    return f"product-identification:off:v1:{gtin}"


def _external_pending_key(gtin):
    return f"product-identification:off-pending:v1:{gtin}"


def _fetch_open_food_facts(gtin):
    global _OPEN_FOOD_FACTS_LAST_REQUEST
    with _OPEN_FOOD_FACTS_LOCK:
        wait_seconds = 1 - (time.monotonic() - _OPEN_FOOD_FACTS_LAST_REQUEST)
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        _OPEN_FOOD_FACTS_LAST_REQUEST = time.monotonic()

    url = f"https://world.openfoodfacts.org/api/v2/product/{quote(gtin)}.json"
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": OPEN_FOOD_FACTS_USER_AGENT,
        },
    )
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(request, timeout=OPEN_FOOD_FACTS_TIMEOUT) as response:
            payload = response.read(500_001)
    except (OSError, URLError, TimeoutError):
        return None
    if len(payload) > 500_000:
        return None
    try:
        data = json.loads(payload)
        if data.get("status") != 1 or not isinstance(data.get("product"), dict):
            return _NEGATIVE_RESULT
        product = data["product"]
    except (json.JSONDecodeError, AttributeError, TypeError):
        return None

    name = str(product.get("product_name") or "").strip()[:200]
    if not name:
        return _NEGATIVE_RESULT
    category_path = product.get("categories_hierarchy") or []
    category = str(category_path[-1]).replace("en:", "").replace("-", " ")[:100] if category_path else ""
    return {
        "status": "found",
        "product": {
            "gtin": gtin,
            "name": name,
            "brand": str(product.get("brands") or "").split(",")[0].strip()[:120],
            "size": str(product.get("quantity") or "")[:80],
            "unit": "",
            "category": category,
            "source": "Open Food Facts",
            "confidence": 0.65,
            "attribution": (
                "Open Food Facts data (ODbL); suggestions require shop confirmation. "
                "Kenyan product coverage may be partial."
            ),
        },
    }


def _run_open_food_facts_lookup(gtin):
    try:
        result = _fetch_open_food_facts(gtin)
        if result is not None:
            cache.set(_external_cache_key(gtin), result, OPEN_FOOD_FACTS_TTL)
    except Exception:
        logger.exception("Open Food Facts background lookup failed for a GTIN.")
    finally:
        cache.delete(_external_pending_key(gtin))


def _queue_open_food_facts_lookup(gtin):
    if not cache.add(_external_pending_key(gtin), True, EXTERNAL_PENDING_TTL):
        return
    try:
        _OPEN_FOOD_FACTS_EXECUTOR.submit(_run_open_food_facts_lookup, gtin)
    except RuntimeError:
        cache.delete(_external_pending_key(gtin))


def identify_gtin(business, value):
    gtin = canonical_gtin(value)
    if not gtin:
        return {"status": "unknown", "reason": "invalid_gtin", "suggestions": []}

    matches = list(
        Product.objects.filter(
            business=business,
            barcode__in=barcode_lookup_values(value),
            is_active=True,
        ).select_related("category").order_by("created_at")[:2]
    )
    if len(matches) == 1:
        return {
            "status": "found_in_shop",
            "product": _shop_product_payload(matches[0], gtin),
        }
    if len(matches) > 1:
        return {"status": "unknown", "reason": "ambiguous_shop_barcode", "suggestions": []}

    entry = ProductDirectoryEntry.objects.filter(
        gtin=gtin,
        status="APPROVED",
        review_required=False,
    ).first()
    if entry:
        return {
            "status": "found_in_directory",
            "suggestion": _directory_payload(entry),
        }

    if getattr(settings, "PRODUCT_IDENTIFICATION_EXTERNAL_ENABLED", False):
        result = cache.get(_external_cache_key(gtin))
        if result and result.get("status") == "found":
            return {
                "status": "found_external",
                "suggestion": result["product"],
            }
        if result is None:
            _queue_open_food_facts_lookup(gtin)
            return {"status": "unknown", "external_pending": True, "suggestions": []}
    return {"status": "unknown", "suggestions": []}


def _field_value(fields, key):
    value = fields.get(key, {})
    if isinstance(value, dict):
        value = value.get("value", "")
    return str(value or "").strip()[:200]


def _field_confidence(fields, key):
    value = fields.get(key, {})
    confidence = value.get("confidence", 0) if isinstance(value, dict) else 0
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
        return 0.0
    return round(max(0.0, min(1.0, float(confidence))), 3)


def _candidate_score(query, candidate, fields):
    normalized_query = normalize_product_name(query)
    normalized_name = normalize_product_name(candidate["name"])
    if not normalized_query or not normalized_name:
        return 0.0
    sequence_score = SequenceMatcher(None, normalized_query, normalized_name).ratio()
    query_tokens = set(normalized_query.split())
    candidate_tokens = set(normalized_name.split())
    token_score = len(query_tokens & candidate_tokens) / max(1, len(query_tokens | candidate_tokens))
    score = max(sequence_score, token_score)

    brand = normalize_product_name(_field_value(fields, "brand"))
    size = normalize_product_name(_field_value(fields, "size"))
    if brand:
        candidate_text = normalize_product_name(
            f"{candidate.get('brand', '')} {candidate['name']}"
        )
        if brand in candidate_text:
            score += 0.1
    if size and size == normalize_product_name(candidate.get("size", "")):
        score += 0.1
    return min(score, 1.0)


def fuzzy_product_suggestions(business, fields, limit=3):
    name = _field_value(fields, "name")
    brand = _field_value(fields, "brand")
    size = _field_value(fields, "size")
    query = " ".join(part for part in (brand, name, size) if part)
    if not query:
        return []

    candidates = []
    products = Product.objects.filter(
        business=business,
        is_active=True,
    ).select_related("category").order_by("name")[:1000]
    for product in products:
        metadata = product.metadata if isinstance(product.metadata, dict) else {}
        candidate = {
            "gtin": canonical_gtin(product.barcode) or "",
            "name": product.name,
            "brand": str(metadata.get("brand", ""))[:120],
            "size": str(metadata.get("size", ""))[:80],
            "unit": product.unit,
            "category": product.category.name if product.category_id else "",
            "source": "shop_catalogue",
        }
        score = _candidate_score(query, candidate, fields)
        if score >= 0.3:
            candidate["confidence"] = round(score, 3)
            candidates.append(candidate)

    directory_entries = ProductDirectoryEntry.objects.filter(
        status="APPROVED",
        review_required=False,
    ).order_by("name")[:1000]
    for entry in directory_entries:
        candidate = _directory_payload(entry)
        score = _candidate_score(query, candidate, fields)
        if score >= 0.3:
            candidate["confidence"] = round(score, 3)
            candidates.append(candidate)

    candidates.sort(key=lambda candidate: (-candidate["confidence"], candidate["name"]))
    deduplicated = []
    seen = set()
    for candidate in candidates:
        key = (candidate["gtin"], normalize_product_name(candidate["name"]))
        if key in seen:
            continue
        seen.add(key)
        deduplicated.append(candidate)
        if len(deduplicated) == limit:
            break
    return deduplicated
