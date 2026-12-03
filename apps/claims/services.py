"""Insurance claims: the only way in. Every amount reaches the books through `ledger.services.post`; money from the
payer is the existing receipt voucher (`invoicing.receive_from_payer`)."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.invoicing.models import Invoice, InvoiceKind, InvoiceLine, PatientCoverage
from apps.ledger import services as ledger
from apps.ledger.money import ZERO, allocate, money
from apps.ledger.services import credit, debit

from .models import (
    AuthStatus,
    BatchStatus,
    ClaimBatch,
    ClaimItem,
    ClaimReceipt,
    ClaimSequence,
    PreAuthorization,
    Resolution,
)

OPEN = [BatchStatus.SUBMITTED, BatchStatus.ANSWERED]  # sent and not closed: the payer's answer or money is awaited


class ClaimError(Exception):
    """Refused. The message is written for the person at the screen."""


def _dec(value, what) -> Decimal:
    try:
        value = Decimal(str(value if value not in (None, "") else "0").replace(",", "").strip())
    except (ArithmeticError, ValueError) as e:
        raise ClaimError(_("%(w)s لازم يتكتب بالأرقام.") % {"w": what}) from e
    if not value.is_finite():
        raise ClaimError(_("%(w)s لازم يتكتب بالأرقام.") % {"w": what})
    return money(value)


def month_start(day: date) -> date:
    return day.replace(day=1)


def month_end(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


# --- prior approvals -----------------------------------------------------------------------------------------------


@transaction.atomic
def save_authorization(
    org, *, payer, patient, description, requested_on, by, number="", valid_until=None, approved_amount=None,
    status=AuthStatus.REQUESTED, answer_note="", appointment=None, operation=None, admission=None, auth=None,
) -> PreAuthorization:  # fmt: skip
    if payer is None or payer.organization_id != org.pk:
        raise ClaimError(_("اختار جهة التعاقد."))
    if patient is None or patient.organization_id != org.pk:
        raise ClaimError(_("اختار المريض."))
    description = " ".join((description or "").split())[:200]
    if not description:
        raise ClaimError(_("اكتب الموافقة على إيه (عملية، إقامة، أشعة...)."))
    if requested_on is None:
        raise ClaimError(_("اكتب تاريخ الطلب."))
    if valid_until is not None and valid_until < requested_on:
        raise ClaimError(_("تاريخ السريان قبل تاريخ الطلب."))
    if status not in AuthStatus.values:
        raise ClaimError(_("اختار حالة الموافقة."))
    number = " ".join((number or "").split())[:60]
    if status == AuthStatus.APPROVED and not number:
        raise ClaimError(_("الموافقة المقبولة لازم يتكتب رقمها."))
    amount = None if approved_amount in (None, "") else _dec(approved_amount, _("المبلغ"))
    if amount is not None and amount < 0:
        raise ClaimError(_("المبلغ مش بالسالب."))
    for linked in (appointment, operation, admission):
        if linked is not None and (linked.organization_id != org.pk or linked.patient_id != patient.pk):
            raise ClaimError(_("الخدمة دي مش للمريض ده."))
    dup = PreAuthorization.objects.filter(organization=org, payer=payer, number=number).exclude(number="")
    if auth is not None:
        dup = dup.exclude(pk=auth.pk)
    if dup.exists():
        raise ClaimError(_("رقم الموافقة ده متسجل قبل كده لنفس الجهة."))
    auth = auth or PreAuthorization(organization=org, created_by=by)
    auth.payer, auth.patient, auth.description, auth.requested_on = payer, patient, description, requested_on
    auth.number, auth.valid_until, auth.approved_amount, auth.status = number, valid_until, amount, status
    auth.answer_note = (answer_note or "").strip()[:200]
    auth.appointment, auth.operation, auth.admission = appointment, operation, admission
    auth._history_user = by
    auth.save()
    return auth


def _invoice_links(invoice) -> tuple[set, set, set]:
    lines = invoice.lines.all()
    return (
        {invoice.appointment_id} | {line.appointment_id for line in lines} - {None},
        {line.operation_id for line in lines} - {None},
        {line.admission_id for line in lines} - {None},
    )


def authorization_for(invoice) -> PreAuthorization | None:
    """The approved prior approval that covers this invoice: one linked to its visit, operation or stay, else the
    only approved one of that patient and payer still valid on the invoice's date with nothing linked."""
    approved = PreAuthorization.objects.filter(
        organization=invoice.organization, payer=invoice.payer, patient=invoice.patient, status=AuthStatus.APPROVED
    )
    visits, operations, stays = _invoice_links(invoice)
    linked = approved.filter(
        Q(appointment_id__in=visits) | Q(operation_id__in=operations) | Q(admission_id__in=stays)
    ).first()
    if linked is not None:
        return linked
    loose = approved.filter(appointment=None, operation=None, admission=None, requested_on__lte=invoice.date).filter(
        Q(valid_until=None) | Q(valid_until__gte=invoice.date)
    )
    return loose.first() if loose.count() == 1 else None


# --- what can be claimed -------------------------------------------------------------------------------------------


def credited_payer(invoices) -> dict[int, Decimal]:
    rows = (
        Invoice.objects.filter(kind=InvoiceKind.CREDIT, credit_of__in=invoices)
        .values("credit_of")
        .annotate(s=Sum("payer_share"))
    )
    return {r["credit_of"]: r["s"] or ZERO for r in rows}


def claimable(payer, until: date):
    """The payer's invoices up to `until` with something left to ask for and not in a live batch."""
    invoices = list(
        Invoice.objects.filter(payer=payer, kind=InvoiceKind.INVOICE, payer_share__gt=0, date__lte=until)
        .exclude(claim_items__is_active=True)
        .select_related("patient", "fiscal_year")
        .order_by("date", "id")
    )
    taken = credited_payer(invoices)
    rest = [(inv, inv.payer_share - taken.get(inv.pk, ZERO)) for inv in invoices]
    return [(inv, left) for inv, left in rest if left > 0]


def _next_number(org, fiscal_year) -> int:
    seq, _created = ClaimSequence.objects.select_for_update().get_or_create(organization=org, fiscal_year=fiscal_year)
    seq.last_number += 1
    seq.save(update_fields=["last_number", "updated_at"])
    return seq.last_number


def _lock(batch) -> ClaimBatch:
    return ClaimBatch.objects.select_for_update(of=("self",)).select_related("payer", "fiscal_year").get(pk=batch.pk)


@transaction.atomic
def build_batch(payer, month: date, *, by, notes="") -> ClaimBatch:
    """A draft claim of `payer`'s invoices up to the end of `month` that were never claimed (earlier months' late
    invoices join it)."""
    org = payer.organization
    if payer.organization_id != org.pk or not payer.is_active:
        raise ClaimError(_("جهة التعاقد دي مش متاحة."))
    month = month_start(month)
    if month > month_start(ledger.today()):
        raise ClaimError(_("الشهر ده لسه ما جاش."))
    rows = claimable(payer, month_end(month))
    if not rows:
        raise ClaimError(_("مفيش فواتير على %(p)s لحد آخر الشهر ده لسه ما اتطالبش بيها.") % {"p": payer.name})
    fiscal_year = ledger.fiscal_year_for(org, month_end(month))
    batch = ClaimBatch(
        organization=org, payer=payer, fiscal_year=fiscal_year, number=_next_number(org, fiscal_year), month=month,
        notes=(notes or "").strip()[:300], created_by=by,
    )  # fmt: skip
    batch._history_user = by
    batch.save()
    _add_items(batch, rows)
    return batch


def _add_items(batch, rows):
    for invoice, amount in rows:
        auth = authorization_for(invoice)
        ClaimItem.objects.create(
            organization=batch.organization, batch=batch, invoice=invoice, claimed=amount,
            preauth_no=auth.number if auth else "",
        )  # fmt: skip


@transaction.atomic
def refresh(batch) -> ClaimBatch:
    """A draft again follows its invoices: credit notes since lower what is asked (a line taken back entirely leaves),
    invoices issued since join."""
    batch = _lock(batch)
    if not batch.is_draft:
        raise ClaimError(_("المطالبة اتبعتت، مينفعش تتغيّر."))
    items = list(batch.items.filter(is_active=True).select_related("invoice"))
    taken = credited_payer([i.invoice for i in items])
    for item in items:
        left = item.invoice.payer_share - taken.get(item.invoice_id, ZERO)
        if left <= 0:
            item.delete()  # a draft line, never sent and never posted
        elif left != item.claimed:
            item.claimed = left
            item.save(update_fields=["claimed", "updated_at"])
    _add_items(batch, claimable(batch.payer, month_end(batch.month)))
    return batch


@transaction.atomic
def remove_item(item, *, by) -> None:
    """Leave an invoice out of a draft (it waits for a later claim)."""
    batch = _lock(item.batch)
    if not batch.is_draft:
        raise ClaimError(_("المطالبة اتبعتت، مينفعش تتغيّر."))
    item.delete()


@transaction.atomic
def set_preauth(item, number, *, by) -> ClaimItem:
    batch = _lock(item.batch)
    if batch.status not in (BatchStatus.DRAFT, BatchStatus.SUBMITTED) or item.answered:
        raise ClaimError(_("البند ده اترد عليه."))
    item.preauth_no = " ".join((number or "").split())[:60]
    item._history_user = by
    item.save(update_fields=["preauth_no", "updated_at"])
    return item


def missing_preauth(batch) -> list[ClaimItem]:
    if not batch.payer.requires_preauth:
        return []
    return [i for i in batch.items.filter(is_active=True).select_related("invoice") if not i.preauth_no]


@transaction.atomic
def submit(batch, *, by, date=None, payer_ref="") -> ClaimBatch:
    """Sent to the payer: what each line asks for is fixed from here on."""
    refresh(batch)
    batch = _lock(batch)
    if not batch.items.filter(is_active=True).exists():
        raise ClaimError(_("المطالبة فاضية."))
    batch.status, batch.submitted_on, batch.submitted_by = BatchStatus.SUBMITTED, date or ledger.today(), by
    batch.payer_ref = (payer_ref or "").strip()[:60]
    batch._history_user = by
    batch.save()
    return batch


@transaction.atomic
def cancel_batch(batch, *, by, reason) -> ClaimBatch:
    """Made or sent by mistake, before any answer or money: its invoices can be claimed again."""
    batch = _lock(batch)
    if batch.status not in (BatchStatus.DRAFT, BatchStatus.SUBMITTED):
        raise ClaimError(_("المطالبة دي %(s)s.") % {"s": batch.get_status_display()})
    if not (reason or "").strip():
        raise ClaimError(_("اكتب سبب الإلغاء."))
    if batch.items.filter(answer_no__gt=0).exists() or received(batch) > 0:
        raise ClaimError(_("اتسجل على المطالبة رد أو تحصيل."))
    batch.items.update(is_active=False)
    batch.status, batch.end_reason = BatchStatus.CANCELLED, reason.strip()[:200]
    batch._history_user = by
    batch.save()
    return batch


# --- the payer's answer --------------------------------------------------------------------------------------------


def _centers(invoice, amount) -> list[tuple]:
    """`amount` spread over the invoice's departments by the payer's part of its live lines."""
    weights = defaultdict(lambda: ZERO)
    lines = InvoiceLine.objects.filter(invoice=invoice).select_related("cost_center")
    live = [line for line in lines if line.is_live and line.payer_amount > 0] or [
        line for line in lines if line.payer_amount > 0
    ]
    centers = {}
    for line in live:
        weights[line.cost_center_id] += line.payer_amount
        centers[line.cost_center_id] = line.cost_center
    keys = sorted(weights)
    if not keys:
        return [("admin", amount)]
    parts = allocate(amount, [weights[k] for k in keys])
    return [(centers[k], part) for k, part in zip(keys, parts, strict=True) if part]


def _rejection_lines(invoice, amount, resolution) -> list:
    lines = [credit("payers_receivable", amount, party=invoice.payer)]
    if resolution == Resolution.PATIENT:
        lines.append(debit("patients_receivable", amount, party=invoice.patient))
    else:
        lines += [debit("claim_rejections", part, cost_center=center) for center, part in _centers(invoice, amount)]
    return lines


@transaction.atomic
def answer(item, *, approved, by, reason="", resolution="", date=None) -> ClaimItem:
    """The payer's answer on one line: what it approved; the rest is rejected and goes to the patient's account or is
    written off (posted now)."""
    batch = _lock(item.batch)
    item = (
        ClaimItem.objects.select_for_update(of=("self",))
        .select_related("invoice__payer", "invoice__patient")
        .get(pk=item.pk)
    )
    if batch.status not in OPEN:
        raise ClaimError(_("المطالبة لازم تكون اتبعتت ولسه مفتوحة."))
    if item.answered:
        raise ClaimError(_("البند ده اترد عليه. ارجع في الرد الأول لو فيه غلط."))
    approved = _dec(approved, _("المبلغ الموافق عليه"))
    if approved < 0 or approved > item.claimed:
        raise ClaimError(_("الموافق عليه لازم يكون بين صفر و%(c)s.") % {"c": item.claimed})
    rejected = item.claimed - approved
    reason = " ".join((reason or "").split())[:200]
    if rejected:
        if resolution not in Resolution.values:
            raise ClaimError(_("المرفوض يروح فين: على المريض ولا خسارة على العيادة؟"))
        if not reason:
            raise ClaimError(_("اكتب سبب الرفض."))
    item.answer_no += 1
    item.answered, item.approved, item.rejected = True, approved, rejected
    item.rejection_reason, item.resolution = (reason, resolution) if rejected else ("", "")
    item.answered_by, item.answered_at = by, timezone.now()
    item._history_user = by
    item.save()
    if rejected:
        memo = _("مرفوض من %(p)s على %(i)s: %(r)s") % {"p": batch.payer.name, "i": item.invoice.label, "r": reason}
        try:
            ledger.post(batch.organization, date=date or ledger.today(), memo=memo[:250],
                        lines=_rejection_lines(item.invoice, rejected, resolution), source=item,
                        event=f"answer:{item.answer_no}", by=by)  # fmt: skip
        except ledger.LedgerError as e:
            raise ClaimError(str(e)) from e
    _follow(batch, by=by)
    return item


@transaction.atomic
def approve_rest(batch, *, by) -> int:
    """Every line without an answer approved in full (nothing to post)."""
    done = 0
    for item in batch.items.filter(is_active=True, answered=False):
        answer(item, approved=item.claimed, by=by)
        done += 1
    return done


@transaction.atomic
def undo_answer(item, *, by) -> ClaimItem:
    """Entered by mistake: the rejection's entry is reversed and the line waits for its answer again."""
    batch = _lock(item.batch)
    item = ClaimItem.objects.select_for_update().get(pk=item.pk)
    if batch.status not in OPEN or not item.answered:
        raise ClaimError(_("البند ده مالوش رد يترجع فيه."))
    entry = ledger.entry_for(item, f"answer:{item.answer_no}")
    if entry is not None:
        try:
            ledger.reverse(entry, by=by, source=item, event=f"undo:{item.answer_no}",
                           memo=_("رجوع عن رد %(b)s") % {"b": batch.label})  # fmt: skip
        except ledger.LedgerError as e:
            raise ClaimError(str(e)) from e
    item.answered, item.approved, item.rejected, item.rejection_reason, item.resolution = False, ZERO, ZERO, "", ""
    item.answered_by, item.answered_at = None, None
    item._history_user = by
    item.save()
    if batch.status == BatchStatus.ANSWERED:
        batch.status = BatchStatus.SUBMITTED
        batch._history_user = by
        batch.save(update_fields=["status", "updated_at"])
    return item


def _follow(batch, *, by):
    """Every line answered -> answered; nothing left to collect -> closed."""
    items = batch.items.filter(is_active=True)
    if batch.status == BatchStatus.SUBMITTED and not items.filter(answered=False).exists():
        batch.status = BatchStatus.ANSWERED
        batch._history_user = by
        batch.save(update_fields=["status", "updated_at"])
    if batch.status == BatchStatus.ANSWERED and outstanding(batch) == 0:
        batch.status, batch.closed_on = BatchStatus.CLOSED, ledger.today()
        batch._history_user = by
        batch.save(update_fields=["status", "closed_on", "updated_at"])


# --- money ---------------------------------------------------------------------------------------------------------


def totals(batch) -> dict:
    agg = batch.items.filter(is_active=True).aggregate(
        t_claimed=Sum("claimed"), t_approved=Sum("approved", filter=Q(answered=True)),
        t_rejected=Sum("rejected", filter=Q(answered=True)), t_pending=Sum("claimed", filter=Q(answered=False)),
    )  # fmt: skip
    out = {k.removeprefix("t_"): v or ZERO for k, v in agg.items()}
    out["received"] = received(batch)
    out["written_off"] = batch.written_off
    out["outstanding"] = outstanding(batch, out)
    return out


def received(batch) -> Decimal:
    rows = ClaimReceipt.objects.filter(batch=batch, voucher__status="posted")
    return rows.aggregate(s=Sum("amount"))["s"] or ZERO


def outstanding(batch, t=None) -> Decimal:
    """What the payer still owes on this batch: approved (and what has no answer yet) less what came in."""
    if batch.status in (BatchStatus.DRAFT, BatchStatus.CANCELLED):
        return ZERO
    items = batch.items.filter(is_active=True)
    asked = (items.filter(answered=True).aggregate(s=Sum("approved"))["s"] or ZERO) + (
        items.filter(answered=False).aggregate(s=Sum("claimed"))["s"] or ZERO
    )
    return max(asked - (t["received"] if t else received(batch)) - batch.written_off, ZERO)


@transaction.atomic
def receive(batch, *, amount, treasury_obj, by, date=None, note=""):
    """Money from the payer for this batch: a receipt voucher on the payer's account, counted against the batch."""
    from apps.invoicing import services as invoicing

    batch = _lock(batch)
    if batch.status not in OPEN:
        raise ClaimError(_("المطالبة لازم تكون اتبعتت ولسه مفتوحة."))
    amount = _dec(amount, _("المبلغ"))
    if amount <= 0:
        raise ClaimError(_("المبلغ لازم يكون أكبر من صفر."))
    left = outstanding(batch)
    if amount > left:
        raise ClaimError(_("المبلغ أكبر من الباقي على المطالبة (%(l)s).") % {"l": left})
    try:
        voucher = invoicing.receive_from_payer(
            batch.payer, amount=amount, treasury_obj=treasury_obj, by=by, date=date,
            note=(note or "").strip() or _("تحصيل المطالبة %(b)s من %(p)s") % {"b": batch.label, "p": batch.payer.name},
        )  # fmt: skip
    except invoicing.InvoiceError as e:
        raise ClaimError(str(e)) from e
    ClaimReceipt.objects.create(organization=batch.organization, batch=batch, voucher=voucher, amount=amount)
    _follow(batch, by=by)
    return voucher


@transaction.atomic
def close(batch, *, by, reason, date=None) -> ClaimBatch:
    """Nothing more will come: what was approved and not paid is written off (and every line must have its answer)."""
    batch = _lock(batch)
    if batch.status != BatchStatus.ANSWERED:
        raise ClaimError(_("سجّل رد الجهة على كل البنود الأول."))
    reason = " ".join((reason or "").split())[:200]
    if not reason:
        raise ClaimError(_("اكتب سبب القفل (ليه الباقي مش هييجي)."))
    rest = outstanding(batch)
    if rest:
        weights = {}
        for item in batch.items.filter(is_active=True, approved__gt=0).select_related("invoice"):
            weights[item] = item.approved
        lines = [credit("payers_receivable", rest, party=batch.payer)]
        keys = list(weights)
        for item, part in zip(keys, allocate(rest, [weights[k] for k in keys]), strict=True):
            lines += [debit("claim_rejections", p, cost_center=c) for c, p in _centers(item.invoice, part) if p]
        try:
            ledger.post(
                batch.organization,
                date=date or ledger.today(),
                lines=lines,
                source=batch,
                event="close",
                memo=_("قفل المطالبة %(b)s: الباقي خسارة (%(r)s)") % {"b": batch.label, "r": reason},
                by=by,
            )
        except ledger.LedgerError as e:
            raise ClaimError(str(e)) from e
    batch.status, batch.closed_on, batch.written_off, batch.end_reason = (
        BatchStatus.CLOSED, date or ledger.today(), rest, reason,
    )  # fmt: skip
    batch._history_user = by
    batch.save()
    return batch


# --- for the patient's account --------------------------------------------------------------------------------------


def billed_to_patient(invoice_ids) -> dict[int, Decimal]:
    """Rejected parts the patient now owes, by invoice (`invoicing.account_state` adds them to what she owes)."""
    rows = (
        ClaimItem.objects.filter(invoice_id__in=invoice_ids, answered=True, resolution=Resolution.PATIENT)
        .values("invoice")
        .annotate(s=Sum("rejected"))
    )
    return {r["invoice"]: r["s"] or ZERO for r in rows}


def member_no(invoice) -> str:
    cov = PatientCoverage.objects.filter(patient_id=invoice.patient_id, payer_id=invoice.payer_id).first()
    return cov.member_no if cov else ""


@dataclass
class PayerSummary:
    payer: object
    waiting: int  # invoices never claimed
    waiting_amount: Decimal
    open_batches: int
    outstanding: Decimal


def overview(org) -> list[PayerSummary]:
    from apps.invoicing.models import Payer

    out = []
    for payer in Payer.objects.filter(organization=org).order_by("-is_active", "name"):
        rows = claimable(payer, ledger.today())
        batches = list(ClaimBatch.objects.filter(payer=payer, status__in=OPEN))
        owed = sum((outstanding(b) for b in batches), ZERO)
        if rows or batches or payer.is_active:
            out.append(PayerSummary(payer, len(rows), sum((a for _i, a in rows), ZERO), len(batches), owed))
    return out
