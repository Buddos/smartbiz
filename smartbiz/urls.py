from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from accounts.platform_admin_views import platform_admin_dashboard_view
from products.identification_views import product_directory_admin_view
from retail.views import retail_dashboard_view
from smartbiz.views import home, onboarding, privacy_policy, terms_conditions

urlpatterns = [
    path("admin/", admin.site.urls),
    path("platform-admin/", platform_admin_dashboard_view, name="platform_admin_dashboard"),
    path(
        "platform-admin/product-directory/",
        product_directory_admin_view,
        name="product_directory_admin",
    ),
    path("", home, name="home"),
    path("onboarding/", onboarding, name="onboarding"),
    path("privacy-policy/", privacy_policy, name="privacy_policy"),
    path("terms-and-conditions/", terms_conditions, name="terms_conditions"),
    path("dashboard/", retail_dashboard_view, name="dashboard"),
    path("accounts/", include("accounts.urls")),
    path("businesses/", include("businesses.urls")),
    path("products/", include("products.urls")),
    path("sales/", include("sales.urls")),
    path("expenses/", include("expenses.urls")),
    path("inventory/", include("inventory.urls")),
    path("customers/", include("customers.urls")),
    path("analytics/", include("analytics.urls")),
    path("ai/", include("ai_engine.urls")),
    path("reports/", include("reports.urls")),
    path("retail/", include("retail.urls")),
    path("api/", include("api.urls", namespace="api")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

handler404 = "smartbiz.views.custom_404"
handler500 = "smartbiz.views.custom_500"
handler403 = "smartbiz.views.custom_403"
