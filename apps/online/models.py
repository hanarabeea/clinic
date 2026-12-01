"""Patients on their own (docs/plan/15-enhancements.md §4.1-4.3): the clinic's booking page, the code that proves the
phone is hers, the WhatsApp booking assistant's conversation, and the personal link to her bookings and prescriptions.

Secrets (the booking code, the link's token) are stored only as SHA-256 hashes.
"""

from django.conf import settings as dj_settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.core.models import TenantScopedModel


class OnlineSettings(TenantScopedModel):
    """One per clinic. Everything starts switched off: the owner decides to open booking to patients."""

    booking_enabled = models.BooleanField(_("صفحة الحجز الأونلاين شغالة"), default=False)
    bot_enabled = models.BooleanField(_('الحجز من الواتساب ("احجز") شغال'), default=False)
    links_enabled = models.BooleanField(_("لينك المريض شغال"), default=False)
    days_ahead = models.PositiveSmallIntegerField(
        _("الحجز لحد كام يوم قدام"), default=14, validators=[MinValueValidator(1), MaxValueValidator(90)]
    )
    min_notice_hours = models.PositiveSmallIntegerField(
        _("أقل وقت قبل الميعاد (ساعة)"), default=2, validators=[MaxValueValidator(72)]
    )
    change_min_hours = models.PositiveSmallIntegerField(
        _("المريض يقدر يلغي أو يغيّر لحد قبل الميعاد بـ (ساعة)"), default=3, validators=[MaxValueValidator(72)]
    )
    link_days = models.PositiveSmallIntegerField(
        _("اللينك شغال لمدة (يوم)"), default=30, validators=[MinValueValidator(1), MaxValueValidator(365)]
    )
    intro = models.CharField(_("كلمة في أول صفحة الحجز"), max_length=300, blank=True)
    show_results = models.BooleanField(_("نتايج التحاليل تظهر في لينك المريض"), default=False)

    class Meta:
        verbose_name = _("إعدادات الحجز الأونلاين")
        verbose_name_plural = _("إعدادات الحجز الأونلاين")
        constraints = [models.UniqueConstraint(fields=["organization"], name="uniq_online_settings")]

    def __str__(self):
        return f"{self.organization} online"

    @classmethod
    def for_org(cls, org):
        return cls.objects.get_or_create(organization=org)[0]


class BookingCode(TenantScopedModel):
    """A booking waiting for the code sent to the phone on WhatsApp. `payload` holds what was chosen (visit type, time,
    name...). Used once; a few wrong tries end it."""

    phone = models.CharField(max_length=20)
    code_hash = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True, blank=True)
    appointment = models.ForeignKey(
        "scheduling.Appointment", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        verbose_name = _("كود حجز")
        verbose_name_plural = _("أكواد الحجز")
        indexes = [models.Index(fields=["organization", "phone", "created_at"])]

    def __str__(self):
        return f"{self.phone[:6]}**** {self.created_at:%Y-%m-%d %H:%M}"


class PatientLink(TenantScopedModel):
    """A personal link a patient gets on WhatsApp: her bookings (cancel / move within the rules), prescriptions and
    invoices. Revoked when a new one is sent, or by reception."""

    patient = models.ForeignKey("patients.Patient", on_delete=models.CASCADE, related_name="links")
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        verbose_name = _("لينك مريض")
        verbose_name_plural = _("لينكات المرضى")

    def __str__(self):
        return f"{self.patient} link {self.created_at:%Y-%m-%d}"


class BotStep(models.TextChoices):
    PATIENT = "patient", _("مين المريض")
    VISIT_TYPE = "visit_type", _("نوع الزيارة")
    TIME = "time", _("الميعاد")


class BotSession(TenantScopedModel):
    """Where one phone number is in the WhatsApp booking conversation. Ends after `bot.IDLE_MINUTES` of quiet."""

    phone = models.CharField(max_length=20)
    patient = models.ForeignKey("patients.Patient", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    step = models.CharField(max_length=12, choices=BotStep.choices)
    data = models.JSONField(default=dict)
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("محادثة حجز واتساب")
        verbose_name_plural = _("محادثات الحجز واتساب")
        indexes = [models.Index(fields=["organization", "phone", "-created_at"])]

    def __str__(self):
        return f"{self.phone[:6]}**** {self.step}"
