from django.urls import path
from .explorer import analytics_explorer_view
from . import views

app_name = 'analytics'

urlpatterns = [
    # Analytics exploration
    path('', analytics_explorer_view, name='home'),
    path('sales/', analytics_explorer_view, {'initial_tab': 'sales'}, name='sales'),
    path('products/', analytics_explorer_view, {'initial_tab': 'products'}, name='products'),
    path('customers/', analytics_explorer_view, {'initial_tab': 'customers'}, name='customers'),
    path('financial/', analytics_explorer_view, {'initial_tab': 'financial'}, name='financial'),
    
    # Insights
    path('generate-insights/', views.generate_insights_view, name='generate_insights'),
    path('insights/<uuid:insight_id>/read/', views.mark_insight_read, name='mark_read'),
    path('insights/<uuid:insight_id>/dismiss/', views.dismiss_insight, name='dismiss'),
    path('insights/<uuid:insight_id>/action/', views.action_insight, name='action'),
    path('notifications/read-all/', views.mark_all_dashboard_notifications_read, name='notifications_mark_all_read'),
    path(
        'notifications/<str:source_type>/<uuid:source_id>/read/',
        views.mark_dashboard_notification_read,
        name='notification_mark_read',
    ),
    
    # API Endpoints
    path('api/dashboard-data/', views.get_dashboard_data_api, name='api_dashboard'),
]