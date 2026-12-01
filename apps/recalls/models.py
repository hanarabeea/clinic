"""Recall campaigns (docs/plan/15-enhancements.md §4.4): reception picks a list (overdue follow-ups, cervical screening
due, contraception to change, the six-week check after a birth, patients not seen for a year), looks it over, and
sends one message to the ones chosen, through the outbox. Who got what is kept, so nobody is asked twice in a row."""

from django.conf import settings as dj_settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.core.models import TenantScopedModel


class RecallKind(models.TextChoices):
    FOLLOWUP = "followup", _("إعادات محتاجة حجز")
    SCREENING = "screening", _("مسحة عنق الرحم")
    CONTRACEPTION = "contraception", _("تغيير وسيلة منع الحمل")
    POSTPARTUM = "postpartum", _("متابعة بعد الولادة")
    LAPSED = "lapsed", _("ماجوش من سنة")


class RecallCampaign(TenantScopedModel):
    kind = models.CharField(max_length=14, choices=RecallKind.choices)
    body = models.TextField(_("نص الرسالة"))
    sent_count = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        verbose_name = _("حملة تذكير")
        verbose_name_plural = _("حملات التذكير")
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.get_kind_display()} {self.created_at:%Y-%m-%d}"


class RecallRecipient(TenantScopedModel):
    campaign = models.ForeignKey(RecallCampaign, on_delete=models.CASCADE, related_name="recipients")
    patient = models.ForeignKey("patients.Patient", on_delete=models.CASCADE, related_name="recalls")
    message = models.ForeignKey(
        "notifications.ScheduledMessage", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        verbose_name = _("مستلم حملة")
        verbose_name_plural = _("مستلمو الحملات")
        constraints = [models.UniqueConstraint(fields=["campaign", "patient"], name="uniq_recall_recipient")]

    def __str__(self):
        return f"{self.campaign_id}: {self.patient_id}"
