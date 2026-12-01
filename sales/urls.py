from django.urls import path
from . import views

app_name = 'sales'

urlpatterns = [
    path('mpesa/unmatched/', views.mpesa_unmatched_view, name='mpesa_unmatched'),
    path('mpesa/unmatched/<uuid:transaction_id>/attach/', views.mpesa_attach_unmatched_view, name='mpesa_attach_unmatched'),
    path('mpesa/settings/save/', views.mpesa_settings_save_view, name='mpesa_settings_save'),
    path('mpesa/settings/test/', views.mpesa_test_connection_view, name='mpesa_test_connection'),
    path('mpesa/settings/register-c2b/', views.mpesa_register_c2b_view, name='mpesa_register_c2b'),
    path('mpesa/callback/<str:callback_token>/stk/', views.mpesa_stk_callback_view, name='mpesa_stk_callback'),
    path('mpesa/callback/<str:callback_token>/validation/', views.mpesa_c2b_validation_view, name='mpesa_c2b_validation'),
    path('mpesa/callback/<str:callback_token>/confirmation/', views.mpesa_c2b_confirmation_view, name='mpesa_c2b_confirmation'),
    path('mpesa/stk/<uuid:transaction_id>/status/', views.mpesa_stk_status_view, name='mpesa_stk_status'),
    path('mpesa/stk/<uuid:transaction_id>/cancel/', views.mpesa_stk_cancel_view, name='mpesa_stk_cancel'),
    path('mpesa/stk/<uuid:sale_id>/start/', views.mpesa_stk_start_view, name='mpesa_stk_start'),
    path('mpesa/manual/<uuid:sale_id>/approve/', views.mpesa_approve_manual_sale_view, name='mpesa_approve_manual_sale'),
    path('mpesa/manual-payment/<uuid:payment_id>/approve/', views.mpesa_approve_manual_payment_view, name='mpesa_approve_manual_payment'),
    # Sale URLs
    path('', views.sale_list_view, name='list'),
    path('create/', views.sale_create_view, name='create'),
    path('quotations/', views.hardware_quotations_view, name='quotations'),
    path('quotations/<uuid:quotation_id>/', views.hardware_quotation_detail_view, name='quotation_detail'),
    path('quotations/<uuid:quotation_id>/action/', views.hardware_quotation_action_view, name='quotation_action'),
    path('quotations/<uuid:quotation_id>/convert/', views.hardware_quotation_convert_view, name='quotation_convert'),
    path('<uuid:sale_id>/', views.sale_detail_view, name='detail'),
    path('<uuid:sale_id>/invoice.pdf', views.invoice_pdf_view, name='invoice_pdf'),
    path('<uuid:sale_id>/send-invoice/', views.send_invoice_view, name='send_invoice'),
    path('<uuid:sale_id>/update/', views.sale_update_view, name='update'),
    path('<uuid:sale_id>/delete/', views.sale_delete_view, name='delete'),
    
    # Payment URLs
    path('<uuid:sale_id>/payment/', views.payment_create_view, name='payment'),
    path('payment/<uuid:payment_id>/receipt/', views.payment_receipt_view, name='receipt'),
    
    # Return URLs
    path('<uuid:sale_id>/return/', views.return_create_view, name='return'),
    
    # Export
    path('export/', views.export_sales_csv, name='export'),
    
    # API Endpoints
    path('api/stats/', views.get_sale_stats, name='api_stats'),
    path('api/invoice/', views.get_sale_by_invoice, name='api_invoice'),
    path('api/offline-catalog/', views.offline_catalog_view, name='offline_catalog'),
    path('api/offline-sync/', views.offline_sales_sync_view, name='offline_sync'),
    path('api/offline-worker.js', views.offline_service_worker_view, name='offline_worker'),
]