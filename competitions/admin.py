"""Django's built-in admin (at /django-admin/) — the site owner's view of EVERYTHING.
Every list shows which organization a record belongs to and can be filtered by it."""
from django.contrib import admin
from django.db.models import Count

from . import models


def _org_column(path):
    """Make an 'Organization' column that follows `path` (e.g. 'competition__organization')."""
    @admin.display(description="Organization", ordering=f"{path}__name")
    def organization(obj):
        value = obj
        for part in path.split("__"):
            value = getattr(value, part, None)
        return value
    return organization


@admin.register(models.Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "competition_count", "admins", "created_at")
    search_fields = ("name",)
    prepopulated_fields = {"slug": ("name",)}     # fills the slug in for you as you type the name

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(n_comps=Count("competitions", distinct=True))

    @admin.display(description="Competitions", ordering="n_comps")
    def competition_count(self, obj):
        return obj.n_comps

    @admin.display(description="Admins")
    def admins(self, obj):
        return ", ".join(m.user.username for m in obj.memberships.select_related("user"))


@admin.register(models.OrganizationMembership)
class OrganizationMembershipAdmin(admin.ModelAdmin):
    list_display = ("user", "organization", "role", "created_at")
    list_filter = ("organization", "role")
    search_fields = ("user__username", "organization__name")


@admin.register(models.Competition)
class CompetitionAdmin(admin.ModelAdmin):
    list_display = ("name", "organization", "kind", "division", "skill", "state", "start_date")
    list_filter = ("organization", "kind", "division", "skill", "state")
    search_fields = ("name", "organization__name")


@admin.register(models.Registration)
class RegistrationAdmin(admin.ModelAdmin):
    list_display = ("display_name", _org_column("competition__organization"), "competition",
                    "gender", "skill", "status")
    list_filter = ("competition__organization", "status", "competition")
    list_select_related = ("competition__organization",)
    search_fields = ("display_name", "competition__name")


@admin.register(models.Match)
class MatchAdmin(admin.ModelAdmin):
    list_display = ("id", _org_column("competition__organization"), "competition", "session",
                    "round_number", "court", "status")
    list_filter = ("competition__organization", "status", "competition")
    list_select_related = ("competition__organization", "session", "court")
    search_fields = ("competition__name",)


@admin.register(models.Team)
class TeamAdmin(admin.ModelAdmin):
    list_display = ("name", _org_column("competition__organization"), "competition", "is_active")
    list_filter = ("competition__organization", "is_active")
    list_select_related = ("competition__organization",)


@admin.register(models.AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", _org_column("competition__organization"), "competition", "actor", "action")
    list_filter = ("competition__organization", "action")
    readonly_fields = ("competition", "actor", "action", "detail", "created_at")


for m in (models.Court, models.Session, models.TeamMembership, models.Invitation, models.Score,
          models.Bye, models.Notification, models.CourtAdminAssignment):
    admin.site.register(m)