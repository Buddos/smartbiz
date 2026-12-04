from django.urls import path

from . import views

app_name = "retail"

urlpatterns = [
    path("demo/clear/", views.clear_demo_data_view, name="clear_demo_data"),
    path("suppliers/", views.supplier_list_view, name="suppliers"),
    path("suppliers/<uuid:supplier_id>/", views.supplier_detail_view, name="supplier_detail"),
    path("purchase-orders/new/", views.purchase_order_create_view, name="purchase_order_create"),
    path(
        "purchase-orders/<uuid:order_id>/edit/",
        views.purchase_order_create_view,
        name="purchase_order_edit",
    ),
    path(
        "purchase-orders/suggestions/",
        views.purchase_order_suggestions_view,
        name="purchase_order_suggestions",
    ),
    path("purchase-orders/<uuid:order_id>/receive/", views.purchase_order_receive_view, name="purchase_order_receive"),
    path("purchase-orders/<uuid:order_id>/", views.purchase_order_detail_view, name="purchase_order_detail"),
    path("cash-drawer/", views.cash_drawer_view, name="cash_drawer"),
    path("cash-drawer/<uuid:session_id>/", views.cash_drawer_detail_view, name="cash_drawer_detail"),
    path("credit/", views.credit_view, name="credit"),
]
