from django.urls import path
from rest_framework.routers import DefaultRouter

from accounts.views import UserViewSet
from products.identification_views import (
    confirm_product_identity_view,
    identify_product_photo_view,
    identify_product_view,
)
from sales.views import payhero_callback_view

router = DefaultRouter()
router.register("users", UserViewSet, basename="api-users")
app_name = "api"

urlpatterns = [
    path(
        "payments/payhero/callback/<str:callback_secret>/",
        payhero_callback_view,
        name="payhero_callback",
    ),
    path("products/identify", identify_product_view, name="product_identify_no_slash"),
    path("products/identify-photo", identify_product_photo_view, name="product_identify_photo_no_slash"),
    path("products/identify-confirm", confirm_product_identity_view, name="product_identify_confirm_no_slash"),
    path("products/identify/", identify_product_view, name="product_identify"),
    path("products/identify-photo/", identify_product_photo_view, name="product_identify_photo"),
    path("products/identify-confirm/", confirm_product_identity_view, name="product_identify_confirm"),
] + router.urls
