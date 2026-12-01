"""Retail-only business capability and navigation configuration."""

from copy import deepcopy


CAPABILITY_REGISTRY = {
    "inventory": {
        "label": "Inventory & stock",
        "description": "Products, stock levels, suppliers, and stock counts",
        "pages": [
            {"label": "Products", "icon": "fa-box", "url": "products:list"},
            {"label": "Inventory", "icon": "fa-warehouse", "url": "inventory:dashboard"},
        ],
    },
    "customer_credit": {
        "label": "Customer credit",
        "description": "Track customer balances and due dates",
        "pages": [{"label": "Customers", "icon": "fa-users", "url": "customers:list"}],
    },
}

CATEGORY_PRESETS = {
    "RETAIL": ["inventory", "customer_credit"],
}

CORE_NAVIGATION = [
    {"label": "Dashboard", "icon": "fa-gauge-high", "url": "dashboard"},
    {"label": "Sales", "icon": "fa-receipt", "url": "sales:list"},
    {"label": "Customers", "icon": "fa-users", "url": "customers:list"},
    {"label": "Inventory", "icon": "fa-warehouse", "url": "inventory:dashboard"},
    {"label": "Expenses", "icon": "fa-wallet", "url": "expenses:list"},
    {"label": "Reports", "icon": "fa-chart-column", "url": "reports:dashboard"},
    {"label": "Business insights", "icon": "fa-brain", "url": "ai_engine:home"},
    {"label": "SmartBiz AI", "icon": "fa-robot", "url": "ai_engine:assistant"},
]

DASHBOARD_PROFILE = {
    "id": "retail",
    "title": "Retail command center",
    "focus": "Stock movement, fast checkout, credit, and your best-selling products.",
    "metric_label": "Products needing attention",
    "primary_action": "New retail sale",
}

RETAIL_SALE_TEMPLATE = {
    "id": "retail",
    "label": "Retail sale",
    "title": "New Retail Sale",
    "description": "Record products sold through the retail POS.",
    "entry_template": "sales/entries/retail.html",
    "item_label": "Products",
    "product_label": "Product or SKU",
    "sections": ["customer", "items", "payment"],
    "fields": ["customer", "customer_name", "customer_phone", "customer_email", "payment_method", "notes"],
}


def capabilities_for_business(business):
    enabled = list(business.enabled_capabilities or [])
    if not enabled:
        enabled = list(CATEGORY_PRESETS["RETAIL"])
    return [capability_id for capability_id in enabled if capability_id in CAPABILITY_REGISTRY]


def navigation_for_business(business):
    return list(CORE_NAVIGATION)


def dashboard_capabilities_for_business(business):
    cards = []
    for capability_id in capabilities_for_business(business):
        capability = CAPABILITY_REGISTRY[capability_id]
        pages = capability["pages"]
        cards.append({
            "id": capability_id,
            "label": capability["label"],
            "description": capability["description"],
            "icon": pages[0]["icon"] if pages else "fa-puzzle-piece",
            "url": pages[0]["url"] if pages else "sales:create",
        })
    return cards


def dashboard_profile_for_business(business):
    profile = deepcopy(DASHBOARD_PROFILE)
    profile["business_type"] = "RETAIL"
    profile["capabilities"] = capabilities_for_business(business)
    return profile


def sale_template_for_business(business):
    template = deepcopy(RETAIL_SALE_TEMPLATE)
    template["capabilities"] = capabilities_for_business(business)
    template["business_type"] = "RETAIL"
    return template


def resolve_business_configuration(business):
    return {
        "navigation": navigation_for_business(business),
        "dashboard_capabilities": dashboard_capabilities_for_business(business),
        "sale_template": sale_template_for_business(business),
    }
