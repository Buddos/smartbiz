import logging
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, connection, transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from expenses.models import Expense
from inventory.models import InventoryTransaction
from products.models import Product
from sales.models import Sale, SaleItem

logger = logging.getLogger(__name__)
_pipeline_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="smartbiz-ai")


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
        queued = {}
        connection._ai_pipeline_queued = queued

    active_atomic_ids = {id(block) for block in connection.atomic_blocks}
    for queued_key in tuple(queued):
        if queued_key[1] is not None and queued_key[1] not in active_atomic_ids:
            queued.pop(queued_key, None)

    transaction_id = id(connection.atomic_blocks[-1]) if connection.in_atomic_block else None
    key = (str(business.pk), transaction_id)
    if key in queued:
        queued[key] = queued[key] or bool(refresh_forecast)
        return
    queued[key] = bool(refresh_forecast)

    def run(refresh_forecast):
        close_old_connections()
        try:
            from businesses.models import Business

            business_for_pipeline = Business.objects.filter(pk=business.pk).first()
            if business_for_pipeline is None:
                return
            from inventory.services import generate_stock_alerts
            from .services import run_intelligence_pipeline, run_sales_forecast

            run_intelligence_pipeline(business_for_pipeline)
            generate_stock_alerts(business_for_pipeline)
            if refresh_forecast:
                run_sales_forecast(business_for_pipeline)
            _invalidate_notification_cache(business_for_pipeline.pk)
            try:
                from realtime.events import queue_business_event

                queue_business_event(
                    business_for_pipeline.pk,
                    "ai_insights",
                    "updated",
                    business_for_pipeline.pk,
                )
                queue_business_event(
                    business_for_pipeline.pk,
                    "ai_recommendations",
                    "updated",
                    business_for_pipeline.pk,
                )
            except Exception:
                logger.debug(
                    "Realtime AI event broadcast skipped for business %s",
                    business_for_pipeline.pk,
                )
        except Exception:
            logger.exception("SmartBiz AI event pipeline failed for business %s", business.pk)
        finally:
            close_old_connections()

    def dispatch():
        current_queued = getattr(connection, "_ai_pipeline_queued", None)
        should_refresh_forecast = (
            current_queued.pop(key, bool(refresh_forecast))
            if current_queued is not None
            else bool(refresh_forecast)
        )
        try:
            _pipeline_executor.submit(run, should_refresh_forecast)
        except RuntimeError:
            logger.exception(
                "Could not queue SmartBiz AI event pipeline for business %s",
                business.pk,
            )

    transaction.on_commit(dispatch)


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
