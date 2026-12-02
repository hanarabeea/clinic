"""Doctor workspace (the visit page as one cockpit): read-only summaries built from data that already exists —
the previous visit, what changed since then, quick phrases learned from the doctor's own notes — plus "reuse from a
previous visit". Nothing here infers clinical facts: an item is shown only when both values really exist."""

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.timeutils import CAIRO

from . import services
from .models import Attachment, Visit, VisitStatus, Vitals

# Fields the doctor can copy from a previous visit ("↻ استخدم الزيارة اللي فاتت").
REUSABLE = ("chief_complaint", "history", "examination", "diagnosis", "plan", "notes", "followup_after_days")
CHECKED_BY_DEFAULT = {"chief_complaint", "examination", "diagnosis"}  # + the prescription; notes/follow-up opt-in

# Shown until the doctor's own phrases take over (a shortcut for typing, not a clinical suggestion).
DEFAULT_PHRASES = {
    "chief_complaint": ["منذ يومين", "منذ 3 أيام", "منذ أسبوع", "ألم شديد", "ارتفاع حرارة", "كحة", "ضيق تنفس"],
    "examination": ["Normal", "Chest clear", "Throat congested", "Abdomen soft, lax", "Heart sounds normal"],
    "notes": ["متابعة", "تحاليل في الزيارة الجاية", "التزام بالعلاج"],
}
PHRASE_FIELDS = tuple(DEFAULT_PHRASES)
_SEGMENTS = re.compile(r"[،,\n.؛;]+")


def previous_visit(visit, same_doctor=False):
    """The patient's last finished visit before this one (any doctor in the clinic, or this visit's doctor), or
    None."""
    qs = Visit.objects.filter(patient=visit.patient, status=VisitStatus.FINISHED, created_at__lt=visit.created_at)
    if same_doctor:
        qs = qs.filter(doctor_id=visit.doctor_id)
    return qs.exclude(pk=visit.pk).select_related("vitals").order_by("-finished_at", "-created_at").first()


def vitals_of(visit):
    return Vitals.objects.filter(visit=visit).first() if visit else None


def final_rx(visit):
    """The visit's latest final prescription (with items), or None."""
    from apps.prescriptions.models import Prescription, RxStatus

    if visit is None:
        return None
    return (
        Prescription.objects.filter(visit=visit, status=RxStatus.FINAL)
        .prefetch_related("items")
        .order_by("-issued_at")
        .first()
    )


def last_rx(patient, exclude_visit=None):
    from apps.prescriptions.models import Prescription, RxStatus

    qs = Prescription.objects.filter(patient=patient, status=RxStatus.FINAL)
    if exclude_visit is not None:
        qs = qs.exclude(visit=exclude_visit)
    return qs.prefetch_related("items").order_by("-issued_at").first()


def followup_due(prev):
    """Date the previous visit asked the patient to come back, or None."""
    if prev is None or not prev.followup_after_days or not prev.finished_at:
        return None
    return timezone.localtime(prev.finished_at, CAIRO).date() + timedelta(days=prev.followup_after_days)


@dataclass
class Change:
    label: str
    before: str = ""
    after: str = ""
    note: str = ""  # used instead of before → after ("ملف جديد: …")
    tone: str = ""  # "up" / "down" / "" (direction only, never a judgement)


def _num(v):
    return f"{v:g}" if isinstance(v, float) else str(v)


def changes_since(visit, prev):
    """Meaningful differences between this visit and the previous one. Only real, recorded values."""
    if prev is None:
        return []
    out = []
    now, before = vitals_of(visit), vitals_of(prev)
    if now and before:
        if now.weight_kg and before.weight_kg and now.weight_kg != before.weight_kg:
            out.append(Change(_("الوزن"), f"{_num(float(before.weight_kg))}", f"{_num(float(now.weight_kg))} kg",
                              tone="up" if now.weight_kg > before.weight_kg else "down"))  # fmt: skip
        if (
            now.bp_systolic
            and before.bp_systolic
            and (now.bp_systolic, now.bp_diastolic)
            != (
                before.bp_systolic,
                before.bp_diastolic,
            )
        ):
            out.append(Change(_("الضغط"), f"{before.bp_systolic}/{before.bp_diastolic or '–'}",
                              f"{now.bp_systolic}/{now.bp_diastolic or '–'}",
                              tone="up" if now.bp_systolic > before.bp_systolic else "down"))  # fmt: skip
        if now.blood_glucose and before.blood_glucose and now.blood_glucose != before.blood_glucose:
            out.append(Change(_("السكر"), str(before.blood_glucose), str(now.blood_glucose),
                              tone="up" if now.blood_glucose > before.blood_glucose else "down"))  # fmt: skip
    since = prev.finished_at or prev.created_at
    for att in Attachment.objects.filter(patient=visit.patient, is_archived=False, created_at__gt=since)[:3]:
        out.append(Change(_("مرفق جديد"), note=str(att)))
    due = followup_due(prev)
    if due:
        today = timezone.localtime(visit.created_at, CAIRO).date()
        if today > due + timedelta(days=3):
            out.append(Change(_("الإعادة"), note=_("كانت مطلوبة %(d)s، اتأخر %(n)s يوم")
                              % {"d": f"{due.day}/{due.month}", "n": (today - due).days}))  # fmt: skip
    return out


def snapshot(visit):
    """Everything the compact patient snapshot needs, in one dict (a handful of queries)."""
    prev = previous_visit(visit)
    rx = final_rx(prev) or last_rx(visit.patient, exclude_visit=visit)
    latest = vitals_of(visit)
    if latest is None or latest.is_empty:
        latest = (
            Vitals.objects.filter(visit__patient=visit.patient).exclude(visit=visit).order_by("-recorded_at").first()
        )
    return {
        "prev": prev,
        "prev_rx": rx,
        "latest_vitals": latest,
        "latest_is_today": latest is not None and latest.visit_id == visit.pk,
        "changes": changes_since(visit, prev),
        "followup_due": followup_due(prev),
        # measured from her last visit with this doctor: a visit with another doctor in between is news
        "since": since_last(visit, previous_visit(visit, same_doctor=True) or prev),
        "compared": comparison(visit, prev),
    }


def quick_phrases(doctor, field, limit=8):
    """The doctor's own most used short phrases in a field (≥ 2 uses), topped up with neutral typing shortcuts."""
    counts = Counter()
    for text in (
        Visit.objects.filter(organization=doctor.organization, doctor=doctor)
        .exclude(**{field: ""})
        .order_by("-created_at")
        .values_list(field, flat=True)[:300]
    ):
        for seg in _SEGMENTS.split(text):
            seg = " ".join(seg.split())
            if 2 <= len(seg) <= 40:
                counts[seg] += 1
    own = [p for p, n in counts.most_common(limit) if n >= 2]
    return own + [p for p in DEFAULT_PHRASES.get(field, []) if p not in own][: max(0, limit - len(own))]


@transaction.atomic
def reuse(visit, source, fields, *, by):
    """Copy the chosen parts of `source` (a previous visit of the same patient) into `visit`. An empty field is filled;
    a field the doctor already wrote in keeps its text and gets the old one appended below it. "prescription" adds
    the source visit's final prescription to this visit's draft (never replaces lines already there)."""
    from apps.prescriptions import services as rx_services

    if source.patient_id != visit.patient_id or source.pk == visit.pk:
        raise services.VisitError(_("الزيارة دي مش لنفس المريض."))
    done = []
    for name in fields:
        if name not in REUSABLE:
            continue
        old = getattr(source, name)
        if old in ("", None):
            continue
        current = getattr(visit, name)
        if name == "followup_after_days":
            value = str(old)
        elif not (current or "").strip():
            value = old
        elif old.strip() in current:
            continue
        else:
            value = f"{current.rstrip()}\n{old}"
        services.save_field(visit, name, value, by=by)
        done.append(name)
    if "prescription" in fields:
        rx = final_rx(source)
        if rx is not None:
            draft = rx_services.current_for_visit(visit)
            if draft.is_editable:
                rx_services.repeat_from(draft, rx)
                done.append("prescription")
    return done


# --- what happened since the last visit (plan 15 §2.7, rule-based: only recorded facts) ----------------------------


@dataclass
class Since:
    icon: str
    text: str
    tone: str = "info"  # danger / warn / info


def _d(dt) -> str:
    from apps.notifications.templating import fmt_date

    return fmt_date(timezone.localtime(dt, CAIRO).date())


def since_last(visit, prev) -> list[Since]:
    """Events between the previous visit and this one, read before the doctor starts: missed bookings, an emergency,
    an operation, a visit with another doctor, new allergies, current medicines started or stopped, abnormal results,
    a message she sent. Nothing when this is her first visit."""
    from apps.center.models import EmergencyCase
    from apps.notifications.models import InboundMessage
    from apps.patients.models import Allergy, CurrentMedication
    from apps.results.models import LabResult
    from apps.scheduling.models import Appointment, AppointmentStatus
    from apps.theatre.models import Operation, OperationStatus

    if prev is None or prev.finished_at is None:
        return []
    patient, since = visit.patient, prev.finished_at
    until = visit.started_at or visit.created_at or timezone.now()
    out: list[Since] = []

    allergies = list(Allergy.objects.filter(patient=patient, created_at__gt=since).values_list("name", flat=True))
    if allergies:
        out.append(Since("warning", _("حساسية جديدة: %(n)s") % {"n": "، ".join(allergies)}, "danger"))
    for case in EmergencyCase.objects.filter(patient=patient, arrived_at__gt=since, arrived_at__lt=until):
        out.append(Since("siren", _("جت طوارئ %(d)s: %(r)s") % {"d": _d(case.arrived_at),
                                                               "r": case.reason_text or case.get_reason_display()},
                         "danger"))  # fmt: skip
    for op in Operation.objects.filter(
        patient=patient, planned_start__gt=since, planned_start__lt=until,
        status__in=(OperationStatus.RECOVERY, OperationStatus.DONE),
    ):  # fmt: skip
        out.append(Since("first-aid-kit", _("عملية %(n)s %(d)s") % {"n": op.procedure_name, "d": _d(op.planned_start)},
                         "warn"))  # fmt: skip
    abnormal = LabResult.objects.filter(patient=patient, created_at__gt=since, is_removed=False).exclude(flag="")
    names = list(dict.fromkeys(abnormal.values_list("name", flat=True)))
    if names:
        out.append(Since("flask", _("نتايج برة الطبيعي: %(n)s") % {"n": "، ".join(names[:5])}, "warn"))
    missed = Appointment.objects.filter(
        patient=patient, status=AppointmentStatus.NO_SHOW, start_at__gt=since, start_at__lt=until
    ).count()
    if missed:
        out.append(Since("calendar-blank", _("غابت عن %(n)s ميعاد") % {"n": missed}, "warn"))
    other = (
        Visit.objects.filter(patient=patient, status=VisitStatus.FINISHED, finished_at__gt=since, finished_at__lt=until)
        .exclude(pk=visit.pk)
        .exclude(doctor_id=visit.doctor_id)
        .select_related("doctor")
    )
    for v in other:
        text = _("كشف عند %(doc)s %(d)s") % {"doc": v.doctor, "d": _d(v.finished_at)}
        if v.diagnosis:
            text += f": {v.diagnosis[:60]}"
        out.append(Since("stethoscope", text))
    meds = CurrentMedication.objects.filter(patient=patient)
    started = list(meds.filter(created_at__gt=since, stopped_on__isnull=True).values_list("name", flat=True))
    if started:
        out.append(Since("pill", _("دوا مستمر جديد: %(n)s") % {"n": "، ".join(started)}))
    stopped = list(meds.filter(stopped_on__gt=timezone.localtime(since, CAIRO).date()).values_list("name", flat=True))
    if stopped:
        out.append(Since("pill", _("وقفت: %(n)s") % {"n": "، ".join(stopped)}))
    message = (
        InboundMessage.objects.filter(patient=patient, received_at__gt=since, action="")
        .order_by("-received_at")
        .first()
    )
    if message and message.body.strip():
        out.append(Since("chat-circle-text", _("بعتت للعيادة: %(t)s") % {"t": message.body.strip()[:80]}))
    return out


# --- the visit comparison (docs/plan/16 phase 31) -----------------------------------------------------------------


@dataclass
class Compared:
    label: str
    unit: str
    before: str  # "" = not recorded then
    before_on: object
    now: str  # "" = not recorded (yet) today
    state: str  # changed / same / missing_now / missing_before


def _fmt(value) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, float):
        return f"{value:g}"
    text = str(value)
    return text.rstrip("0").rstrip(".") if "." in text else text


def comparison(visit, prev) -> list[Compared]:
    """Each measurement of this visit next to the previous visit's, with its date. "Missing" is never read as a change,
    and a change is never read as good or bad."""
    if prev is None:
        return []
    now, before = vitals_of(visit), vitals_of(prev)
    before_on = timezone.localtime(prev.finished_at or prev.created_at, CAIRO).date()

    def bp(v):
        return f"{v.bp_systolic}/{v.bp_diastolic or '-'}" if v and v.bp_systolic else ""

    pairs = [
        (_("الوزن"), "kg", _fmt(getattr(before, "weight_kg", None)), _fmt(getattr(now, "weight_kg", None))),
        (_("الضغط"), "mmHg", bp(before), bp(now)),
        (_("النبض"), "/min", _fmt(getattr(before, "pulse", None)), _fmt(getattr(now, "pulse", None))),
        (_("الحرارة"), "°C", _fmt(getattr(before, "temperature_c", None)), _fmt(getattr(now, "temperature_c", None))),
        (_("السكر"), "mg/dL", _fmt(getattr(before, "blood_glucose", None)), _fmt(getattr(now, "blood_glucose", None))),
    ]
    try:
        sheet_now = visit.antenatal
    except Exception:  # no antenatal sheet on this visit
        sheet_now = None
    try:
        sheet_before = prev.antenatal
    except Exception:
        sheet_before = None
    if sheet_now or sheet_before:
        pairs += [
            (_("عمر الحمل"), "", getattr(sheet_before, "ga_label", ""), getattr(sheet_now, "ga_label", "")),
            (_("ارتفاع الرحم"), "cm", _fmt(getattr(sheet_before, "fundal_height_cm", None)),
             _fmt(getattr(sheet_now, "fundal_height_cm", None))),
            (_("نبض الجنين"), "/min", _fmt(getattr(sheet_before, "fetal_heart_rate", None)),
             _fmt(getattr(sheet_now, "fetal_heart_rate", None))),
            (_("وزن الجنين"), "g", _fmt(getattr(sheet_before, "efw_g", None)), _fmt(getattr(sheet_now, "efw_g", None))),
        ]  # fmt: skip
    rows = []
    for label, unit, b, n in pairs:
        if not b and not n:
            continue
        if b and n:
            state = "same" if b == n else "changed"
        else:
            state = "missing_now" if b else "missing_before"
        rows.append(Compared(label, unit, b, before_on, n, state))
    return rows


# --- the review before finishing (docs/plan/16 phase 33) ------------------------------------------------------------


@dataclass
class FinishReview:
    visit: object
    rx: object = None  # the visit's draft with lines, else its latest final prescription
    items: list = field(default_factory=list)
    requests: list = field(default_factory=list)
    to_confirm: int = 0  # dictated lines still to confirm
    warnings: list = field(default_factory=list)  # safety warnings that need a tick
    followup_date: object = None
    sends: list = field(default_factory=list)  # what goes to the patient after finishing ("الروشتة", ...)
    missing: list = field(default_factory=list)  # what is empty (never blocks)

    @property
    def will_finalize(self):
        return self.rx is not None and self.rx.status == "draft" and bool(self.items)


def finish_review(visit) -> FinishReview:
    """Everything the doctor is about to sign in one place: the diagnosis and notes, the prescription (what will be
    approved and printed), the investigations, the follow-up date, the advice and what the patient will be sent.
    Read only: it creates nothing (not even an empty draft) and never blocks the finish."""
    from apps.notifications.models import NotificationSettings
    from apps.prescriptions import safety
    from apps.prescriptions.models import Prescription, RxStatus

    review = FinishReview(visit)
    rxs = Prescription.objects.filter(visit=visit).exclude(status=RxStatus.VOIDED).prefetch_related("items", "requests")
    draft = next((r for r in rxs.filter(status=RxStatus.DRAFT).order_by("-created_at") if r.items.all()), None)
    rx = draft or rxs.filter(status=RxStatus.FINAL).order_by("-issued_at").first()
    if rx is not None:
        review.rx = rx
        review.items = list(rx.items.all())
        review.requests = list(rx.requests.all())
        if rx.status == RxStatus.DRAFT:
            review.to_confirm = sum(1 for i in review.items if i.needs_review)
            review.warnings = [w for w in safety.warnings_for(rx) if w["needs_ack"]]
    today = timezone.localtime(timezone.now(), CAIRO).date()
    if rx is not None and rx.next_visit_date:
        review.followup_date = rx.next_visit_date
    elif visit.followup_after_days:
        review.followup_date = today + timedelta(days=visit.followup_after_days)
    patient = visit.patient
    if rx is not None and review.items and patient.messaging_consent:
        ns = NotificationSettings.for_org(visit.organization)
        if ns.send_prescription_after_visit and rx.send_to_patient:
            review.sends.append(_("الروشتة (PDF)"))
    for name, label in (("chief_complaint", _("الشكوى")), ("examination", _("الفحص")), ("diagnosis", _("التشخيص"))):
        if not (getattr(visit, name) or "").strip():
            review.missing.append(label)
    if review.followup_date is None:
        review.missing.append(_("ميعاد الإعادة"))
    return review
