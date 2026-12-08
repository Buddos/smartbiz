from django.urls import path

from . import views

app_name = "ai_engine"

urlpatterns = [
    path("", views.intelligence_home, name="home"),
    path("generate/", views.generate_view, name="generate"),
    path("forecast/", views.forecast_view, name="forecast"),
    path("assistant/", views.assistant_view, name="assistant"),
    path("scanner-lab/", views.scanner_lab_view, name="scanner_lab"),
    path("assistant/ask/", views.assistant_question_view, name="assistant_question"),
    path("assistant/data/", views.assistant_data_view, name="assistant_data"),
    path(
        "assistant/approvals/<uuid:approval_id>/<str:decision>/",
        views.assistant_approval_decision_view,
        name="assistant_approval_decision",
    ),
    path(
        "assistant/activities/<uuid:activity_id>/undo/",
        views.assistant_undo_view,
        name="assistant_undo",
    ),
    path("insights/<uuid:insight_id>/data/", views.insight_data_view, name="insight_data"),
    path("recommendations/<uuid:rec_id>/outcome/", views.recommendation_outcome_view, name="rec_outcome"),
    path("recommendations/<uuid:rec_id>/<str:status>/", views.recommendation_status, name="rec_status"),
    path("insights/<uuid:insight_id>/feedback/<str:action>/", views.insight_feedback_view, name="insight_feedback"),
    path("insights/<uuid:insight_id>/remind/", views.insight_remind_view, name="insight_remind"),
    path("insights/<uuid:insight_id>/undo-dismiss/", views.insight_undo_dismiss_view, name="insight_undo_dismiss"),
    path("insights/<uuid:insight_id>/status/<str:status>/", views.insight_status_view, name="insight_status"),
    path("autopilot/pause/", views.autopilot_pause_view, name="autopilot_pause"),
    path("autopilot/autonomy/", views.autopilot_business_autonomy_view, name="autopilot_business_autonomy"),
    path("autopilot/actions/<str:action_key>/autonomy/", views.autopilot_autonomy_view, name="autopilot_autonomy"),
    path("autopilot/actions/<str:action_key>/run/", views.autopilot_request_action_view, name="autopilot_request"),
    path("autopilot/approvals/<uuid:approval_id>/<str:decision>/", views.autopilot_approval_view, name="autopilot_approval"),
    path("autopilot/activities/<uuid:activity_id>/undo/", views.autopilot_undo_view, name="autopilot_undo"),
]
