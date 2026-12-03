"""Insurance claims (plan 17 E, plan 15 §5.3): what a contracted company or insurer is asked to pay, batch by batch.

The money side already exists (phase 16): an invoice under a payer debits the payer's own account in "payers
receivable" for its share, and money from the payer is a receipt voucher against that account. This app adds the
paperwork around it and the two things the books were missing: the part the payer refuses (billed back to the patient
or written off) and the shortfall when a batch is closed.

    batch        draft (built from the payer's invoices, editable) -> submitted (numbers fixed) -> answered (every
                 line approved or partly rejected) -> closed (collected, the rest written off); or cancelled
    rejection    to the patient: Dr patients receivable [patient] / Cr payers receivable [payer]
                 written off:   Dr claim rejections [department]  / Cr payers receivable [payer]
    close        what was approved and never paid: written off the same way

Prior approvals (`PreAuthorization`) are the payer's OK before a service; their number travels on the claim line.
"""

from decimal import Decimal

from django.conf import settings as dj_settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from simple_history.models import HistoricalRecords

from apps.core.models import TenantScopedModel

MONEY = {"max_digits": 12, "decimal_places": 2}


class AuthStatus(models.TextChoices):
    REQUESTED = "requested", _("مستنية رد")
    APPROVED = "approved", _("موافق عليها")
    REJECTED = "rejected", _("مرفوضة")
    CANCELLED = "cancelled", _("ملغية")


class PreAuthorization(TenantScopedModel):
    """The payer's approval before a service (an operation, a stay, an expensive test). Its number is what the payer
    asks for on the claim."""

    payer = models.ForeignKey("invoicing.Payer", on_delete=models.PROTECT, related_name="authorizations")
    patient = models.ForeignKey("patients.Patient", on_delete=models.PROTECT, related_name="authorizations")
    number = models.CharField(_("رقم الموافقة"), max_length=60, blank=True)
    description = models.CharField(_("على إيه"), max_length=200)
    requested_on = models.DateField(_("اتطلبت يوم"))
    valid_until = models.DateField(_("سارية لحد"), null=True, blank=True)
    approved_amount = models.DecimalField(_("المبلغ الموافق عليه"), null=True, blank=True, **MONEY)
    status = models.CharField(max_length=10, choices=AuthStatus.choices, default=AuthStatus.REQUESTED)
    answer_note = models.CharField(max_length=200, blank=True)
    appointment = models.ForeignKey(
        "scheduling.Appointment", null=True, blank=True, on_delete=models.PROTECT, related_name="authorizations"
    )
    operation = models.ForeignKey(
        "theatre.Operation", null=True, blank=True, on_delete=models.PROTECT, related_name="authorizations"
    )
    admission = models.ForeignKey(
        "theatre.Admission", null=True, blank=True, on_delete=models.PROTECT, related_name="authorizations"
    )
    created_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("موافقة مسبقة")
        verbose_name_plural = _("الموافقات المسبقة")
        ordering = ["-requested_on", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "payer", "number"], condition=~Q(number=""), name="uniq_preauth_number"
            ),
        ]

    def __str__(self):
        return f"{self.payer} {self.number or self.description}"


class ClaimSequence(TenantScopedModel):
    fiscal_year = models.ForeignKey("ledger.FiscalYear", on_delete=models.CASCADE, related_name="+")
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["organization", "fiscal_year"], name="uniq_claim_sequence")]


class BatchStatus(models.TextChoices):
    DRAFT = "draft", _("مسودة")
    SUBMITTED = "submitted", _("اتبعتت")
    ANSWERED = "answered", _("اترد عليها")
    CLOSED = "closed", _("اتقفلت")
    CANCELLED = "cancelled", _("ملغية")


class ClaimBatch(TenantScopedModel):
    """One claim sent to one payer, usually for one month's invoices (late invoices of earlier months join the next
    batch). Numbered per fiscal year when it is made (`CLM-2026-00001`)."""

    payer = models.ForeignKey("invoicing.Payer", on_delete=models.PROTECT, related_name="claim_batches")
    fiscal_year = models.ForeignKey("ledger.FiscalYear", on_delete=models.PROTECT, related_name="+")
    number = models.PositiveIntegerField()
    month = models.DateField()  # the first day of the month it claims (invoices dated up to its end)
    status = models.CharField(max_length=10, choices=BatchStatus.choices, default=BatchStatus.DRAFT)
    payer_ref = models.CharField(_("رقم المطالبة عند الجهة"), max_length=60, blank=True)
    submitted_on = models.DateField(null=True, blank=True)
    submitted_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    closed_on = models.DateField(null=True, blank=True)
    written_off = models.DecimalField(default=0, **MONEY)  # approved and never paid, written off at close
    end_reason = models.CharField(max_length=200, blank=True)
    notes = models.CharField(_("ملاحظات"), max_length=300, blank=True)
    created_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("مطالبة")
        verbose_name_plural = _("المطالبات")
        ordering = ["-month", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "fiscal_year", "number"], name="uniq_claim_number"),
            models.CheckConstraint(condition=Q(written_off__gte=0), name="claim_written_off_positive"),
        ]
        indexes = [models.Index(fields=["organization", "payer", "status"])]

    def __str__(self):
        return f"{self.label} {self.payer}"

    @property
    def label(self) -> str:
        return f"CLM-{self.fiscal_year.start_date.year}-{self.number:05d}"

    @property
    def is_draft(self) -> bool:
        return self.status == BatchStatus.DRAFT


class Resolution(models.TextChoices):
    PATIENT = "patient", _("على المريض")
    WRITE_OFF = "write_off", _("خسارة على العيادة")


class ClaimItem(TenantScopedModel):
    """One invoice's payer share in a batch. `claimed` is what is asked for (the invoice's payer share less credit
    notes, fixed at submission); the payer's answer splits it into `approved` and `rejected`."""

    batch = models.ForeignKey(ClaimBatch, on_delete=models.PROTECT, related_name="items")
    invoice = models.ForeignKey("invoicing.Invoice", on_delete=models.PROTECT, related_name="claim_items")
    is_active = models.BooleanField(default=True)  # off when its batch was cancelled: the invoice can be claimed again
    claimed = models.DecimalField(validators=[MinValueValidator(0)], **MONEY)
    preauth_no = models.CharField(_("رقم الموافقة"), max_length=60, blank=True)
    answered = models.BooleanField(default=False)
    answer_no = models.PositiveSmallIntegerField(default=0, editable=False)  # posts `answer:<n>`, undone `undo:<n>`
    approved = models.DecimalField(default=0, validators=[MinValueValidator(0)], **MONEY)
    rejected = models.DecimalField(default=0, validators=[MinValueValidator(0)], **MONEY)
    rejection_reason = models.CharField(_("سبب الرفض"), max_length=200, blank=True)
    resolution = models.CharField(max_length=10, choices=Resolution.choices, blank=True)
    answered_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    answered_at = models.DateTimeField(null=True, blank=True)

    history = HistoricalRecords()

    class Meta:
        verbose_name = _("بند مطالبة")
        verbose_name_plural = _("بنود المطالبات")
        ordering = ["invoice__date", "invoice_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["invoice"], condition=Q(is_active=True), name="one_active_claim_per_invoice"
            ),
            models.CheckConstraint(
                condition=Q(answered=False) | Q(approved__lte=models.F("claimed")), name="claim_approved_le_claimed"
            ),
            models.CheckConstraint(
                condition=Q(answered=False) | Q(approved=models.F("claimed") - models.F("rejected")),
                name="claim_answer_adds_up",
            ),
        ]

    def __str__(self):
        return f"{self.batch.label} {self.invoice}"


class ClaimReceipt(TenantScopedModel):
    """Money from the payer counted against a batch: the receipt voucher itself is the money (and its entry)."""

    batch = models.ForeignKey(ClaimBatch, on_delete=models.PROTECT, related_name="receipts")
    voucher = models.OneToOneField("treasury.Voucher", on_delete=models.PROTECT, related_name="claim_receipt")
    amount = models.DecimalField(validators=[MinValueValidator(Decimal("0.01"))], **MONEY)

    class Meta:
        verbose_name = _("تحصيل مطالبة")
        verbose_name_plural = _("تحصيلات المطالبات")

    def __str__(self):
        return f"{self.batch.label} {self.amount}"
