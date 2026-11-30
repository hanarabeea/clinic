from django.contrib import admin

from .models import LabResult


@admin.register(LabResult)
class LabResultAdmin(admin.ModelAdmin):
    list_display = ("patient", "name", "taken_on", "value_num", "value_text", "flag", "reviewed_at", "is_removed")
    list_filter = ("organization", "flag", "not_done")
    search_fields = ("name", "patient__full_name")
    raw_id_fields = ("patient", "request", "attachment")
