from django.contrib import admin
from simple_history.admin import SimpleHistoryAdmin

from .models import Attachment, IntakeAnswer, IntakeQuestion, Visit, Vitals


@admin.register(Visit)
class VisitAdmin(SimpleHistoryAdmin):
    list_display = ("patient", "doctor", "organization", "status", "started_at", "finished_at")
    list_filter = ("organization", "status")
    raw_id_fields = ("appointment", "patient")


@admin.register(Vitals)
class VitalsAdmin(SimpleHistoryAdmin):
    list_display = ("visit", "weight_kg", "bp_systolic", "bp_diastolic", "pulse", "recorded_at")
    raw_id_fields = ("visit",)


@admin.register(Attachment)
class AttachmentAdmin(SimpleHistoryAdmin):
    list_display = ("patient", "organization", "kind", "title", "content_type", "taken_on", "is_archived")
    list_filter = ("organization", "kind", "is_archived")
    raw_id_fields = ("patient", "visit")


@admin.register(IntakeQuestion)
class IntakeQuestionAdmin(admin.ModelAdmin):
    list_display = ("text", "organization", "kind", "target", "specialty", "is_active")
    list_filter = ("organization", "kind", "is_active")


@admin.register(IntakeAnswer)
class IntakeAnswerAdmin(admin.ModelAdmin):
    list_display = ("patient", "question", "source", "confirmed_at")
    raw_id_fields = ("patient", "question", "recorded_by", "confirmed_by")
