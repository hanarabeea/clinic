from django.contrib import admin

from .models import BookingCode, BotSession, OnlineSettings, PatientLink


@admin.register(OnlineSettings)
class OnlineSettingsAdmin(admin.ModelAdmin):
    list_display = ("organization", "booking_enabled", "bot_enabled", "links_enabled", "days_ahead")


@admin.register(BookingCode)
class BookingCodeAdmin(admin.ModelAdmin):
    list_display = ("organization", "created_at", "expires_at", "attempts", "used_at", "appointment")
    exclude = ("code_hash", "phone")  # never shown: the hash, and the number is in the booking it made
    readonly_fields = ("payload", "ip", "appointment", "expires_at", "attempts", "used_at")


@admin.register(PatientLink)
class PatientLinkAdmin(admin.ModelAdmin):
    list_display = ("patient", "organization", "created_at", "expires_at", "revoked_at", "last_used_at")
    exclude = ("token_hash",)
    raw_id_fields = ("patient", "created_by")


@admin.register(BotSession)
class BotSessionAdmin(admin.ModelAdmin):
    list_display = ("organization", "step", "created_at", "expires_at", "closed_at")
    exclude = ("phone",)
    raw_id_fields = ("patient",)
