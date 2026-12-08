from django.urls import path
from . import views

app_name = 'products'

urlpatterns = [
    # Category URLs
    path('categories/', views.category_list_view, name='categories'),
    path('categories/create/', views.category_create_view, name='category_create'),
    path('categories/<uuid:category_id>/update/', views.category_update_view, name='category_update'),
    path('categories/<uuid:category_id>/delete/', views.category_delete_view, name='category_delete'),
    
    # Product URLs
    path('', views.product_list_view, name='list'),
    path('create/', views.product_create_view, name='create'),
    path('<uuid:product_id>/', views.product_detail_view, name='detail'),
    path('<uuid:product_id>/update/', views.product_update_view, name='update'),
    path('<uuid:product_id>/delete/', views.product_delete_view, name='delete'),
    path('<uuid:product_id>/duplicate/', views.product_duplicate_view, name='duplicate'),
    
    # Bulk Operations
    path('bulk-upload/', views.product_bulk_upload_view, name='bulk_upload'),
    path('bulk-action/', views.product_bulk_action_view, name='bulk_action'),
    path('load-demo/', views.product_load_demo_view, name='load_demo'),
    path('export/', views.product_export_view, name='export'),
    path('categories/quick-create/', views.category_quick_create_view, name='category_quick_create'),
    path('categories/merge/', views.category_merge_view, name='category_merge'),
    path('categories/reorder/', views.category_reorder_view, name='category_reorder'),
    path('categories/template/', views.category_template_view, name='category_template'),
    path('categories/<uuid:category_id>/rename/', views.category_quick_update_view, name='category_quick_update'),
    
    # API Endpoints
    path('api/barcode/', views.get_product_by_barcode, name='api_barcode'),
    path('api/quick-create/', views.api_quick_create_by_barcode, name='api_quick_create'),
    path('api/scan-quick-create/', views.product_scan_quick_create_view, name='scan_quick_create'),
    path('api/identification-request/', views.product_identification_request_view, name='identification_request'),
    path('api/identification-request/<uuid:request_id>/resolve/', views.resolve_product_identification_request_view, name='resolve_identification_request'),
    path('api/update-stock/', views.update_stock, name='api_update_stock'),
]