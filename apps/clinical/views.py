"""Doctor desk (03 §3.5) and the medical file. Every view here is clinical: `clinical.view` / `clinical.edit`
(reception gets 403), opening a file is audited, and the desk locks after 15 idle minutes (04 §4.1)."""

from functools import wraps

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.accounts.permissions import has_perm, require_perm
from apps.audit import services as audit
from apps.center import services as center
from apps.core.ratelimit import search_limit
from apps.core.timeutils import CAIRO
from apps.doctors import services as doctor_services
from apps.obstetrics import context as ob_context
from apps.obstetrics import services as obstetrics
from apps.patients import custom_fields
from apps.patients.models import FieldScope, Patient
from apps.prescriptions import services as rx_services
from apps.scheduling.models import Appointment

from . import services, workspace
from .forms import AttachmentForm
from .models import Attachment, Visit, VisitStatus, Vitals

LOCK_KEY = "desk_locked"


def desk_unlocked(view):
    """Server-side half of the idle lock: while the session is locked, desk pages show the lock screen."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.session.get(LOCK_KEY):
            if request.htmx:
                resp = HttpResponse(status=204)
                resp["HX-Redirect"] = request.get_full_path() if request.method == "GET" else "/desk/"
                return resp
            return render(request, "clinical/lock.html", {"next": request.get_full_path()}, status=423)
        return view(request, *args, **kwargs)

    return wrapper


def _patient(request, pk):
    return get_object_or_404(Patient.objects.for_org(request.organization), pk=pk)


def _visit(request, pk):
    return get_object_or_404(
        Visit.objects.for_org(request.organization).select_related(
            "patient", "appointment__visit_type", "appointment__emergency", "doctor"
        ),
        pk=pk,
    )


def _age(patient):
    if not patient.date_of_birth:
        return None
    today = timezone.localtime(timezone.now(), CAIRO).date()
    dob = patient.date_of_birth
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def _header_ctx(patient, current=None):
    visits = Visit.objects.filter(patient=patient).order_by("created_at")
    previous = visits.filter(status=VisitStatus.FINISHED)
    if current is not None:
        previous = previous.exclude(pk=current.pk)
    ctx = {
        "patient": patient,
        "age": _age(patient),
        "allergies": list(patient.allergies.all()),
        "conditions": list(patient.chronic_conditions.all()),
        "medications": list(patient.medications.active()),
        "last_visit": previous.order_by("-finished_at").first(),
        "visit_number": (visits.filter(created_at__lte=current.created_at).count() if current else None),
        "vitals": Vitals.objects.filter(visit=current).first() if current else None,
        # an emergency arrival: its triage, reason and times sit under the header
        "emergency": center.case_of(current.appointment) if current else None,
    }
    if obstetrics.enabled(patient.organization) and obstetrics.applies_to(patient):
        ctx.update(ob_context.overview(patient))  # the pregnancy tag in the header + the band under it
    return ctx


def _queue_ctx(request):
    """Whose queue: the doctor in the request, the one picked last, else the signed-in user's own doctor record."""
    doctors = doctor_services.active_doctors(request.organization)
    doctor = doctor_services.current_doctor(request, doctors)
    current, waiting, not_arrived = services.today_queue(doctor)
    from apps.prescriptions import speech
    from apps.prescriptions.models import PrescriptionSettings

    rx_settings = PrescriptionSettings.for_org(request.organization)
    voice = rx_settings.voice_dictation_enabled
    return {
        "voice_engine": speech.engine(rx_settings) if voice else "",
        "voice_local_ready": voice and speech.engine(rx_settings) != "browser" and speech.local_ready(),
        "doctor": doctor,
        "doctors": doctors,
        "q_current": current,
        "q_waiting": waiting,
        "q_not_arrived": not_arrived,
        "voice_enabled": voice,
    }


# --- desk ------------------------------------------------------------------------------------


@require_perm("clinical.view")
@desk_unlocked
def desk(request):
    ctx = _queue_ctx(request)
    if ctx["q_current"]:
        # Called in from reception (or another tab): the visit may not exist yet — start_visit creates it.
        visit = services.start_visit(ctx["q_current"][0], by=request.user)
        return redirect("clinical:visit", pk=visit.pk)
    return render(request, "clinical/desk.html", ctx)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def desk_call(request, appt_pk):
    appt = get_object_or_404(Appointment.objects.for_org(request.organization), pk=appt_pk)
    try:
        visit = services.start_visit(appt, by=request.user)
    except (services.VisitError, services.booking.InvalidTransition) as e:
        messages.error(request, str(e))
        return redirect("clinical:desk")
    return redirect("clinical:visit", pk=visit.pk)


@require_perm("clinical.view")
@desk_unlocked
@search_limit
def desk_search(request):
    q = request.GET.get("q", "").strip()
    patients = Patient.objects.for_org(request.organization).filter(is_active=True).search(q)[:10] if q else []
    return render(request, "clinical/partials/search_results.html", {"patients": patients, "q": q})


# --- visit -----------------------------------------------------------------------------------


def _visit_form_ctx(visit):
    defs = custom_fields.definitions(visit.organization, FieldScope.VISIT)
    return {
        "visit": visit,
        "custom": [(custom_fields.PREFIX + d.key, d, visit.custom_fields.get(d.key)) for d in defs],
        "diagnoses": services.diagnosis_suggestions(visit.doctor),
        "phrases": {f: workspace.quick_phrases(visit.doctor, f) for f in workspace.PHRASE_FIELDS},
        "followup_choices": [(7, _("أسبوع")), (14, _("أسبوعين")), (30, _("شهر")), (90, _("3 شهور"))],
        "followup_base": timezone.localtime(visit.finished_at or timezone.now(), CAIRO).date(),
    }


@require_perm("clinical.view")
@desk_unlocked
def visit_view(request, pk):
    visit = _visit(request, pk)
    services.log_clinical_view(request, visit.patient)
    ctx = {**_queue_ctx(request), **_header_ctx(visit.patient, visit), **_visit_form_ctx(visit), "tab": "visit",
           **workspace.snapshot(visit)}  # fmt: skip
    if ctx.get("ob_patient"):
        ctx.update(ob_context.antenatal_ctx(request, visit))
    if has_perm(request.membership, "clinical.edit"):
        from . import visit_templates

        ctx["visit_templates"] = list(visit_templates.for_doctor(visit.doctor))
    from apps.results import services as results

    ctx["new_results"] = list(results.to_review(request.organization, patient=visit.patient))
    from apps.children import services as children

    ctx["child_patient"] = children.applies_to(visit.patient)
    ctx.update(_first_ctx(visit, ctx.get("prev")))
    return render(request, "clinical/visit.html", ctx)


def _first_ctx(visit, prev=None, *, is_first=None):
    """The first-visit panel (docs/plan/16 phase 31)."""
    from . import intake

    if is_first is None:
        is_first = prev is None and workspace.previous_visit(visit) is None
    first = intake.first_visit(visit, is_first=is_first)
    unconfirmed = [a for a in first.answers if not a.is_confirmed]
    return {"first": first, "has_unconfirmed": bool(unconfirmed), "unconfirmed_count": len(unconfirmed)}


def _first_panel(request, visit):
    ctx = {"visit": visit, **_first_ctx(visit)}
    return render(request, "clinical/partials/first_visit.html", ctx)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def intake_confirm(request, pk, answer_pk):
    from . import intake
    from .models import IntakeAnswer

    visit = _visit(request, pk)
    answer = get_object_or_404(IntakeAnswer.objects.for_org(request.organization).filter(patient=visit.patient),
                                pk=answer_pk)  # fmt: skip
    intake.confirm(answer, by=request.user)
    audit.log("patient.intake_confirmed", request=request, target=visit.patient, summary=answer.question.text[:80])
    return _first_panel(request, visit)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def intake_confirm_all(request, pk):
    from . import intake

    visit = _visit(request, pk)
    n = intake.confirm_all(visit.patient, by=request.user)
    audit.log("patient.intake_confirmed", request=request, target=visit.patient, summary=f"all ({n})")
    return _first_panel(request, visit)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def intake_nka(request, pk):
    from . import intake

    visit = _visit(request, pk)
    try:
        intake.mark_no_known_allergies(visit.patient, by=request.user)
    except intake.IntakeError:
        pass  # an allergy was added meanwhile: the panel shows it
    audit.log("patient.no_known_allergies", request=request, target=visit.patient)
    return _first_panel(request, visit)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def visit_field(request, pk):
    visit = _visit(request, pk)
    name = request.POST.get("field", "")
    try:
        services.save_field(visit, name, request.POST.get("value", ""), by=request.user)
    except ValidationError as e:
        return render(request, "clinical/partials/autosave.html", {"error": " ".join(e.messages)})
    resp = render(request, "clinical/partials/autosave.html", {"saved_at": timezone.now()})
    if name == "diagnosis":
        resp["HX-Trigger"] = "diagnosis-changed"  # the prescription's suggestions follow the diagnosis
    return resp


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def visit_finish(request, pk):
    visit = _visit(request, pk)
    try:
        services.finish_visit(visit, by=request.user)
    except services.VisitError as e:
        messages.error(request, str(e))
        return redirect("clinical:visit", pk=visit.pk)
    audit.log("visit.finished", request=request, target=visit, summary=visit.patient.full_name)
    if request.htmx:  # the workspace finishes in place (the print dialog keeps running) and waits for the next patient
        return render(request, "clinical/partials/finished.html", {"visit": visit, **_poll_ctx(request)})
    if visit.followup_after_days:
        messages.info(request, _("الاستقبال هيشوف طلب حجز الإعادة."))
    if request.POST.get("next") == "1":
        nxt = services.call_next(visit.doctor, by=request.user)
        if nxt:
            return redirect("clinical:visit", pk=nxt.pk)
        messages.info(request, _("مفيش حد مستني."))
    return redirect("clinical:desk")


def _poll_ctx(request):
    current, waiting, _n = services.today_queue(doctor_services.current_doctor(request))
    return {"ready": current[0] if current else None, "waiting_count": len(waiting)}


@require_perm("clinical.view")
@desk_unlocked
def desk_poll(request):
    """ "مستني المريض الجاي": reception moves the next patient in → this shows "مريض جديد جاهز" (polled every 5 s)."""
    return render(request, "clinical/partials/next_patient.html", _poll_ctx(request))


def _waiting_emergencies(request):
    """Emergency arrivals waiting for the desk's doctor, the most urgent first."""
    now = timezone.now()
    today = timezone.localtime(now, CAIRO).date()
    doctor = doctor_services.current_doctor(request)
    cases = [c for c in center.active_cases(request.organization, today, [doctor]) if c.seen_at is None]
    for case in cases:
        case.waiting = int((now - case.arrived_at).total_seconds() // 60)
    return cases


@require_perm("clinical.view")
@desk_unlocked
def emergency_alert(request):
    """The red banner on the doctor's desk (polled every 10 s by every desk page)."""
    return render(request, "clinical/partials/emergency_alert.html", {"alerts": _waiting_emergencies(request)})


@require_perm("clinical.view")
@desk_unlocked
def visit_compare(request, pk, other_pk):
    """A previous visit next to the current one (drawer): preview, compare, and pick what to reuse."""
    visit = _visit(request, pk)
    other = get_object_or_404(
        Visit.objects.for_org(request.organization).filter(patient=visit.patient).exclude(pk=visit.pk), pk=other_pk
    )
    labels = {f: Visit._meta.get_field(f).verbose_name for f in workspace.REUSABLE}
    rows = [
        (f, labels[f], getattr(other, f), getattr(visit, f), f in workspace.CHECKED_BY_DEFAULT)
        for f in workspace.REUSABLE
        if getattr(other, f) not in ("", None)
    ]
    ctx = {
        "rows": rows,
        "visit": visit,
        "other": other,
        "now_vitals": workspace.vitals_of(visit),
        "other_vitals": workspace.vitals_of(other),
        "other_rx": workspace.final_rx(other),
        "now_rx": rx_services.current_for_visit(visit)
        if visit.status != VisitStatus.FINISHED
        else workspace.final_rx(visit),
        "can_edit": has_perm(request.membership, "clinical.edit") and visit.status != VisitStatus.FINISHED,
    }
    return render(request, "clinical/partials/compare.html", ctx)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def visit_reuse(request, pk):
    visit = _visit(request, pk)
    source = get_object_or_404(Visit.objects.for_org(request.organization), pk=request.POST.get("source"))
    fields = request.POST.getlist("fields")
    if "prescription" in fields and not has_perm(request.membership, "prescription.write"):
        fields.remove("prescription")
    try:
        done = workspace.reuse(visit, source, fields, by=request.user)
    except (services.VisitError, ValidationError) as e:
        messages.error(request, " ".join(getattr(e, "messages", [str(e)])))
    else:
        audit.log("visit.reused", request=request, target=visit, summary=",".join(done))
        messages.success(request, _("اتنقل من الزيارة اللي فاتت.") if done else _("مفيش حاجة جديدة تتنقل."))
    resp = HttpResponse(status=204)
    resp["HX-Refresh"] = "true"  # fields + prescription re-render from the server
    return resp


# --- patient file (any patient, from search) --------------------------------------------------


@require_perm("clinical.view")
@desk_unlocked
def patient_record(request, pk):
    patient = _patient(request, pk)
    services.log_clinical_view(request, patient)
    ctx = {**_queue_ctx(request), **_header_ctx(patient), "tab": "history"}
    return render(request, "clinical/record.html", ctx)


@require_perm("clinical.view")
@desk_unlocked
def patient_history(request, pk):
    patient = _patient(request, pk)
    visits = list(
        Visit.objects.filter(patient=patient)
        .select_related("appointment__visit_type", "vitals")
        .prefetch_related("attachments")
        .order_by("-created_at")
    )
    series = [v.vitals for v in reversed(visits) if hasattr(v, "vitals")]
    weights = [(v.recorded_at, float(v.weight_kg)) for v in series if v.weight_kg]
    systolic = [(v.recorded_at, v.bp_systolic) for v in series if v.bp_systolic]
    return render(
        request,
        "clinical/partials/tab_history.html",
        {
            "patient": patient,
            "visits": visits,
            "weight_chart": _chart(weights),
            "bp_chart": _chart(systolic),
            "current_visit": int(request.GET["visit"]) if request.GET.get("visit", "").isdigit() else None,
        },
    )


def _chart(points, width=280, height=60):
    """Tiny inline-SVG sparkline: list of (x, y) → polyline points + min/max labels (None if < 2 values)."""
    if len(points) < 2:
        return None
    ys = [y for _x, y in points]
    lo, hi = min(ys), max(ys)
    span = (hi - lo) or 1
    step = width / (len(points) - 1)
    coords = " ".join(f"{i * step:.1f},{height - (y - lo) / span * (height - 8) - 4:.1f}" for i, y in enumerate(ys))
    return {"points": coords, "min": lo, "max": hi, "last": ys[-1], "width": width, "height": height}


@require_perm("clinical.view")
@desk_unlocked
def patient_attachments(request, pk):
    patient = _patient(request, pk)
    return render(request, "clinical/partials/tab_attachments.html", _attachments_ctx(request, patient))


def _attachments_ctx(request, patient, form=None):
    return {
        "patient": patient,
        "attachments": Attachment.objects.filter(patient=patient, is_archived=False),
        "form": form or AttachmentForm(),
        "visit_id": request.GET.get("visit") or request.POST.get("visit") or "",
    }


@require_perm("clinical.view")
@desk_unlocked
def patient_data(request, pk):
    patient = _patient(request, pk)
    defs = custom_fields.definitions(request.organization, FieldScope.PATIENT)
    extra = [(d.label_ar, patient.custom_fields.get(d.key)) for d in defs]
    return render(request, "clinical/partials/tab_data.html", {"patient": patient, "extra": extra})


# --- attachments -----------------------------------------------------------------------------


@require_POST
@require_perm("attachment.upload")
def attachment_upload(request, pk):
    """Reception may upload (e.g. a lab result the patient brought) but only clinical roles see the list."""
    patient = _patient(request, pk)
    form = AttachmentForm(request.POST, request.FILES)
    visit = None
    if request.POST.get("visit", "").isdigit():
        visit = Visit.objects.for_org(request.organization).filter(patient=patient, pk=request.POST["visit"]).first()
    if form.is_valid():
        try:
            att = services.add_attachment(patient=patient, f=form.cleaned_data["file"], kind=form.cleaned_data["kind"],
                                          title=form.cleaned_data["title"], taken_on=form.cleaned_data["taken_on"],
                                          visit=visit, by=request.user)  # fmt: skip
        except ValidationError as e:
            form.add_error("file", e)
        else:
            audit.log("attachment.uploaded", request=request, target=patient, summary=str(att))
            form = None
    if has_perm(request.membership, "clinical.view"):
        return render(request, "clinical/partials/tab_attachments.html", _attachments_ctx(request, patient, form))
    if form is None:
        messages.success(request, _("الملف اترفع."))
    else:
        messages.error(request, " ".join(e for errs in form.errors.values() for e in errs))
    return redirect("patients:detail", pk=patient.pk)


@require_perm("clinical.view")
def attachment_file(request, pk):
    att = get_object_or_404(Attachment.objects.for_org(request.organization), pk=pk)
    services.log_clinical_view(request, att.patient)
    resp = FileResponse(att.file.open("rb"), content_type=att.content_type)
    resp["Content-Disposition"] = "inline"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


# --- idle lock -------------------------------------------------------------------------------


@require_POST
@require_perm("clinical.view")
def desk_lock(request):
    request.session[LOCK_KEY] = True
    return HttpResponse(status=204)


@require_POST
@require_perm("clinical.view")
def desk_unlock(request):
    nxt = request.POST.get("next") or "/desk/"
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/desk/"
    if request.user.check_password(request.POST.get("password", "")):
        request.session.pop(LOCK_KEY, None)
        return redirect(nxt)
    audit.log("desk.unlock_failed", request=request)
    return render(request, "clinical/lock.html", {"next": nxt, "error": _("كلمة المرور غلط.")}, status=423)


@require_perm("clinical.view")
@desk_unlocked
def patient_export(request, pk):
    """04 §4.4: the patient's file as one PDF (when the patient asks for their data). Audited."""
    from django.template.loader import render_to_string

    from apps.documents import pdf as engine
    from apps.prescriptions.models import Prescription, RxStatus

    patient = _patient(request, pk)
    ctx = {
        **_header_ctx(patient),
        "visits": Visit.objects.filter(patient=patient).select_related("vitals").order_by("created_at"),
        "prescriptions": Prescription.objects.filter(patient=patient, status=RxStatus.FINAL).prefetch_related("items"),
        "attachments": Attachment.objects.filter(patient=patient, is_archived=False),
        "fonts": engine.font_css(),
        "clinic": request.organization,
        "generated_at": timezone.now(),
        **ob_context.export_ctx(request.organization, patient),
    }
    try:
        data = engine.render_pdf(render_to_string("pdf/patient_summary.html", ctx), print_background=True,
                                 prefer_css_page_size=True)  # fmt: skip
    except Exception:
        return HttpResponse(_("مش قادر أعمل الـPDF دلوقتي، جرب تاني."), status=503)
    audit.log("patient.exported", request=request, target=patient, summary=patient.full_name)
    resp = HttpResponse(data, content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="patient-{patient.file_number}.pdf"'
    return resp


# --- visit templates (plan 15 §2.1) --------------------------------------------------------------------------------


def _templates_response(request, visit, **extra):
    from . import visit_templates

    ctx = {"visit": visit, "visit_templates": list(visit_templates.for_doctor(visit.doctor)), **extra}
    return render(request, "clinical/partials/visit_templates.html", ctx)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def visit_template_apply(request, pk, tpl_pk):
    from . import visit_templates
    from .models import VisitTemplate

    visit = _visit(request, pk)
    template = get_object_or_404(VisitTemplate.objects.for_org(request.organization), pk=tpl_pk)
    try:
        done = visit_templates.apply(visit, template, by=request.user,
                                     with_prescription=has_perm(request.membership, "prescription.write"))  # fmt: skip
    except (visit_templates.TemplateError, ValidationError, rx_services.PrescriptionError) as e:
        messages.error(request, " ".join(getattr(e, "messages", [str(e)])))
    else:
        audit.log("visit.template_applied", request=request, target=visit, summary=template.name)
        messages.success(request, _("اتملى من القالب: %(n)s") % {"n": template.name} if done
                         else _("القالب ده مكتوب في الكشف فعلًا."))  # fmt: skip
    resp = HttpResponse(status=204)
    resp["HX-Refresh"] = "true"  # the fields and the prescription re-render from the server
    return resp


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def visit_template_save(request, pk):
    from . import visit_templates

    visit = _visit(request, pk)
    try:
        template = visit_templates.save_from_visit(visit, request.POST.get("name", ""), by=request.user)
    except visit_templates.TemplateError as e:
        return _templates_response(request, visit, error=str(e))
    audit.log("visit.template_saved", request=request, target=visit, summary=template.name)
    return _templates_response(request, visit, notice=_("اتحفظ القالب: %(n)s") % {"n": template.name})


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def visit_template_remove(request, pk, tpl_pk):
    from . import visit_templates
    from .models import VisitTemplate

    visit = _visit(request, pk)
    template = get_object_or_404(VisitTemplate.objects.for_org(request.organization), pk=tpl_pk, doctor=visit.doctor)
    visit_templates.remove(template)
    return _templates_response(request, visit)


# --- medical documents (plan 15 §2.3) --------------------------------------------------------------------------


def _date_or_none(raw):
    from datetime import date

    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


@require_perm("clinical.edit")
@desk_unlocked
def document_new(request, pk):
    """The drawer form: pick a kind, the clinic's wording comes filled with this visit; the doctor edits and issues."""
    from . import documents
    from .models import DocumentKind

    visit = _visit(request, pk)
    kind = request.GET.get("kind", "")
    ctx = {"visit": visit, "patient": visit.patient, "kinds": DocumentKind.choices, "kind": kind}
    if kind in DocumentKind.values:
        days = request.GET.get("days", "")
        ctx["draft"] = documents.draft(
            visit.patient, kind, visit=visit, days=int(days) if days.isdigit() else None,
            from_date=_date_or_none(request.GET.get("from_date")), recipient=request.GET.get("recipient", ""),
        )  # fmt: skip
    return render(request, "clinical/partials/document_form.html", ctx)


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def document_issue(request, pk):
    from . import documents
    from .models import DocumentKind

    visit = _visit(request, pk)
    data = request.POST
    days = data.get("days", "")
    try:
        doc = documents.issue(
            visit.patient, kind=data.get("kind", ""), title=data.get("title", ""), body=data.get("body", ""),
            doctor=visit.doctor, by=request.user, visit=visit, recipient=data.get("recipient", ""),
            days=int(days) if days.isdigit() else None, from_date=_date_or_none(data.get("from_date")),
        )  # fmt: skip
    except documents.DocumentError as e:
        draft = documents.Draft(kind=data.get("kind", ""), title=data.get("title", ""), body=data.get("body", ""),
                                recipient=data.get("recipient", ""), days=int(days) if days.isdigit() else None,
                                from_date=_date_or_none(data.get("from_date")))  # fmt: skip
        ctx = {"visit": visit, "patient": visit.patient, "kinds": DocumentKind.choices, "kind": draft.kind,
               "draft": draft, "error": str(e)}  # fmt: skip
        return render(request, "clinical/partials/document_form.html", ctx)
    audit.log("document.issued", request=request, target=visit.patient, summary=f"{doc.number} {doc.title}")
    return render(request, "clinical/partials/document_issued.html", {"doc": doc, "visit": visit})


@require_perm("clinical.view")
@desk_unlocked
def patient_documents(request, pk):
    patient = _patient(request, pk)
    docs = list(patient.documents.select_related("doctor"))
    return render(request, "clinical/partials/documents.html", {"patient": patient, "docs": docs,
                                                               "visit_pk": request.GET.get("visit", "")})  # fmt: skip


@require_perm("clinical.view")
def document_pdf(request, pk):
    from . import documents
    from .models import MedicalDocument

    doc = get_object_or_404(MedicalDocument.objects.for_org(request.organization).select_related("patient"), pk=pk)
    audit.log("document.printed", request=request, target=doc.patient, summary=doc.number)
    resp = HttpResponse(documents.render_pdf(doc), content_type="application/pdf")
    resp["Content-Disposition"] = f'inline; filename="{doc.number}.pdf"'
    return resp


@require_POST
@require_perm("clinical.edit")
@desk_unlocked
def document_void(request, pk):
    from . import documents
    from .models import MedicalDocument

    doc = get_object_or_404(MedicalDocument.objects.for_org(request.organization), pk=pk)
    try:
        documents.void(doc, reason=request.POST.get("reason", ""), by=request.user)
    except documents.DocumentError as e:
        messages.error(request, str(e))
    else:
        audit.log("document.voided", request=request, target=doc.patient, summary=doc.number)
    docs = list(doc.patient.documents.select_related("doctor"))
    return render(request, "clinical/partials/documents.html", {"patient": doc.patient, "docs": docs})


@require_perm("settings.manage")
def document_templates(request):
    """Settings → المستندات الطبية: the clinic's wording of each kind."""
    from . import documents
    from .models import DocumentKind

    org = request.organization
    templates = documents.ensure_templates(org)
    error, saved = "", ""
    if request.method == "POST":
        kind = request.POST.get("kind", "")
        tpl = templates.get(kind)
        title, body = request.POST.get("title", "").strip(), request.POST.get("body", "").strip()
        try:
            if tpl is None or not title or not body:
                raise documents.DocumentError(_("العنوان والنص مطلوبين."))
            documents.validate_body(body)
        except documents.DocumentError as e:
            error = str(e)
        else:
            tpl.title, tpl.body = title[:150], body
            tpl.save(update_fields=["title", "body", "updated_at"])
            audit.log("settings.document_template", request=request, target=tpl, summary=kind)
            saved = kind
    ctx = {
        "rows": [(value, label, templates[value]) for value, label in DocumentKind.choices],
        "tab": "documents",
        "variables": documents.VARIABLES, "error": error, "saved": saved,
    }  # fmt: skip
    return render(request, "clinical/document_templates.html", ctx)


@require_perm("settings.manage")
def intake_questions(request):
    """Settings → "أسئلة قبل الكشف": the clinic's questionnaire. A question is switched off, never deleted."""
    from . import intake
    from .models import IntakeKind, IntakeQuestion, IntakeTarget

    org = request.organization
    intake.ensure_questions(org)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            text = " ".join(request.POST.get("text", "").split())[:200]
            kind = request.POST.get("kind", IntakeKind.TEXT)
            target = request.POST.get("target", "")
            choices = [c.strip() for c in request.POST.get("choices", "").replace("،", ",").split(",") if c.strip()]
            if not text or kind not in IntakeKind.values or target not in IntakeTarget.values:
                messages.error(request, _("اكتب السؤال واختار نوعه."))
            elif kind == IntakeKind.CHOICE and len(choices) < 2:
                messages.error(request, _("سؤال الاختيار محتاج اختيارين على الأقل."))
            else:
                last = IntakeQuestion.objects.filter(organization=org).order_by("-order").first()
                IntakeQuestion.objects.create(
                    organization=org, text=text, kind=kind, target=target, choices=choices,
                    specialty="obgyn" if request.POST.get("obgyn") else "",
                    women_only=bool(request.POST.get("women_only")), order=(last.order + 1) if last else 0,
                )  # fmt: skip
                audit.log("settings.intake", request=request, summary=text[:80])
        elif action == "toggle":
            q = get_object_or_404(IntakeQuestion.objects.for_org(org), pk=request.POST.get("question"))
            q.is_active = not q.is_active
            q.save(update_fields=["is_active", "updated_at"])
        return redirect("clinical:intake_questions")
    ctx = {
        "questions": IntakeQuestion.objects.for_org(org).order_by("order", "id"),
        "kinds": IntakeKind.choices, "targets": IntakeTarget.choices, "tab": "intake",
    }  # fmt: skip
    return render(request, "clinical/intake_questions.html", ctx)


@require_perm("clinical.edit")
@desk_unlocked
def finish_review(request, pk):
    """The dialog before finishing (docs/plan/16 phase 33): what the doctor is about to sign, in one place."""
    visit = _visit(request, pk)
    return render(request, "clinical/partials/finish_review.html", {"r": workspace.finish_review(visit)})
