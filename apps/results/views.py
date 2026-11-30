from datetime import date

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.accounts.permissions import has_perm, require_perm
from apps.audit import services as audit
from apps.doctors import services as doctor_services
from apps.patients.models import Patient
from apps.prescriptions.models import PrescriptionRequest

from . import catalog, services
from .models import LabResult


def _next(request, fallback):
    target = request.POST.get("next") or request.GET.get("next") or ""
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        return target
    return fallback


def _home(request):
    return reverse("results:board") if has_perm(request.membership, "clinical.view") else reverse("results:waiting")


def _request(request, pk):
    return get_object_or_404(
        PrescriptionRequest.objects.filter(organization=request.organization).select_related(
            "prescription", "prescription__patient", "prescription__doctor"
        ),
        pk=pk,
    )


def _date(raw):
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


# --- the doctor's screen: to review / waiting ------------------------------------------------------------------


@require_perm("clinical.view")
def board(request):
    org = request.organization
    doctors = doctor_services.active_doctors(org)
    raw = request.GET.get("doctor", "")
    doctor = next((d for d in doctors if str(d.pk) == raw), None)
    review = list(services.to_review(org)[:200])
    waiting = list(services.pending(org, doctor=doctor)[:200])
    ctx = {"review": review, "waiting": waiting, "doctors": doctors, "doctor": doctor,
           "tab": request.GET.get("tab", "review")}  # fmt: skip
    return render(request, "results/board.html", ctx)


@require_perm("result.enter")
def waiting(request):
    """Reception's list: what the doctors asked for and is still waiting, to enter as the papers come back."""
    rows = list(services.pending(request.organization)[:300])
    return render(request, "results/waiting.html", {"waiting": rows})


# --- entering ---------------------------------------------------------------------------------------------------


def _attach(request, patient, kind):
    from apps.clinical import services as clinical

    f = request.FILES.get("file")
    if not f:
        return None
    return clinical.add_attachment(patient=patient, f=f, kind=kind, title=_("نتيجة"), by=request.user)


@require_perm("result.enter")
def enter(request, pk):
    req = _request(request, pk)
    patient = req.prescription.patient
    tests = [catalog.TESTS[k] for k in catalog.tests_for_request(req.name)]
    data = request.POST if request.method == "POST" else {}
    fields = [(t, data.get(f"v_{t.key}", "")) for t in tests]
    ctx = {"req": req, "patient": patient, "tests": tests, "fields": fields, "next": _next(request, _home(request)),
           "today": services.today()}  # fmt: skip
    if request.method == "POST":
        from django.core.exceptions import ValidationError

        entries = [services.Entry(test=t.key, raw=request.POST.get(f"v_{t.key}", "")) for t in tests]
        if not tests:
            entries = [services.Entry(test="", name=req.name, raw=request.POST.get("v_free", ""))]
        try:
            attachment = _attach(request, patient, "radiology" if req.is_imaging else "lab")
            services.record(
                patient, entries, by=request.user, request=req, attachment=attachment,
                taken_on=_date(request.POST.get("taken_on")), notes=request.POST.get("notes", ""),
            )  # fmt: skip
        except (services.ResultError, ValidationError) as e:
            ctx["error"] = " ".join(getattr(e, "messages", [str(e)]))
            ctx["posted"] = request.POST
            return render(request, "results/enter.html", ctx)
        audit.log("result.entered", request=request, target=patient, summary=req.name)
        messages.success(request, _("اتسجلت نتيجة %(n)s.") % {"n": req.name})
        return redirect(ctx["next"])
    return render(request, "results/enter.html", ctx)


@require_perm("result.enter")
def enter_free(request, pk):
    """A result nobody asked for here (she came with it): pick the test from the catalog, or write its name."""
    from django.core.exceptions import ValidationError

    patient = get_object_or_404(Patient.objects.for_org(request.organization), pk=pk)
    ctx = {"patient": patient, "catalog": sorted(catalog.TESTS.values(), key=lambda t: t.name.lower()),
           "next": _next(request, _home(request)), "today": services.today()}  # fmt: skip
    if request.method == "POST":
        key = request.POST.get("test", "")
        entry = services.Entry(test=key if key in catalog.TESTS else "", name=request.POST.get("name", ""),
                               raw=request.POST.get("value", ""))  # fmt: skip
        try:
            attachment = _attach(request, patient, "lab")
            services.record(
                patient, [entry], by=request.user, attachment=attachment,
                taken_on=_date(request.POST.get("taken_on")), notes=request.POST.get("notes", ""),
            )  # fmt: skip
        except (services.ResultError, ValidationError) as e:
            ctx["error"] = " ".join(getattr(e, "messages", [str(e)]))
            ctx["posted"] = request.POST
            return render(request, "results/enter_free.html", ctx)
        audit.log("result.entered", request=request, target=patient, summary=entry.name or key)
        messages.success(request, _("اتسجلت النتيجة."))
        return redirect(ctx["next"])
    return render(request, "results/enter_free.html", ctx)


@require_POST
@require_perm("result.enter")
def not_done(request, pk):
    req = _request(request, pk)
    try:
        services.not_done(req, by=request.user, reason=request.POST.get("reason", ""))
    except services.ResultError as e:
        messages.error(request, str(e))
    else:
        audit.log("result.not_done", request=request, target=req.prescription.patient, summary=req.name)
    return redirect(_next(request, _home(request)))


@require_POST
@require_perm("result.enter")
def remove(request, pk):
    result = get_object_or_404(LabResult.objects.for_org(request.organization), pk=pk, is_removed=False)
    try:
        services.remove(result, by=request.user)
    except services.ResultError as e:
        messages.error(request, str(e))
    else:
        audit.log("result.removed", request=request, target=result.patient, summary=result.name)
    return redirect(_next(request, _home(request)))


# --- reviewing --------------------------------------------------------------------------------------------------


@require_POST
@require_perm("clinical.edit")
def review(request, pk):
    result = get_object_or_404(LabResult.objects.for_org(request.organization), pk=pk)
    services.review([result], by=request.user, note=request.POST.get("note", ""))
    audit.log("result.reviewed", request=request, target=result.patient, summary=result.name)
    if request.htmx:
        result.refresh_from_db()
        return render(request, "results/partials/review_row.html", {"r": result})
    return redirect(_next(request, reverse("results:board")))


@require_POST
@require_perm("clinical.edit")
def review_patient(request, pk):
    patient = get_object_or_404(Patient.objects.for_org(request.organization), pk=pk)
    n = services.review(list(services.to_review(request.organization, patient=patient)), by=request.user)
    audit.log("result.reviewed", request=request, target=patient, summary=str(n))
    if request.htmx:
        return patient_results(request, pk)
    return redirect(_next(request, reverse("results:board")))


@require_perm("clinical.view")
def patient_results(request, pk):
    """Drawer on the visit page / medical file: new results to review, what is still waiting, and every test's trend."""
    patient = get_object_or_404(Patient.objects.for_org(request.organization), pk=pk)
    ctx = {
        "patient": patient,
        "new": list(services.to_review(request.organization, patient=patient)),
        "waiting": list(services.pending(request.organization, patient=patient)),
        "trends": services.trends(patient),
    }
    return render(request, "results/partials/patient_results.html", ctx)
