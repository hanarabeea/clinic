"""The pregnancy file on the doctor's desk (docs/plan/14-obgyn-center.md §14.2). Clinical views: `clinical.view` to
read, `clinical.edit` to change, behind the desk's idle lock; reception never reaches them (it only gets the
gestational-age tag next to a patient's name, with `pregnancy.view_basic`).

Every change answers with the fresh panel and an `ob-changed` event, so the tag in the patient header, the band
under it and the antenatal sheet of the open visit re-read themselves: one dating change moves every screen."""

import json

from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.accounts.permissions import has_perm, require_perm
from apps.audit import services as audit
from apps.clinical.models import Visit
from apps.clinical.services import log_clinical_view
from apps.clinical.views import desk_unlocked
from apps.doctors.services import current_doctor
from apps.patients.models import Patient

from . import curves, fertility, gyn, services
from .context import antenatal_ctx, growth_ctx, overview
from .forms import (
    CycleCloseForm,
    CycleForm,
    CycleStartForm,
    DatingForm,
    DetailsForm,
    ObstetricSettingsForm,
    OutcomeForm,
    ProfileForm,
    ScanForm,
)
from .models import (
    AntenatalVisit,
    FertilityCycle,
    FollicleScan,
    Milestone,
    ObstetricSettings,
    Pregnancy,
    PregnancyHistory,
)


def _patient(request, pk):
    if not services.enabled(request.organization):
        raise Http404
    return get_object_or_404(Patient.objects.for_org(request.organization), pk=pk)


def _pregnancy(request, pk):
    if not services.enabled(request.organization):
        raise Http404
    return get_object_or_404(Pregnancy.objects.for_org(request.organization).select_related("patient"), pk=pk)


def _panel_ctx(request, patient, *, error="", forms=None):
    forms = forms or {}
    on = services.today()
    ctx = overview(patient, on)
    pregnancy, profile = ctx["ob_pregnancy"], services.profile_for(patient)
    ctx["ob_profile"] = profile
    rows = list(services.history_rows(patient).select_related("pregnancy"))
    sheets = []
    if pregnancy is not None:
        sheets = list(
            AntenatalVisit.objects.filter(pregnancy=pregnancy)
            .select_related("visit", "visit__vitals")
            .order_by("visit__created_at")
        )
        ctx["milestones"] = services.milestones_for(pregnancy, profile, on)
    last_closed = (
        Pregnancy.objects.filter(patient=patient).exclude(status="active").order_by("-ended_on", "-id").first()
        if pregnancy is None
        else None
    )
    dating = services.dating_of(pregnancy) if pregnancy else services.Dating(cycle_days=profile.cycle_days or 28)
    if pregnancy is not None:
        ctx["curves"] = curves.for_pregnancy(pregnancy, sheets)
    cycles = list(fertility.cycles_of(patient))
    current_cycle = next((c for c in cycles if c.is_open), None)
    ctx.update(
        {
            "patient": patient,
            "applies": services.applies_to(patient),
            "can_edit": has_perm(request.membership, "clinical.edit"),
            "error": error,
            "rows": rows,
            "sheets": sheets,
            "last_closed": last_closed,
            "today": on,
            "dating_form": forms.get("dating")
            or DatingForm(
                initial={
                    "method": dating.method,
                    "lmp": dating.lmp,
                    "cycle_days": dating.cycle_days,
                    "us_date": dating.us_date,
                    "us_weeks": dating.us_weeks,
                    "us_days": dating.us_days,
                    "transfer_date": dating.transfer_date,
                    "embryo_age_days": dating.embryo_age_days,
                    "fetuses": pregnancy.fetuses if pregnancy else 1,
                }
            ),
            "details_form": forms.get("details")
            or DetailsForm(
                initial={
                    "fetuses": pregnancy.fetuses,
                    "risk_level": pregnancy.risk_level,
                    "risk_notes": pregnancy.risk_notes,
                    "notes": pregnancy.notes,
                    "pre_pregnancy_weight_kg": pregnancy.pre_pregnancy_weight_kg,
                }
                if pregnancy
                else None
            ),
            "close_form": forms.get("close") or OutcomeForm(initial={"ended_on": on}, prefix="close"),
            "history_form": forms.get("history") or OutcomeForm(prefix="past"),
            "profile_form": forms.get("profile") or ProfileForm(instance=profile),
            "gyn_reminders": gyn.reminders(profile, on),
            "cycle": fertility.view(current_cycle) if current_cycle else None,
            "past_cycles": [c for c in cycles if not c.is_open],
            "cycle_start_form": forms.get("cycle_start") or CycleStartForm(initial={"started_on": on}),
            "cycle_form": forms.get("cycle") or (CycleForm(instance=current_cycle) if current_cycle else None),
            "scan_form": forms.get("scan") or ScanForm(initial={"scanned_on": on}),
            "cycle_close_form": CycleCloseForm(),
        }
    )
    return ctx


def _panel(request, patient, *, changed=False, error="", forms=None):
    resp = render(
        request, "obstetrics/partials/panel.html", _panel_ctx(request, patient, error=error, forms=forms),
        status=200,
    )  # fmt: skip
    if changed:
        resp["HX-Trigger"] = json.dumps({"ob-changed": {"patient": patient.pk}})
    return resp


def _form_error(form) -> str:
    return " ".join(
        f"{form.fields[name].label}: {' '.join(errs)}" for name, errs in form.errors.items() if name in form.fields
    )


# --- read ------------------------------------------------------------------------------------------------------


@require_perm("clinical.view")
@desk_unlocked
def panel(request, pk):
    """The whole pregnancy file of a patient (drawer on the visit page, tab on her medical file)."""
    patient = _patient(request, pk)
    log_clinical_view(request, patient)
    return _panel(request, patient)


@require_perm("clinical.view")
@desk_unlocked
def tag(request, pk):
    """The gestational-age tag in the sticky patient header (re-read after a change)."""
    return render(request, "obstetrics/partials/header_tag.html", overview(_patient(request, pk)))


@require_perm("clinical.view")
@desk_unlocked
def band(request, pk):
    """The band under the patient header: EDD, counts, risk flags, what is due."""
    return render(request, "obstetrics/partials/band.html", overview(_patient(request, pk)))


@require_perm("clinical.view")
@desk_unlocked
def antenatal(request, pk):
    """The antenatal sheet of a visit (re-read when a pregnancy starts or its dating changes)."""
    visit = _visit(request, pk)
    return render(request, "obstetrics/partials/antenatal.html", antenatal_ctx(request, visit))


def _visit(request, pk):
    if not services.enabled(request.organization):
        raise Http404
    return get_object_or_404(Visit.objects.for_org(request.organization).select_related("patient"), pk=pk)


# --- write -----------------------------------------------------------------------------------------------------


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def pregnancy_start(request, pk):
    patient = _patient(request, pk)
    form = DatingForm(request.POST)
    if not form.is_valid():
        return _panel(request, patient, error=_form_error(form), forms={"dating": form})
    try:
        pregnancy = services.start_pregnancy(
            patient, form.dating(), by=request.user, doctor=current_doctor(request),
            fetuses=form.cleaned_data.get("fetuses") or 1,
        )  # fmt: skip
    except services.ObstetricError as e:
        return _panel(request, patient, error=str(e), forms={"dating": form})
    audit.log("pregnancy.started", request=request, target=patient, summary=f"EDD {pregnancy.edd:%Y-%m-%d}")
    return _panel(request, patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def pregnancy_dating(request, pk):
    pregnancy = _pregnancy(request, pk)
    form = DatingForm(request.POST)
    if not form.is_valid():
        return _panel(request, pregnancy.patient, error=_form_error(form), forms={"dating": form})
    before = pregnancy.edd
    try:
        pregnancy = services.set_dating(pregnancy, form.dating())
    except services.ObstetricError as e:
        return _panel(request, pregnancy.patient, error=str(e), forms={"dating": form})
    audit.log(
        "pregnancy.dated", request=request, target=pregnancy.patient,
        summary=f"EDD {before:%Y-%m-%d} > {pregnancy.edd:%Y-%m-%d} ({pregnancy.edd_method})",
    )  # fmt: skip
    return _panel(request, pregnancy.patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def pregnancy_details(request, pk):
    pregnancy = _pregnancy(request, pk)
    form = DetailsForm(request.POST)
    if not form.is_valid():
        return _panel(request, pregnancy.patient, error=_form_error(form), forms={"details": form})
    try:
        services.update_details(pregnancy, **form.cleaned_data)
    except services.ObstetricError as e:
        return _panel(request, pregnancy.patient, error=str(e), forms={"details": form})
    return _panel(request, pregnancy.patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def pregnancy_close(request, pk):
    pregnancy = _pregnancy(request, pk)
    form = OutcomeForm(request.POST, prefix="close")
    if not form.is_valid():
        return _panel(request, pregnancy.patient, error=_form_error(form), forms={"close": form})
    try:
        row = services.close_pregnancy(
            pregnancy, outcome=form.cleaned_data["outcome"], ended_on=form.cleaned_data.get("ended_on"),
            by=request.user, **form.details(),
        )  # fmt: skip
    except services.ObstetricError as e:
        return _panel(request, pregnancy.patient, error=str(e), forms={"close": form})
    audit.log("pregnancy.closed", request=request, target=pregnancy.patient, summary=row.get_outcome_display())
    return _panel(request, pregnancy.patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def pregnancy_transfer(request, pk):
    pregnancy = _pregnancy(request, pk)
    try:
        services.transfer_pregnancy(pregnancy)
    except services.ObstetricError as e:
        return _panel(request, pregnancy.patient, error=str(e))
    audit.log("pregnancy.closed", request=request, target=pregnancy.patient, summary="transferred")
    return _panel(request, pregnancy.patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def pregnancy_reopen(request, pk):
    pregnancy = _pregnancy(request, pk)
    try:
        services.reopen_pregnancy(pregnancy)
    except services.ObstetricError as e:
        return _panel(request, pregnancy.patient, error=str(e))
    audit.log("pregnancy.reopened", request=request, target=pregnancy.patient)
    return _panel(request, pregnancy.patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def history_add(request, pk):
    patient = _patient(request, pk)
    form = OutcomeForm(request.POST, prefix="past")
    if not form.is_valid():
        return _panel(request, patient, error=_form_error(form), forms={"history": form})
    try:
        services.add_history(
            patient, outcome=form.cleaned_data["outcome"], by=request.user, year=form.cleaned_data.get("year"),
            weeks=form.cleaned_data.get("weeks"), **form.details(),
        )  # fmt: skip
    except services.ObstetricError as e:
        return _panel(request, patient, error=str(e), forms={"history": form})
    return _panel(request, patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def history_remove(request, pk):
    if not services.enabled(request.organization):
        raise Http404
    row = get_object_or_404(PregnancyHistory.objects.for_org(request.organization).select_related("patient"), pk=pk)
    try:
        services.remove_history(row)
    except services.ObstetricError as e:
        return _panel(request, row.patient, error=str(e))
    audit.log("pregnancy.history_removed", request=request, target=row.patient, summary=row.get_outcome_display())
    return _panel(request, row.patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def profile_save(request, pk):
    patient = _patient(request, pk)
    profile = services.profile_for(patient)
    form = ProfileForm(request.POST, instance=profile)
    if not form.is_valid():
        return _panel(request, patient, error=_form_error(form), forms={"profile": form})
    data = {name: form.cleaned_data[name] for name in form.Meta.fields if name in form.cleaned_data}
    gyn.save_profile(profile, data, changed=set(form.changed_data))
    return _panel(request, patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def milestone_toggle(request, pk, milestone_pk):
    pregnancy = _pregnancy(request, pk)
    milestone = get_object_or_404(Milestone.objects.for_org(request.organization), pk=milestone_pk)
    services.toggle_milestone(pregnancy, milestone, by=request.user)
    return _panel(request, pregnancy.patient, changed=True)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def antenatal_field(request, pk):
    visit = _visit(request, pk)
    field = request.POST.get("field", "")
    try:
        services.save_antenatal_field(visit, field, request.POST.get("value", ""))
    except ValidationError as e:
        return render(request, "clinical/partials/autosave.html", {"error": " ".join(e.messages)})
    resp = render(request, "clinical/partials/autosave.html", {"saved_at": timezone.now()})
    if field in GROWTH_FIELDS:
        # the percentile line under the scan values follows what was just typed (an out-of-band swap)
        line = render(request, "obstetrics/partials/growth_line.html", {**growth_ctx(visit), "oob": True})
        resp.content += line.content
    return resp


GROWTH_FIELDS = {"efw_g", "bpd_mm", "hc_mm", "ac_mm", "fl_mm", "fundal_height_cm"}


# --- the clinic's follow-up schedule (Settings → متابعة الحمل) -----------------------------------------------------


def _obgyn_or_404(request):
    if not services.enabled(request.organization):
        raise Http404


@require_perm("settings.manage")
def milestones(request):
    """The list every pregnancy is checked against: what is due in which weeks. Rows are switched off, not deleted
    (pregnancies already ticked them)."""
    _obgyn_or_404(request)
    org = request.organization
    services.ensure_milestones(org)
    ctx = {
        "milestones": Milestone.objects.for_org(org).order_by("from_week", "order", "id").select_related("reviewed_by"),
        "unreviewed": services.unreviewed_count(org),
        "tab": "pregnancy",
        "gyn_form": ObstetricSettingsForm(instance=ObstetricSettings.for_org(org)),
    }
    return render(request, "obstetrics/milestones.html", ctx)


@require_perm("settings.manage")
def milestone_edit(request, pk=None):
    from django.shortcuts import redirect

    from .forms import MilestoneForm

    _obgyn_or_404(request)
    org = request.organization
    milestone = get_object_or_404(Milestone.objects.for_org(org), pk=pk) if pk else None
    form = MilestoneForm(request.POST or None, instance=milestone, org=org)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.organization = org
        services.save_milestone(obj, changed=form.changed_data)
        audit.log("obstetrics.milestone", request=request, target=obj, summary=obj.name)
        return redirect("obstetrics:milestones")
    return render(request, "obstetrics/milestone_form.html", {"form": form, "milestone": milestone, "tab": "pregnancy"})


@require_POST
@require_perm("settings.manage")
def gyn_settings(request):
    """The gynaecology reminders (Settings → متابعة الحمل)."""
    from django.contrib import messages
    from django.shortcuts import redirect

    _obgyn_or_404(request)
    form = ObstetricSettingsForm(request.POST, instance=ObstetricSettings.for_org(request.organization))
    if form.is_valid():
        form.save()
        audit.log("obstetrics.settings", request=request, target=form.instance)
        messages.success(request, _("اتحفظ."))
    else:
        messages.error(request, _form_error(form))
    return redirect("obstetrics:milestones")


# --- infertility follow-up (docs/plan/15-enhancements.md §3.5) -----------------------------------------------------


def _cycle(request, pk):
    if not services.enabled(request.organization):
        raise Http404
    return get_object_or_404(FertilityCycle.objects.for_org(request.organization).select_related("patient"), pk=pk)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def cycle_start(request, pk):
    patient = _patient(request, pk)
    form = CycleStartForm(request.POST)
    if not form.is_valid():
        return _panel(request, patient, error=_form_error(form), forms={"cycle_start": form})
    try:
        fertility.start_cycle(patient, by=request.user, doctor=current_doctor(request), **form.cleaned_data)
    except fertility.FertilityError as e:
        return _panel(request, patient, error=str(e), forms={"cycle_start": form})
    audit.log("fertility.cycle_started", request=request, target=patient)
    return _panel(request, patient)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def cycle_update(request, pk):
    cycle = _cycle(request, pk)
    form = CycleForm(request.POST, instance=FertilityCycle(organization=cycle.organization))
    if not form.is_valid():
        return _panel(request, cycle.patient, error=_form_error(form), forms={"cycle": form})
    try:
        fertility.update_cycle(cycle, **{name: form.cleaned_data[name] for name in CycleForm.Meta.fields})
    except fertility.FertilityError as e:
        return _panel(request, cycle.patient, error=str(e), forms={"cycle": form})
    return _panel(request, cycle.patient)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def scan_add(request, pk):
    cycle = _cycle(request, pk)
    form = ScanForm(request.POST)
    if not form.is_valid():
        return _panel(request, cycle.patient, error=_form_error(form), forms={"scan": form})
    try:
        fertility.add_scan(cycle, by=request.user, **form.cleaned_data)
    except fertility.FertilityError as e:
        return _panel(request, cycle.patient, error=str(e), forms={"scan": form})
    return _panel(request, cycle.patient)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def scan_remove(request, pk):
    if not services.enabled(request.organization):
        raise Http404
    scan = get_object_or_404(
        FollicleScan.objects.for_org(request.organization).select_related("cycle", "cycle__patient"), pk=pk
    )
    try:
        fertility.remove_scan(scan)
    except fertility.FertilityError as e:
        return _panel(request, scan.cycle.patient, error=str(e))
    return _panel(request, scan.cycle.patient)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def cycle_close(request, pk):
    cycle = _cycle(request, pk)
    form = CycleCloseForm(request.POST)
    if not form.is_valid():
        return _panel(request, cycle.patient, error=_form_error(form))
    try:
        fertility.close_cycle(cycle, form.cleaned_data["outcome"])
    except fertility.FertilityError as e:
        return _panel(request, cycle.patient, error=str(e))
    audit.log("fertility.cycle_closed", request=request, target=cycle.patient, summary=form.cleaned_data["outcome"])
    return _panel(request, cycle.patient)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def cycle_pregnancy(request, pk):
    """The cycle gave a pregnancy: follow it, dated from the transfer / IUI / trigger."""
    cycle = _cycle(request, pk)
    try:
        pregnancy = fertility.start_pregnancy(cycle, by=request.user, doctor=current_doctor(request))
    except fertility.FertilityError as e:
        return _panel(request, cycle.patient, error=str(e))
    audit.log("pregnancy.started", request=request, target=cycle.patient, summary=f"EDD {pregnancy.edd:%Y-%m-%d}")
    return _panel(request, cycle.patient, changed=True)


@require_perm("clinical.edit")
def protocol_review(request):
    """A doctor reads the clinic's pregnancy schedule and marks it reviewed (docs/plan/16 phase 33): its notes reach
    the pregnancy band only after that, and any later change to a row takes the review off again."""
    from django.contrib import messages
    from django.shortcuts import redirect

    _obgyn_or_404(request)
    org = request.organization
    services.ensure_milestones(org)
    if request.method == "POST":
        pk = request.POST.get("milestone")
        n = services.review_milestones(org, by=request.user, pks=[pk] if pk and pk.isdigit() else None)
        audit.log("obstetrics.protocol_reviewed", request=request, summary=str(n))
        messages.success(request, _("اتعلّمت إنها اتراجعت."))
        return redirect("obstetrics:protocol_review")
    rows = Milestone.objects.for_org(org).filter(is_active=True).select_related("reviewed_by")
    return render(request, "obstetrics/protocol_review.html", {
        "milestones": rows.order_by("from_week", "order", "id"),
        "unreviewed": services.unreviewed_count(org),
    })  # fmt: skip
