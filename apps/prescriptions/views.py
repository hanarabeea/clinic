"""Prescription builder (03 §3.6) inside the doctor desk, PDFs, catalog and settings screens."""

from datetime import date

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.accounts.permissions import has_perm, require_membership, require_perm
from apps.audit import services as audit
from apps.clinical.models import Visit
from apps.clinical.views import desk_unlocked
from apps.doctors.services import active_doctors, current_doctor
from apps.documents import pdf as engine
from apps.notifications.models import NotificationSettings

from . import categories as cats
from . import extraction, matching, pdf, phrases, safety, services, speech
from .forms import DrugForm, PrescriptionSettingsForm, RxNotifyForm
from .models import (
    DRUG_FORMS,
    CategoryLevel,
    DoctorCategory,
    DosePhrase,
    Drug,
    DrugCategory,
    PhraseKind,
    Prescription,
    PrescriptionItem,
    PrescriptionRequest,
    PrescriptionSettings,
    PrescriptionTemplate,
    PrintMode,
    RxStatus,
)

# --- helpers ---------------------------------------------------------------------------------


def _rx(request, pk):
    return get_object_or_404(
        Prescription.objects.for_org(request.organization).select_related("patient", "doctor", "visit"), pk=pk
    )


def _req(request, pk):
    return get_object_or_404(
        PrescriptionRequest.objects.filter(organization=request.organization).select_related("prescription"), pk=pk
    )


def _item(request, pk):
    return get_object_or_404(
        PrescriptionItem.objects.filter(organization=request.organization).select_related("prescription"), pk=pk
    )


def can_print(request) -> bool:
    """Doctor/owner always; reception only when the clinic allows reprints (04 §4.3 ⚙)."""
    if has_perm(request.membership, "prescription.print"):
        return True
    return (
        has_perm(request.membership, "reception.operate")
        and PrescriptionSettings.for_org(request.organization).reception_can_reprint
    )


_current_for_visit = services.current_for_visit


def _builder_ctx(request, rx, **extra):
    org = request.organization
    ns = NotificationSettings.for_org(org)
    state = safety.patient_state(rx.patient) if rx.is_editable else safety.NONE
    ctx = {
        "rx": rx,
        "items": list(rx.items.select_related("drug")),
        "rx_state": state,
        "warnings": safety.warnings_for(rx, state=state) if rx.is_editable else [],
        "phrase_groups": [g for g in phrases.grouped(org) if g.phrases],
        "templates": PrescriptionTemplate.objects.filter(organization=org, doctor=rx.doctor)[:30],
        "has_previous": Prescription.objects.filter(patient=rx.patient, status=RxStatus.FINAL)
        .exclude(pk=rx.pk)
        .exists(),
        "send_enabled": ns.send_prescription_after_visit,
        "rx_settings": PrescriptionSettings.for_org(org),
        "categories": cats.for_doctor(rx.doctor),
        "recent": services.recent_for_patient(rx.patient, exclude_rx=rx) if rx.is_editable else [],
        "favorites": services.favorites_for_doctor(rx.doctor) if rx.is_editable else [],
        "drug_forms": DRUG_FORMS,
        "revisions": Prescription.objects.filter(visit=rx.visit).exclude(pk=rx.pk).order_by("-created_at")
        if rx.visit_id
        else [],
    }
    # الطلبات (labs / imaging) printed under the medicines
    from .investigations import IMAGING, LABS

    ctx.update(_suggest_ctx(rx))
    if rx.status == RxStatus.FINAL:
        from apps.notifications.models import ScheduledMessage

        from . import schedule

        ctx["schedule_text"] = schedule.text(rx)
        ctx["schedule_message"] = (
            ScheduledMessage.objects.filter(dedupe_key__startswith=f"rxsched:{rx.pk}:").order_by("-id").first()
        )
    ctx["requests"] = list(rx.requests.all())
    ctx["lab_requests"] = [r for r in ctx["requests"] if r.kind != "imaging"]
    ctx["imaging_requests"] = [r for r in ctx["requests"] if r.kind == "imaging"]
    asked = {r.name.lower() for r in ctx["requests"]}
    frequent = (
        [n for n in services.frequent_requests(rx.doctor, limit=16) if n.lower() not in asked] if rx.is_editable else []
    )
    from .investigations import kind_for

    ctx["frequent_labs"] = [n for n in frequent if kind_for(n) != "imaging" and n not in IMAGING][:8]
    ctx["frequent_imaging"] = [n for n in frequent if kind_for(n) == "imaging" or n in IMAGING][:8]
    ctx["request_groups"] = [
        ("lab", ctx["lab_requests"], ctx["frequent_labs"], "flask", _("تحاليل"), "Lab tests"),
        ("imaging", ctx["imaging_requests"], ctx["frequent_imaging"], "scan", _("أشعة"), "Imaging"),
    ]
    ctx["request_suggestions"] = [*LABS, *IMAGING]
    # quick-add chips: hide what's already on this prescription
    have = {(it.drug_id or it.drug_name.strip().lower()) for it in ctx["items"]}
    ctx["recent"] = [it for it in ctx["recent"] if (it.drug_id or it.drug_name.strip().lower()) not in have]
    ctx["favorites"] = [it for it in ctx["favorites"] if it.drug_id not in have]
    ctx.update(extra)
    return ctx


def _builder(request, rx, **extra):
    return render(request, "prescriptions/partials/builder.html", _builder_ctx(request, rx, **extra))


def _suggest_ctx(rx) -> dict:
    """The suggestion box (docs/plan/16 phase 29): proposals only, see prep.py."""
    from . import prep
    from .models import ItemSource

    box = prep.suggestions(rx) if rx.is_editable else None
    groups = []
    if box is not None:
        groups = [
            (ItemSource.PREVIOUS, _("من الروشتة اللي فاتت"), box.previous),
            (ItemSource.DIAGNOSIS, _("حسب التشخيص"), box.diagnosis),
            (ItemSource.PAIRED, _("بتكتبه عادة معاهم"), box.paired),
        ]
    return {"prep": box, "groups": groups}


def _error(request, rx, exc):
    return _builder(request, rx, error=str(exc))


# --- builder ---------------------------------------------------------------------------------


@require_perm("prescription.write")
@desk_unlocked
def builder(request, visit_pk):
    visit = get_object_or_404(Visit.objects.for_org(request.organization), pk=visit_pk)
    if not settings.TESTING:
        engine.warm_up()  # Chromium starts while the doctor writes, so "اعتماد وطباعة" is fast
        matching.warm(request.organization)  # the voice index too, so the first dictation doesn't wait for it
    return _builder(request, _current_for_visit(visit))


@require_perm("prescription.write")
@desk_unlocked
def drug_search(request, pk):
    rx = _rx(request, pk)
    q = (request.GET.get("q") or request.GET.get("drug_name") or "").strip()
    category = _category(request)
    drugs = services.search_drugs(request.organization, q, limit=12, category=category) if q or category else []
    state = safety.patient_state(rx.patient) if drugs else safety.NONE
    ctx = {"rx": rx, "drugs": [(d, safety.drug_flags(d, state)) for d in drugs], "q": q, "category": category}
    return render(request, "prescriptions/partials/drug_results.html", ctx)


def _category(request):
    raw = request.GET.get("category") or request.POST.get("category") or ""
    if not raw.isdigit():
        return None
    return DrugCategory.objects.filter(organization=request.organization, pk=int(raw)).first()


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def item_add(request, pk):
    rx = _rx(request, pk)
    drug = None
    if request.POST.get("drug", "").isdigit():
        drug = Drug.objects.filter(organization=request.organization, pk=request.POST["drug"]).first()
    elif request.POST.get("free") != "1":
        # Enter in the search box (possibly before the suggestions arrived): take the best catalog match, the same
        # one the dropdown would list first. "+ إضافة" (free=1) always adds the typed text as-is.
        q = request.POST.get("drug_name", "")
        matches = services.search_drugs(request.organization, q, limit=1, category=_category(request)) if q else []
        drug = matches[0] if matches else None
    # Defaults: what the chip carried (the patient's previous line), else how this doctor last prescribed the drug,
    # else the catalog's default (inside add_item). A workflow shortcut — every cell stays editable.
    instructions = request.POST.get("instructions")
    duration = request.POST.get("duration")
    form = request.POST.get("form")
    if drug is not None and instructions is None:
        last = services.last_usage(rx.doctor, drug.pk)
        if last is not None:
            instructions, duration, form = last.instructions, last.duration, last.form or None
    try:
        services.add_item(rx, drug=drug, drug_name=request.POST.get("drug_name", ""), instructions=instructions,
                          duration=duration, form=form)  # fmt: skip
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    return _builder(request, rx, focus_last=True)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def item_update(request, item_pk):
    """Autosave of one cell. Returns the save status + an out-of-band refresh of the warnings box."""
    item = _item(request, item_pk)
    try:
        services.update_item(item, request.POST.get("field", ""), request.POST.get("value", ""))
    except services.PrescriptionError as e:
        return render(request, "prescriptions/partials/cell_status.html", {"error": str(e)})
    rx = item.prescription
    ctx = {"rx": rx, "warnings": safety.warnings_for(rx), "oob": True, "item": item}
    if request.POST.get("field") == "instructions":
        from . import shorthand

        ctx["reading"] = shorthand.parse(item.instructions, item.form)  # shown under the cell; used only on a press
        ctx["hint"] = True
    return render(request, "prescriptions/partials/cell_status.html", ctx)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def item_action(request, item_pk, action):
    item = _item(request, item_pk)
    rx = item.prescription
    try:
        if action == "remove":
            services.remove_item(item)
        elif action in ("up", "down"):
            services.move_item(item, action)
        elif action == "confirm":
            services.confirm_item(item)
        elif action == "shorthand":
            services.apply_shorthand(item, request.POST.get("raw", ""))
        elif action == "substitute_ok":
            services.toggle_substitute(item)
        else:
            raise Http404
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    return _builder(request, rx)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def rx_fields(request, pk):
    rx = _rx(request, pk)
    try:
        next_visit = request.POST.get("next_visit_date")
        services.update_fields(
            rx,
            advice=request.POST.get("advice") if "advice" in request.POST else None,
            next_visit_date=(date.fromisoformat(next_visit) if next_visit else "")
            if "next_visit_date" in request.POST
            else None,
            send_to_patient=(request.POST.get("send_to_patient") == "1") if "send_to_patient" in request.POST else None,
        )
    except (services.PrescriptionError, ValueError) as e:
        return render(request, "prescriptions/partials/cell_status.html", {"error": str(e)})
    return render(request, "prescriptions/partials/cell_status.html", {})


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def rx_action(request, pk, action):
    rx = _rx(request, pk)
    try:
        if action == "template":
            tpl = get_object_or_404(PrescriptionTemplate.objects.filter(organization=request.organization),
                                    pk=request.POST.get("template"))  # fmt: skip
            services.apply_template(rx, tpl)
        elif action == "repeat":
            services.repeat_last(rx)
        elif action == "save_template":
            tpl = services.save_as_template(rx, request.POST.get("name", ""))
            return _builder(request, rx, notice=_("اتحفظ كقالب: %(n)s") % {"n": tpl.name})
        elif action == "finalize":
            rx = services.finalize(rx, by=request.user, acknowledged=request.POST.getlist("ack"))
            audit.log("prescription.finalized", request=request, target=rx, summary=rx.display_number)
            return _builder(request, rx, print_now=True)
        elif action == "revise":
            new = services.revise(rx, by=request.user)
            return _builder(request, new)
        elif action == "void":
            services.void(rx, reason=request.POST.get("reason", ""), by=request.user)
            audit.log("prescription.voided", request=request, target=rx, summary=rx.display_number)
            return _builder(request, _current_for_visit(rx.visit) if rx.visit_id else rx)
        elif action == "new":
            if rx.visit_id is None:
                raise Http404
            return _builder(request, services.draft_for_visit(rx.visit))
        else:
            raise Http404
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    return _builder(request, rx)


@require_POST
@require_perm("drug.manage")
@desk_unlocked
def item_to_catalog(request, item_pk):
    """ "ضيفه للكتالوج" for a free-typed line."""
    item = _item(request, item_pk)
    if len(item.drug_name.split()) > 6:  # a whole sentence would become a "drug" the voice keeps matching
        return _error(request, item.prescription, _("ده شكله جملة مش اسم دوا، اكتب الاسم بس قبل ما تضيفه للكتالوج."))
    drug, _created = Drug.objects.get_or_create(
        organization=request.organization,
        name=item.drug_name,
        defaults={"form": item.form, "default_instructions": item.instructions, "default_duration": item.duration},
    )
    category = _category(request)
    if category is not None:
        drug.categories.add(category)
    if item.prescription.is_editable:
        PrescriptionItem.objects.filter(pk=item.pk).update(drug=drug)
    return _builder(request, item.prescription, notice=_("%(d)s اتضاف للكتالوج") % {"d": drug.name})


# --- voice dictation (13 §13.3) ---------------------------------------------------------------


FALLBACK_MIN_SCORE = 90


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def dictate(request, pk):
    """Dictated speech → one row per medicine mentioned (name + الجرعة + المدة), ignoring the rest of the
    conversation. If no medicine is recognised at all, fall back to one row per spoken line. Nothing is saved here."""
    rx = _rx(request, pk)
    text = request.POST.get("text", "")[:4000]
    # tests / scans said while dictating the prescription go to الطلبات, and are taken out of the medicine search
    from .investigations import split_requests

    heard_requests, text_for_drugs = split_requests(text)
    lines = extraction.extract(request.organization, text_for_drugs)
    extracted = bool(lines)
    if not extracted:
        # nothing recognised in the conversation: fall back to line by line, but only close matches — a loose first-word
        # match ("بص" → BEE TONIC) is worse than saying nothing was found
        lines = [ln for ln in matching.match_text(request.organization, text[:2000])
                 if ln.candidates and ln.candidates[0].score >= FALLBACK_MIN_SCORE]  # fmt: skip
    if not lines and heard_requests:
        extracted = True  # only requests were said: no line-by-line drug guessing on them
    ctx = {"rx": rx, "lines": lines, "extracted": extracted, "heard": text.strip(), "heard_requests": heard_requests}
    return render(request, "prescriptions/partials/dictation_results.html", ctx)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def dictate_add(request, pk):
    """The doctor reviewed the line in the voice box (dose/duration editable there) and pressed "أضف": that press is the
    confirmation required by 13 §13.4, so the line goes in ready (no second "تأكيد"). Learns the spoken alias."""
    rx = _rx(request, pk)
    drug = None
    if request.POST.get("drug", "").isdigit():
        drug = Drug.objects.filter(organization=request.organization, pk=request.POST["drug"]).first()
    instructions = request.POST.get("instructions", "").strip()
    try:
        services.add_item(
            rx,
            drug=drug,
            drug_name=request.POST.get("spoken", ""),
            instructions=instructions or None,
            duration=request.POST.get("duration", "").strip() or None,
            needs_review=False,
        )
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    if drug is not None:
        matching.learn_alias(drug, request.POST.get("spoken", ""))
    return _builder(request, rx)


# --- الطلبات (labs / imaging on the prescription) -----------------------------------------------


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def request_add(request, pk):
    rx = _rx(request, pk)
    try:
        services.add_request(rx, request.POST.get("name", ""), kind=request.POST.get("kind") or None,
                             notes=request.POST.get("notes", ""))  # fmt: skip
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    return _builder(request, rx)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def request_dictate(request, pk):
    """Requests typed or said as a list ("صورة دم وسكر صايم وسونار على البطن") → each one in its section. A typed
    entry nothing was recognised in is added as written."""
    from .investigations import find_requests

    rx = _rx(request, pk)
    text = request.POST.get("text", "")[:1000].strip()
    found, _unknown = find_requests(text)
    try:
        if not found and text and not request.POST.get("spoken"):
            services.add_request(rx, text)  # typed: take it as written
            return _builder(request, rx)
        for name, kind in found:
            services.add_request(rx, name, kind=kind)
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    if found:
        notice = _("اتضاف: %(l)s") % {"l": "، ".join(n for n, _k in found)}
        return _builder(request, rx, notice=notice)
    return _builder(request, rx, error=_("مالقيتش تحاليل أو أشعة في الكلام، قول الاسم تاني أو اكتبه."))


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def request_add_many(request, pk):
    """The requests heard by the prescription mic, added together (names[] / kinds[])."""
    rx = _rx(request, pk)
    try:
        for name, kind in zip(request.POST.getlist("names"), request.POST.getlist("kinds"), strict=False):
            services.add_request(rx, name, kind=kind if kind in ("lab", "imaging", "other") else None)
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    return _builder(request, rx)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def request_update(request, req_pk):
    req = _req(request, req_pk)
    try:
        services.update_request(req, request.POST.get("field", ""), request.POST.get("value", ""))
    except services.PrescriptionError as e:
        return render(request, "prescriptions/partials/cell_status.html", {"error": str(e)})
    return render(request, "prescriptions/partials/cell_status.html", {})


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def request_remove(request, req_pk):
    req = _req(request, req_pk)
    rx = req.prescription
    try:
        services.remove_request(req)
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    return _builder(request, rx)


# --- PDFs ------------------------------------------------------------------------------------


@require_membership
def rx_pdf(request, pk):
    """`?mode=print` follows the clinic's print setting; patients always get `full` (stored at finalize)."""
    rx = _rx(request, pk)
    is_writer = has_perm(request.membership, "prescription.write")
    if rx.status == RxStatus.DRAFT:
        if not is_writer:
            raise PermissionDenied
    elif not (is_writer or can_print(request)):
        raise PermissionDenied
    requested = request.GET.get("mode", "full")
    mode = PrescriptionSettings.for_org(request.organization).print_mode if requested == "print" else PrintMode.FULL
    if rx.status == RxStatus.FINAL and mode == PrintMode.FULL and services.ensure_pdf(rx):
        with rx.pdf_full.open("rb") as fh:
            data = fh.read()
    else:
        try:
            data = pdf.render_prescription(rx, mode=mode)
        except Exception:
            return HttpResponse(_("مش قادر أعمل الـPDF دلوقتي، جرب تاني."), status=503)
    audit.log("prescription.printed", request=request, target=rx, summary=f"{rx.display_number} {mode}")
    if rx.status == RxStatus.FINAL and requested == "print":
        services.mark_printed(rx)
    resp = HttpResponse(data, content_type="application/pdf")
    resp["Content-Disposition"] = f'inline; filename="{rx.display_number or "draft"}.pdf"'
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@require_perm("settings.manage")
def calibration_pdf(request):
    try:
        data = pdf.render_calibration(request.organization)
    except Exception:
        return HttpResponse(_("مش قادر أعمل الـPDF دلوقتي، جرب تاني."), status=503)
    resp = HttpResponse(data, content_type="application/pdf")
    resp["Content-Disposition"] = 'inline; filename="calibration.pdf"'
    return resp


# --- offline speech (speech.py) --------------------------------------------------------------


MAX_AUDIO_BYTES = 2 * 1024 * 1024  # ~60 s of 16 kHz mono 16-bit WAV (dictation.js cuts utterances well before that)


@require_POST
@require_membership
def transcribe(request):
    """The offline recogniser: the mic posts each utterance (a WAV) here and gets the text back. Anyone who can write
    in a visit or a prescription may dictate. Nothing said is stored or logged."""
    m = request.membership
    if not (has_perm(m, "clinical.edit") or has_perm(m, "prescription.write")):
        raise PermissionDenied
    if int(request.headers.get("Content-Length") or 0) > MAX_AUDIO_BYTES:
        return JsonResponse({"error": "too_long"}, status=413)
    try:
        text = speech.transcribe(request.body)
    except speech.SpeechError as e:
        return JsonResponse({"error": str(e)}, status=503)
    return JsonResponse({"text": text})


# --- patient's prescriptions (desk tab + reception reprint) ----------------------------------


@require_membership
def patient_prescriptions(request, patient_pk):
    """The medical file's prescriptions tab (clinical.view: with the drugs), or reception's reprint list."""
    sees_medical = has_perm(request.membership, "clinical.view")
    printable = can_print(request)
    if not (sees_medical or printable):
        raise PermissionDenied
    rxs = (
        Prescription.objects.for_org(request.organization).filter(patient_id=patient_pk).exclude(status=RxStatus.DRAFT)
    )
    return render(
        request,
        "prescriptions/partials/patient_list.html",
        # Reception (reprint only) sees numbers and dates — not the drugs (04 §4.3).
        {
            "prescriptions": services.with_states(rxs.prefetch_related("items") if sees_medical else rxs),
            "show_items": sees_medical,
            "can_print": printable,
        },
    )


# --- settings & catalog ----------------------------------------------------------------------


@require_perm("settings.manage")
def settings_prescription(request):
    org = request.organization
    s = PrescriptionSettings.for_org(org)
    ns = NotificationSettings.for_org(org)
    form = PrescriptionSettingsForm(request.POST or None, instance=s)
    notify_form = RxNotifyForm(request.POST or None, instance=ns)
    if request.method == "POST" and form.is_valid() and notify_form.is_valid():
        form.save()
        notify_form.save()
        audit.log("settings.prescription", request=request)
        messages.success(request, _("إعدادات الروشتة اتحفظت."))
        return redirect("prescriptions:settings")
    from . import speech

    return render(
        request,
        "prescriptions/settings.html",
        {"form": form, "notify_form": notify_form, "tab": "rx", "speech_status": speech.status()},
    )


@require_perm("drug.manage")
def drug_catalog(request):
    org = request.organization
    doctor = current_doctor(request)
    form = DrugForm(request.POST or None, org=org, doctor=doctor)
    if request.method == "POST" and form.is_valid():
        drug = form.save(commit=False)
        drug.organization = org
        if Drug.objects.filter(organization=org, name=drug.name).exists():
            form.add_error("name", _("الدوا ده موجود."))
        else:
            drug.save()
            form.save_m2m()
            messages.success(request, _("%(d)s اتضاف.") % {"d": drug.name})
            return redirect("prescriptions:drugs")
    q = request.GET.get("q", "").strip()
    category = _category(request)
    if q or category:
        drugs = services.search_drugs(org, q, limit=300, category=category)
    else:
        drugs = list(Drug.objects.filter(organization=org).prefetch_related("categories")[:300])
    ctx = {"form": form, "drugs": drugs, "q": q, "drug_forms": DRUG_FORMS, "category": category,
           "doctor_categories": cats.for_doctor(doctor)}  # fmt: skip
    return render(request, "prescriptions/drugs.html", ctx)


@require_POST
@require_perm("drug.manage")
def drug_toggle(request, pk):
    drug = get_object_or_404(Drug.objects.filter(organization=request.organization), pk=pk)
    drug.is_active = not drug.is_active
    drug.save(update_fields=["is_active", "updated_at"])
    return redirect("prescriptions:drugs")


@require_perm("rx_template.manage")
def template_list(request):
    tpls = PrescriptionTemplate.objects.filter(organization=request.organization).prefetch_related("items")
    return render(request, "prescriptions/templates.html", {"tpls": tpls})


@require_POST
@require_perm("rx_template.manage")
def template_delete(request, pk):
    tpl = get_object_or_404(PrescriptionTemplate.objects.filter(organization=request.organization), pk=pk)
    tpl.delete()
    messages.success(request, _("القالب اتمسح."))
    return redirect("prescriptions:templates")


@require_perm("drug.manage")
def drug_edit(request, pk):
    drug = get_object_or_404(Drug.objects.filter(organization=request.organization), pk=pk)
    form = DrugForm(request.POST or None, instance=drug, org=request.organization,
                    doctor=current_doctor(request))  # fmt: skip
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, _("%(d)s اتحفظ.") % {"d": drug.name})
        return redirect("prescriptions:drugs")
    return render(request, "prescriptions/drug_edit.html", {"form": form, "drug": drug, "drug_forms": DRUG_FORMS})


# --- drug categories per doctor (Settings → تصنيفات الأدوية) ---------------------------------


@require_perm("drug.manage")
def categories_settings(request):
    from .specialties import SPECIALTIES, SPECIALTY_CHOICES

    doctor = current_doctor(request)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "specialty":
            key = request.POST.get("specialty", "")
            try:
                cats.apply_specialty(doctor, key)
            except ValueError:
                messages.error(request, _("اختار تخصص."))
            else:
                audit.log("settings.drug_categories", request=request, summary=key)
                messages.success(request, _("التصنيفات اتظبطت على التخصص."))
        elif action == "add":
            name = request.POST.get("name", "").strip()
            level = request.POST.get("level") or CategoryLevel.PRIMARY
            if name:
                cats.add(doctor, name, level if level in CategoryLevel.values else CategoryLevel.PRIMARY)
                messages.success(request, _("%(n)s اتضاف.") % {"n": name})
        elif action in ("up", "down", "remove"):
            entry = get_object_or_404(DoctorCategory.objects.filter(doctor=doctor), pk=request.POST.get("entry"))
            if action == "remove":
                entry.delete()  # the category name and its drug tags stay; it can be added back any time
            else:
                cats.move(entry, action)
        return redirect("prescriptions:categories")
    entries = cats.for_doctor(doctor, include_hidden=True)
    counts = dict(
        DrugCategory.objects.filter(organization=request.organization).annotate(n=Count("drugs")).values_list("pk", "n")
    )
    for e in entries:
        e.drug_count = counts.get(e.category_id, 0)
    ctx = {
        "doctor": doctor,
        "doctors": active_doctors(request.organization),
        "entries": entries,
        "specialties": SPECIALTY_CHOICES,
        "levels": CategoryLevel.choices,
        # Suggestions for "add": every name the presets or this clinic use, so the doctor reuses existing names
        # (drug tags match by category, not by spelling variants).
        "known_categories": sorted(
            {n for _name, items in SPECIALTIES.values() for n, _lvl in items}
            | set(DrugCategory.objects.filter(organization=request.organization).values_list("name", flat=True)),
            key=str.lower,
        ),
        "tab": "drug_categories",
    }
    return render(request, "prescriptions/categories.html", ctx)


# --- ready dose phrases (Settings → الجمل الجاهزة) -------------------------------------------------------------------


@require_perm("drug.manage")
def phrases_settings(request):
    org = request.organization
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            if action == "add":
                p = phrases.add(org, request.POST.get("kind", ""), request.POST.get("text", ""))
                audit.log("settings.dose_phrases", request=request, summary=f"+ {p.text}")
                messages.success(request, _("«%(t)s» اتضافت.") % {"t": p.text})
            elif action == "defaults":
                n = phrases.add_missing_defaults(org)
                audit.log("settings.dose_phrases", request=request, summary=f"defaults +{n}")
                messages.success(request, _("اتضاف %(n)s جملة.") % {"n": n} if n else _("كل الجمل الأساسية موجودة."))
            elif action in ("rename", "up", "down", "remove"):
                phrase = get_object_or_404(DosePhrase.objects.filter(organization=org), pk=request.POST.get("phrase"))
                if action == "rename":
                    phrases.rename(phrase, request.POST.get("text", ""))
                elif action == "remove":
                    audit.log("settings.dose_phrases", request=request, summary=f"- {phrase.text}")
                    phrases.remove(phrase)
                else:
                    phrases.move(phrase, action)
        except phrases.PhraseError as e:
            messages.error(request, str(e))
        return redirect("prescriptions:phrases")
    phrases.ensure(org)
    return render(request, "prescriptions/phrases.html", {
        "groups": phrases.grouped(org),
        "kinds": PhraseKind.choices,
        "max_length": phrases.MAX_LENGTH,
        "tab": "dose_phrases",
    })  # fmt: skip


# --- suggestions (docs/plan/16 phase 29) -----------------------------------------------------------------------------


@require_perm("prescription.write")
@desk_unlocked
def suggestions(request, pk):
    rx = _rx(request, pk)
    ctx = {"rx": rx, "items": list(rx.items.all()), **_suggest_ctx(rx)}
    return render(request, "prescriptions/partials/suggestions.html", ctx)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def suggestion_add(request, pk):
    from . import prep

    rx = _rx(request, pk)
    try:
        item = prep.accept(rx, request.POST.get("token", ""), by=request.user)
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    if item is None:
        return _builder(request, rx, error=_("الاقتراح ده مبقاش موجود."))
    return _builder(request, rx)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def suggestion_add_all(request, pk):
    from . import prep

    rx = _rx(request, pk)
    try:
        prep.accept_all(rx, request.POST.get("kind", ""), by=request.user)
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    return _builder(request, rx)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def suggestion_hide(request, pk):
    from . import prep

    rx = _rx(request, pk)
    prep.hide(rx.doctor, request.POST.get("key", "")[:160])
    return _builder(request, rx)


@require_perm("prescription.write")
def learned(request):
    """What the suggestions learned for one doctor, and the doctor's control over it: switch off, hide / bring back a
    drug, start again from today."""
    from apps.doctors.services import current_doctor

    from . import prep
    from .models import PrescribingPreference

    doctor = current_doctor(request)
    pref = PrescribingPreference.for_doctor(doctor)
    if request.method == "POST":
        action = request.POST.get("action", "")
        key = request.POST.get("key", "")[:160]
        if action == "off":
            prep.set_enabled(doctor, False)
        elif action == "on":
            prep.set_enabled(doctor, True)
        elif action == "hide":
            prep.hide(doctor, key)
        elif action == "unhide":
            prep.unhide(doctor, key)
        elif action == "reset":
            prep.reset(doctor)
        audit.log("prescription.suggestions", request=request, target=doctor, summary=action)
        return redirect(f"{reverse('prescriptions:learned')}?doctor={doctor.pk}")
    pref.refresh_from_db()
    rows = prep.learned(doctor, pref)
    ctx = {
        "doctor": doctor, "doctors": active_doctors(request.organization), "pref": pref, "rows": rows,
        "min_support": prep.MIN_SUPPORT,
        "hidden": _hidden_names(request.organization, pref.hidden),
    }  # fmt: skip
    return render(request, "prescriptions/learned.html", ctx)


def _hidden_names(org, keys):
    """[(key, drug name)] for the suggestion keys a doctor hid ("d<pk>" = a catalog drug, "n<name>" = typed text)."""
    ids = [int(k[1:]) for k in keys if k.startswith("d") and k[1:].isdigit()]
    names = dict(Drug.objects.filter(organization=org, pk__in=ids).values_list("pk", "name"))
    out = []
    for k in keys:
        if k.startswith("d") and k[1:].isdigit():
            out.append((k, names.get(int(k[1:]), k)))
        else:
            out.append((k, k[1:]))
    return out


# --- alternatives (docs/plan/16 phase 30) ----------------------------------------------------------------------------


@require_perm("prescription.write")
@desk_unlocked
def item_alternatives(request, item_pk):
    from . import alternatives

    item = _item(request, item_pk)
    found = alternatives.alternatives(item.drug) if item.drug_id else []
    state = safety.patient_state(item.prescription.patient) if found else safety.NONE
    rows = [(a, safety.drug_flags(a.drug, state)) for a in found]
    return render(request, "prescriptions/partials/alternatives.html", {"item": item, "rows": rows})


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def item_substitute(request, item_pk):
    from . import alternatives

    item = _item(request, item_pk)
    rx = item.prescription
    wanted = request.POST.get("drug", "")
    allowed = {a.drug.pk: a.drug for a in alternatives.alternatives(item.drug)} if item.drug_id else {}
    drug = allowed.get(int(wanted)) if wanted.isdigit() else None
    if drug is None:
        return _builder(request, rx, error=_("البديل ده مش متاح."))
    try:
        services.substitute(item, drug)
    except services.PrescriptionError as e:
        return _error(request, rx, e)
    return _builder(request, rx)


# --- verification and the patient's schedule (docs/plan/16 phase 32) ------------------------------------------------


def verify(request, token):
    """Public page the printed QR opens: is this prescription valid, voided, replaced or old? Nothing about the patient
    or the medicines (only how many)."""
    from apps.core.ratelimit import ratelimit

    @ratelimit("rx-verify", per_minute=30)
    def _page(request):
        rx, state = services.verification(token)
        ctx = {"rx": rx, "state": state}
        if rx is not None:
            settings_ = getattr(rx.organization, "settings", None)
            ctx.update({
                "clinic": (settings_.clinic_name_ar if settings_ else "") or rx.organization.name_ar,
                "doctor_name": (rx.doctor_snapshot or {}).get("name_ar") or str(rx.doctor),
                "items": rx.items.count(),
                "brand_settings": settings_,
            })  # fmt: skip
        resp = render(request, "prescriptions/verify.html", ctx, status=200 if rx else 404)
        resp["X-Robots-Tag"] = "noindex, nofollow"
        resp["Cache-Control"] = "no-store"
        return resp

    return _page(request)


@require_POST
@require_perm("prescription.write")
@desk_unlocked
def send_schedule(request, pk):
    rx = _rx(request, pk)
    try:
        services.send_schedule(rx, by=request.user)
    except services.PrescriptionError as e:
        return _builder(request, rx, error=str(e))
    audit.log("prescription.schedule_sent", request=request, target=rx.patient, summary=rx.display_number)
    return _builder(request, rx, notice=_("الجدول اتجهز وهيتبعت على الواتساب."))
