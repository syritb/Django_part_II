"""Very small fixed-window rate limiter backed by Django's cache."""
from django.core.cache import cache


def client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")


def hit(request, scope, limit, window_seconds):
    """Record one attempt. Returns True if the caller is now over the limit."""
    key = f"rl:{scope}:{client_ip(request)}"
    added = cache.add(key, 1, window_seconds)
    if added:
        return False
    try:
        count = cache.incr(key)
    except ValueError:  # key expired between add and incr
        cache.set(key, 1, window_seconds)
        count = 1
    return count > limit


def is_limited(request, scope, limit):
    return (cache.get(f"rl:{scope}:{client_ip(request)}") or 0) >= limit
