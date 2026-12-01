import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from businesses.models import Business
from expenses.models import Expense
from products.models import Product
from sales.models import Sale, SaleItem
from ai_engine.services import run_intelligence_pipeline, run_sales_forecast


LOCAL_ARTIFACTS_DIR = Path(settings.BASE_DIR) / "ai_engine" / "artifacts"


def get_or_create_local_business(business_id=None, business_name="SmartBiz Local AI", currency="KES"):
    if business_id:
        try:
            business = Business.objects.get(id=business_id)
        except Business.DoesNotExist:
            raise ValueError(f"Business with id {business_id} not found.")
        if business.business_type != "RETAIL":
            raise ValueError("Local AI training is restricted to retail businesses.")
        return business

    business, _ = Business.objects.get_or_create(
        name=business_name,
        defaults={
            "business_type": "RETAIL",
            "email": "local-ai@smartbiz.local",
            "phone_number": "0700000000",
            "currency": currency,
            "is_active": True,
        },
    )
    if business.business_type != "RETAIL":
        raise ValueError("Local AI training is restricted to retail businesses.")
    return business


def _create_product_for_training(business, index=1):
    sku = f"LOCAL-AI-{index:02d}-{business.id.hex[:6].upper()}"
    product, created = Product.objects.get_or_create(
        business=business,
        sku=sku,
        defaults={
            "name": f"Local AI Product {index}",
            "purchase_price": Decimal("80.00"),
            "selling_price": Decimal("120.00"),
            "current_stock": 100,
            "reorder_level": 10,
            "is_active": True,
            "status": "ACTIVE",
        },
    )
    if not created:
        product.current_stock = max(product.current_stock, 50)
        product.reorder_level = max(product.reorder_level, 8)
        product.save(update_fields=["current_stock", "reorder_level"])
    return product


def seed_local_training_data(business=None, days=30, products=3):
    business = business or get_or_create_local_business()
    product_list = [_create_product_for_training(business, index=i + 1) for i in range(max(1, products))]

    start_date = timezone.now().date() - timedelta(days=max(1, days - 1))
    created_sales = 0

    for offset in range(days):
        sale_date = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=offset)
        for product_index, product in enumerate(product_list):
            if offset % 7 == 0 and product_index > 0:
                continue
            quantity = ((offset + product_index + 2) % 5) + 1
            sale = Sale.objects.create(
                business=business,
                sale_number=f"LOCAL-AI-{business.id.hex[:8]}-{offset}-{product_index + 1}",
                sale_date=sale_date,
                subtotal=Decimal("0.00"),
                total=Decimal("0.00"),
                order_status="COMPLETED",
                metadata={"training_seed": True},
            )
            SaleItem.objects.create(
                sale=sale,
                product=product,
                product_name=product.name,
                product_sku=product.sku,
                unit=product.unit,
                unit_price=product.selling_price,
                cost_price=product.purchase_price,
                quantity=quantity,
                tax_rate=Decimal("0.00"),
                discount=Decimal("0.00"),
            )
            sale.recalculate()
            created_sales += 1

    for product in product_list:
        Expense.objects.get_or_create(
            business=business,
            title=f"Training cost for {product.name}",
            defaults={
                "amount": Decimal("1200.00"),
                "expense_date": timezone.now(),
                "category": None,
            },
        )

    return {
        "business_id": str(business.id),
        "business_name": business.name,
        "days": days,
        "products": len(product_list),
        "sales_created": created_sales,
        "first_date": start_date.isoformat(),
    }


def train_local_model(business=None, horizon_days=7, seed_if_missing=False):
    if business is None:
        business = get_or_create_local_business()

    if seed_if_missing and not Sale.objects.filter(business=business).exists():
        seed_local_training_data(business=business, days=30, products=3)

    insights = run_intelligence_pipeline(business)
    forecast = run_sales_forecast(business, horizon_days=horizon_days)

    LOCAL_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    model_summary = {
        "business_id": str(business.id),
        "business_name": business.name,
        "insight_count": len(insights),
        "forecast_horizon_days": horizon_days,
        "forecast_id": str(forecast.id),
        "forecast_predicted_value": float(forecast.predicted_value),
        "forecast_model": forecast.model_name,
        "forecast_notes": forecast.notes,
        "generated_at": timezone.now().isoformat(),
    }
    artifact_path = LOCAL_ARTIFACTS_DIR / f"{business.id}-local-model.json"
    artifact_path.write_text(json.dumps(model_summary, indent=2), encoding="utf-8")

    return model_summary
