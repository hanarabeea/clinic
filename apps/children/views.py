"""A child's follow-up: the file (page + the drawer on the visit page), recording a measurement or a shot, the printed
vaccination card, the list of children with a late dose, and the clinic's vaccine schedule in Settings.

Seeing it is `patient.view_basic` (reception tells the parents what is due); writing a measurement or a shot is
`vitals.record` (whoever weighs the child); the schedule is `settings.manage`."""

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.accounts.permissions import require_perm
from apps.audit import services as audit
from apps.patients.models import Patient

from . import services
from .forms import ChildSettingsForm, VaccineForm
from .models import ChildSettings, GrowthMeasurement, VaccinationRecord, Vaccine


def _patient(request, pk):
    return get_object_or_404(Patient.objects.for_org(request.organization), pk=pk)


def _ctx(request, patient, *, error="", panel=False):
    ctx = {"patient": patient, "error": error, "panel": panel, "today": services.today()}
    if patient.date_of_birth:
        f = services.child_file(patient)
        ctx.update(cf=f, charts=services.charts(patient, f.readings), places=VaccinationRecord.Place.choices,
                   followed=services.applies_to(patient))  # fmt: skip
        ctx["vaccines"] = [d.vaccine for g in f.schedule.groups for d in g.doses if d.status != "done"]
    return ctx


def _render_body(request, patient, *, error=""):
    panel = request.POST.get("panel") == "1" or request.GET.get("panel") == "1"
    return render(request, "children/partials/file_body.html", _ctx(request, patient, error=error, panel=panel))


@require_perm("patient.view_basic")
def child_file(request, pk):
    patient = _patient(request, pk)
    return render(request, "children/file.html", _ctx(request, patient))


@require_perm("patient.view_basic")
def panel(request, pk):
    """The same file inside the visit page's drawer."""
    patient = _patient(request, pk)
    return render(request, "children/partials/file_body.html", _ctx(request, patient, panel=True))


@require_POST
@require_perm("vitals.record")
def measure(request, pk):
    patient = _patient(request, pk)
    error = ""
    try:
        services.add_measurement(
            patient, by=request.user, measured_on=request.POST.get("measured_on"),
            weight_kg=request.POST.get("weight_kg"), length_cm=request.POST.get("length_cm"),
            head_cm=request.POST.get("head_cm"), notes=request.POST.get("notes", ""),
        )  # fmt: skip
    except services.ChildError as e:
        error = str(e)
    return _render_body(request, patient, error=error)


@require_POST
@require_perm("vitals.record")
def vaccinate(request, pk):
    patient = _patient(request, pk)
    vaccine = None
    raw = request.POST.get("vaccine", "")
    if raw.isdigit():
        vaccine = get_object_or_404(Vaccine.objects.for_org(request.organization), pk=int(raw))
    error = ""
    try:
        services.record_vaccination(
            patient, by=request.user, given_on=request.POST.get("given_on"), vaccine=vaccine,
            name=request.POST.get("name", ""), place=request.POST.get("place") or VaccinationRecord.Place.HEALTH_OFFICE,
            lot=request.POST.get("lot", ""), notes=request.POST.get("notes", ""),
        )  # fmt: skip
    except services.ChildError as e:
        error = str(e)
    return _render_body(request, patient, error=error)


@require_POST
@require_perm("vitals.record")
def measurement_remove(request, pk):
    m = get_object_or_404(GrowthMeasurement.objects.for_org(request.organization).select_related("patient"), pk=pk)
    services.remove_measurement(m, by=request.user)
    audit.log("child.measurement_removed", request=request, target=m.patient)
    return _render_body(request, m.patient)


@require_POST
@require_perm("vitals.record")
def vaccination_remove(request, pk):
    rec = get_object_or_404(VaccinationRecord.objects.for_org(request.organization).select_related("patient"), pk=pk)
    services.remove_vaccination(rec, by=request.user)
    audit.log("child.vaccination_removed", request=request, target=rec.patient, summary=rec.name)
    return _render_body(request, rec.patient)


@require_perm("patient.view_basic")
def card_pdf(request, pk):
    """The vaccination card and the latest measurements on one page, for the parents."""
    from apps.documents.pdf import font_css, logo_uri, render_pdf

    patient = _patient(request, pk)
    if not patient.date_of_birth:
        messages.error(request, _("اكتب تاريخ الميلاد الأول."))
        return redirect("patients:detail", pk=patient.pk)
    org_settings = getattr(request.organization, "settings", None)
    ctx = _ctx(request, patient)
    ctx.update(org=request.organization, settings=org_settings, font_css=font_css(), logo_uri=logo_uri(org_settings))
    html = render_to_string("pdf/child_card.html", ctx)
    audit.log("child.card_printed", request=request, target=patient)
    resp = HttpResponse(render_pdf(html, format="A4", print_background=True), content_type="application/pdf")
    resp["Content-Disposition"] = f'inline; filename="vaccines-{patient.file_number}.pdf"'
    return resp


@require_perm("patient.view_basic")
def overdue(request):
    """Children with a dose of the schedule overdue: who to call."""
    rows = services.overdue_children(request.organization)
    return render(request, "children/overdue.html", {"rows": rows})


# --- Settings → التطعيمات -----------------------------------------------------------------------------------------


@require_perm("settings.manage")
def settings_view(request):
    org = request.organization
    services.ensure_vaccines(org)
    instance = ChildSettings.for_org(org)
    form = ChildSettingsForm(request.POST or None, instance=instance)
    if request.method == "POST":
        if form.is_valid():
            form.save()
            audit.log("children.settings", request=request, target=instance)
            messages.success(request, _("اتحفظ."))
            return redirect("children:settings")
        messages.error(request, _("راجع الخانات."))
    vaccines = Vaccine.objects.for_org(org).order_by("-is_active", "due_months", "order", "id")
    return render(request, "children/settings.html", {"form": form, "vaccines": vaccines, "tab": "vaccines",
                                                      "age_label": services.age_label})  # fmt: skip


@require_perm("settings.manage")
def vaccine_edit(request, pk=None):
    org = request.organization
    instance = get_object_or_404(Vaccine.objects.for_org(org), pk=pk) if pk else Vaccine(organization=org)
    form = VaccineForm(request.POST or None, instance=instance)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.organization = org
        obj._history_user = request.user
        obj.save()
        audit.log("children.vaccine_saved", request=request, target=obj, summary=obj.name)
        messages.success(request, _("اتحفظ."))
        return redirect("children:settings")
    return render(request, "children/vaccine_form.html", {"form": form, "obj": instance if pk else None,
                                                          "tab": "vaccines"})  # fmt: skip


@require_POST
@require_perm("settings.manage")
def vaccine_toggle(request, pk):
    v = get_object_or_404(Vaccine.objects.for_org(request.organization), pk=pk)
    v.is_active = not v.is_active
    v._history_user = request.user
    v.save(update_fields=["is_active", "updated_at"])
    audit.log("children.vaccine_toggled", request=request, target=v, summary=v.name)
    return redirect("children:settings")
