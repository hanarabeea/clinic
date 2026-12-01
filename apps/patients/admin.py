from django.contrib import admin

from .models import (
    Allergy,
    ChronicCondition,
    CurrentMedication,
    PastHistoryItem,
    Patient,
    PatientFieldDefinition,
    PatientSequence,
)


@admin.register(Patient)
class PatientAdmin(admin.ModelAdmin):
    list_display = ("full_name", "file_number", "organization", "phone", "is_active")
    list_filter = ("organization", "is_active", "gender")
    search_fields = ("full_name", "phone", "file_number", "national_id")


@admin.register(Allergy)
class AllergyAdmin(admin.ModelAdmin):
    list_display = ("patient", "name", "severity", "is_removed")
    list_filter = ("organization", "severity", "is_removed")

    def get_queryset(self, request):
        return Allergy.all_objects.all()  # the hidden ones too


@admin.register(ChronicCondition)
class ChronicConditionAdmin(admin.ModelAdmin):
    list_display = ("patient", "name", "is_removed")
    list_filter = ("organization", "is_removed")

    def get_queryset(self, request):
        return ChronicCondition.all_objects.all()  # the hidden ones too


@admin.register(PatientFieldDefinition)
class PatientFieldDefinitionAdmin(admin.ModelAdmin):
    list_display = ("label_ar", "key", "scope", "type", "is_active")
    list_filter = ("organization", "scope")


@admin.register(PatientSequence)
class PatientSequenceAdmin(admin.ModelAdmin):
    list_display = ("organization", "last_value")


@admin.register(CurrentMedication)
class CurrentMedicationAdmin(admin.ModelAdmin):
    list_display = ("patient", "name", "dose", "stopped_on")
    list_filter = ("organization",)
    search_fields = ("name",)
    raw_id_fields = ("patient", "drug")


@admin.register(PastHistoryItem)
class PastHistoryItemAdmin(admin.ModelAdmin):
    list_display = ("patient", "kind", "text", "year", "is_removed")
    list_filter = ("organization", "kind")
    raw_id_fields = ("patient",)
