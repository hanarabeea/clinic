"""Recall lists and sending them (docs/plan/15-enhancements.md §4.4).

`candidates(org, kind)` is read-only: who is due, why, and whether she may get messages. A patient who already has a
booking ahead is left out (she is coming anyway), and so is one recalled for the same reason in the last
`COOLDOWN_DAYS`. `send()` writes one outbox row per chosen patient (WhatsApp, the clinic's own text rendered at send
time, quiet hours and consent re-checked by the dispatcher), at most `MAX_PER_CAMPAIGN` at once; the dispatcher's
WhatsApp gap paces them.
"""

from dataclasses import dataclass
from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.timeutils import CAIRO
from apps.notifications import templating
from apps.patients.models import Gender, Patient
from apps.scheduling.models import Appointment, AppointmentStatus

from .models import RecallCampaign, RecallKind, RecallRecipient

COOLDOWN_DAYS = 30
MAX_PER_CAMPAIGN = 300
FOLLOWUP_AHEAD_DAYS = 7
CONTRACEPTION_AHEAD_DAYS = 30
POSTPARTUM_WEEKS = (5, 8)
LAPSED_DAYS = 365
OBGYN_KINDS = (RecallKind.SCREENING, RecallKind.CONTRACEPTION, RecallKind.POSTPARTUM)

_TAIL = "\nللحجز: {clinic_phone}\n{clinic_name}"
DEFAULT_BODIES = {
    RecallKind.FOLLOWUP: "أهلًا {first_name}، الدكتور كان طالب ميعاد إعادة ولسه ماحجزتش." + _TAIL,
    RecallKind.SCREENING: "أهلًا {first_name}، جه ميعاد مسحة عنق الرحم الدورية للاطمئنان." + _TAIL,
    RecallKind.CONTRACEPTION: "أهلًا {first_name}، قرب ميعاد تغيير وسيلة منع الحمل." + _TAIL,
    RecallKind.POSTPARTUM: "حمد لله على سلامتك يا {first_name}. جه ميعاد متابعة بعد الولادة." + _TAIL,
    RecallKind.LAPSED: "أهلًا {first_name}، وحشتنا! لو محتاج كشف متابعة احنا موجودين." + _TAIL,
}


class RecallError(Exception):
    pass


@dataclass
class Candidate:
    patient: Patient
    reason: str
    due: date | None

    @property
    def can_message(self) -> bool:
        p = self.patient
        return p.messaging_consent and bool(p.whatsapp or p.phone)


def today():
    return timezone.localtime(timezone.now(), CAIRO).date()


def kinds_for(org) -> list:
    from apps.obstetrics.services import enabled

    obgyn = enabled(org)
    return [(k, label) for k, label in RecallKind.choices if obgyn or k not in OBGYN_KINDS]


def _booked_ahead(org) -> set:
    return set(
        Appointment.objects.filter(
            organization=org,
            status__in=(AppointmentStatus.BOOKED, AppointmentStatus.CONFIRMED),
            start_at__gte=timezone.now(),
        ).values_list("patient_id", flat=True)
    )


def _recently_recalled(org, kind) -> set:
    since = timezone.now() - timedelta(days=COOLDOWN_DAYS)
    return set(
        RecallRecipient.objects.filter(organization=org, campaign__kind=kind, created_at__gte=since).values_list(
            "patient_id", flat=True
        )
    )


def _fmt(day):
    return templating.fmt_date(day) if day else ""


def candidates(org, kind) -> list[Candidate]:
    if kind not in dict(kinds_for(org)):
        raise RecallError(_("نوع التذكير ده مش متاح."))
    on = today()
    out: list[Candidate] = []
    if kind == RecallKind.FOLLOWUP:
        from apps.clinical.services import followups_due

        for visit, due in followups_due(org):
            if due <= on + timedelta(days=FOLLOWUP_AHEAD_DAYS):
                out.append(Candidate(visit.patient, _("إعادة كانت مطلوبة يوم %(d)s") % {"d": _fmt(due)}, due))
    elif kind in (RecallKind.SCREENING, RecallKind.CONTRACEPTION):
        from apps.obstetrics.models import Contraception, ObstetricProfile, Pregnancy, PregnancyStatus

        profiles = ObstetricProfile.objects.filter(
            organization=org, patient__is_active=True, patient__gender=Gender.FEMALE
        ).select_related("patient")
        if kind == RecallKind.SCREENING:
            pregnant = set(
                Pregnancy.objects.filter(organization=org, status=PregnancyStatus.ACTIVE).values_list(
                    "patient_id", flat=True
                )
            )
            for p in profiles.filter(screening_due_on__lte=on).exclude(patient_id__in=pregnant):
                out.append(Candidate(p.patient, _("ميعاد المسحة %(d)s") % {"d": _fmt(p.screening_due_on)},
                                     p.screening_due_on))  # fmt: skip
        else:
            soon = profiles.filter(contraception_until__lte=on + timedelta(days=CONTRACEPTION_AHEAD_DAYS)).exclude(
                contraception_method__in=("", Contraception.NONE)
            )
            for p in soon:
                out.append(Candidate(p.patient, _("تغيير %(m)s يوم %(d)s") % {
                    "m": p.get_contraception_method_display(), "d": _fmt(p.contraception_until)},
                    p.contraception_until))  # fmt: skip
    elif kind == RecallKind.POSTPARTUM:
        from apps.obstetrics.models import Pregnancy, PregnancyStatus

        first, last = POSTPARTUM_WEEKS
        births = Pregnancy.objects.filter(
            organization=org, status=PregnancyStatus.DELIVERED, patient__is_active=True,
            ended_on__gte=on - timedelta(weeks=last), ended_on__lte=on - timedelta(weeks=first),
        ).select_related("patient")  # fmt: skip
        for p in births:
            seen = Appointment.objects.filter(patient=p.patient, date__gt=p.ended_on).exclude(
                status__in=(AppointmentStatus.CANCELLED, AppointmentStatus.RESCHEDULED)
            )
            if not seen.exists():
                out.append(Candidate(p.patient, _("ولدت يوم %(d)s") % {"d": _fmt(p.ended_on)}, p.ended_on))
    else:  # lapsed
        cutoff = on - timedelta(days=LAPSED_DAYS)
        last = (
            Appointment.objects.filter(organization=org, status=AppointmentStatus.COMPLETED)
            .values("patient_id")
            .annotate(last=Max("date"))
            .filter(last__lt=cutoff)
            .order_by("last")[:1000]
        )
        by_id = {row["patient_id"]: row["last"] for row in last}
        for p in Patient.objects.filter(pk__in=by_id, is_active=True, merged_into__isnull=True):
            out.append(Candidate(p, _("آخر زيارة %(d)s") % {"d": _fmt(by_id[p.pk])}, by_id[p.pk]))
    skip = _booked_ahead(org) | _recently_recalled(org, kind)
    seen_ids: set = set()
    result = []
    for c in sorted(out, key=lambda c: (c.due or on, c.patient.pk)):
        if c.patient.pk in skip or c.patient.pk in seen_ids or not c.patient.is_active:
            continue
        seen_ids.add(c.patient.pk)
        result.append(c)
    return result


def check_body(body: str) -> str:
    body = (body or "").strip()
    if not body:
        raise RecallError(_("اكتب نص الرسالة."))
    try:
        templating.validate_body(body)
    except ValidationError as e:
        raise RecallError(" ".join(e.messages)) from e
    return body


@transaction.atomic
def send(org, kind, patient_ids, body, *, by=None) -> RecallCampaign:
    """One message to each chosen patient who is still on the list and may get messages."""
    from apps.notifications.models import Event, MessageChannel, MessageStatus, NotificationSettings, ScheduledMessage
    from apps.notifications.services import apply_quiet, recipient_for

    body = check_body(body)
    wanted = {int(i) for i in patient_ids}
    chosen = [c for c in candidates(org, kind) if c.patient.pk in wanted and c.can_message]
    if not chosen:
        raise RecallError(_("مفيش حد من اللي اخترتهم ينفع يتبعتله (موافقة الرسايل أو اتحجز خلاص)."))
    if len(chosen) > MAX_PER_CAMPAIGN:
        raise RecallError(_("أكتر من %(n)s مرة واحدة. قسّمهم على كذا مرة.") % {"n": MAX_PER_CAMPAIGN})
    ns = NotificationSettings.for_org(org)
    if not ns.is_enabled:
        raise RecallError(_("الرسايل التلقائية مقفولة من الإعدادات."))
    campaign = RecallCampaign.objects.create(organization=org, kind=kind, body=body, created_by=by)
    send_at, _reason = apply_quiet(timezone.now(), ns, event=Event.RECALL)
    for c in chosen:
        row = ScheduledMessage.objects.create(
            organization=org, patient=c.patient, event=Event.RECALL, channel=MessageChannel.WHATSAPP,
            recipient=recipient_for(c.patient, MessageChannel.WHATSAPP), send_at=send_at, next_attempt_at=send_at,
            status=MessageStatus.PENDING, context={"template_body": body},
            dedupe_key=f"recall:{campaign.pk}:{c.patient.pk}:whatsapp", created_by=by,
        )  # fmt: skip
        RecallRecipient.objects.create(organization=org, campaign=campaign, patient=c.patient, message=row)
    campaign.sent_count = len(chosen)
    campaign.save(update_fields=["sent_count", "updated_at"])
    return campaign
