from decimal import Decimal

from django.db import transaction

from accounts.models import UserActivity
from products.models import Product


@transaction.atomic
def update_selling_price(
    *,
    business,
    product_id,
    selling_price,
    actor=None,
    expected_price=None,
):
    product = Product.objects.select_for_update().filter(
        business=business,
        pk=product_id,
        is_active=True,
    ).first()
    if not product:
        raise ValueError("This product is no longer active in this shop.")
    price = Decimal(str(selling_price))
    if price < 0:
        raise ValueError("Selling price cannot be negative.")
    if expected_price is not None and product.selling_price != Decimal(str(expected_price)):
        raise ValueError("The product price changed before this update.")
    previous_price = product.selling_price
    if previous_price == price:
        return product
    product.selling_price = price
    product.save(update_fields=["selling_price", "updated_at"])
    if actor:
        UserActivity.objects.create(
            user=actor,
            business=business,
            action="UPDATE",
            model_name="Product",
            object_id=str(product.pk),
            changes={
                "selling_price": {
                    "before": str(previous_price),
                    "after": str(price),
                },
            },
        )
    return product
