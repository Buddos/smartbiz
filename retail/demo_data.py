from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from accounts.models import User, UserActivity
from ai_engine.models import AIInsight, AIRecommendation, FeatureSnapshot, InsightDelivery
from customers.models import Customer, CustomerFeedback
from electronics.models import PurchaseOrderItem as ElectronicsPurchaseOrderItem, RepairJob
from expenses.models import Expense, ExpenseCategory, RecurringExpense
from inventory.models import (
    InventoryAlert,
    InventoryTransaction,
    StockCount,
    StockCountItem,
)
from products.models import (
    Category,
    Product,
    ProductImage,
    ProductReview,
    ProductVariant,
)
from sales.models import CustomerMpesaCredit, Payment, Return, Sale, SaleItem

from .models import (
    CashDrawerPayout,
    CashDrawerSession,
    DemoRecord,
    RetailCreditDue,
    RetailPurchaseOrder,
    RetailPurchaseOrderItem,
    RetailSupplier,
)


def tracked_model_queries(business):
    return [
        (Category, {"business": business}),
        (Product, {"business": business}),
        (Customer, {"business": business}),
        (CustomerFeedback, {"business": business}),
        (RetailSupplier, {"business": business}),
        (RetailPurchaseOrder, {"business": business}),
        (RetailPurchaseOrderItem, {"order__business": business}),
        (RetailCreditDue, {"business": business}),
        (CashDrawerSession, {"business": business}),
        (CashDrawerPayout, {"session__business": business}),
        (ExpenseCategory, {"business": business}),
        (Expense, {"business": business}),
        (RecurringExpense, {"business": business}),
        (Sale, {"business": business}),
        (SaleItem, {"sale__business": business}),
        (Payment, {"business": business}),
        (Return, {"business": business}),
        (InventoryTransaction, {"business": business}),
        (StockCount, {"business": business}),
        (StockCountItem, {"stock_count__business": business}),
        (InventoryAlert, {"business": business}),
        (AIInsight, {"business": business}),
        (AIRecommendation, {"business": business}),
        (InsightDelivery, {"business": business}),
        (FeatureSnapshot, {"business": business}),
        (UserActivity, {"business": business}),
        (User, {"business": business}),
    ]


def snapshot_business_records(business):
    return {
        model: set(model.objects.filter(**filters).values_list("pk", flat=True))
        for model, filters in tracked_model_queries(business)
    }


def track_new_business_records(business, before):
    records = []
    for model, filters in tracked_model_queries(business):
        content_type = ContentType.objects.get_for_model(model)
        new_ids = set(model.objects.filter(**filters).values_list("pk", flat=True)) - before[model]
        records.extend(
            DemoRecord(
                business=business,
                content_type=content_type,
                object_id=str(object_id),
            )
            for object_id in new_ids
        )
    DemoRecord.objects.bulk_create(records, ignore_conflicts=True)
    return len(records)


class DemoDataInUse(Exception):
    pass


def _recorded_ids(records, model):
    content_type = ContentType.objects.get_for_model(model)
    return {
        record.object_id
        for record in records
        if record.content_type_id == content_type.pk
    }


def _assert_demo_objects_are_not_used_by_real_records(business, records):
    product_ids = _recorded_ids(records, Product)
    category_ids = _recorded_ids(records, Category)
    customer_ids = _recorded_ids(records, Customer)
    supplier_ids = _recorded_ids(records, RetailSupplier)
    sale_ids = _recorded_ids(records, Sale)
    order_ids = _recorded_ids(records, RetailPurchaseOrder)
    stock_count_ids = _recorded_ids(records, StockCount)
    transaction_ids = _recorded_ids(records, InventoryTransaction)
    alert_ids = _recorded_ids(records, InventoryAlert)
    snapshot_ids = _recorded_ids(records, FeatureSnapshot)
    user_ids = _recorded_ids(records, User)
    feedback_ids = _recorded_ids(records, CustomerFeedback)
    activity_ids = _recorded_ids(records, UserActivity)

    checks = [
        (
            product_ids
            and SaleItem.objects.filter(
                sale__business=business, product_id__in=product_ids
            ).exclude(sale_id__in=sale_ids).exists(),
            "a demo product is used by a non-demo sale",
        ),
        (
            product_ids
            and InventoryTransaction.objects.filter(
                business=business, product_id__in=product_ids
            ).exclude(pk__in=transaction_ids).exists(),
            "a demo product has a non-demo inventory transaction",
        ),
        (
            product_ids
            and RetailPurchaseOrderItem.objects.filter(
                order__business=business, product_id__in=product_ids
            ).exclude(order_id__in=order_ids).exists(),
            "a demo product is used by a non-demo purchase order",
        ),
        (
            product_ids
            and StockCountItem.objects.filter(
                stock_count__business=business, product_id__in=product_ids
            ).exclude(stock_count_id__in=stock_count_ids).exists(),
            "a demo product is used by a non-demo stock count",
        ),
        (
            product_ids
            and InventoryAlert.objects.filter(
                business=business, product_id__in=product_ids
            ).exclude(pk__in=alert_ids).exists(),
            "a demo product has a non-demo inventory alert",
        ),
        (
            product_ids
            and FeatureSnapshot.objects.filter(
                business=business, product_id__in=product_ids
            ).exclude(pk__in=snapshot_ids).exists(),
            "a demo product has a non-demo insight snapshot",
        ),
        (
            product_ids
            and ProductVariant.objects.filter(product_id__in=product_ids).exists(),
            "a demo product has product variants",
        ),
        (
            product_ids
            and ProductImage.objects.filter(product_id__in=product_ids).exists(),
            "a demo product has product images",
        ),
        (
            product_ids
            and ProductReview.objects.filter(product_id__in=product_ids).exists(),
            "a demo product has non-demo reviews",
        ),
        (
            product_ids
            and ElectronicsPurchaseOrderItem.objects.filter(product_id__in=product_ids).exists(),
            "a demo product is used by an electronics purchase order",
        ),
        (
            category_ids
            and Product.objects.filter(
                business=business, category_id__in=category_ids
            ).exclude(pk__in=product_ids).exists(),
            "a demo category is used by a non-demo product",
        ),
        (
            customer_ids
            and Sale.objects.filter(
                business=business, customer_id__in=customer_ids
            ).exclude(pk__in=sale_ids).exists(),
            "a demo customer is used by a non-demo sale",
        ),
        (
            customer_ids
            and CustomerFeedback.objects.filter(
                business=business, customer_id__in=customer_ids
            ).exclude(pk__in=feedback_ids).exists(),
            "a demo customer has non-demo feedback",
        ),
        (
            customer_ids
            and CustomerMpesaCredit.objects.filter(customer_id__in=customer_ids).exists(),
            "a demo customer has an M-Pesa credit transaction",
        ),
        (
            customer_ids
            and RepairJob.objects.filter(customer_id__in=customer_ids).exists(),
            "a demo customer is attached to a repair job",
        ),
        (
            supplier_ids
            and RetailPurchaseOrder.objects.filter(
                business=business, supplier_id__in=supplier_ids
            ).exclude(pk__in=order_ids).exists(),
            "a demo supplier is used by a non-demo purchase order",
        ),
        (
            user_ids
            and UserActivity.objects.filter(
                business=business, user_id__in=user_ids
            ).exclude(pk__in=activity_ids).exists(),
            "a demo user has a non-demo activity record",
        ),
    ]
    for conflict, reason in checks:
        if conflict:
            raise DemoDataInUse(
                f"Demo data was kept because {reason}. Remove or reassign those records first."
            )


@transaction.atomic
def clear_demo_data(business):
    records = list(
        DemoRecord.objects.filter(business=business)
        .select_related("content_type")
    )
    if not records:
        return 0

    _assert_demo_objects_are_not_used_by_real_records(business, records)

    delete_order = {
        "retailpurchaseorderitem": 10,
        "return": 10,
        "payment": 10,
        "saleitem": 10,
        "stockcountitem": 10,
        "cashdrawerpayout": 10,
        "retailcreditdue": 10,
        "inventorytransaction": 10,
        "inventoryalert": 10,
        "insightdelivery": 10,
        "airecommendation": 10,
        "featuresnapshot": 10,
        "aiinsight": 20,
        "sale": 30,
        "retailpurchaseorder": 30,
        "stockcount": 30,
        "cashdrawersession": 30,
        "expense": 30,
        "recurringexpense": 30,
        "product": 40,
        "customerfeedback": 40,
        "customer": 40,
        "retailsupplier": 40,
        "expensecategory": 50,
        "category": 50,
        "useractivity": 60,
        "user": 70,
    }
    records.sort(
        key=lambda record: delete_order.get(record.content_type.model, 45)
    )

    deleted = 0
    for record in records:
        obj = record.content_object
        if obj is not None:
            obj.delete()
            deleted += 1
        record.delete()
    return deleted
