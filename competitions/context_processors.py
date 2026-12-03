from django.conf import settings

from .permissions import is_admin_user


def app_context(request):
    user = request.user
    authed = user.is_authenticated
    return {
        "APP_NAME": settings.APP_NAME,
        "POLL_SECONDS": settings.LIVE_POLL_SECONDS,
        "is_admin": authed and is_admin_user(user),
        "unread_count": user.notifications.filter(is_read=False).count() if authed else 0,
    }
