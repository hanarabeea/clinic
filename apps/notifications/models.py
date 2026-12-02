"""Notifications engine (docs/plan/06-notifications-engine.md). Every outgoing message is a `ScheduledMessage`
row (the outbox); only `dispatcher.py` actually sends anything."""

from datetime import time

from django.conf import settings as dj_settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from simple_history.models import HistoricalRecords

from apps.core.models import BaseModel, OrgQuerySet, TenantScopedModel


class QuietPolicy(models.TextChoices):
    DEFER = "defer", _("يتأجل لنهاية ساعات الهدوء")
    SKIP = "skip", _("يتلغي")


class DefaultChannel(models.TextChoices):
    PREFERRED = "preferred", _("حسب المريض")
    WHATSAPP = "whatsapp", _("واتساب")
    EMAIL = "email", _("إيميل")
    BOTH = "both", _("الاتنين")


class NoShowPolicy(models.TextChoices):
    AUTO_REBOOK = "auto_rebook", _("إعادة حجز تلقائي + رسالة")
    NOTIFY = "notify", _("رسالة افتقدناك بس")
    NONE = "none", _("ولا حاجة")


class NoShowQueueMarkAt(models.TextChoices):
    PERIOD_END = "period_end", _("آخر الفترة")
    MANUAL = "manual", _("يدوي")


class NotificationSettings(TenantScopedModel):
    is_enabled = models.BooleanField(_("الرسايل التلقائية شغالة"), default=True)
    quiet_start = models.TimeField(_("ساعات الهدوء من"), default=time(22, 0))
    quiet_end = models.TimeField(_("لحد"), default=time(9, 0))
    quiet_policy = models.CharField(
        _("رسالة جت في ساعات الهدوء"), max_length=10, choices=QuietPolicy.choices, default=QuietPolicy.DEFER
    )
    # 06 §6.5: rescheduled/cancelled messages for today/tomorrow still go out during quiet hours before this time.
    urgent_until = models.TimeField(_("رسايل التعديل/الإلغاء العاجلة مسموحة لحد"), default=time(23, 0))
    default_channel = models.CharField(
        _("القناة الافتراضية"), max_length=10, choices=DefaultChannel.choices, default=DefaultChannel.PREFERRED
    )
    email_fallback = models.BooleanField(_("لو الواتساب فشل ابعت إيميل"), default=True)
    send_prescription_after_visit = models.BooleanField(_("ابعت الروشتة بعد الكشف"), default=False)
    prescription_channel = models.CharField(
        _("قناة الروشتة"), max_length=10, choices=DefaultChannel.choices[1:], default=DefaultChannel.WHATSAPP
    )
    no_show_policy = models.CharField(
        _("سياسة الغياب"), max_length=15, choices=NoShowPolicy.choices, default=NoShowPolicy.AUTO_REBOOK
    )
    no_show_grace_minutes = models.PositiveIntegerField(_("مهلة السماح (دقيقة)"), default=30)
    no_show_queue_mark_at = models.CharField(
        _("الغياب في نظام الدور"),
        max_length=15,
        choices=NoShowQueueMarkAt.choices,
        default=NoShowQueueMarkAt.PERIOD_END,
    )
    auto_rebook_after_days = models.PositiveIntegerField(_("إعادة الحجز بعد (يوم)"), default=7)
    auto_rebook_window_days = models.PositiveIntegerField(_("يدوّر على ميعاد خلال (يوم)"), default=14)
    wa_min_gap_seconds = models.PositiveIntegerField(_("أقل فاصل بين رسايل الواتساب (ثانية)"), default=15)

    # --- replies, waiting list, no-show risk (plan 15 §1.1, §1.3, §1.6) ---
    replies_enabled = models.BooleanField(
        _("المريض يرد بـ1 للتأكيد و2 للإلغاء"),
        default=True,
        help_text=_("بيتضاف سطر للتأكيد والتذكير على الواتساب، والرد بيأكد أو يلغي الحجز لوحده."),
    )
    reply_hint = models.CharField(_("سطر الرد"), max_length=200, default="للتأكيد ابعت 1، وللإلغاء ابعت 2")
    reply_window_hours = models.PositiveSmallIntegerField(_("الرد بيتحسب لحد كام ساعة بعد الرسالة"), default=48)
    waitlist_enabled = models.BooleanField(
        _("لما ميعاد يفضى يتعرض على قايمة الانتظار"),
        default=True,
        help_text=_("بيتعرض على أول واحد مناسب في القايمة على الواتساب، ولو رد بـ1 يتحجزله."),
    )
    waitlist_hold_minutes = models.PositiveSmallIntegerField(_("مهلة الرد على عرض الميعاد (دقيقة)"), default=60)
    no_show_risk_count = models.PositiveSmallIntegerField(
        _('علامة "بيغيب" بعد كام غياب'), default=2, help_text=_("0 = مقفولة.")
    )
    risk_extra_reminder_hours = models.PositiveSmallIntegerField(
        _("تذكير زيادة للي بيغيب قبلها بكام ساعة"), default=3, help_text=_("0 = مفيش تذكير زيادة.")
    )
    # the owner's nightly summary (plan 15 §5.5): numbers only, never a patient's name
    digest_enabled = models.BooleanField(
        _("ملخص اليوم لصاحب العيادة كل ليلة"), default=False,
        help_text=_("زيارات، غياب، إيراد، فروق خزينة، نتايج مستنية، شيكات مستحقة. أرقام بس، من غير أسماء مرضى."),
    )  # fmt: skip
    digest_hour = models.PositiveSmallIntegerField(_("الساعة (0-23)"), default=22)
    digest_whatsapp = models.CharField(_("رقم واتساب للملخص"), max_length=20, blank=True)
    digest_email = models.BooleanField(_("وكمان على إيميل أصحاب العيادة"), default=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("إعدادات الرسايل")
        verbose_name_plural = _("إعدادات الرسايل")
        constraints = [models.UniqueConstraint(fields=["organization"], name="uniq_notification_settings")]

    def __str__(self):
        return f"{self.organization}"

    @classmethod
    def for_org(cls, org):
        return cls.objects.get_or_create(organization=org)[0]


class Event(models.TextChoices):
    BOOKING_CONFIRMED = "booking_confirmed", _("تأكيد الحجز")
    REMINDER = "reminder", _("تذكير")
    RESCHEDULED = "rescheduled", _("تعديل الميعاد")
    CANCELLED = "cancelled", _("إلغاء")
    NO_SHOW_REBOOKED = "no_show_rebooked", _("غياب + إعادة حجز")
    NO_SHOW_MISSED = "no_show_missed", _("غياب (افتقدناك)")
    NEAR_TURN = "near_turn", _("دورك قرّب")
    PRESCRIPTION = "prescription", _("الروشتة")
    FOLLOWUP_DUE = "followup_due", _("ميعاد الإعادة")
    OPERATION_BOOKED = "operation_booked", _("حجز عملية")
    OPERATION_REMINDER = "operation_reminder", _("تذكير بعملية")
    OPERATION_CHANGED = "operation_changed", _("تغيير ميعاد عملية")
    MILESTONE_DUE = "milestone_due", _("محطة متابعة حمل")
    POSTPARTUM = "postpartum", _("متابعة بعد الولادة")
    WAITLIST_OFFER = "waitlist_offer", _("ميعاد فضي (قايمة الانتظار)")
    REPLY_CONFIRMED = "reply_confirmed", _("رد: الميعاد اتأكد")
    CONTRACEPTION_DUE = "contraception_due", _("ميعاد تغيير وسيلة منع الحمل")
    SCREENING_DUE = "screening_due", _("ميعاد مسحة عنق الرحم")
    PATIENT_LINK = "patient_link", _("لينك المريض")
    RX_SCHEDULE = "rx_schedule", _("جدول الأدوية")
    VACCINE_DUE = "vaccine_due", _("ميعاد تطعيم الطفل")
    RECALL = "recall", _("حملة تذكير")
    SYSTEM = "system", _("رد آلي")
    TEST = "test", _("تجربة")


# Events whose text is not a clinic template: a test, an automatic reply (a booking code, the WhatsApp booking
# assistant: text written for that moment, `context["body"]`), a recall campaign (its own text,
# `context["template_body"]`).
FREE_TEXT_EVENTS = (Event.TEST, Event.SYSTEM)
TEMPLATE_EVENTS = [c for c in Event.choices if c[0] not in (Event.TEST, Event.SYSTEM, Event.RECALL)]


class TemplateChannel(models.TextChoices):
    DEFAULT = "default", _("الافتراضية")
    WHATSAPP = "whatsapp", _("واتساب")
    EMAIL = "email", _("إيميل")
    BOTH = "both", _("الاتنين")


class AppliesTo(models.TextChoices):
    ALL = "all", _("الكل")
    SLOTS = "slots", _("بالميعاد بس")
    QUEUE = "queue", _("بالدور بس")


class NotificationTemplate(TenantScopedModel):
    event = models.CharField(_("الحدث"), max_length=20, choices=TEMPLATE_EVENTS)
    name_ar = models.CharField(_("الاسم"), max_length=100)
    offset_minutes = models.PositiveIntegerField(
        _("قبل الميعاد بـ(دقيقة)"), null=True, blank=True, help_text=_("للتذكير بس: 1440 = يوم، 60 = ساعة")
    )
    min_lead_minutes = models.PositiveIntegerField(
        _("أقل وقت متبقي (دقيقة)"),
        default=0,
        help_text=_("لو الباقي على الميعاد أقل من كده وقت الإرسال، متتبعتش"),
    )
    channel = models.CharField(
        _("القناة"), max_length=10, choices=TemplateChannel.choices, default=TemplateChannel.DEFAULT
    )
    body = models.TextField(_("النص"))
    email_subject = models.CharField(_("عنوان الإيميل"), max_length=200, blank=True)
    attach_pdf = models.BooleanField(_("إرفاق PDF"), default=False)
    applies_to_mode = models.CharField(_("ينطبق على"), max_length=10, choices=AppliesTo.choices, default=AppliesTo.ALL)
    is_enabled = models.BooleanField(_("مفعّل"), default=True)
    order = models.PositiveSmallIntegerField(default=0)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("قالب رسالة")
        verbose_name_plural = _("قوالب الرسايل")
        ordering = ["order", "id"]

    def __str__(self):
        return self.name_ar

    def applies_to(self, booking_mode) -> bool:
        return self.applies_to_mode in (AppliesTo.ALL, booking_mode)


class MessageStatus(models.TextChoices):
    PENDING = "pending", _("مستنية")
    SENDING = "sending", _("بتتبعت")
    SENT = "sent", _("اتبعتت")
    FAILED = "failed", _("فشلت")
    CANCELLED = "cancelled", _("اتلغت")
    SKIPPED = "skipped", _("متبعتتش")


class MessageChannel(models.TextChoices):
    WHATSAPP = "whatsapp", _("واتساب")
    EMAIL = "email", _("إيميل")


class ScheduledMessage(TenantScopedModel):
    """The outbox. `rendered_text` is filled at send time so template/data edits are always reflected."""

    patient = models.ForeignKey(
        "patients.Patient", null=True, blank=True, on_delete=models.CASCADE, related_name="scheduled_messages"
    )
    appointment = models.ForeignKey(
        "scheduling.Appointment", null=True, blank=True, on_delete=models.CASCADE, related_name="messages"
    )
    prescription = models.ForeignKey(
        "prescriptions.Prescription", null=True, blank=True, on_delete=models.CASCADE, related_name="messages"
    )
    template = models.ForeignKey(
        NotificationTemplate, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    event = models.CharField(max_length=20, choices=Event.choices)
    channel = models.CharField(max_length=10, choices=MessageChannel.choices)
    recipient = models.CharField(max_length=254, blank=True)
    send_at = models.DateTimeField()
    appointment_version = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=MessageStatus.choices, default=MessageStatus.PENDING)
    status_reason = models.CharField(max_length=200, blank=True)
    # Extra render variables that can't be recomputed at send time (old_date/old_time, patients_ahead, test body).
    context = models.JSONField(default=dict, blank=True)
    rendered_text = models.TextField(blank=True)
    rendered_subject = models.CharField(max_length=250, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True, blank=True)
    dedupe_key = models.CharField(max_length=200, unique=True)
    created_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    objects = OrgQuerySet.as_manager()

    class Meta:
        verbose_name = _("رسالة مجدولة")
        verbose_name_plural = _("الرسايل المجدولة")
        ordering = ["send_at", "id"]
        indexes = [
            models.Index(fields=["status", "send_at", "next_attempt_at"]),
            models.Index(fields=["organization", "-send_at"]),
        ]

    def __str__(self):
        return f"{self.get_event_display()} → {self.get_channel_display()} ({self.status})"

    @property
    def can_retry(self):
        return self.status in (MessageStatus.FAILED, MessageStatus.SKIPPED) and self.event not in (
            Event.TEST,
            Event.SYSTEM,
        )

    @property
    def can_cancel(self):
        return self.status == MessageStatus.PENDING


class SchedulerHeartbeat(BaseModel):
    """One row per scheduler name; screens warn when `beat_at` is older than 2 minutes (06 §6.2)."""

    name = models.CharField(max_length=50, unique=True)
    beat_at = models.DateTimeField()
    pid = models.PositiveIntegerField(default=0)
    host = models.CharField(max_length=100, blank=True)

    def __str__(self):
        return f"{self.name} @ {self.beat_at}"


class ReplyAction(models.TextChoices):
    NONE = "", _("رسالة")
    CONFIRMED = "confirmed", _("أكد الميعاد")
    CANCELLED = "cancelled", _("لغى الميعاد")
    WAITLIST_BOOKED = "waitlist_booked", _("قبل الميعاد الفاضي واتحجز")
    WAITLIST_DECLINED = "waitlist_declined", _("رفض الميعاد الفاضي")
    TOO_LATE = "too_late", _("رد متأخر")
    BOT = "bot", _("رد عليه مساعد الحجز")


class InboundMessage(TenantScopedModel):
    """Messages patients send to the clinic's WhatsApp (06 §6.7). A "1" / "2" answering one of our messages is acted on
    by `replies.handle` (plan 15 §1.1: confirm / cancel / take a freed slot), and `action` says what it did; anything
    else waits in the reception inbox until someone marks it handled."""

    patient = models.ForeignKey(
        "patients.Patient", null=True, blank=True, on_delete=models.SET_NULL, related_name="inbound_messages"
    )
    from_number = models.CharField(max_length=20)
    body = models.TextField(blank=True)
    provider_message_id = models.CharField(max_length=250, unique=True)
    received_at = models.DateTimeField(default=timezone.now)
    appointment = models.ForeignKey(
        "scheduling.Appointment", null=True, blank=True, on_delete=models.SET_NULL, related_name="replies"
    )
    action = models.CharField(max_length=20, choices=ReplyAction.choices, blank=True, default="")
    action_note = models.CharField(max_length=300, blank=True)
    handled_at = models.DateTimeField(null=True, blank=True)
    handled_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        verbose_name = _("رسالة واردة")
        verbose_name_plural = _("الرسايل الواردة")
        ordering = ["-received_at"]

    def __str__(self):
        return f"{self.from_number} @ {self.received_at:%Y-%m-%d %H:%M}"
