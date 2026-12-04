from django.urls import path

from . import library
from . import views

app_name = "reports"

urlpatterns = [
    path("", library.report_library_view, name="list"),
    path("run/<slug:report_key>/", library.report_run_view, name="run"),
    path("export/<slug:report_key>/", library.report_export_view, name="export"),
    path("save-filter/", library.save_report_filter_view, name="save_filter"),
    path("generate/", views.report_generate_view, name="generate"),
    path("<uuid:report_id>/", library.report_record_detail_view, name="detail"),
]
