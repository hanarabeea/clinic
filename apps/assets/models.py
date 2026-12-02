"""Fixed assets (plan 17 D): the register of what the center owns for years (ultrasound machines, beds, theatre
equipment, furniture, computers), straight-line depreciation posted monthly through the ledger, and disposal.

Every amount that reaches the books goes through `assets.services` (and `ledger.services.post`). Nothing is deleted:
an asset registered by mistake is cancelled, a depreciation month posted by mistake is reversed.
"""

from decimal import Decimal

from django.conf import settings as dj_settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from simple_history.models import HistoricalRecords

from apps.core.models import TenantScopedModel

MONEY = {"max_digits": 14, "decimal_places": 2}


class AssetSettings(TenantScopedModel):
    """One per clinic. Also the lock row: registering, depreciating and disposing take it `select_for_update`, so two
    people can never post the same month or dispose of an asset while its month is being posted."""

    auto_depreciate = models.BooleanField(
        _("ترحيل الإهلاك لوحده أول كل شهر"), default=True,
        help_text=_("البرنامج بيرحّل إهلاك الشهر اللي خلص. لو مقفول، المحاسب بيرحّله بنفسه من شاشة الإهلاك."),
    )  # fmt: skip
    last_number = models.PositiveIntegerField(default=0, editable=False)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("إعدادات الأصول")
        verbose_name_plural = _("إعدادات الأصول")
        constraints = [models.UniqueConstraint(fields=["organization"], name="uniq_asset_settings_per_org")]

    @classmethod
    def for_org(cls, org) -> "AssetSettings":
        return cls.objects.get_or_create(organization=org)[0]


class AssetStatus(models.TextChoices):
    ACTIVE = "active", _("في الخدمة")
    DISPOSED = "disposed", _("اتباع / اتكهّن")
    CANCELLED = "cancelled", _("ملغي")


class DisposalKind(models.TextChoices):
    SOLD = "sold", _("اتباع")
    SCRAPPED = "scrapped", _("اتكهّن")


class FixedAsset(TenantScopedModel):
    """One thing the center owns. `account` is its cost account (a leaf under الأصول الثابتة بالتكلفة) and says what
    kind of asset it is; `cost_center` carries its depreciation expense.

    Depreciation is straight-line by month, starting with the month it went into service (a full month). An asset the
    clinic already had when it started using the program is registered with what was depreciated before
    (`opening_accumulated` through the month of `opening_through`); the rest is spread over the months left."""

    number = models.PositiveIntegerField(editable=False)
    name = models.CharField(_("الأصل"), max_length=150)
    account = models.ForeignKey("ledger.Account", on_delete=models.PROTECT, related_name="+", verbose_name=_("النوع"))
    cost_center = models.ForeignKey(
        "ledger.CostCenter", on_delete=models.PROTECT, related_name="+", verbose_name=_("القسم")
    )
    location = models.CharField(_("مكانه"), max_length=100, blank=True)
    serial_number = models.CharField(_("الرقم المسلسل"), max_length=80, blank=True)
    supplier = models.ForeignKey(
        "purchasing.Supplier", null=True, blank=True, on_delete=models.PROTECT, related_name="assets"
    )
    purchase_line = models.ForeignKey(
        "purchasing.PurchaseLine", null=True, blank=True, on_delete=models.PROTECT, related_name="assets"
    )
    acquired_on = models.DateField(_("تاريخ الشراء"))
    in_service_on = models.DateField(_("بدأ يشتغل"))
    cost = models.DecimalField(_("التكلفة"), validators=[MinValueValidator(Decimal("0.01"))], **MONEY)
    salvage_value = models.DecimalField(
        _("قيمة الخردة"), default=0, validators=[MinValueValidator(0)], **MONEY,
        help_text=_("اللي ممكن يتباع بيه في آخر عمره. غالبًا صفر."),
    )  # fmt: skip
    useful_life_months = models.PositiveSmallIntegerField(
        _("العمر بالشهور"), validators=[MinValueValidator(1), MaxValueValidator(600)]
    )
    opening_accumulated = models.DecimalField(default=0, validators=[MinValueValidator(0)], **MONEY)
    opening_through = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=AssetStatus.choices, default=AssetStatus.ACTIVE)
    # disposal (the last one: undoing a disposal keeps the count, so the next one posts under a new event)
    disposal_no = models.PositiveSmallIntegerField(default=0, editable=False)
    disposed_on = models.DateField(null=True, blank=True)
    disposal_kind = models.CharField(max_length=10, choices=DisposalKind.choices, blank=True)
    proceeds = models.DecimalField(default=0, **MONEY)
    disposal_treasury = models.ForeignKey(
        "treasury.Treasury", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    disposal_depreciation = models.DecimalField(default=0, **MONEY)  # the months up to the sale, posted with it
    disposal_reason = models.CharField(max_length=200, blank=True)
    cancel_reason = models.CharField(max_length=200, blank=True)
    notes = models.CharField(_("ملاحظات"), max_length=300, blank=True)
    created_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("أصل ثابت")
        verbose_name_plural = _("الأصول الثابتة")
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "number"], name="uniq_asset_number"),
            models.CheckConstraint(
                condition=(
                    Q(cost__gt=0)
                    & Q(salvage_value__gte=0)
                    & Q(salvage_value__lt=models.F("cost"))
                    & Q(opening_accumulated__gte=0)
                    & Q(opening_accumulated__lte=models.F("cost") - models.F("salvage_value"))
                    & Q(useful_life_months__gte=1)
                ),
                name="asset_amounts",
            ),
            models.CheckConstraint(condition=Q(in_service_on__gte=models.F("acquired_on")), name="asset_in_service"),
        ]
        indexes = [models.Index(fields=["organization", "status"])]

    def __str__(self):
        return f"{self.label} {self.name}"

    @property
    def label(self) -> str:
        return f"FA-{self.number:05d}"

    @property
    def depreciable(self) -> Decimal:
        return self.cost - self.salvage_value


class RunStatus(models.TextChoices):
    POSTED = "posted", _("مترحّل")
    REVERSED = "reversed", _("اتعكس")


class DepreciationRun(TenantScopedModel):
    """One month's depreciation of every asset in service: one entry dated the month's last day (Dr depreciation per
    department / Cr accumulated depreciation). Reversing it (the latest only) lets the month be posted again."""

    month = models.DateField()  # the first day of the month
    total = models.DecimalField(**MONEY)
    status = models.CharField(max_length=10, choices=RunStatus.choices, default=RunStatus.POSTED)
    automatic = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    reversed_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    reversed_at = models.DateTimeField(null=True, blank=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("إهلاك شهر")
        verbose_name_plural = _("الإهلاك الشهري")
        ordering = ["-month", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "month"], condition=Q(status="posted"), name="one_posted_run_per_month"
            ),
            models.CheckConstraint(condition=Q(total__gt=0), name="run_total_positive"),
        ]

    def __str__(self):
        return self.label

    @property
    def label(self) -> str:
        return f"DEP-{self.month:%Y-%m}"


class DepreciationLine(TenantScopedModel):
    run = models.ForeignKey(DepreciationRun, on_delete=models.PROTECT, related_name="lines")
    asset = models.ForeignKey(FixedAsset, on_delete=models.PROTECT, related_name="depreciation")
    amount = models.DecimalField(**MONEY)

    class Meta:
        verbose_name = _("إهلاك أصل في شهر")
        verbose_name_plural = _("إهلاك الأصول")
        ordering = ["run_id", "asset_id"]
        constraints = [
            models.UniqueConstraint(fields=["run", "asset"], name="uniq_run_asset"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="depreciation_positive"),
        ]

    def __str__(self):
        return f"{self.run.label} {self.asset.label} {self.amount}"
