from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, override_settings

from businesses.models import Business
from .signals import _queue_pipeline


@override_settings(AI_ENGINE_EVENT_PIPELINE=True)
class EventPipelineDispatchTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Pipeline Dispatch Shop",
            email="pipeline-dispatch@example.com",
            phone_number="0700000199",
        )

    def test_on_commit_dispatches_refresh_to_background_executor(self):
        with patch("ai_engine.signals._pipeline_executor.submit") as submit:
            with self.captureOnCommitCallbacks(execute=True):
                _queue_pipeline(self.business, refresh_forecast=False)
                _queue_pipeline(self.business, refresh_forecast=True)

        submit.assert_called_once()
        self.assertTrue(callable(submit.call_args.args[0]))
        self.assertTrue(submit.call_args.args[1])

    def test_rolled_back_sale_does_not_suppress_a_later_pipeline_refresh(self):
        with patch("ai_engine.signals._pipeline_executor.submit") as submit:
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(RuntimeError):
                    with transaction.atomic():
                        _queue_pipeline(self.business, refresh_forecast=False)
                        raise RuntimeError("roll back transaction")
                _queue_pipeline(self.business, refresh_forecast=True)

        submit.assert_called_once()
        self.assertTrue(submit.call_args.args[1])
