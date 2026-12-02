"""Prescriptions (docs/plan/02-database-schema.md §2.7, 05-prescription-pdf.md). A `final` prescription is
immutable: editing it creates a new revision (`RX-2026-00042-R1`). Nothing here is ever hard-deleted."""

from django.conf import settings as dj_settings
from django.core.validators import MaxValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _
from simple_history.models import HistoricalRecords

from apps.core.models import OrgQuerySet, TenantScopedModel

# Suggested values for Drug.form / PrescriptionItem.form (free text is allowed).
DRUG_FORMS = ["قرص", "كبسولة", "شراب", "حقن", "نقط", "نقط أنف", "كريم", "بخاخ", "لبوس", "فوار", "أكياس"]


class DrugCategory(TenantScopedModel):
    """A category name drugs are tagged with ("Antibiotics", "NSAIDs"...). Shared across the clinic's doctors;
    each doctor chooses which ones to show, and in what order, through `DoctorCategory`."""

    name = models.CharField(_("التصنيف"), max_length=100)

    class Meta:
        verbose_name = _("تصنيف أدوية")
        verbose_name_plural = _("تصنيفات الأدوية")
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["organization", "name"], name="uniq_drug_category_name")]

    def __str__(self):
        return self.name


class CategoryLevel(models.TextChoices):
    PRIMARY = "primary", "Primary"
    COMMON = "common", "Common"
    OCCASIONAL = "occasional", "Occasional"
    NOT_TYPICAL = "not_typical", "Not typical"


class DoctorCategory(TenantScopedModel):
    """One doctor's category buttons in the prescription builder, in order (seeded from the specialty preset)."""

    doctor = models.ForeignKey("doctors.Doctor", on_delete=models.CASCADE, related_name="drug_categories")
    category = models.ForeignKey(DrugCategory, on_delete=models.CASCADE, related_name="doctor_entries")
    order = models.PositiveSmallIntegerField(default=0)
    level = models.CharField(max_length=12, choices=CategoryLevel.choices, default=CategoryLevel.PRIMARY)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["order", "id"]
        constraints = [models.UniqueConstraint(fields=["doctor", "category"], name="uniq_doctor_category")]

    def __str__(self):
        return f"{self.doctor} — {self.category}"


class Drug(TenantScopedModel):
    name = models.CharField(_("الاسم التجاري"), max_length=150, db_index=True)
    generic_name = models.CharField(_("الاسم العلمي"), max_length=400, blank=True)
    form = models.CharField(_("الشكل"), max_length=20, blank=True)
    strength = models.CharField(_("التركيز"), max_length=50, blank=True)
    aliases_ar = models.JSONField(_("أسماء بالعربي"), default=list, blank=True)
    default_instructions = models.CharField(_("الجرعة الافتراضية"), max_length=200, blank=True)
    default_duration = models.CharField(_("المدة الافتراضية"), max_length=100, blank=True)
    manufacturer = models.CharField(_("الشركة"), max_length=150, blank=True)
    # "eg-db" = imported from the Egyptian drug database (apps/prescriptions/data/README.md); "" = added by the clinic.
    source = models.CharField(max_length=20, blank=True, db_index=True)
    categories = models.ManyToManyField(DrugCategory, blank=True, related_name="drugs", verbose_name=_("التصنيفات"))
    usage_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = _("دوا")
        verbose_name_plural = _("الأدوية")
        ordering = ["-usage_count", "name"]
        constraints = [models.UniqueConstraint(fields=["organization", "name"], name="uniq_drug_name_per_org")]

    def __str__(self):
        return self.name


class PhraseKind(models.TextChoices):
    DOSE = "dose", _("الجرعة")
    FREQUENCY = "frequency", _("التكرار")
    TIMING = "timing", _("التوقيت")
    DURATION = "duration", _("المدة")


class DosePhrase(TenantScopedModel):
    text = models.CharField(max_length=100)
    kind = models.CharField(max_length=10, choices=PhraseKind.choices)
    order = models.PositiveSmallIntegerField(default=0)
    usage_count = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = _("جملة جاهزة")
        verbose_name_plural = _("الجمل الجاهزة")
        ordering = ["kind", "order", "id"]

    def __str__(self):
        return self.text


class PageSize(models.TextChoices):
    A5 = "A5", "A5"
    A4 = "A4", "A4"


class PrintMode(models.TextChoices):
    FULL = "full", _("تصميم كامل")
    PREPRINTED = "preprinted", _("ورق العيادة المطبوع")


class VoiceEngine(models.TextChoices):
    AUTO = "auto", _("تلقائي، المتصفح لو فيه إنترنت، والجهاز لو مفيش")
    LOCAL = "local", _("على الجهاز بس، الصوت مايطلعش برّه الجهاز خالص")
    BROWSER = "browser", _("المتصفح بس (Chrome / Edge، محتاج إنترنت)")


class PrescriptionSettings(TenantScopedModel):
    page_size = models.CharField(_("مقاس الورق"), max_length=2, choices=PageSize.choices, default=PageSize.A5)
    print_mode = models.CharField(_("وضع الطباعة"), max_length=10, choices=PrintMode.choices, default=PrintMode.FULL)
    margin_top_mm = models.PositiveSmallIntegerField(_("هامش فوق (مم)"), default=45)
    margin_bottom_mm = models.PositiveSmallIntegerField(_("هامش تحت (مم)"), default=25)
    margin_right_mm = models.PositiveSmallIntegerField(_("هامش يمين (مم)"), default=12)
    margin_left_mm = models.PositiveSmallIntegerField(_("هامش شمال (مم)"), default=12)
    voice_dictation_enabled = models.BooleanField(_("الإملاء الصوتي"), default=True)
    voice_engine = models.CharField(
        _("محرك الصوت"),
        max_length=10,
        choices=VoiceEngine.choices,
        default=VoiceEngine.AUTO,
        help_text=_("على الجهاز: من غير إنترنت (لازم يتسطب مرة واحدة). المتصفح: Chrome / Edge ومحتاج إنترنت."),
    )
    reception_can_reprint = models.BooleanField(_("الاستقبال تقدر تعيد طباعة الروشتات"), default=False)
    verify_days = models.PositiveSmallIntegerField(
        _("كود التحقق (QR) صالح لمدة (يوم)"),
        default=90,
        validators=[MaxValueValidator(3650)],
        help_text=_("بعدها الصيدلي يشوف إن الروشتة قديمة. 0 = من غير مدة."),
    )
    qr_on_print = models.BooleanField(_("اطبع كود تحقق (QR) على الروشتة"), default=True)
    lactation_months = models.PositiveSmallIntegerField(
        _("تحذيرات الرضاعة لحد كام شهر بعد الولادة"),
        default=6,
        validators=[MaxValueValidator(36)],
        help_text=_("بعد ولادة طفل عايش، الأدوية بتتراجع على الرضاعة المدة دي. 0 = مقفول."),
    )

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("إعدادات الروشتة")
        verbose_name_plural = _("إعدادات الروشتة")
        constraints = [models.UniqueConstraint(fields=["organization"], name="uniq_rx_settings")]

    def __str__(self):
        return f"{self.organization}"

    @classmethod
    def for_org(cls, org):
        return cls.objects.get_or_create(organization=org)[0]


class PrescriptionSequence(TenantScopedModel):
    """One row per org+year; `services.next_number()` increments it under select_for_update()."""

    year = models.PositiveSmallIntegerField()
    last = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["organization", "year"], name="uniq_rx_seq_year")]


class ItemSource(models.TextChoices):
    TYPED = "", _("كتبها الدكتور")
    DIAGNOSIS = "diagnosis", _("مقترح حسب التشخيص")
    PREVIOUS = "previous", _("من الروشتة اللي فاتت")
    PAIRED = "paired", _("بيتكتب معاه عادة")


class RxStatus(models.TextChoices):
    DRAFT = "draft", _("مسودة")
    FINAL = "final", _("معتمدة")
    VOIDED = "voided", _("ملغية")


def pdf_upload_to(instance, filename):
    return f"org_{instance.organization_id}/prescriptions/{instance.issued_at:%Y}/{filename}"


class Prescription(TenantScopedModel):
    visit = models.ForeignKey("clinical.Visit", null=True, blank=True, on_delete=models.PROTECT,
                              related_name="prescriptions")  # fmt: skip
    patient = models.ForeignKey("patients.Patient", on_delete=models.PROTECT, related_name="prescriptions")
    doctor = models.ForeignKey("doctors.Doctor", on_delete=models.PROTECT, related_name="prescriptions")
    number = models.CharField(max_length=30, blank=True)  # assigned when final; revisions share the base number
    revision = models.PositiveSmallIntegerField(default=0)
    revision_of = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="revisions")
    status = models.CharField(max_length=10, choices=RxStatus.choices, default=RxStatus.DRAFT)
    advice = models.TextField(_("نصايح"), blank=True)
    next_visit_date = models.DateField(_("الزيارة الجاية"), null=True, blank=True)
    patient_snapshot = models.JSONField(default=dict, blank=True)
    doctor_snapshot = models.JSONField(default=dict, blank=True)
    allergy_ack = models.JSONField(default=list, blank=True)  # warnings the doctor confirmed before finalizing
    send_to_patient = models.BooleanField(_("ابعتها للمريض"), default=True)
    pdf_full = models.FileField(upload_to=pdf_upload_to, blank=True)
    issued_at = models.DateTimeField(null=True, blank=True)
    issued_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="+")  # fmt: skip
    void_reason = models.CharField(max_length=200, blank=True)
    # the printed QR opens /v/<token>/ (phase 32): valid / voided / replaced / expired, no patient data
    verify_token = models.CharField(max_length=24, blank=True, db_index=True)
    printed_at = models.DateTimeField(null=True, blank=True)  # last printed (phase 33: the states)

    objects = OrgQuerySet.as_manager()
    history = HistoricalRecords()

    class Meta:
        verbose_name = _("روشتة")
        verbose_name_plural = _("الروشتات")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "number", "revision"],
                condition=~models.Q(number=""),
                name="uniq_rx_number_revision",
            )
        ]

    def __str__(self):
        return self.display_number or f"draft #{self.pk}"

    @property
    def display_number(self):
        if not self.number:
            return ""
        return f"{self.number}-R{self.revision}" if self.revision else self.number

    @property
    def is_editable(self):
        return self.status == RxStatus.DRAFT

    STATE_LABELS = {
        "draft": _("مسودة"),
        "review": _("محتاجة مراجعة"),
        "approved": _("معتمدة"),
        "printed": _("اتطبعت"),
        "sent": _("اتبعتت للمريض"),
        "voided": _("ملغية"),
    }

    @property
    def state(self) -> str:
        """Where it stands (docs/plan/16 phase 33), computed, never stored: a draft with lines still to confirm is
        "review"; a final one is "sent" once a copy or the schedule reached the patient, else "printed" once printed.
        Lists set `_rx_state` for all rows at once (`services.with_states`)."""
        if getattr(self, "_rx_state", None):
            return self._rx_state
        if self.status == RxStatus.VOIDED:
            return "voided"
        if self.status == RxStatus.DRAFT:
            return "review" if self.items.filter(needs_review=True).exists() else "draft"
        from apps.notifications.models import MessageStatus, ScheduledMessage

        sent = ScheduledMessage.objects.filter(status=MessageStatus.SENT).filter(
            models.Q(prescription=self) | models.Q(dedupe_key__startswith=f"rxsched:{self.pk}:")
        )
        if sent.exists():
            return "sent"
        return "printed" if self.printed_at else "approved"

    @property
    def state_label(self):
        return self.STATE_LABELS[self.state]


class PrescriptionItem(TenantScopedModel):
    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name="items")
    drug = models.ForeignKey(Drug, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    drug_name = models.CharField(_("الدوا"), max_length=150)
    form = models.CharField(_("الشكل"), max_length=20, blank=True)
    instructions = models.CharField(_("الجرعة"), max_length=250, blank=True)
    duration = models.CharField(_("المدة"), max_length=100, blank=True)
    notes = models.CharField(_("ملاحظات"), max_length=200, blank=True)
    order = models.PositiveSmallIntegerField(default=0)
    # Phase 8: lines added by voice must be confirmed by the doctor before the prescription can be finalized.
    needs_review = models.BooleanField(default=False)
    # where the line came from (docs/plan/16 phase 29): typed by the doctor ("") or a suggestion the doctor accepted,
    # and why it was suggested. Later changes are in the item's history; the approval is the prescription's.
    source = models.CharField(max_length=20, choices=ItemSource.choices, blank=True, default="")
    source_reason = models.CharField(max_length=200, blank=True)
    # dose shorthand (phase 30): what the doctor typed ("1x3x5") and how it was read, kept next to the printed text
    dose_input = models.CharField(max_length=60, blank=True)
    dose_parsed = models.JSONField(default=dict, blank=True)
    # "or any brand with the same active ingredient" printed on the line (phase 30)
    allow_substitute = models.BooleanField(_("يقبل بديل"), default=False)

    history = HistoricalRecords()

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.drug_name


class PrescribingPreference(TenantScopedModel):
    """What one doctor's suggestions may learn from (docs/plan/16 phase 29). Suggestions come only from this doctor's
    approved prescriptions issued after `learn_since`; `hidden` drugs are never suggested."""

    doctor = models.OneToOneField("doctors.Doctor", on_delete=models.CASCADE, related_name="prescribing_preference")
    enabled = models.BooleanField(_("اقتراحات الروشتة شغالة"), default=True)
    learn_since = models.DateTimeField(null=True, blank=True)  # a reset: only approvals after this count
    hidden = models.JSONField(default=list, blank=True)  # suggestion keys ("d<drug pk>" or "n<name>") never shown

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("اقتراحات الروشتة لدكتور")
        verbose_name_plural = _("اقتراحات الروشتة")

    def __str__(self):
        return f"{self.doctor} suggestions"

    @classmethod
    def for_doctor(cls, doctor):
        return cls.objects.get_or_create(doctor=doctor, defaults={"organization": doctor.organization})[0]


class RequestKind(models.TextChoices):
    LAB = "lab", _("تحليل")
    IMAGING = "imaging", _("أشعة")
    OTHER = "other", _("أخرى")


class PrescriptionRequest(TenantScopedModel):
    """A lab test / imaging requested on the prescription ("الطلبات"), printed under the medicines. Same lifecycle as
    the lines: editable on a draft, frozen once the prescription is final, copied to a revision."""

    prescription = models.ForeignKey(Prescription, on_delete=models.CASCADE, related_name="requests")
    kind = models.CharField(_("النوع"), max_length=10, choices=RequestKind.choices, default=RequestKind.LAB)
    name = models.CharField(_("الطلب"), max_length=150)
    notes = models.CharField(_("ملاحظة"), max_length=200, blank=True)
    order = models.PositiveSmallIntegerField(default=0)

    history = HistoricalRecords()

    class Meta:
        ordering = ["order", "id"]
        verbose_name = _("طلب (تحليل / أشعة)")
        verbose_name_plural = _("الطلبات (تحاليل وأشعة)")

    def __str__(self):
        return self.name

    @property
    def is_imaging(self):
        return self.kind == RequestKind.IMAGING


class PrescriptionTemplate(TenantScopedModel):
    doctor = models.ForeignKey("doctors.Doctor", on_delete=models.CASCADE, related_name="rx_templates")
    name = models.CharField(_("اسم القالب"), max_length=100)
    advice = models.TextField(_("نصايح"), blank=True)
    usage_count = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = _("قالب روشتة")
        verbose_name_plural = _("قوالب الروشتات")
        ordering = ["-usage_count", "name"]

    def __str__(self):
        return self.name


class PrescriptionTemplateItem(TenantScopedModel):
    template = models.ForeignKey(PrescriptionTemplate, on_delete=models.CASCADE, related_name="items")
    drug = models.ForeignKey(Drug, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    drug_name = models.CharField(max_length=150)
    form = models.CharField(max_length=20, blank=True)
    instructions = models.CharField(max_length=250, blank=True)
    duration = models.CharField(max_length=100, blank=True)
    notes = models.CharField(max_length=200, blank=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]
