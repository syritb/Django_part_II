from django.contrib import admin

from .models import Profile


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ("display_name", "user", "gender", "skill")
    list_filter = ("gender", "skill")
    search_fields = ("display_name", "user__username", "user__email")
