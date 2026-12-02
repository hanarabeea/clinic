"""OB/GYN layer on the medical file (docs/plan/14-obgyn-center.md §14.2). Switched on per clinic with
`OrganizationSettings.specialty = "obgyn"`.

Medical records: nothing here is hard-deleted (a wrong obstetric-history row is marked `is_removed`), and every model
keeps its history.
"""

from django.conf import settings as dj_settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from simple_history.models import HistoricalRecords

from apps.core.models import TenantScopedModel

from . import calc


class BloodGroup(models.TextChoices):
    A_POS = "A+", "A+"
    A_NEG = "A-", "A-"
    B_POS = "B+", "B+"
    B_NEG = "B-", "B-"
    AB_POS = "AB+", "AB+"
    AB_NEG = "AB-", "AB-"
    O_POS = "O+", "O+"
    O_NEG = "O-", "O-"


class Flow(models.TextChoices):
    LIGHT = "light", _("قليلة")
    NORMAL = "normal", _("عادية")
    HEAVY = "heavy", _("كتيرة")


class PeriodPain(models.TextChoices):
    NONE = "none", _("مفيش")
    MILD = "mild", _("خفيف")
    SEVERE = "severe", _("شديد")


class Contraception(models.TextChoices):
    NONE = "none", _("مفيش")
    PILLS = "pills", _("حبوب")
    COPPER_IUD = "copper_iud", _("لولب نحاس")
    HORMONAL_IUD = "hormonal_iud", _("لولب هرموني")
    IMPLANT = "implant", _("كبسولة تحت الجلد")
    INJECTION = "injection", _("حقنة")
    CONDOM = "condom", _("واقي")
    OTHER = "other", _("غير كده")


# how long a method lasts before it is changed / repeated (the date is filled in, the doctor can change it)
CONTRACEPTION_DAYS = {
    Contraception.COPPER_IUD: 10 * 365,
    Contraception.HORMONAL_IUD: 5 * 365,
    Contraception.IMPLANT: 3 * 365,
    Contraception.INJECTION: 12 * 7,  # three-monthly injection: due again at 12 weeks
}


class PapResult(models.TextChoices):
    NORMAL = "normal", _("سليمة")
    ASCUS = "ascus", "ASC-US"
    LSIL = "lsil", "LSIL"
    HSIL = "hsil", "HSIL"
    OTHER = "other", _("غير كده")


class HpvResult(models.TextChoices):
    NEGATIVE = "negative", _("سلبي")
    POSITIVE = "positive", _("إيجابي")


class ObstetricProfile(TenantScopedModel):
    """What stays true of the woman between pregnancies. G/P/A/L are *not* stored here: they are counted from her
    obstetric history and her current pregnancy (services.gpal), so they can never disagree with it."""

    patient = models.OneToOneField("patients.Patient", on_delete=models.PROTECT, related_name="obstetric_profile")
    blood_group = models.CharField(_("فصيلة الدم"), max_length=3, choices=BloodGroup.choices, blank=True)
    husband_blood_group = models.CharField(_("فصيلة دم الزوج"), max_length=3, choices=BloodGroup.choices, blank=True)
    cycle_days = models.PositiveSmallIntegerField(
        _("طول الدورة (يوم)"), null=True, blank=True, validators=[MinValueValidator(15), MaxValueValidator(60)]
    )
    cycle_regular = models.BooleanField(_("الدورة منتظمة"), null=True, blank=True)
    contraception = models.CharField(_("تفاصيل وسيلة منع الحمل"), max_length=100, blank=True)
    notes = models.TextField(_("ملاحظات نسا وتوليد"), blank=True)

    # the gynaecology file (docs/plan/15-enhancements.md §3.4): menstrual history, contraception, screening
    last_period = models.DateField(_("أول يوم في آخر دورة"), null=True, blank=True)
    period_days = models.PositiveSmallIntegerField(
        _("مدة الدورة (يوم)"), null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(15)]
    )
    flow = models.CharField(_("كمية الدم"), max_length=6, choices=Flow.choices, blank=True)
    period_pain = models.CharField(_("ألم الدورة"), max_length=6, choices=PeriodPain.choices, blank=True)
    menopause_year = models.PositiveSmallIntegerField(
        _("سنة انقطاع الدورة"), null=True, blank=True, validators=[MinValueValidator(1950), MaxValueValidator(2100)]
    )
    contraception_method = models.CharField(
        _("وسيلة منع الحمل"), max_length=16, choices=Contraception.choices, blank=True
    )
    contraception_started = models.DateField(_("من تاريخ"), null=True, blank=True)
    # when it has to be changed / repeated: the patient gets a reminder before (ObstetricSettings)
    contraception_until = models.DateField(_("ميعاد التغيير"), null=True, blank=True)
    last_pap_on = models.DateField(_("آخر مسحة عنق رحم"), null=True, blank=True)
    last_pap_result = models.CharField(_("نتيجتها"), max_length=8, choices=PapResult.choices, blank=True)
    hpv_result = models.CharField(_("فحص HPV"), max_length=8, choices=HpvResult.choices, blank=True)
    screening_due_on = models.DateField(_("ميعاد المسحة الجاية"), null=True, blank=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("ملف نسا وتوليد")
        verbose_name_plural = _("ملفات النسا والتوليد")

    def __str__(self):
        return f"{self.patient} (OB)"

    @property
    def rh_negative(self) -> bool:
        return self.blood_group.endswith("-")


class Outcome(models.TextChoices):
    VAGINAL = "vaginal", _("ولادة طبيعية")
    CESAREAN = "cesarean", _("قيصرية")
    STILLBIRTH = "stillbirth", _("ولادة ميتة")
    MISCARRIAGE = "miscarriage", _("إجهاض")
    ECTOPIC = "ectopic", _("حمل خارج الرحم")
    MOLAR = "molar", _("حمل عنقودي")


# a birth (counts in "P"); the rest ended early (count in "A")
BIRTHS = (Outcome.VAGINAL, Outcome.CESAREAN, Outcome.STILLBIRTH)
LIVE_BIRTHS = (Outcome.VAGINAL, Outcome.CESAREAN)


class BabySex(models.TextChoices):
    MALE = "male", _("ولد")
    FEMALE = "female", _("بنت")


class PregnancyStatus(models.TextChoices):
    ACTIVE = "active", _("متابَع")
    DELIVERED = "delivered", _("اتولد")
    LOST = "lost", _("انتهى من غير ولادة")
    TRANSFERRED = "transferred", _("المتابعة اتنقلت")


class EddMethod(models.TextChoices):
    LMP = "lmp", _("آخر دورة")
    ULTRASOUND = "ultrasound", _("السونار")
    IVF = "ivf", _("حقن مجهري / نقل أجنة")


class RiskLevel(models.TextChoices):
    LOW = "low", _("عادي")
    HIGH = "high", _("حمل عالي الخطورة")


class Pregnancy(TenantScopedModel):
    """One pregnancy being followed. `edd` is the single stored anchor: the dating fields say how it was found
    (services.set_dating computes it), and the gestational age is always worked out from it for the day asked
    (`ga()`), never stored."""

    patient = models.ForeignKey("patients.Patient", on_delete=models.PROTECT, related_name="pregnancies")
    doctor = models.ForeignKey(
        "doctors.Doctor", null=True, blank=True, on_delete=models.SET_NULL, related_name="pregnancies"
    )
    status = models.CharField(max_length=12, choices=PregnancyStatus.choices, default=PregnancyStatus.ACTIVE)

    edd_method = models.CharField(_("طريقة الحساب"), max_length=10, choices=EddMethod.choices, default=EddMethod.LMP)
    edd = models.DateField(_("ميعاد الولادة المتوقع"))
    lmp = models.DateField(_("أول يوم في آخر دورة"), null=True, blank=True)
    cycle_days = models.PositiveSmallIntegerField(
        _("طول الدورة (يوم)"), default=calc.STANDARD_CYCLE, validators=[MinValueValidator(15), MaxValueValidator(60)]
    )
    us_date = models.DateField(_("تاريخ السونار"), null=True, blank=True)
    us_weeks = models.PositiveSmallIntegerField(
        _("عمر الحمل في السونار (أسابيع)"), null=True, blank=True, validators=[MaxValueValidator(44)]
    )
    us_days = models.PositiveSmallIntegerField(_("وأيام"), default=0, validators=[MaxValueValidator(6)])
    transfer_date = models.DateField(_("تاريخ نقل الأجنة"), null=True, blank=True)
    embryo_age_days = models.PositiveSmallIntegerField(
        _("عمر الجنين عند النقل (يوم)"), default=5, validators=[MinValueValidator(2), MaxValueValidator(6)]
    )
    # the weight before the pregnancy: the weight-gain chart measures from it (docs/plan/15-enhancements.md §3.2)
    pre_pregnancy_weight_kg = models.DecimalField(
        _("الوزن قبل الحمل (كجم)"), max_digits=4, decimal_places=1, null=True, blank=True,
        validators=[MinValueValidator(25), MaxValueValidator(250)],
    )  # fmt: skip

    fetuses = models.PositiveSmallIntegerField(
        _("عدد الأجنة"), default=1, validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    risk_level = models.CharField(_("الخطورة"), max_length=5, choices=RiskLevel.choices, default=RiskLevel.LOW)
    risk_notes = models.CharField(_("سبب الخطورة"), max_length=300, blank=True)
    notes = models.TextField(_("ملاحظات"), blank=True)

    ended_on = models.DateField(_("تاريخ الانتهاء"), null=True, blank=True)
    created_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("حمل")
        verbose_name_plural = _("حالات الحمل")
        ordering = ["-created_at"]
        constraints = [
            # one followed pregnancy per woman, enforced by the database (two tabs, two doctors)
            models.UniqueConstraint(
                fields=["patient"], condition=Q(status="active"), name="uniq_active_pregnancy_per_patient"
            ),
        ]
        indexes = [models.Index(fields=["organization", "status", "edd"])]

    def __str__(self):
        return f"{self.patient} EDD {self.edd:%Y-%m-%d}"

    @property
    def is_active(self) -> bool:
        return self.status == PregnancyStatus.ACTIVE

    def ga(self, on) -> calc.GestationalAge:
        """Gestational age on a day; for a pregnancy that ended, never past the day it ended."""
        if self.ended_on and on > self.ended_on:
            on = self.ended_on
        return calc.gestational_age(self.edd, on)


class PregnancyHistory(TenantScopedModel):
    """A previous pregnancy and how it ended. Rows the doctor types for the past, plus the row written
    automatically when a followed pregnancy is closed (`pregnancy`)."""

    patient = models.ForeignKey("patients.Patient", on_delete=models.PROTECT, related_name="pregnancy_history")
    pregnancy = models.OneToOneField(
        Pregnancy, null=True, blank=True, on_delete=models.PROTECT, related_name="history_row"
    )
    year = models.PositiveSmallIntegerField(
        _("السنة"), null=True, blank=True, validators=[MinValueValidator(1950), MaxValueValidator(2100)]
    )
    outcome = models.CharField(_("انتهى بـ"), max_length=12, choices=Outcome.choices)
    weeks = models.PositiveSmallIntegerField(_("في الأسبوع"), null=True, blank=True, validators=[MaxValueValidator(44)])
    living_children = models.PositiveSmallIntegerField(
        _("أطفال عايشين منه"), default=0, validators=[MaxValueValidator(6)]
    )
    baby_sex = models.CharField(_("النوع"), max_length=6, choices=BabySex.choices, blank=True)
    baby_weight_g = models.PositiveIntegerField(
        _("وزن المولود (جرام)"), null=True, blank=True, validators=[MaxValueValidator(7000)]
    )
    place = models.CharField(_("المكان"), max_length=100, blank=True)
    complications = models.CharField(_("مضاعفات / ملاحظات"), max_length=300, blank=True)
    is_removed = models.BooleanField(default=False)  # entered by mistake: hidden and not counted, never deleted
    recorded_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("حمل سابق")
        verbose_name_plural = _("التاريخ الولادي")
        ordering = ["year", "id"]

    def __str__(self):
        return f"{self.patient}: {self.get_outcome_display()} {self.year or ''}"


class FetalMovement(models.TextChoices):
    GOOD = "good", _("كويسة")
    REDUCED = "reduced", _("قليلة")
    ABSENT = "absent", _("مفيش")


class Presentation(models.TextChoices):
    CEPHALIC = "cephalic", _("رأسي")
    BREECH = "breech", _("مقعدي")
    TRANSVERSE = "transverse", _("مستعرض")


class Dipstick(models.TextChoices):
    NEGATIVE = "neg", _("سلبي")
    TRACE = "trace", _("آثار")
    ONE = "1", "+"
    TWO = "2", "++"
    THREE = "3", "+++"


class Edema(models.TextChoices):
    NONE = "none", _("مفيش")
    ONE = "1", "+"
    TWO = "2", "++"
    THREE = "3", "+++"


class AntenatalVisit(TenantScopedModel):
    """The antenatal sheet of one visit (weight and blood pressure stay in clinical.Vitals). `ga_days` is the
    gestational age on the visit's day, kept as written so an old visit still reads right if the dating is changed
    later (the pregnancy itself always shows the current dating)."""

    visit = models.OneToOneField("clinical.Visit", on_delete=models.PROTECT, related_name="antenatal")
    pregnancy = models.ForeignKey(Pregnancy, on_delete=models.PROTECT, related_name="visits")
    ga_days = models.PositiveSmallIntegerField()
    fundal_height_cm = models.DecimalField(
        _("ارتفاع الرحم (سم)"), max_digits=4, decimal_places=1, null=True, blank=True,
        validators=[MinValueValidator(5), MaxValueValidator(60)],
    )  # fmt: skip
    fetal_heart_rate = models.PositiveSmallIntegerField(
        _("نبض الجنين"), null=True, blank=True, validators=[MinValueValidator(50), MaxValueValidator(240)]
    )
    fetal_movement = models.CharField(_("حركة الجنين"), max_length=8, choices=FetalMovement.choices, blank=True)
    presentation = models.CharField(_("وضع الجنين"), max_length=10, choices=Presentation.choices, blank=True)
    edema = models.CharField(_("تورم"), max_length=4, choices=Edema.choices, blank=True)
    urine_albumin = models.CharField(_("زلال البول"), max_length=5, choices=Dipstick.choices, blank=True)
    urine_sugar = models.CharField(_("سكر البول"), max_length=5, choices=Dipstick.choices, blank=True)
    hemoglobin = models.DecimalField(
        _("الهيموجلوبين"), max_digits=3, decimal_places=1, null=True, blank=True,
        validators=[MinValueValidator(3), MaxValueValidator(20)],
    )  # fmt: skip
    efw_g = models.PositiveIntegerField(
        _("وزن الجنين التقديري (جرام)"), null=True, blank=True, validators=[MaxValueValidator(7000)]
    )
    afi_cm = models.DecimalField(
        _("السائل الأمنيوسي AFI (سم)"), max_digits=4, decimal_places=1, null=True, blank=True,
        validators=[MaxValueValidator(50)],
    )  # fmt: skip
    # fetal biometry in millimetres, as the machine gives it
    bpd_mm = models.PositiveSmallIntegerField(
        "BPD (mm)", null=True, blank=True, validators=[MinValueValidator(5), MaxValueValidator(120)]
    )
    hc_mm = models.PositiveSmallIntegerField(
        "HC (mm)", null=True, blank=True, validators=[MinValueValidator(20), MaxValueValidator(420)]
    )
    ac_mm = models.PositiveSmallIntegerField(
        "AC (mm)", null=True, blank=True, validators=[MinValueValidator(20), MaxValueValidator(450)]
    )
    fl_mm = models.PositiveSmallIntegerField(
        "FL (mm)", null=True, blank=True, validators=[MinValueValidator(3), MaxValueValidator(95)]
    )
    placenta = models.CharField(_("المشيمة"), max_length=100, blank=True)
    ultrasound_notes = models.TextField(_("ملاحظات السونار"), blank=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("متابعة حمل")
        verbose_name_plural = _("متابعات الحمل")

    def __str__(self):
        return f"ANC {self.visit_id} ({self.ga_days} d)"

    @property
    def ga_label(self) -> str:
        """Weeks+days on the visit's day, the way it is written in the notes ("24+3")."""
        return f"{self.ga_days // 7}+{self.ga_days % 7}"


class MilestoneKind(models.TextChoices):
    LAB = "lab", _("تحاليل")
    SCAN = "scan", _("سونار")
    OTHER = "other", _("أخرى")


class Milestone(TenantScopedModel):
    """Something every pregnancy should get in a window of weeks (the clinic's own list, seeded with the usual
    schedule). Data, not code: the clinic edits the weeks and the names."""

    name = models.CharField(_("الاسم"), max_length=120)
    kind = models.CharField(_("النوع"), max_length=5, choices=MilestoneKind.choices, default=MilestoneKind.OTHER)
    from_week = models.PositiveSmallIntegerField(_("من الأسبوع"), validators=[MaxValueValidator(42)])
    to_week = models.PositiveSmallIntegerField(_("لحد الأسبوع"), validators=[MaxValueValidator(42)])
    rh_negative_only = models.BooleanField(_("للـRh السالب بس"), default=False)
    # catalog test keys (apps/results/catalog.py) whose results complete this milestone (plan 15 §3.3)
    tests = models.JSONField(_("التحاليل"), default=list, blank=True)
    order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    # what the doctor should do or check in this window (the clinic's protocol, docs/plan/16 phase 33). Shown on the
    # pregnancy band only once a doctor has reviewed the row; never a medicine the program would add by itself.
    doctor_note = models.TextField(_("تعليمات للدكتور"), blank=True)
    reviewed_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")  # fmt: skip
    reviewed_at = models.DateTimeField(null=True, blank=True)

    REVIEWED_FIELDS = ("name", "kind", "from_week", "to_week", "rh_negative_only", "tests", "doctor_note")

    @property
    def is_reviewed(self):
        return self.reviewed_at is not None

    class Meta:
        verbose_name = _("محطة متابعة")
        verbose_name_plural = _("محطات متابعة الحمل")
        ordering = ["from_week", "order", "id"]
        constraints = [models.UniqueConstraint(fields=["organization", "name"], name="uniq_milestone_name")]

    def __str__(self):
        return f"{self.name} ({self.from_week}-{self.to_week})"


class MilestoneCheck(TenantScopedModel):
    """A milestone done (or deliberately skipped) for one pregnancy."""

    pregnancy = models.ForeignKey(Pregnancy, on_delete=models.CASCADE, related_name="milestone_checks")
    milestone = models.ForeignKey(Milestone, on_delete=models.PROTECT, related_name="checks")
    done_on = models.DateField()
    note = models.CharField(max_length=200, blank=True)
    recorded_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("محطة اتعملت")
        verbose_name_plural = _("محطات اتعملت")
        constraints = [models.UniqueConstraint(fields=["pregnancy", "milestone"], name="uniq_milestone_check")]

    def __str__(self):
        return f"{self.milestone} {self.done_on:%Y-%m-%d}"


class ObstetricSettings(TenantScopedModel):
    """The clinic's gynaecology reminders (Settings → متابعة الحمل)."""

    pap_interval_years = models.PositiveSmallIntegerField(
        _("المسحة كل (سنين)"), default=3, validators=[MinValueValidator(1), MaxValueValidator(10)]
    )
    contraception_remind_days = models.PositiveSmallIntegerField(
        _("تذكير بتغيير وسيلة منع الحمل قبلها بـ (يوم)"), default=14, validators=[MaxValueValidator(90)]
    )
    reminders_enabled = models.BooleanField(_("ابعت التذكيرات دي للمريضات"), default=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("إعدادات النسا")
        verbose_name_plural = _("إعدادات النسا")
        constraints = [models.UniqueConstraint(fields=["organization"], name="uniq_obstetric_settings")]

    def __str__(self):
        return f"{self.organization} OB settings"

    @classmethod
    def for_org(cls, org):
        return cls.objects.get_or_create(organization=org)[0]


class CycleKind(models.TextChoices):
    NATURAL = "natural", _("طبيعي (متابعة تبويض)")
    INDUCTION = "induction", _("تنشيط تبويض")
    IUI = "iui", _("حقن مجهري داخل الرحم (IUI)")
    IVF = "ivf", _("أطفال أنابيب / حقن مجهري (IVF/ICSI)")


class CycleOutcome(models.TextChoices):
    ONGOING = "", _("شغالة")
    PREGNANT = "pregnant", _("حمل")
    NEGATIVE = "negative", _("مفيش حمل")
    CANCELLED = "cancelled", _("اتلغت")


class FertilityCycle(TenantScopedModel):
    """One treatment cycle of a woman followed for infertility (docs/plan/15-enhancements.md §3.5): the follicle
    scans, then the trigger / IUI / transfer dates. A pregnancy started from it is dated from those dates."""

    patient = models.ForeignKey("patients.Patient", on_delete=models.PROTECT, related_name="fertility_cycles")
    doctor = models.ForeignKey("doctors.Doctor", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    kind = models.CharField(_("النوع"), max_length=10, choices=CycleKind.choices, default=CycleKind.INDUCTION)
    started_on = models.DateField(_("أول يوم في الدورة"))
    protocol = models.CharField(_("البروتوكول / الأدوية"), max_length=300, blank=True)
    trigger_on = models.DateField(_("حقنة التفجير"), null=True, blank=True)
    iui_on = models.DateField(_("يوم الحقن (IUI)"), null=True, blank=True)
    retrieval_on = models.DateField(_("سحب البويضات"), null=True, blank=True)
    transfer_on = models.DateField(_("نقل الأجنة"), null=True, blank=True)
    embryo_age_days = models.PositiveSmallIntegerField(
        _("عمر الأجنة عند النقل (يوم)"), default=5, validators=[MinValueValidator(2), MaxValueValidator(6)]
    )
    embryos_transferred = models.PositiveSmallIntegerField(
        _("عدد الأجنة المنقولة"), null=True, blank=True, validators=[MaxValueValidator(5)]
    )
    outcome = models.CharField(_("النتيجة"), max_length=10, choices=CycleOutcome.choices, blank=True, default="")
    closed_on = models.DateField(null=True, blank=True)
    pregnancy = models.OneToOneField(
        Pregnancy, null=True, blank=True, on_delete=models.PROTECT, related_name="fertility_cycle"
    )
    notes = models.TextField(_("ملاحظات"), blank=True)
    created_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("دورة علاج تأخر الإنجاب")
        verbose_name_plural = _("دورات علاج تأخر الإنجاب")
        ordering = ["-started_on", "-id"]
        constraints = [
            # one open cycle per woman
            models.UniqueConstraint(fields=["patient"], condition=Q(outcome=""), name="uniq_open_cycle_per_patient"),
        ]

    def __str__(self):
        return f"{self.patient}: {self.get_kind_display()} {self.started_on:%Y-%m-%d}"

    @property
    def is_open(self) -> bool:
        return self.outcome == CycleOutcome.ONGOING

    def cycle_day(self, day) -> int:
        """Day 1 = the first day of the period."""
        return (day - self.started_on).days + 1


class FollicleScan(TenantScopedModel):
    """One folliculometry scan: the follicles of each ovary in millimetres and the endometrium."""

    cycle = models.ForeignKey(FertilityCycle, on_delete=models.PROTECT, related_name="scans")
    scanned_on = models.DateField(_("التاريخ"))
    right_mm = models.JSONField(_("المبيض اليمين (مم)"), default=list, blank=True)
    left_mm = models.JSONField(_("المبيض الشمال (مم)"), default=list, blank=True)
    endometrium_mm = models.DecimalField(
        _("بطانة الرحم (مم)"), max_digits=3, decimal_places=1, null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(30)],
    )  # fmt: skip
    notes = models.CharField(_("ملاحظات"), max_length=200, blank=True)
    is_removed = models.BooleanField(default=False)  # entered by mistake: hidden, never deleted
    recorded_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("متابعة بويضات")
        verbose_name_plural = _("متابعات البويضات")
        ordering = ["scanned_on", "id"]

    def __str__(self):
        return f"{self.cycle_id} {self.scanned_on:%Y-%m-%d}"

    @property
    def day(self) -> int:
        return self.cycle.cycle_day(self.scanned_on)

    @property
    def leading_mm(self):
        sizes = [*self.right_mm, *self.left_mm]
        return max(sizes) if sizes else None
