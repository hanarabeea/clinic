"""Results of lab tests and imaging (plan 15 §2.2): what came back for what the doctor asked for.

One `LabResult` row per value: a request "CBC" on a prescription is answered by three rows (Hb, WBC, platelets),
each linked to the request. A request with no row is "waiting for its result"; a request that will not be done gets
one row with `not_done`. The flag (low / high / abnormal) is worked out once, when the value is entered, from the
range the catalog had then (kept on the row), so a later change of range never rewrites an old result. Nothing is
deleted: a wrong row is `is_removed`.
"""

from django.conf import settings as dj_settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from simple_history.models import HistoricalRecords

from apps.core.models import TenantScopedModel


class Flag(models.TextChoices):
    NORMAL = "", _("طبيعي")
    LOW = "low", _("أقل من الطبيعي")
    HIGH = "high", _("أعلى من الطبيعي")
    ABNORMAL = "abnormal", _("غير طبيعي")


class LabResult(TenantScopedModel):
    patient = models.ForeignKey("patients.Patient", on_delete=models.PROTECT, related_name="lab_results")
    request = models.ForeignKey(
        "prescriptions.PrescriptionRequest", null=True, blank=True, on_delete=models.PROTECT, related_name="results"
    )
    test = models.CharField(max_length=20, blank=True)  # catalog key; blank = a free result
    name = models.CharField(_("التحليل"), max_length=150)
    taken_on = models.DateField(_("تاريخ التحليل"))
    value_num = models.DecimalField(_("القيمة"), max_digits=10, decimal_places=3, null=True, blank=True)
    value_text = models.CharField(_("النتيجة"), max_length=300, blank=True)
    unit = models.CharField(max_length=30, blank=True)
    ref_low = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    ref_high = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    flag = models.CharField(max_length=10, choices=Flag.choices, blank=True, default="")
    attachment = models.ForeignKey(
        "clinical.Attachment", null=True, blank=True, on_delete=models.SET_NULL, related_name="results"
    )
    not_done = models.BooleanField(default=False)
    notes = models.CharField(_("ملاحظات"), max_length=300, blank=True)
    entered_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    entered_at = models.DateTimeField(default=timezone.now)
    reviewed_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=300, blank=True)
    is_removed = models.BooleanField(default=False)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("نتيجة")
        verbose_name_plural = _("النتايج")
        ordering = ["-taken_on", "-id"]
        indexes = [
            models.Index(fields=["organization", "patient", "test", "-taken_on"]),
            models.Index(fields=["organization", "reviewed_at"]),
        ]

    def __str__(self):
        return f"{self.name}: {self.display_value}"

    @property
    def display_value(self) -> str:
        if self.not_done:
            return str(_("ما اتعملش"))
        if self.value_num is not None:
            value = f"{self.value_num.normalize():f}"
            return f"{value} {self.unit}".strip()
        return self.value_text

    @property
    def is_abnormal(self) -> bool:
        return bool(self.flag)

    @property
    def range_label(self) -> str:
        low, high = self.ref_low, self.ref_high
        if low is not None and high is not None:
            return f"{low.normalize():f}-{high.normalize():f}"
        if low is not None:
            return f">= {low.normalize():f}"
        if high is not None:
            return f"<= {high.normalize():f}"
        return ""
