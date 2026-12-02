"""A child's own follow-up (plan 17 B): the vaccination schedule the clinic follows (seeded from the Ministry of Health
schedule), the shots each child got, and growth measurements read against the WHO standards (`children.growth`).

Medical records: nothing here is deleted. A row written by mistake is `is_removed`; a vaccine the clinic stops
following is switched off.
"""

from django.conf import settings as dj_settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _
from simple_history.models import HistoricalRecords

from apps.core.models import TenantScopedModel


class ChildSettings(TenantScopedModel):
    """The clinic's vaccination reminders (Settings → التطعيمات)."""

    reminders_enabled = models.BooleanField(_("ابعت تذكير بميعاد التطعيم للأهل"), default=True)
    remind_days_before = models.PositiveSmallIntegerField(
        _("قبل الميعاد بـ (يوم)"), default=3, validators=[MaxValueValidator(30)]
    )
    follow_until_years = models.PositiveSmallIntegerField(
        _("متابعة الطفل لحد سن (سنة)"), default=16, validators=[MinValueValidator(1), MaxValueValidator(18)]
    )

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("إعدادات الأطفال")
        verbose_name_plural = _("إعدادات الأطفال")
        constraints = [models.UniqueConstraint(fields=["organization"], name="uniq_child_settings")]

    def __str__(self):
        return f"{self.organization} child settings"

    @classmethod
    def for_org(cls, org):
        return cls.objects.get_or_create(organization=org)[0]


class Vaccine(TenantScopedModel):
    """One dose of the schedule the clinic follows, given at an age (months from birth; 0 = at birth)."""

    name = models.CharField(_("التطعيم"), max_length=120)
    dose = models.CharField(_("الجرعة"), max_length=60, blank=True)
    protects = models.CharField(_("ضد"), max_length=200, blank=True)
    amount = models.CharField(_("الكمية"), max_length=40, blank=True)
    route = models.CharField(_("طريقة الإعطاء"), max_length=80, blank=True)
    due_months = models.PositiveSmallIntegerField(_("السن (شهر)"), validators=[MaxValueValidator(216)])
    grace_days = models.PositiveSmallIntegerField(
        _("يتاخد في خلال (يوم)"), default=30, validators=[MaxValueValidator(365)],
        help_text=_("بعد الميعاد بالمدة دي يتحسب متأخر."),
    )  # fmt: skip
    compulsory = models.BooleanField(_("إجباري (وزارة الصحة)"), default=True)
    order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(_("مفعّل"), default=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("تطعيم في الجدول")
        verbose_name_plural = _("جدول التطعيمات")
        ordering = ["due_months", "order", "id"]

    def __str__(self):
        return f"{self.name} ({self.due_months})"


class VaccinationRecord(TenantScopedModel):
    """A shot a child got: in the clinic, at the health office, or written from her card."""

    class Place(models.TextChoices):
        CLINIC = "clinic", _("في العيادة")
        HEALTH_OFFICE = "office", _("في مكتب الصحة")
        ELSEWHERE = "other", _("مكان تاني")

    patient = models.ForeignKey("patients.Patient", on_delete=models.PROTECT, related_name="vaccinations")
    vaccine = models.ForeignKey(Vaccine, null=True, blank=True, on_delete=models.PROTECT, related_name="records")
    name = models.CharField(_("التطعيم"), max_length=120)  # as it was when written (or an extra vaccine)
    given_on = models.DateField(_("اتاخد يوم"))
    place = models.CharField(_("المكان"), max_length=8, choices=Place.choices, default=Place.HEALTH_OFFICE)
    lot = models.CharField(_("رقم التشغيلة"), max_length=40, blank=True)
    notes = models.CharField(_("ملاحظات"), max_length=200, blank=True)
    recorded_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    is_removed = models.BooleanField(default=False)
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("تطعيم اتاخد")
        verbose_name_plural = _("التطعيمات اللي اتاخدت")
        ordering = ["given_on", "id"]
        indexes = [models.Index(fields=["organization", "patient"])]

    def __str__(self):
        return f"{self.name} {self.given_on}"


class GrowthMeasurement(TenantScopedModel):
    """Weight, length / height and head circumference on one day (any of them may be blank)."""

    patient = models.ForeignKey("patients.Patient", on_delete=models.PROTECT, related_name="growth_measurements")
    measured_on = models.DateField(_("يوم القياس"))
    weight_kg = models.DecimalField(
        _("الوزن (كجم)"), max_digits=5, decimal_places=3, null=True, blank=True,
        validators=[MinValueValidator(0.3), MaxValueValidator(150)],
    )  # fmt: skip
    length_cm = models.DecimalField(
        _("الطول (سم)"), max_digits=4, decimal_places=1, null=True, blank=True,
        validators=[MinValueValidator(25), MaxValueValidator(220)],
    )  # fmt: skip
    head_cm = models.DecimalField(
        _("محيط الرأس (سم)"), max_digits=4, decimal_places=1, null=True, blank=True,
        validators=[MinValueValidator(20), MaxValueValidator(70)],
    )  # fmt: skip
    notes = models.CharField(_("ملاحظات"), max_length=200, blank=True)
    recorded_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    is_removed = models.BooleanField(default=False)
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("قياس نمو")
        verbose_name_plural = _("قياسات النمو")
        ordering = ["measured_on", "id"]
        indexes = [models.Index(fields=["organization", "patient"])]

    def __str__(self):
        return f"{self.patient_id} {self.measured_on}"
