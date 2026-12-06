from django.urls import path
from . import owner_views, views

app_name = 'businesses'

urlpatterns = [
    # Business Setup & Owner Dashboard
    path('setup/', views.business_setup, name='setup'),
    path('owner-dashboard/', owner_views.owner_dashboard_view, name='owner_dashboard'),
    
    # Business Settings
    path('settings/', views.business_settings_view, name='settings'),
    path('settings/save/', views.business_settings_save, name='settings_save'),
    path('settings/export/', views.business_data_export_view, name='settings_export'),
    path('settings/deletion-request/', views.business_deletion_request_view, name='settings_deletion_request'),
    path('settings/security/sessions/<uuid:session_id>/revoke/', views.revoke_security_session_view, name='settings_revoke_session'),
    path('settings/capabilities/save/', views.capabilities_save, name='capabilities_save'),
    
    # Business Management (Admin)
    path('list/', views.business_list_view, name='list'),
    path('<uuid:business_id>/', views.business_detail_view, name='detail'),
    
    # Branches
    path('branches/', views.branch_list_view, name='branches'),
    path('branches/create/', views.branch_create_view, name='branch_create'),
    path('branches/<uuid:branch_id>/update/', views.branch_update_view, name='branch_update'),
    path('branches/<uuid:branch_id>/delete/', views.branch_delete_view, name='branch_delete'),
]