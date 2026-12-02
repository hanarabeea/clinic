"""Public pages (no sign-in): the clinic's booking page and the patient's own link. Staff pages: the settings tab and
"send the patient her link".

Public pages are reached by the clinic's slug only when the clinic switched them on (else 404), are rate-limited per
address, never framed, and tell search engines to stay away. The patient link is the token alone: a wrong, old or
revoked one gets the same "link ended" page.
"""

from django.contrib import messages
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.accounts.permissions import require_perm
from apps.audit import services as audit
from apps.core.ratelimit import ratelimit
from apps.organizations.branding import logo_content_type
from apps.organizations.models import Organization
from apps.patients.models import Patient

from . import services
from .forms import CodeForm, DetailsForm, OnlineSettingsForm
from .models import OnlineSettings

public_limit = ratelimit("online-public", per_minute=40)


def _ip(request):
    return request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip() or request.META.get("REMOTE_ADDR")


def _public(resp):
    resp["X-Robots-Tag"] = "noindex, nofollow"
    resp["Cache-Control"] = "no-store"
    return resp


def _clinic(slug):
    org = get_object_or_404(Organization, slug=slug, is_active=True)
    ns = OnlineSettings.for_org(org)
    if not ns.booking_enabled:
        raise Http404
    return org, ns


def _into(resp, target):
    """An error goes under the form (the form itself stays as filled)."""
    resp["HX-Retarget"], resp["HX-Reswap"] = target, "innerHTML"
    return resp


def _ctx(org, ns, **extra):
    settings = getattr(org, "settings", None)
    return {"org": org, "ns": ns, "brand_settings": settings, "clinic_settings": settings, **extra}


# --- the booking page --------------------------------------------------------------------------------------------


@public_limit
def book(request, slug):
    org, ns = _clinic(slug)
    types = list(services.bookable_types(org))
    vt = types[0] if len(types) == 1 else None
    return _public(render(request, "online/book.html", _ctx(org, ns, types=types, vt=vt)))


def _vt(org, request):
    raw = request.GET.get("visit_type") or request.POST.get("visit_type") or ""
    vt = services.bookable_types(org).filter(pk=raw).first() if raw.isdigit() else None
    if vt is None:
        raise Http404
    return vt


@public_limit
def book_days(request, slug):
    org, ns = _clinic(slug)
    vt = _vt(org, request)
    days = services.days_with_room(vt, ns=ns)
    return _public(render(request, "online/partials/days.html", _ctx(org, ns, vt=vt, days=days)))


@public_limit
def book_times(request, slug):
    from datetime import date

    org, ns = _clinic(slug)
    vt = _vt(org, request)
    try:
        day = date.fromisoformat(request.GET.get("day", ""))
    except ValueError as e:
        raise Http404 from e
    options = services.choices(vt, day, ns=ns)
    form = DetailsForm(initial={"visit_type": vt.pk})
    return _public(render(request, "online/partials/times.html", _ctx(org, ns, vt=vt, day=day, options=options,
                                                                      form=form)))  # fmt: skip


@require_POST
@public_limit
def book_details(request, slug):
    org, ns = _clinic(slug)
    form = DetailsForm(request.POST)
    vt = _vt(org, request)
    if not form.is_valid():
        resp = render(request, "online/partials/details_error.html", _ctx(org, ns, form=form))
        return _public(_into(resp, "#details-msg"))
    data = form.cleaned_data
    payload = {k: data[k] for k in ("visit_type", "choice", "name", "gender", "consent", "reason")}
    try:
        bc = services.request_code(org, phone_raw=data["phone"], payload=payload, ip=_ip(request))
        choice = services.find_choice(vt, data["choice"], ns=ns)
    except services.OnlineError as e:
        resp = render(request, "online/partials/details_error.html", _ctx(org, ns, error=str(e)))
        return _public(_into(resp, "#details-msg"))
    return _public(render(request, "online/partials/code.html", _ctx(
        org, ns, vt=vt, choice=choice, code_form=CodeForm(initial={"code_id": bc.pk}), phone=bc.phone,
    )))  # fmt: skip


@require_POST
@public_limit
def book_verify(request, slug):
    org, ns = _clinic(slug)
    form = CodeForm(request.POST)
    if not form.is_valid():
        resp = render(request, "online/partials/details_error.html", _ctx(org, ns, form=form))
        return _public(_into(resp, "#code-msg"))
    try:
        appt = services.confirm_code(org, form.cleaned_data["code_id"], form.cleaned_data["code"])
    except services.OnlineError as e:
        resp = render(request, "online/partials/code_error.html", _ctx(org, ns, error=str(e)))
        return _public(_into(resp, "#code-msg"))
    return _public(render(request, "online/partials/booked.html", _ctx(org, ns, appt=appt)))


def clinic_logo(request, slug):
    """The clinic's logo on its own booking page (the clinic opened the page to the public; the logo is on its sign)."""
    org, _ns = _clinic(slug)
    settings = getattr(org, "settings", None)
    if settings is None or not settings.logo:
        raise Http404
    resp = FileResponse(settings.logo.open("rb"), content_type=logo_content_type(settings.logo.name))
    resp["Cache-Control"] = "public, max-age=86400"
    return resp


# --- the patient's link ------------------------------------------------------------------------------------------


def _link(token):
    link = services.link_for(token)
    if link is None:
        raise Http404
    return link


def _portal_ctx(link, **extra):
    from apps.invoicing.models import Invoice
    from apps.prescriptions.models import Prescription, RxStatus

    patient, org = link.patient, link.organization
    ns = OnlineSettings.for_org(org)
    coming = list(services.coming(patient))
    ctx = _ctx(org, ns, link=link, patient=patient, coming=[(a, services.can_change(a, ns)) for a in coming])
    ctx["prescriptions"] = list(
        Prescription.objects.filter(patient=patient, status=RxStatus.FINAL).order_by("-issued_at", "-id")[:10]
    )
    ctx["invoices"] = list(Invoice.objects.filter(patient=patient).order_by("-date", "-id")[:10])
    from apps.clinical import intake

    ctx["intake_rows"] = intake.unanswered(patient) if coming else []
    if ns.show_results:
        from apps.results.models import LabResult

        ctx["results"] = list(
            LabResult.objects.filter(patient=patient, is_removed=False, not_done=False).order_by("-taken_on", "-id")[
                :30
            ]
        )
    ctx.update(extra)
    return ctx


def portal(request, token):
    link = services.link_for(token)
    if link is None:
        return _public(render(request, "online/link_ended.html", {}, status=404))
    return _public(render(request, "online/portal.html", _portal_ctx(link, token=token)))


@require_POST
@public_limit
def portal_cancel(request, token, pk):
    link = _link(token)
    appt = get_object_or_404(services.coming(link.patient), pk=pk)
    try:
        services.patient_cancel(link, appt)
        notice = _("الحجز اتلغى.")
        error = ""
    except services.OnlineError as e:
        notice, error = "", str(e)
    return _public(render(request, "online/portal.html", _portal_ctx(link, token=token, notice=notice, error=error)))


@public_limit
def portal_move(request, token, pk):
    from datetime import date

    link = _link(token)
    appt = get_object_or_404(services.coming(link.patient).select_related("visit_type"), pk=pk)
    ns = OnlineSettings.for_org(link.organization)
    if request.method == "POST":
        try:
            new = services.patient_move(link, appt, request.POST.get("choice", ""))
        except services.OnlineError as e:
            return _public(render(request, "online/portal.html", _portal_ctx(link, token=token, error=str(e))))
        from apps.notifications.templating import fmt_date, fmt_time

        notice = _("الميعاد اتغير: %(d)s، %(t)s") % {"d": fmt_date(new.date), "t": fmt_time(new.start_at)}
        return _public(render(request, "online/portal.html", _portal_ctx(link, token=token, notice=notice)))
    if not services.can_change(appt, ns):
        raise Http404
    day = None
    if request.GET.get("day"):
        try:
            day = date.fromisoformat(request.GET["day"])
        except ValueError as e:
            raise Http404 from e
    ctx = _ctx(link.organization, ns, token=token, appt=appt, days=services.days_with_room(appt.visit_type, ns=ns),
               day=day, options=services.choices(appt.visit_type, day, ns=ns) if day else [])  # fmt: skip
    return _public(render(request, "online/portal_move.html", ctx))


def portal_prescription(request, token, pk):
    from apps.prescriptions.models import Prescription, RxStatus
    from apps.prescriptions.services import ensure_pdf

    link = _link(token)
    rx = get_object_or_404(Prescription.objects.filter(patient=link.patient, status=RxStatus.FINAL), pk=pk)
    stored = ensure_pdf(rx)
    if not stored:
        raise Http404
    audit.log("patient_link.prescription", target=link.patient, summary=rx.display_number, org=link.organization)
    resp = FileResponse(stored.open("rb"), content_type="application/pdf", filename=f"{rx.display_number}.pdf")
    return _public(resp)


# --- staff -------------------------------------------------------------------------------------------------------


@require_perm("settings.manage")
def settings_view(request):
    org = request.organization
    ns = OnlineSettings.for_org(org)
    from apps.doctors.models import VisitType

    types = VisitType.objects.for_org(org).filter(is_active=True, is_system=False).select_related("doctor")
    form = OnlineSettingsForm(request.POST or None, instance=ns)
    if request.method == "POST" and form.is_valid():
        form.save()
        chosen = {int(v) for v in request.POST.getlist("online_types") if v.isdigit()}
        for vt in types:
            if vt.bookable_online != (vt.pk in chosen):
                vt.bookable_online = vt.pk in chosen
                vt.save(update_fields=["bookable_online", "updated_at"])
        audit.log("settings.online", request=request, target=ns)
        messages.success(request, _("اتحفظ."))
        return redirect("online:settings")
    url = request.build_absolute_uri(f"/book/{org.slug}/")
    return render(request, "online/settings.html", {"form": form, "types": types, "book_url": url, "tab": "online"})


@require_POST
@require_perm("appointment.book")
def send_link(request, pk):
    patient = get_object_or_404(Patient.objects.for_org(request.organization), pk=pk)
    try:
        services.send_link(patient, by=request.user)
    except services.OnlineError as e:
        messages.error(request, str(e))
    else:
        audit.log("patient_link.sent", request=request, target=patient)
        messages.success(request, _("اللينك اتبعت على الواتساب. أي لينك قديم وقف."))
    return redirect("patients:detail", pk=patient.pk)


@require_POST
@require_perm("appointment.book")
def revoke_link(request, pk):
    patient = get_object_or_404(Patient.objects.for_org(request.organization), pk=pk)
    services.revoke_links(patient)
    audit.log("patient_link.revoked", request=request, target=patient)
    messages.success(request, _("اللينك وقف."))
    return redirect("patients:detail", pk=patient.pk)


@require_POST
@public_limit
def portal_intake(request, token):
    """The patient answers the pre-visit questions from her link (docs/plan/16 phase 31); the doctor confirms them."""
    from apps.clinical import intake
    from apps.clinical.models import AnswerSource

    link = _link(token)
    data = {k[2:]: v for k, v in request.POST.items() if k.startswith("q_")}
    try:
        intake.save_answers(link.patient, data, source=AnswerSource.PATIENT)
        notice, error = _("شكرًا، الإجابات وصلت للدكتور."), ""
    except intake.IntakeError as e:
        notice, error = "", str(e)
    return _public(render(request, "online/portal.html", _portal_ctx(link, token=token, notice=notice, error=error)))
