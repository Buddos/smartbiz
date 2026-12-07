from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal
from typing import Callable
from uuid import UUID

from .automation import (
    create_reorder_purchase_order_drafts,
    preview_reorder_purchase_order_drafts,
    serialize_reorder_purchase_order,
    undo_reorder_purchase_order_drafts,
)


AUTONOMY_LEVELS = ("OFF", "SHADOW", "SUGGEST", "PREPARE", "AUTO")
RISK_LEVELS = ("low", "medium", "high")


@dataclass(frozen=True)
class ActionLimits:
    max_per_day: int
    max_value_per_action: Decimal
    max_value_per_day: Decimal
    max_items_per_bulk_change: int


@dataclass(frozen=True)
class ActionDefinition:
    key: str
    description: str
    input_schema: dict
    risk: str
    reversible: bool
    undo_handler: Callable | None
    allowed_request_roles: tuple[str, ...]
    allowed_approver_roles: tuple[str, ...]
    minimum_readiness: int
    minimum_history_days: int
    default_autonomy: str
    limits: ActionLimits
    dry_run: Callable
    executor: Callable
    value_from_preview: Callable
    estimated_minutes_saved: int
    financial: bool = False
    detector: Callable | None = None
    auto_condition: Callable | None = None
    maximum_autonomy: str = "AUTO"
    requires_explicit_approval: bool = False
    param_validator: Callable | None = None


def _validate_reorder_params(params):
    if not isinstance(params, dict):
        raise ValueError("Action parameters must be an object.")
    if set(params) - {"product_ids"}:
        raise ValueError("This action received unsupported parameters.")

    product_ids = params.get("product_ids")
    if product_ids is None:
        return {}
    if not isinstance(product_ids, list):
        raise ValueError("Product IDs must be a list.")
    if len(product_ids) > 10:
        raise ValueError("Choose no more than 10 products per bulk action.")
    normalized = []
    for product_id in product_ids:
        if not isinstance(product_id, str):
            raise ValueError("Every product ID must be a string UUID.")
        try:
            normalized.append(str(UUID(product_id)))
        except ValueError as error:
            raise ValueError("Every product ID must be a valid UUID.") from error
    if len(set(normalized)) != len(normalized):
        raise ValueError("Product IDs must not be repeated.")
    return {"product_ids": normalized}


def _reorder_dry_run(business, params):
    return preview_reorder_purchase_order_drafts(
        business,
        product_ids=params.get("product_ids"),
    )


def _reorder_executor(business, params, context):
    orders = create_reorder_purchase_order_drafts(
        business,
        product_ids=params.get("product_ids"),
        created_by=context.get("actor") or context.get("approved_by"),
        expected_preview=context.get("expected_preview"),
    )
    serialized = [serialize_reorder_purchase_order(order) for order in orders]
    total = sum((Decimal(order["total"]) for order in serialized), Decimal("0"))
    order_count = len(serialized)
    item_count = sum(len(order["items"]) for order in serialized)
    return {
        "orders": serialized,
        "order_count": order_count,
        "item_count": item_count,
        "total_value": str(total),
        "measured_impact": {
            "created_order_count": order_count,
            "created_item_count": item_count,
            "total_value": str(total),
        },
    }


def _undo_reorder(business, before_snapshot, after_snapshot, params):
    del before_snapshot, params
    return undo_reorder_purchase_order_drafts(
        business,
        after_snapshot.get("orders", []),
    )


def _decimal_value(preview):
    return Decimal(str(preview.get("total_value", "0")))


REGISTRY = {
    "retail.reorder_drafts": ActionDefinition(
        key="retail.reorder_drafts",
        description="Prepare reviewable purchase-order drafts for eligible low-stock products.",
        input_schema={
            "type": "object",
            "properties": {
                "product_ids": {
                    "type": "array",
                    "items": {"type": "string", "format": "uuid"},
                    "maxItems": 10,
                },
            },
            "additionalProperties": False,
        },
        risk="low",
        reversible=True,
        undo_handler=_undo_reorder,
        allowed_request_roles=("OWNER", "MANAGER"),
        allowed_approver_roles=("OWNER", "MANAGER", "ACCOUNTANT"),
        minimum_readiness=60,
        minimum_history_days=14,
        default_autonomy="PREPARE",
        limits=ActionLimits(
            max_per_day=3,
            max_value_per_action=Decimal("5000.00"),
            max_value_per_day=Decimal("10000.00"),
            max_items_per_bulk_change=10,
        ),
        dry_run=_reorder_dry_run,
        executor=_reorder_executor,
        value_from_preview=_decimal_value,
        estimated_minutes_saved=15,
        financial=True,
        maximum_autonomy="PREPARE",
    ),
}

_RETAIL_ACTIONS_LOADED = False


def _load_retail_actions():
    global _RETAIL_ACTIONS_LOADED
    if _RETAIL_ACTIONS_LOADED:
        return
    from . import retail_actions

    REGISTRY.update(retail_actions.retail_action_definitions())
    from . import profit_optimizer

    REGISTRY.update(profit_optimizer.profit_action_definitions())
    REGISTRY["inventory.clearance_proposal"] = replace(
        REGISTRY["inventory.clearance_proposal"],
        dry_run=profit_optimizer.preview_dead_stock_action,
        detector=profit_optimizer.thresholded_detector(
            "inventory.clearance_proposal",
            profit_optimizer.detect_dead_stock,
            profit_optimizer.preview_dead_stock_action,
        ),
    )
    REGISTRY["retail.reorder_drafts"] = replace(
        REGISTRY["retail.reorder_drafts"],
        dry_run=retail_actions.preview_reorder_drafts,
        executor=retail_actions.execute_reorder_drafts,
        undo_handler=retail_actions.undo_reorder_drafts,
        detector=retail_actions.detect_reorder_drafts,
    )
    _RETAIL_ACTIONS_LOADED = True


def validate_registry(registry=None):
    if registry is None:
        _load_retail_actions()
    registry = REGISTRY if registry is None else registry
    errors = []
    for key, action in registry.items():
        if key != action.key or not key or "." not in key:
            errors.append(f"Invalid action key: {key!r}.")
        if action.risk not in RISK_LEVELS:
            errors.append(f"{key}: unsupported risk level.")
        if action.default_autonomy not in AUTONOMY_LEVELS:
            errors.append(f"{key}: unsupported default autonomy.")
        if action.maximum_autonomy not in AUTONOMY_LEVELS:
            errors.append(f"{key}: unsupported maximum autonomy.")
        if (
            action.default_autonomy in AUTONOMY_LEVELS
            and action.maximum_autonomy in AUTONOMY_LEVELS
            and AUTONOMY_LEVELS.index(action.default_autonomy)
            > AUTONOMY_LEVELS.index(action.maximum_autonomy)
        ):
            errors.append(f"{key}: default autonomy exceeds its maximum.")
        if action.risk == "high" and action.default_autonomy in {"PREPARE", "AUTO"}:
            errors.append(f"{key}: high-risk actions cannot default above SUGGEST.")
        if action.risk == "high" and action.maximum_autonomy in {"PREPARE", "AUTO"}:
            errors.append(f"{key}: high-risk actions cannot allow above SUGGEST.")
        if action.risk == "medium" and action.default_autonomy != "SUGGEST":
            errors.append(f"{key}: medium-risk actions must default to SUGGEST.")
        if action.reversible != callable(action.undo_handler):
            errors.append(f"{key}: reversible actions require exactly one undo handler.")
        if (
            not callable(action.dry_run)
            or not callable(action.executor)
            or (action.detector is not None and not callable(action.detector))
            or (action.auto_condition is not None and not callable(action.auto_condition))
        ):
            errors.append(f"{key}: dry-run and executor handlers are required.")
        if not action.description or not isinstance(action.input_schema, dict):
            errors.append(f"{key}: a description and typed input schema are required.")
        if not action.allowed_request_roles:
            errors.append(f"{key}: at least one request role is required.")
        if not action.allowed_approver_roles:
            errors.append(f"{key}: at least one approver role is required.")
        if not 0 <= action.minimum_readiness <= 100:
            errors.append(f"{key}: readiness must be from 0 to 100.")
        if action.minimum_history_days < 0:
            errors.append(f"{key}: minimum history cannot be negative.")
        if (
            action.limits.max_per_day < 1
            or action.limits.max_value_per_action < 0
            or action.limits.max_value_per_day < 0
            or action.limits.max_items_per_bulk_change < 1
        ):
            errors.append(f"{key}: action limits must be non-negative and usable.")
        if action.estimated_minutes_saved < 0:
            errors.append(f"{key}: estimated minutes saved cannot be negative.")
    if errors:
        raise ValueError("Invalid action registry: " + " ".join(errors))
    return True


def get_action(action_key):
    validate_registry()
    try:
        return REGISTRY[action_key]
    except KeyError as error:
        raise ValueError(f"Unregistered Autopilot action: {action_key}.") from error


def validate_action_params(action, params):
    if action.key == "retail.reorder_drafts":
        return _validate_reorder_params(params)
    if action.param_validator:
        return action.param_validator(params)
    if not isinstance(params, dict):
        raise ValueError("Action parameters must be an object.")
    schema = action.input_schema
    if schema.get("type") != "object":
        raise ValueError("Action parameters must be an object.")
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if set(params) - set(properties):
        raise ValueError("This action received unsupported parameters.")
    if any(field not in params for field in required):
        raise ValueError("This action is missing required parameters.")
    normalized = {}
    for field, value in params.items():
        field_schema = properties[field]
        field_type = field_schema.get("type")
        if field_type == "string":
            if not isinstance(value, str):
                raise ValueError(f"{field} must be a string.")
            if field_schema.get("format") == "uuid":
                try:
                    value = str(UUID(value))
                except ValueError as error:
                    raise ValueError(f"{field} must be a valid UUID.") from error
            if field_schema.get("enum") and value not in field_schema["enum"]:
                raise ValueError(f"{field} has an unsupported value.")
        elif field_type == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{field} must be an integer.")
        elif field_type == "boolean":
            if not isinstance(value, bool):
                raise ValueError(f"{field} must be true or false.")
        elif field_type == "array":
            if not isinstance(value, list):
                raise ValueError(f"{field} must be a list.")
            if len(value) > field_schema.get("maxItems", 100):
                raise ValueError(f"{field} contains too many items.")
        normalized[field] = value
    if schema.get("additionalProperties") is False and set(normalized) != set(params):
        raise ValueError("This action received unsupported parameters.")
    if schema.get("properties") or params:
        return normalized
    if params:
        raise ValueError("This action does not accept parameters.")
    return normalized


def action_catalog():
    validate_registry()
    return tuple(REGISTRY.values())
