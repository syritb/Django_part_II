from django import template
from django.templatetags.static import static
from django.utils.html import format_html

register = template.Library()

STATUS_ICONS = {"draft": "pencil", "scheduled": "clock", "in_progress": "play", "final": "check",
                "cancelled": "x", "published": "send", "completed": "flag", "active": "check",
                "withdrawn": "x", "replaced": "swap", "revoked": "x", "expired": "clock",
                "used up": "x", "up": "trophy", "down": "alert", "ok": "check","unknown": "clock"}


@register.simple_tag
def icon(name, label=""):
    """Locally bundled SVG sprite icon. Pass a label when the icon stands alone."""
    aria = format_html('role="img" aria-label="{}"', label) if label else format_html('aria-hidden="true"')
    return format_html('<svg class="icon" {}><use href="{}#{}"></use></svg>',
                       aria, static("img/icons.svg"), name)


@register.simple_tag
def badge(status, label=None):
    """Status pill with BOTH an icon and text — never colour alone."""
    key = str(status)
    return format_html('<span class="badge badge-{}">{}{}</span>', key.replace(" ", "-"),
                       icon(STATUS_ICONS.get(key, "dot")), label or key.replace("_", " ").capitalize())


@register.filter
def get_item(d, key):
    try:
        return d.get(key)
    except AttributeError:
        return None


@register.filter
def contains(collection, item):
    try:
        return item in collection
    except TypeError:
        return False
