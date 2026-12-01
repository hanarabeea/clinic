from django.contrib import admin

from .models import RecallCampaign, RecallRecipient


class RecipientInline(admin.TabularInline):
    model = RecallRecipient
    extra = 0
    raw_id_fields = ("patient", "message")


@admin.register(RecallCampaign)
class RecallCampaignAdmin(admin.ModelAdmin):
    list_display = ("kind", "organization", "created_at", "sent_count", "created_by")
    list_filter = ("organization", "kind")
    inlines = [RecipientInline]
