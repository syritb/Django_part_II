"""Django's built-in admin (at /django-admin/) — a power-user back door.
Directors normally use the CourtFlow screens instead."""
from django.contrib import admin

from . import models


@admin.register(models.Competition)
class CompetitionAdmin(admin.ModelAdmin):
    list_display = ("name", "organization", "kind", "division", "skill", "state", "start_date")
    list_filter = ("kind", "division", "skill", "state")
    search_fields = ("name",)


@admin.register(models.Registration)
class RegistrationAdmin(admin.ModelAdmin):
    list_display = ("display_name", "competition", "gender", "skill", "status")
    list_filter = ("status", "competition")
    search_fields = ("display_name",)


@admin.register(models.Match)
class MatchAdmin(admin.ModelAdmin):
    list_display = ("id", "competition", "session", "round_number", "court", "status", "version")
    list_filter = ("status", "competition")


@admin.register(models.AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", "competition", "actor", "action")
    list_filter = ("action",)
    readonly_fields = ("competition", "actor", "action", "detail", "created_at")


for m in (models.Organization, models.OrganizationMembership, models.Court, models.Session,
          models.Team, models.TeamMembership, models.Invitation, models.Score, models.Bye,
          models.Notification, models.CourtAdminAssignment):
    admin.site.register(m)
