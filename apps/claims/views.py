"""Insurance-claim screens: the payers' claims month by month, one claim's lines with the payer's answer and the money,
and the prior approvals. Thin views: `claims.services` does the work."""

from datetime import timedelta

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.accounts.permissions import require_perm
from apps.audit import services as audit
from apps.invoicing.models import PatientCoverage, Payer
from apps.ledger import services as ledger
from apps.ledger.export import Table, respond
from apps.ledger.views import _parse_date
from apps.patients.models import Patient
from apps.treasury.models import Treasury

from . import services
from .models import AuthStatus, BatchStatus, ClaimBatch, ClaimItem, PreAuthorization, Resolution
from .services import ClaimError


def _batch(request, pk):
    return get_object_or_404(
        ClaimBatch.objects.for_org(request.organization).select_related("payer", "fiscal_year", "submitted_by"), pk=pk
    )


def _item(request, pk):
    return get_object_or_404(
        ClaimItem.objects.for_org(request.organization).select_related("batch__payer", "batch__fiscal_year", "invoice"),
        pk=pk,
    )


def _back(item_or_batch):
    batch = getattr(item_or_batch, "batch", item_or_batch)
    return redirect("claims:batch", pk=batch.pk)


@require_perm("claim.view")
def home(request):
    org = request.organization
    show = request.GET.get("status", "open")
    batches = ClaimBatch.objects.for_org(org).select_related("payer", "fiscal_year")
    if show == "open":
        batches = batches.filter(status__in=[BatchStatus.DRAFT, *services.OPEN])
    elif show in BatchStatus.values:
        batches = batches.filter(status=show)
    batches = list(batches[:200])
    for b in batches:
        b.t = services.totals(b)
    today = ledger.today()
    ctx = {
        "summaries": services.overview(org), "batches": batches, "show": show, "statuses": BatchStatus.choices,
        "payers": Payer.objects.for_org(org).filter(is_active=True),
        "last_month": services.month_start(services.month_start(today) - timedelta(days=1)), "tab": "claims",
    }  # fmt: skip
    return render(request, "claims/home.html", ctx)


@require_POST
@require_perm("claim.manage")
def batch_new(request):
    org = request.organization
    payer = Payer.objects.for_org(org).filter(pk=request.POST.get("payer") or 0).first()
    month = _parse_date((request.POST.get("month") or "") + "-01", None) if request.POST.get("month") else None
    try:
        if payer is None or month is None:
            raise ClaimError(_("اختار الجهة والشهر."))
        batch = services.build_batch(payer, month, by=request.user, notes=request.POST.get("notes", ""))
    except ClaimError as e:
        messages.error(request, str(e))
        return redirect("claims:home")
    audit.log("claim.created", request=request, target=batch, summary=batch.label)
    return redirect("claims:batch", pk=batch.pk)


@require_perm("claim.view")
def batch_detail(request, pk):
    batch = _batch(request, pk)
    items = list(
        batch.items.filter(is_active=True).select_related("invoice__patient", "invoice__fiscal_year", "answered_by")
    )
    members = dict(
        PatientCoverage.objects.filter(payer=batch.payer, patient_id__in=[i.invoice.patient_id for i in items])
        .values_list("patient_id", "member_no")
    )  # fmt: skip
    for item in items:
        item.member = members.get(item.invoice.patient_id, "")
    table = Table(
        title=_("مطالبة %(b)s إلى %(p)s") % {"b": batch.label, "p": batch.payer.name},
        subtitle=_("فواتير لحد %(m)s") % {"m": services.month_end(batch.month).strftime("%d/%m/%Y")},
        headers=[_("الفاتورة"), _("التاريخ"), _("المريض"), _("رقم الكارنيه"), _("رقم الموافقة"), _("المطلوب")],
        rows=[
            [
                i.invoice.label,
                f"{i.invoice.date:%d/%m/%Y}",
                i.invoice.patient.full_name,
                i.member,
                i.preauth_no,
                i.claimed,
            ]
            for i in items
        ],
        totals=[_("الإجمالي"), "", "", "", "", sum((i.claimed for i in items), 0)],
    )
    exported = respond(request, table, f"claim-{batch.label}")
    if exported is not None:
        return exported
    ctx = {
        "batch": batch, "items": items, "t": services.totals(batch), "missing": services.missing_preauth(batch),
        "receipts": batch.receipts.select_related("voucher__treasury", "voucher__fiscal_year"),
        # money from a company usually reaches the bank: non-cash treasuries first
        "treasuries": sorted(Treasury.objects.for_org(request.organization).filter(is_active=True),
                             key=lambda t: (t.holds_cash, t.pk)),
        "resolutions": Resolution.choices, "is_open": batch.status in services.OPEN, "today": ledger.today(),
        "can_cancel": batch.status in (BatchStatus.DRAFT, BatchStatus.SUBMITTED)
        and not any(i.answer_no for i in items) and not batch.receipts.exists(),
        "tab": "claims",
    }  # fmt: skip
    return render(request, "claims/batch.html", ctx)


def _act(request, target, fn, done_message, action):
    try:
        result = fn()
    except ClaimError as e:
        messages.error(request, str(e))
    else:
        batch = getattr(target, "batch", target)
        audit.log(action, request=request, target=batch, summary=batch.label)
        if done_message:
            messages.success(request, done_message)
        return result
    return None


@require_POST
@require_perm("claim.manage")
def batch_refresh(request, pk):
    batch = _batch(request, pk)
    _act(request, batch, lambda: services.refresh(batch), _("المطالبة اتحدّثت."), "claim.refreshed")
    return _back(batch)


@require_POST
@require_perm("claim.manage")
def batch_submit(request, pk):
    batch = _batch(request, pk)
    post = request.POST

    def run():
        return services.submit(
            batch, by=request.user, payer_ref=post.get("payer_ref", ""), date=_parse_date(post.get("date"), None)
        )

    _act(request, batch, run, _("المطالبة اتسجلت إنها اتبعتت."), "claim.submitted")
    return _back(batch)


@require_POST
@require_perm("claim.manage")
def batch_cancel(request, pk):
    batch = _batch(request, pk)
    _act(request, batch, lambda: services.cancel_batch(batch, by=request.user, reason=request.POST.get("reason", "")),
         _("المطالبة اتلغت."), "claim.cancelled")  # fmt: skip
    return _back(batch)


@require_POST
@require_perm("claim.manage")
def item_remove(request, pk):
    item = _item(request, pk)
    _act(request, item, lambda: services.remove_item(item, by=request.user), _("الفاتورة اتشالت من المطالبة."),
         "claim.item_removed")  # fmt: skip
    return _back(item)


@require_POST
@require_perm("claim.manage")
def item_preauth(request, pk):
    item = _item(request, pk)
    _act(request, item, lambda: services.set_preauth(item, request.POST.get("preauth_no", ""), by=request.user), "",
         "claim.preauth")  # fmt: skip
    return _back(item)


@require_POST
@require_perm("claim.manage")
def item_answer(request, pk):
    item = _item(request, pk)
    post = request.POST
    _act(request, item, lambda: services.answer(item, approved=post.get("approved"), reason=post.get("reason", ""),
         resolution=post.get("resolution", ""), by=request.user), "", "claim.answered")  # fmt: skip
    return _back(item)


@require_POST
@require_perm("claim.manage")
def item_undo(request, pk):
    item = _item(request, pk)
    done = _("الرد اترجع فيه.")
    _act(request, item, lambda: services.undo_answer(item, by=request.user), done, "claim.answer_undone")
    return _back(item)


@require_POST
@require_perm("claim.manage")
def approve_rest(request, pk):
    batch = _batch(request, pk)
    _act(request, batch, lambda: services.approve_rest(batch, by=request.user), _("الباقي اتسجل موافق عليه كامل."),
         "claim.approved_rest")  # fmt: skip
    return _back(batch)


@require_POST
@require_perm("claim.manage")
def batch_receive(request, pk):
    batch = _batch(request, pk)
    treasury = Treasury.objects.for_org(request.organization).filter(pk=request.POST.get("treasury") or 0).first()
    post = request.POST

    def run():
        return services.receive(
            batch, amount=post.get("amount"), treasury_obj=treasury, by=request.user,
            date=_parse_date(post.get("date"), None),
        )  # fmt: skip

    _act(request, batch, run, _("التحصيل اتسجل."), "claim.received")
    return _back(batch)


@require_POST
@require_perm("claim.manage")
def batch_close(request, pk):
    batch = _batch(request, pk)
    _act(request, batch, lambda: services.close(batch, by=request.user, reason=request.POST.get("reason", "")),
         _("المطالبة اتقفلت."), "claim.closed")  # fmt: skip
    return _back(batch)


# --- prior approvals --------------------------------------------------------------------------------------------------


@require_perm("preauth.manage")
def auths(request):
    org = request.organization
    show = request.GET.get("status", "requested")
    rows = PreAuthorization.objects.for_org(org).select_related("payer", "patient", "operation", "admission")
    if show in AuthStatus.values:
        rows = rows.filter(status=show)
    ctx = {"rows": rows[:300], "show": show, "statuses": AuthStatus.choices, "tab": "auths"}
    return render(request, "claims/auths.html", ctx)


@require_perm("preauth.manage")
def auth_edit(request, pk=None):
    org = request.organization
    auth = get_object_or_404(PreAuthorization.objects.for_org(org), pk=pk) if pk else None
    covered = PatientCoverage.objects.for_org(org).filter(is_active=True).select_related("patient", "payer")
    post = request.POST
    chosen = post.get("patient") or request.GET.get("patient") or (str(auth.patient_id) if auth else "")
    patient = Patient.objects.for_org(org).filter(pk=chosen).first() if str(chosen).isdigit() else None
    error = ""
    if request.method == "POST":
        from apps.theatre.models import Admission, Operation

        operation = admission = None
        if patient is not None:
            operation = Operation.objects.for_org(org).filter(patient=patient, pk=post.get("operation") or 0).first()
            admission = Admission.objects.for_org(org).filter(patient=patient, pk=post.get("admission") or 0).first()
        try:
            saved = services.save_authorization(
                org, auth=auth, payer=Payer.objects.for_org(org).filter(pk=post.get("payer") or 0).first(),
                patient=patient, description=post.get("description", ""), number=post.get("number", ""),
                requested_on=_parse_date(post.get("requested_on"), None),
                valid_until=_parse_date(post.get("valid_until"), None), approved_amount=post.get("approved_amount"),
                status=post.get("status", AuthStatus.REQUESTED), answer_note=post.get("answer_note", ""),
                operation=operation, admission=admission, by=request.user,
            )  # fmt: skip
        except ClaimError as e:
            error = str(e)
        else:
            audit.log("preauth.saved", request=request, target=saved, summary=str(saved))
            messages.success(request, _("الموافقة اتحفظت."))
            return redirect("claims:auths")
    values = post or (
        {
            "payer": str(auth.payer_id), "description": auth.description, "number": auth.number,
            "requested_on": auth.requested_on.isoformat(), "status": auth.status, "answer_note": auth.answer_note,
            "valid_until": auth.valid_until.isoformat() if auth.valid_until else "",
            "approved_amount": "" if auth.approved_amount is None else f"{auth.approved_amount:f}",
            "operation": str(auth.operation_id or ""), "admission": str(auth.admission_id or ""),
        }
        if auth else {"requested_on": ledger.today().isoformat(), "status": AuthStatus.REQUESTED}
    )  # fmt: skip
    if patient is not None and not values.get("payer"):
        cov = covered.filter(patient=patient).first()
        values = {**values, "payer": str(cov.payer_id) if cov else ""}
    operations = admissions = []
    if patient is not None:
        from apps.theatre.models import Admission, Operation

        operations = Operation.objects.for_org(org).filter(patient=patient).order_by("-planned_start")[:20]
        admissions = Admission.objects.for_org(org).filter(patient=patient).order_by("-admitted_at")[:20]
    ctx = {
        "auth": auth, "values": values, "error": error, "patient": patient, "covered": covered,
        "payers": Payer.objects.for_org(org).filter(is_active=True), "statuses": AuthStatus.choices,
        "operations": operations, "admissions": admissions, "tab": "auths",
    }  # fmt: skip
    return render(request, "claims/auth_form.html", ctx)
