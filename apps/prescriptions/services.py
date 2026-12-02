"""Prescription builder logic (03 §3.6, 05). Views stay thin. Final prescriptions are immutable."""

import logging
from datetime import timedelta

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Case, Exists, F, IntegerField, Max, OuterRef, Q, Value, When
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.arabic import normalize_arabic
from apps.core.timeutils import CAIRO

from . import safety
from .models import (
    Drug,
    Prescription,
    PrescriptionItem,
    PrescriptionRequest,
    PrescriptionSequence,
    PrescriptionTemplate,
    PrescriptionTemplateItem,
    RxStatus,
)

logger = logging.getLogger(__name__)

ITEM_FIELDS = ("drug_name", "form", "instructions", "duration", "notes")


class PrescriptionError(Exception):
    pass


# --- drafts & items --------------------------------------------------------------------------


@transaction.atomic
def draft_for_visit(visit):
    """The visit's open draft (created on first use). The visit row is locked first, so two tabs (or a double click)
    opening the builder at once still end up with one draft."""
    from apps.clinical.models import Visit

    Visit.objects.select_for_update().filter(pk=visit.pk).first()
    rx = (
        Prescription.objects.filter(visit=visit, status=RxStatus.DRAFT, revision_of__isnull=True)
        .order_by("-created_at")
        .first()
    )
    if rx is None:
        rx = Prescription.objects.create(
            organization=visit.organization,
            visit=visit,
            patient=visit.patient,
            doctor=visit.doctor,
            next_visit_date=_suggested_next_visit(visit),
        )
    return rx


def _suggested_next_visit(visit):
    if not visit.followup_after_days:
        return None
    return timezone.localtime(timezone.now(), CAIRO).date() + timedelta(days=visit.followup_after_days)


def _require_draft(rx):
    """Edits are checked against the status in the database, not the object in hand: a builder open in a second tab
    (or a request racing the finalize) must not change a prescription that was approved meanwhile."""
    if not rx.is_editable:
        raise PrescriptionError(_("الروشتة دي معتمدة، اعمل نسخة معدلة."))
    status = Prescription.objects.filter(pk=rx.pk).values_list("status", flat=True).first()
    if status is not None and status != RxStatus.DRAFT:
        rx.status = status
        raise PrescriptionError(_("الروشتة دي اتعتمدت من شاشة تانية. افتحها من جديد."))


def search_drugs(org, q, limit=8, *, category=None):
    """Catalog search. With a category: only that category's drugs whose trade name, generic name or an Arabic
    alias *starts with* `q` (an empty `q` lists the category). Without: anywhere in the name, prefix matches first."""
    q = (q or "").strip()
    qs = Drug.objects.filter(organization=org, is_active=True)
    norm = normalize_arabic(q)
    starts = Q(name__istartswith=q) | Q(generic_name__istartswith=q) | Q(aliases_ar__icontains=f'"{norm}')
    trade_first = Case(When(name__istartswith=q, then=Value(0)), default=Value(1), output_field=IntegerField())
    if category is not None:
        qs = qs.filter(categories=category)
        if q:
            # trade names starting with the text first, then ingredient / Arabic-alias matches ("panto" → all brands)
            qs = qs.filter(starts).annotate(trade=trade_first).order_by("trade", "-usage_count", "name")
        else:
            qs = qs.order_by("-usage_count", "name")
        return list(qs.distinct()[:limit])
    if not q:
        return []
    qs = qs.filter(Q(name__icontains=q) | Q(generic_name__icontains=q) | Q(aliases_ar__icontains=norm))
    qs = qs.annotate(
        prefix=Case(When(starts, then=Value(0)), default=Value(1), output_field=IntegerField()),
        # real medicines (they have a category) before cosmetics / personal care from the Egyptian database
        medicine=Exists(Drug.categories.through.objects.filter(drug_id=OuterRef("pk"))),
    )
    return list(qs.order_by("prefix", "-usage_count", "-medicine", "name")[:limit])


def _next_order(rx):
    return (rx.items.aggregate(m=Max("order"))["m"] or 0) + 1


def add_item(
    rx, *, drug=None, drug_name="", instructions=None, duration=None, form=None, needs_review=False, source="",
    source_reason="",
):  # fmt: skip
    _require_draft(rx)
    name = (drug.name if drug else drug_name).strip()
    if not name:
        raise PrescriptionError(_("اكتب اسم الدوا."))
    return PrescriptionItem.objects.create(
        organization=rx.organization,
        prescription=rx,
        drug=drug,
        drug_name=name[:150],
        form=form if form is not None else (drug.form if drug else ""),
        instructions=instructions if instructions is not None else (drug.default_instructions if drug else ""),
        duration=duration if duration is not None else (drug.default_duration if drug else ""),
        order=_next_order(rx),
        needs_review=needs_review,
        source=source,
        source_reason=source_reason[:200],
    )


REQUEST_FIELDS = ("name", "notes", "kind")


def add_request(rx, name, *, kind=None, notes=""):
    """A lab test / imaging on the prescription. Same test twice is ignored (returns the existing one)."""
    from .investigations import kind_for

    _require_draft(rx)
    name = " ".join((name or "").split())[:150]
    if not name:
        raise PrescriptionError(_("اكتب اسم التحليل أو الأشعة."))
    existing = rx.requests.filter(name__iexact=name).first()
    if existing:
        return existing
    last = rx.requests.aggregate(m=Max("order"))["m"]
    return PrescriptionRequest.objects.create(
        organization=rx.organization, prescription=rx, name=name, kind=kind or kind_for(name), notes=notes[:200],
        order=(last or 0) + 1,
    )  # fmt: skip


def update_request(req, field, value):
    _require_draft(req.prescription)
    if field not in REQUEST_FIELDS:
        raise PrescriptionError(_("حقل مش معروف."))
    value = (value or "").strip()[: PrescriptionRequest._meta.get_field(field).max_length]
    if field == "name" and not value:
        raise PrescriptionError(_("اكتب اسم التحليل أو الأشعة."))
    setattr(req, field, value)
    req.save(update_fields=[field, "updated_at"])
    return req


def remove_request(req):
    _require_draft(req.prescription)
    req.delete()


def frequent_requests(doctor, limit=10):
    """The doctor's most requested tests (final prescriptions), else the most common ones."""
    from django.db.models import Count

    from .investigations import IMAGING, LABS

    rows = (
        PrescriptionRequest.objects.filter(prescription__doctor=doctor, prescription__status=RxStatus.FINAL)
        .values("name")
        .annotate(n=Count("id"))
        .order_by("-n", "name")[:limit]
    )
    own = [r["name"] for r in rows]
    defaults = [*LABS[:8], *IMAGING[:6]]
    return own + [d for d in defaults if d not in own][: max(0, limit - len(own))]


def _copy_requests(src, dst):
    have = {r.name.lower() for r in dst.requests.all()}
    for r in src.requests.all():
        if r.name.lower() not in have:
            add_request(dst, r.name, kind=r.kind, notes=r.notes)


def update_item(item, field, value):
    _require_draft(item.prescription)
    if field not in ITEM_FIELDS:
        raise PrescriptionError(_("حقل مش معروف."))
    max_len = PrescriptionItem._meta.get_field(field).max_length
    setattr(item, field, (value or "").strip()[:max_len])
    if field == "drug_name" and not item.drug_name:
        raise PrescriptionError(_("اكتب اسم الدوا."))
    item.save(update_fields=[field, "updated_at"])
    return item


def confirm_item(item):
    """Phase 8: a dictated line becomes final only once the doctor confirms it."""
    _require_draft(item.prescription)
    item.needs_review = False
    item.save(update_fields=["needs_review", "updated_at"])


def remove_item(item):
    _require_draft(item.prescription)
    item.delete()


def move_item(item, direction):
    _require_draft(item.prescription)
    items = list(item.prescription.items.order_by("order", "id"))
    i = items.index(item)
    j = i - 1 if direction == "up" else i + 1
    if 0 <= j < len(items):
        items[i], items[j] = items[j], items[i]
        for n, it in enumerate(items, start=1):
            if it.order != n:
                PrescriptionItem.objects.filter(pk=it.pk).update(order=n)


def update_fields(rx, *, advice=None, next_visit_date=None, send_to_patient=None):
    _require_draft(rx)
    fields = []
    if advice is not None:
        rx.advice = advice[:4000]
        fields.append("advice")
    if next_visit_date is not None:
        rx.next_visit_date = next_visit_date or None
        fields.append("next_visit_date")
    if send_to_patient is not None:
        rx.send_to_patient = send_to_patient
        fields.append("send_to_patient")
    if fields:
        rx.save(update_fields=[*fields, "updated_at"])


# --- templates & repeat ----------------------------------------------------------------------


def apply_template(rx, tpl):
    """Adds the template's lines to the current prescription (never replaces what's there)."""
    _require_draft(rx)
    for t in tpl.items.all():
        add_item(rx, drug=t.drug, drug_name=t.drug_name, instructions=t.instructions, duration=t.duration,
                 form=t.form)  # fmt: skip
    if tpl.advice and not rx.advice:
        update_fields(rx, advice=tpl.advice)
    PrescriptionTemplate.objects.filter(pk=tpl.pk).update(usage_count=F("usage_count") + 1)


def current_for_visit(visit):
    """The prescription the visit's builder shows: its draft, else its latest final one, else a new draft."""
    draft = Prescription.objects.filter(visit=visit, status=RxStatus.DRAFT).order_by("-created_at").first()
    if draft:
        return draft
    final = Prescription.objects.filter(visit=visit, status=RxStatus.FINAL).order_by("-issued_at").first()
    return final or draft_for_visit(visit)


def repeat_from(rx, source):
    """Add `source`'s lines (a final prescription of the same patient) to this draft, skipping drugs already there."""
    _require_draft(rx)
    have = {(it.drug_id, it.drug_name.strip().lower()) for it in rx.items.all()}
    for it in source.items.all():
        if (it.drug_id, it.drug_name.strip().lower()) in have:
            continue
        add_item(rx, drug=it.drug, drug_name=it.drug_name, instructions=it.instructions, duration=it.duration,
                 form=it.form)  # fmt: skip
    if source.advice and not rx.advice:
        update_fields(rx, advice=source.advice)
    _copy_requests(source, rx)
    return source


def recent_for_patient(patient, *, exclude_rx=None, limit=8):
    """The patient's medicines from their final prescriptions, newest first, one per drug, with how they were taken."""
    items = (
        PrescriptionItem.objects.filter(prescription__patient=patient, prescription__status=RxStatus.FINAL)
        .exclude(prescription=exclude_rx)
        .select_related("drug")
        .order_by("-prescription__issued_at", "order")[:200]
    )
    seen, out = set(), []
    for it in items:
        key = it.drug_id or it.drug_name.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
        if len(out) >= limit:
            break
    return out


def favorites_for_doctor(doctor, *, limit=10):
    """The doctor's most prescribed catalog drugs (final prescriptions), each with the doctor's latest dose/duration."""
    from django.db.models import Count

    top = (
        PrescriptionItem.objects.filter(prescription__doctor=doctor, prescription__status=RxStatus.FINAL)
        .exclude(drug=None)
        .values("drug")
        .annotate(n=Count("id"))
        .order_by("-n")[:limit]
    )
    ids = [row["drug"] for row in top if row["n"] >= 2]
    usage = {pk: last_usage(doctor, pk) for pk in ids}
    return [usage[pk] for pk in ids if usage[pk] is not None]


def last_usage(doctor, drug_id):
    """How this doctor last prescribed this drug (the item), or None — used as the line's default dose/duration."""
    return (
        PrescriptionItem.objects.filter(
            prescription__doctor=doctor, prescription__status=RxStatus.FINAL, drug_id=drug_id
        )
        .select_related("drug")
        .order_by("-prescription__issued_at")
        .first()
    )


def repeat_last(rx):
    """Copy the patient's last final prescription into this draft."""
    _require_draft(rx)
    last = (
        Prescription.objects.filter(patient=rx.patient, status=RxStatus.FINAL)
        .exclude(pk=rx.pk)
        .order_by("-issued_at")
        .first()
    )
    if last is None:
        raise PrescriptionError(_("مفيش روشتة قبل كده للمريض ده."))
    for it in last.items.all():
        add_item(rx, drug=it.drug, drug_name=it.drug_name, instructions=it.instructions, duration=it.duration,
                 form=it.form)  # fmt: skip
    if last.advice and not rx.advice:
        update_fields(rx, advice=last.advice)
    _copy_requests(last, rx)
    return last


@transaction.atomic
def save_as_template(rx, name):
    name = (name or "").strip()
    if not name:
        raise PrescriptionError(_("اكتب اسم للقالب."))
    tpl = PrescriptionTemplate.objects.create(organization=rx.organization, doctor=rx.doctor, name=name[:100],
                                              advice=rx.advice)  # fmt: skip
    for it in rx.items.all():
        PrescriptionTemplateItem.objects.create(
            organization=rx.organization, template=tpl, drug=it.drug, drug_name=it.drug_name, form=it.form,
            instructions=it.instructions, duration=it.duration, notes=it.notes, order=it.order,
        )  # fmt: skip
    return tpl


# --- finalize / revise / void ----------------------------------------------------------------


def _next_number(org, year):
    seq, _created = PrescriptionSequence.objects.select_for_update().get_or_create(organization=org, year=year)
    seq.last += 1
    seq.save(update_fields=["last", "updated_at"])
    return f"RX-{year}-{seq.last:05d}"


def _snapshots(rx):
    p, d = rx.patient, rx.doctor
    today = timezone.localtime(timezone.now(), CAIRO).date()
    age = None
    if p.date_of_birth:
        dob = p.date_of_birth
        age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    patient = {"name": p.full_name, "age": age, "gender": p.get_gender_display(), "file_number": p.file_number}
    doctor = {
        "name_ar": f"{d.title_ar} {d.name_ar}".strip(),
        "name_en": d.name_en,
        "specialty_ar": d.specialty_ar,
        "qualifications": list(d.qualifications or []),
    }
    return patient, doctor


@transaction.atomic
def finalize(rx, *, by, acknowledged=()):
    """draft → final: number, snapshots, immutable items. Every safety warning that needs it (allergy, duplicate,
    pregnancy, breastfeeding, interaction; not the `info` advice) must be acknowledged and every dictated line
    confirmed. The PDF is rendered right after (outside the lock)."""
    rx = Prescription.objects.select_for_update().get(pk=rx.pk)
    _require_draft(rx)
    items = list(rx.items.all())
    if not items:
        raise PrescriptionError(_("الروشتة فاضية."))
    if any(i.needs_review for i in items):
        raise PrescriptionError(_("فيه سطور متملية بالصوت لسه محتاجة مراجعة."))
    pending = safety.pending(safety.warnings_for(rx), acknowledged)
    if pending:
        raise PrescriptionError(_("لازم تأكد التحذيرات الأول: ") + " · ".join(w["text"] for w in pending))
    now = timezone.now()
    if rx.revision_of_id:
        rx.number = rx.revision_of.number
    else:
        rx.number = _next_number(rx.organization, timezone.localtime(now, CAIRO).year)
    rx.patient_snapshot, rx.doctor_snapshot = _snapshots(rx)
    rx.allergy_ack = list(acknowledged)
    rx.status = RxStatus.FINAL
    rx.issued_at, rx.issued_by = now, by
    rx.verify_token = new_verify_token()
    rx.save()
    Drug.objects.filter(pk__in=[i.drug_id for i in items if i.drug_id]).update(usage_count=F("usage_count") + 1)
    transaction.on_commit(lambda: ensure_pdf(rx))
    return rx


def ensure_pdf(rx):
    """Render and store the `full` PDF once (the copy sent to patients). Failures are logged, not raised: printing
    regenerates on demand and the send step retries."""
    from .pdf import render_prescription

    rx.refresh_from_db()
    if rx.pdf_full or rx.status == RxStatus.DRAFT:
        return rx.pdf_full
    try:
        data = render_prescription(rx, mode="full")
        rx.pdf_full.save(f"{rx.display_number}.pdf", ContentFile(data), save=False)
    except Exception:  # Chromium missing/crashed, or storage not writable — never break the caller
        logger.exception("could not store the PDF of prescription %s", rx.pk)
        return None
    Prescription.objects.filter(pk=rx.pk).update(pdf_full=rx.pdf_full.name)
    return rx.pdf_full


@transaction.atomic
def revise(rx, *, by):
    """Editing a final prescription = a new draft revision (`-R1`, `-R2`...) with the same lines."""
    if rx.status != RxStatus.FINAL:
        raise PrescriptionError(_("التعديل بيكون على روشتة معتمدة بس."))
    root = rx.revision_of or rx
    open_draft = Prescription.objects.filter(revision_of=root, status=RxStatus.DRAFT).first()
    if open_draft:
        return open_draft
    last_rev = Prescription.objects.filter(Q(pk=root.pk) | Q(revision_of=root)).aggregate(m=Max("revision"))["m"]
    new = Prescription.objects.create(
        organization=rx.organization, visit=rx.visit, patient=rx.patient, doctor=rx.doctor, revision=last_rev + 1,
        revision_of=root, advice=rx.advice, next_visit_date=rx.next_visit_date, send_to_patient=rx.send_to_patient,
    )  # fmt: skip
    for it in rx.items.all():
        PrescriptionItem.objects.create(
            organization=rx.organization, prescription=new, drug=it.drug, drug_name=it.drug_name, form=it.form,
            instructions=it.instructions, duration=it.duration, notes=it.notes, order=it.order,
        )  # fmt: skip
    for r in rx.requests.all():
        PrescriptionRequest.objects.create(organization=rx.organization, prescription=new, kind=r.kind, name=r.name,
                                           notes=r.notes, order=r.order)  # fmt: skip
    return new


def void(rx, *, reason, by):
    if rx.status != RxStatus.FINAL:
        raise PrescriptionError(_("مينفعش تلغي غير روشتة معتمدة."))
    rx.status = RxStatus.VOIDED
    rx.void_reason = (reason or "")[:200]
    rx._history_user = by
    rx.save(update_fields=["status", "void_reason", "updated_at"])
    return rx


def open_drafts_with_items(visit):
    return Prescription.objects.filter(visit=visit, status=RxStatus.DRAFT, items__isnull=False).distinct()


# --- dose shorthand and alternatives (docs/plan/16 phase 30) -------------------------------------------------------


def apply_shorthand(item, raw: str):
    """The doctor pressed "استخدمها" on the reading of what they typed: the dose (and the duration, when one was typed)
    become the Arabic text; the original and its structure are kept on the line. Nothing missing is filled in."""
    from . import shorthand

    _require_draft(item.prescription)
    reading = shorthand.parse(raw, item.form)
    if reading is None or not reading.ok:
        raise PrescriptionError(reading.error if reading else _("مش اختصار معروف."))
    item.instructions = reading.instructions[:250]
    if reading.duration:
        item.duration = reading.duration[:100]
    item.dose_input, item.dose_parsed = raw.strip()[:60], reading.structure
    item.save(update_fields=["instructions", "duration", "dose_input", "dose_parsed", "updated_at"])
    return item


def substitute(item, drug):
    """Put another product (the doctor chose it from the alternatives) on this line; dose and duration stay."""
    _require_draft(item.prescription)
    old = item.drug_name
    item.drug, item.drug_name, item.form = drug, drug.name[:150], drug.form or item.form
    item.source_reason = (_("بديل لـ%(n)s") % {"n": old})[:200]
    item.save(update_fields=["drug", "drug_name", "form", "source_reason", "updated_at"])
    return item


def toggle_substitute(item):
    _require_draft(item.prescription)
    item.allow_substitute = not item.allow_substitute
    item.save(update_fields=["allow_substitute", "updated_at"])
    return item


# --- verification (QR) and the patient's schedule (docs/plan/16 phase 32) -----------------------------------------


def new_verify_token() -> str:
    import secrets

    return secrets.token_urlsafe(12)[:16]


def ensure_verify_token(rx) -> str:
    """Final prescriptions from before phase 32 get their token the first time they are printed."""
    if rx.status != RxStatus.DRAFT and not rx.verify_token:
        rx.verify_token = new_verify_token()
        Prescription.objects.filter(pk=rx.pk, verify_token="").update(verify_token=rx.verify_token)
        rx.refresh_from_db(fields=["verify_token"])
    return rx.verify_token


def verify_url(rx) -> str:
    from django.conf import settings
    from django.urls import reverse

    return settings.SITE_URL.rstrip("/") + reverse("prescriptions:verify", args=[ensure_verify_token(rx)])


def verification(token: str):
    """(prescription or None, state): valid / voided / replaced / expired / unknown."""
    if not token or len(token) > 24:
        return None, "unknown"
    rx = (
        Prescription.objects.filter(verify_token=token)
        .exclude(status=RxStatus.DRAFT)
        .select_related("organization", "doctor")
        .first()
    )
    if rx is None:
        return None, "unknown"
    if rx.status == RxStatus.VOIDED:
        return rx, "voided"
    root = rx.revision_of or rx
    newer = (
        Prescription.objects.filter(revision_of=root, status=RxStatus.FINAL, issued_at__gt=rx.issued_at)
        .exclude(pk=rx.pk)
        .exists()
    )
    if newer:
        return rx, "replaced"
    from datetime import timedelta

    from .models import PrescriptionSettings

    days = PrescriptionSettings.for_org(rx.organization).verify_days
    if days and rx.issued_at and timezone.now() - rx.issued_at > timedelta(days=days):
        return rx, "expired"
    return rx, "valid"


def mark_printed(rx):
    Prescription.objects.filter(pk=rx.pk).update(printed_at=timezone.now())


def send_schedule(rx, *, by=None):
    """The patient's medication schedule on WhatsApp (after approval, with consent; one per prescription)."""
    from apps.notifications import services as outbox
    from apps.notifications.models import Event

    from . import schedule

    if rx.status != RxStatus.FINAL:
        raise PrescriptionError(_("الجدول بيتبعت بعد اعتماد الروشتة بس."))
    if not rx.patient.messaging_consent:
        raise PrescriptionError(_("المريض مش موافق على الرسايل."))
    rows = outbox.enqueue_for_patient(
        org=rx.organization, patient=rx.patient, event=Event.RX_SCHEDULE, send_at=timezone.now(),
        context={"schedule": schedule.text(rx)}, key=f"rxsched:{rx.pk}", by=by,
    )  # fmt: skip
    if not rows:
        raise PrescriptionError(_("مفيش نص رسالة للجدول (الإعدادات ← الرسايل)."))
    return rows


def with_states(rxs):
    """Set every prescription's state in two queries (lists): see `Prescription.state`."""
    from apps.notifications.models import MessageStatus, ScheduledMessage

    rxs = list(rxs)
    ids = [rx.pk for rx in rxs]
    sent = set(
        ScheduledMessage.objects.filter(prescription_id__in=ids, status=MessageStatus.SENT).values_list(
            "prescription_id", flat=True
        )
    )
    keys = ScheduledMessage.objects.filter(
        status=MessageStatus.SENT, dedupe_key__startswith="rxsched:", patient_id__in={rx.patient_id for rx in rxs}
    ).values_list("dedupe_key", flat=True)
    for key in keys:
        part = key.split(":")[1]
        if part.isdigit():
            sent.add(int(part))
    review = set(
        PrescriptionItem.objects.filter(prescription_id__in=ids, needs_review=True).values_list(
            "prescription_id", flat=True
        )
    )
    for rx in rxs:
        if rx.status == RxStatus.VOIDED:
            rx._rx_state = "voided"
        elif rx.status == RxStatus.DRAFT:
            rx._rx_state = "review" if rx.pk in review else "draft"
        else:
            rx._rx_state = "sent" if rx.pk in sent else "printed" if rx.printed_at else "approved"
    return rxs
