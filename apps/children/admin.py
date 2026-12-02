from django.contrib import admin
from simple_history.admin import SimpleHistoryAdmin

from .models import ChildSettings, GrowthMeasurement, VaccinationRecord, Vaccine


@admin.register(ChildSettings)
class ChildSettingsAdmin(SimpleHistoryAdmin):
    list_display = ("organization", "reminders_enabled", "remind_days_before", "follow_until_years")


@admin.register(Vaccine)
class VaccineAdmin(SimpleHistoryAdmin):
    list_display = ("name", "dose", "due_months", "grace_days", "compulsory", "is_active", "organization")
    list_filter = ("organization", "is_active", "compulsory")


@admin.register(VaccinationRecord)
class VaccinationRecordAdmin(SimpleHistoryAdmin):
    list_display = ("patient", "name", "given_on", "place", "is_removed")
    list_filter = ("organization", "place", "is_removed")
    search_fields = ("name", "patient__full_name")
    raw_id_fields = ("patient", "vaccine")


@admin.register(GrowthMeasurement)
class GrowthMeasurementAdmin(SimpleHistoryAdmin):
    list_display = ("patient", "measured_on", "weight_kg", "length_cm", "head_cm", "is_removed")
    list_filter = ("organization", "is_removed")
    search_fields = ("patient__full_name",)
    raw_id_fields = ("patient",)
