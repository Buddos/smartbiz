import logging

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from expenses.models import Expense
from inventory.models import InventoryTransaction
from products.models import Product
from sales.models import Sale, SaleItem

logger = logging.getLogger(__name__)


def _invalidate_notification_cache(business_id):
    if not business_id:
        return
    for role in ("OWNER", "MANAGER", "ACCOUNTANT", "STAFF"):
        for is_super in (0, 1):
            cache.delete(f"dash_notif:{business_id}:{role}:{is_super}")


def _queue_pipeline(business, refresh_forecast=False):
    if not business or not getattr(settings, "AI_ENGINE_EVENT_PIPELINE", True):
        return

    queued = getattr(connection, "_ai_pipeline_queued", None)
    if queued is None:
        queued = set()
        connection._ai_pipeline_queued = queued

    key = (str(business.pk), bool(refresh_forecast))
    if key in queued:
        return
    queued.add(key)

    def run():
        current_queued = getattr(connection, "_ai_pipeline_queued", None)
        if current_queued is not None:
            current_queued.discard(key)
        try:
            from inventory.services import generate_stock_alerts
            from .services import run_intelligence_pipeline, run_sales_forecast

            run_intelligence_pipeline(business)
            generate_stock_alerts(business)
            if refresh_forecast:
                run_sales_forecast(business)
            _invalidate_notification_cache(business.pk)
            try:
                from realtime.events import queue_business_event

                queue_business_event(business.pk, "ai_insights", "updated", business.pk)
                queue_business_event(business.pk, "ai_recommendations", "updated", business.pk)
            except Exception:
                logger.debug("Realtime AI event broadcast skipped for business %s", business.pk)
        except Exception:
            logger.exception("SmartBiz AI event pipeline failed for business %s", business.pk)

    transaction.on_commit(run)


@receiver(post_save, sender=Sale)
def sale_saved(sender, instance, **kwargs):
    if instance.order_status == "COMPLETED":
        _queue_pipeline(instance.business, refresh_forecast=True)


@receiver(post_save, sender=SaleItem)
def sale_item_saved(sender, instance, **kwargs):
    _queue_pipeline(instance.sale.business, refresh_forecast=True)


@receiver(post_save, sender=Expense)
def expense_saved(sender, instance, **kwargs):
    _queue_pipeline(instance.business)


@receiver(post_save, sender=InventoryTransaction)
def inventory_transaction_saved(sender, instance, **kwargs):
    _queue_pipeline(instance.business)


@receiver(post_save, sender=Product)
def product_saved(sender, instance, **kwargs):
    if instance.is_active and instance.current_stock <= instance.reorder_level:
        _queue_pipeline(instance.business)
