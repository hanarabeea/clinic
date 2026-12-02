from django.contrib import admin
from simple_history.admin import SimpleHistoryAdmin

from .models import (
    AntenatalVisit,
    FertilityCycle,
    FollicleScan,
    Milestone,
    MilestoneCheck,
    ObstetricProfile,
    ObstetricSettings,
    Pregnancy,
    PregnancyHistory,
)


@admin.register(ObstetricProfile)
class ObstetricProfileAdmin(SimpleHistoryAdmin):
    list_display = ("patient", "organization", "blood_group", "cycle_days")
    list_filter = ("organization", "blood_group")
    raw_id_fields = ("patient",)


@admin.register(Pregnancy)
class PregnancyAdmin(SimpleHistoryAdmin):
    list_display = ("patient", "organization", "status", "edd", "edd_method", "fetuses", "risk_level")
    list_filter = ("organization", "status", "edd_method", "risk_level")
    raw_id_fields = ("patient", "doctor", "created_by")
    date_hierarchy = "edd"


@admin.register(PregnancyHistory)
class PregnancyHistoryAdmin(SimpleHistoryAdmin):
    list_display = ("patient", "organization", "year", "outcome", "weeks", "living_children", "is_removed")
    list_filter = ("organization", "outcome", "is_removed")
    raw_id_fields = ("patient", "pregnancy", "recorded_by")


@admin.register(AntenatalVisit)
class AntenatalVisitAdmin(SimpleHistoryAdmin):
    list_display = ("visit", "organization", "pregnancy", "ga_days", "fundal_height_cm", "fetal_heart_rate")
    list_filter = ("organization",)
    raw_id_fields = ("visit", "pregnancy")


@admin.register(Milestone)
class MilestoneAdmin(admin.ModelAdmin):
    list_display = ("name", "organization", "kind", "from_week", "to_week", "is_active", "reviewed_at")
    list_filter = ("organization", "kind", "is_active")
    readonly_fields = ("reviewed_by", "reviewed_at")

    def save_model(self, request, obj, form, change):
        from .services import save_milestone

        save_milestone(obj, changed=form.changed_data if change else ())


@admin.register(MilestoneCheck)
class MilestoneCheckAdmin(SimpleHistoryAdmin):
    list_display = ("pregnancy", "milestone", "done_on", "recorded_by")
    raw_id_fields = ("pregnancy", "milestone", "recorded_by")


@admin.register(ObstetricSettings)
class ObstetricSettingsAdmin(SimpleHistoryAdmin):
    list_display = ("organization", "pap_interval_years", "contraception_remind_days", "reminders_enabled")


class FollicleScanInline(admin.TabularInline):
    model = FollicleScan
    extra = 0
    fields = ("scanned_on", "right_mm", "left_mm", "endometrium_mm", "notes", "is_removed")


@admin.register(FertilityCycle)
class FertilityCycleAdmin(SimpleHistoryAdmin):
    list_display = ("patient", "organization", "kind", "started_on", "outcome", "transfer_on")
    list_filter = ("organization", "kind", "outcome")
    raw_id_fields = ("patient", "doctor", "pregnancy", "created_by")
    inlines = [FollicleScanInline]


@admin.register(FollicleScan)
class FollicleScanAdmin(SimpleHistoryAdmin):
    list_display = ("cycle", "organization", "scanned_on", "endometrium_mm", "is_removed")
    raw_id_fields = ("cycle", "recorded_by")
