from django.core.cache import cache
from django.utils import timezone
from .models import UserActivity, UserSession

_SKIP_PREFIXES = ('/static/', '/media/', '/favicon.ico')


class BusinessMiddleware:
    """Middleware to set current business in request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if any(request.path.startswith(p) for p in _SKIP_PREFIXES):
            return self.get_response(request)

        if request.user.is_authenticated:
            biz_id = getattr(request.user, 'business_id', None)
            if biz_id:
                biz_cache_key = f'mw_business:{biz_id}'
                biz = cache.get(biz_cache_key)
                if biz is None:
                    biz = request.user.business
                    if biz is not None:
                        cache.set(biz_cache_key, biz, 60)
                elif not request.user._state.fields_cache.get('business'):
                    request.user._state.fields_cache['business'] = biz
                request.current_business = biz
            else:
                request.current_business = None

            session_key = request.session.session_key
            if session_key:
                cache_key = f'user_session_ping:{session_key}'
                if not cache.get(cache_key):
                    UserSession.objects.filter(
                        user=request.user,
                        session_key=session_key,
                        is_active=True,
                    ).update(last_activity=timezone.now())
                    cache.set(cache_key, 1, 120)
        else:
            request.current_business = None

        return self.get_response(request)

class AuditLogMiddleware:
    """Middleware to log user actions."""
    
    def __init__(self, get_response):
        self.get_response = get_response
    
    def __call__(self, request):
        response = self.get_response(request)
        
        # Log view actions for authenticated users
        if request.user.is_authenticated and request.method == 'GET':
            # Skip AJAX and API requests
            if not request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                if not request.path.startswith('/api/'):
                    # Skip static and media files
                    skip_paths = ['/static/', '/media/', '/favicon.ico']
                    if not any(request.path.startswith(path) for path in skip_paths):
                        try:
                            UserActivity.objects.create(
                                user=request.user,
                                action='VIEW',
                                model_name='Page',
                                object_id=request.path,
                                ip_address=request.META.get('REMOTE_ADDR'),
                                user_agent=request.META.get('HTTP_USER_AGENT', '')
                            )
                        except:
                            pass
        
        return response