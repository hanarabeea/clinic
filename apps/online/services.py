"""Patients on their own (docs/plan/15-enhancements.md §4.1, §4.3), on the same booking engine as reception
(`apps.scheduling.services.book / cancel / reschedule`): nothing here decides a free time by itself.

- The booking page: the visit types the clinic opened online → the days with room → the free times → name and phone →
  a 6-digit code on WhatsApp → the booking (source "online"). The phone is proved before anything is written about
  the patient. Limits: 3 codes per phone and 10 per address per hour, 5 tries per code, 10 minutes.
- The patient link: a personal URL (token kept only as a hash) to her coming bookings (cancel / move up to
  `change_min_hours` before), her prescriptions (PDF), invoices, and, if the clinic chooses, results.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.arabic import normalize_arabic
from apps.core.phones import to_e164
from apps.core.timeutils import CAIRO
from apps.doctors.models import BookingMode, VisitType
from apps.patients.models import Gender, Patient
from apps.scheduling import services as booking
from apps.scheduling.models import AppointmentStatus, BookingSource

from .models import BookingCode, OnlineSettings, PatientLink

CODE_MINUTES = 10
CODE_TRIES = 5
CODES_PER_PHONE_HOUR = 3
CODES_PER_IP_HOUR = 10


class OnlineError(Exception):
    pass


def today():
    return timezone.localtime(timezone.now(), CAIRO).date()


def clinic_name(org) -> str:
    from apps.notifications.templating import patient_ctx

    return patient_ctx(org, None).get("clinic_name") or org.name_ar


def _hash(value: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), value.encode(), hashlib.sha256).hexdigest()


# --- what can be booked ----------------------------------------------------------------------------------------


def bookable_types(org):
    return (
        VisitType.objects.for_org(org)
        .filter(is_active=True, is_system=False, bookable_online=True, doctor__is_active=True)
        .select_related("doctor")
        .order_by("doctor_id", "order", "id")
    )


@dataclass
class Choice:
    key: str  # "s:<UTC iso>" (a time) or "q:<date>:<period id>" (a place in a queue)
    start_at: datetime  # the time, or the estimated time of the next number
    day: object
    period_key: str = ""
    number: int | None = None

    @property
    def is_queue(self) -> bool:
        return self.key.startswith("q:")


def choices(vt, day, *, ns=None) -> list[Choice]:
    """The times a patient may pick on `day` for this visit type, with the clinic's notice and horizon applied."""
    ns = ns or OnlineSettings.for_org(vt.organization)
    now = timezone.now()
    if day < today() or day > today() + timedelta(days=ns.days_ahead):
        return []
    earliest = now + timedelta(hours=ns.min_notice_hours)
    doctor = vt.doctor
    if doctor.booking_mode == BookingMode.SLOTS:
        return [
            Choice(f"s:{s.astimezone(UTC).isoformat()}", s, day)
            for s in booking.free_slots(doctor, vt, day)
            if s >= earliest
        ]
    out = []
    for p in booking.queue_availability(doctor, day):
        if p.remaining == 0 or p.estimated_time < earliest:
            continue
        out.append(Choice(f"q:{day.isoformat()}:{p.period_id}", p.estimated_time, day, p.period_id, p.next_number))
    return out


def days_with_room(vt, *, ns=None) -> list:
    """[(day, how many choices)] for the days ahead that have any."""
    ns = ns or OnlineSettings.for_org(vt.organization)
    out = []
    for n in range(ns.days_ahead + 1):
        day = today() + timedelta(days=n)
        count = len(choices(vt, day, ns=ns))
        if count:
            out.append((day, count))
    return out


def find_choice(vt, key: str, *, ns=None) -> Choice:
    """The choice behind a key, if it is still free (keys come from the browser: never trusted)."""
    try:
        if key.startswith("s:"):
            day = datetime.fromisoformat(key[2:]).astimezone(CAIRO).date()
        elif key.startswith("q:"):
            day = datetime.fromisoformat(key.split(":")[1]).date()
        else:
            raise ValueError(key)
    except (ValueError, IndexError) as e:
        raise OnlineError(_("الميعاد ده مش متاح، اختار ميعاد تاني.")) from e
    found = next((c for c in choices(vt, day, ns=ns) if c.key == key), None)
    if found is None:
        raise OnlineError(_("الميعاد ده اتحجز أو مبقاش متاح، اختار ميعاد تاني."))
    return found


def book_choice(patient, vt, choice: Choice, *, source=BookingSource.ONLINE, reason=""):
    try:
        if choice.is_queue:
            return booking.book(
                patient=patient, doctor=vt.doctor, visit_type=vt, by=None, day=choice.day,
                period_key=choice.period_key, source=source, reason=reason,
            )  # fmt: skip
        return booking.book(patient=patient, doctor=vt.doctor, visit_type=vt, by=None, start_at=choice.start_at,
                            source=source, reason=reason)  # fmt: skip
    except booking.BookingError as e:
        raise OnlineError(_("الميعاد ده اتحجز في نفس اللحظة، اختار ميعاد تاني.")) from e


# --- who is booking ----------------------------------------------------------------------------------------------


def phone_of(raw: str) -> str:
    try:
        return to_e164(raw)
    except ValidationError as e:
        raise OnlineError(_("رقم الموبايل ده مش صحيح.")) from e


def _same_name(a: str, b: str) -> bool:
    """The first two words, written the Arabic-search way ("محمد احمد" = "محمد أحمد علي")."""

    def words(text):
        return normalize_arabic(text or "").split()[:2]

    return bool(words(a)) and words(a) == words(b)


def patient_for(org, *, phone: str, name: str, gender: str = "", consent: bool = True) -> Patient:
    """The file of whoever booked: an active file with this phone and the same first two names, else a new one.
    Families share a number, so the phone alone never picks a file."""
    from apps.patients import services as patients

    files = Patient.objects.for_org(org).filter(is_active=True, merged_into__isnull=True)
    for p in files.filter(phone=phone) | files.filter(whatsapp=phone):
        if _same_name(p.full_name, name):
            if consent and not p.messaging_consent:
                p.messaging_consent = True
                p.save()
            return p
    instance = Patient(
        organization=org, full_name=" ".join(name.split())[:150], phone=phone, whatsapp=phone,
        gender=gender or Gender.FEMALE, messaging_consent=consent,
    )  # fmt: skip
    return patients.create_patient(org, instance, by=None)


# --- the code ----------------------------------------------------------------------------------------------------


def request_code(org, *, phone_raw: str, payload: dict, ip=None) -> BookingCode:
    """Check the choice is still free, then send a code to the phone on WhatsApp."""
    ns = OnlineSettings.for_org(org)
    if not ns.booking_enabled:
        raise OnlineError(_("الحجز الأونلاين مقفول."))
    phone = phone_of(phone_raw)
    hour_ago = timezone.now() - timedelta(hours=1)
    recent = BookingCode.objects.filter(organization=org, created_at__gte=hour_ago)
    if recent.filter(phone=phone).count() >= CODES_PER_PHONE_HOUR or (
        ip and recent.filter(ip=ip).count() >= CODES_PER_IP_HOUR
    ):
        raise OnlineError(_("طلبت أكواد كتير. جرّب تاني بعد شوية أو كلّم العيادة."))
    vt = bookable_types(org).filter(pk=payload.get("visit_type")).first()
    if vt is None:
        raise OnlineError(_("نوع الزيارة ده مش متاح أونلاين."))
    find_choice(vt, payload.get("choice", ""), ns=ns)
    code = f"{secrets.randbelow(10**6):06d}"
    with transaction.atomic():
        bc = BookingCode.objects.create(
            organization=org, phone=phone, code_hash=_hash(f"{phone}:{code}"), payload=payload, ip=ip,
            expires_at=timezone.now() + timedelta(minutes=CODE_MINUTES),
        )  # fmt: skip
        from apps.notifications import services as outbox

        body = _("كود تأكيد الحجز في %(clinic)s: %(code)s\nصالح %(n)s دقايق. لو ماطلبتش حجز، تجاهل الرسالة.") % {
            "clinic": clinic_name(org), "code": code, "n": CODE_MINUTES,
        }  # fmt: skip
        outbox.send_text(org, phone=phone, body=body, key=f"otp:{bc.pk}", secret=code)
    return bc


def confirm_code(org, code_id, code: str):
    """The right code books it. Returns the appointment. A wrong one is counted (committed before the error)."""
    with transaction.atomic():
        left = _wrong_try(org, code_id, code)
    if left is not None:
        if left <= 0:
            raise OnlineError(_("الكود غلط. اطلب كود جديد."))
        raise OnlineError(_("الكود غلط. فاضل %(n)s محاولات.") % {"n": left})
    with transaction.atomic():
        return _book_with_code(org, code_id)


def _wrong_try(org, code_id, code) -> int | None:
    """None when the code is right; else the tries left (after counting this one)."""
    bc = BookingCode.objects.select_for_update().filter(organization=org, pk=code_id).first()
    if bc is None or bc.used_at is not None:
        raise OnlineError(_("الطلب ده خلص. ابدأ الحجز من الأول."))
    if bc.expires_at < timezone.now() or bc.attempts >= CODE_TRIES:
        raise OnlineError(_("الكود انتهى. اطلب كود جديد."))
    clean = "".join(ch for ch in (code or "").translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")) if ch.isdigit())
    if hmac.compare_digest(_hash(f"{bc.phone}:{clean}"), bc.code_hash):
        return None
    bc.attempts += 1
    bc.save(update_fields=["attempts", "updated_at"])
    return CODE_TRIES - bc.attempts


def _book_with_code(org, code_id):
    bc = BookingCode.objects.select_for_update().get(organization=org, pk=code_id)
    if bc.used_at is not None:  # two clicks at once: the second finds it used
        raise OnlineError(_("الطلب ده خلص. ابدأ الحجز من الأول."))
    p = bc.payload
    vt = bookable_types(org).filter(pk=p.get("visit_type")).first()
    if vt is None:
        raise OnlineError(_("نوع الزيارة ده مبقاش متاح أونلاين."))
    choice = find_choice(vt, p.get("choice", ""))
    patient = patient_for(org, phone=bc.phone, name=p.get("name", ""), gender=p.get("gender", ""),
                          consent=bool(p.get("consent")))  # fmt: skip
    appt = book_choice(patient, vt, choice, reason=p.get("reason", ""))
    bc.used_at, bc.appointment = timezone.now(), appt
    bc.save(update_fields=["used_at", "appointment", "updated_at"])
    return appt


# --- the patient link --------------------------------------------------------------------------------------------


def link_url(token: str) -> str:
    return settings.SITE_URL.rstrip("/") + reverse("online:portal", args=[token])


@transaction.atomic
def issue_link(patient, *, by=None) -> tuple[PatientLink, str]:
    """A new link (the earlier ones stop working). Returns the link row and its URL (shown once, never stored)."""
    ns = OnlineSettings.for_org(patient.organization)
    now = timezone.now()
    PatientLink.objects.filter(patient=patient, revoked_at__isnull=True).update(revoked_at=now)
    token = secrets.token_urlsafe(24)
    link = PatientLink.objects.create(
        organization=patient.organization, patient=patient, token_hash=_hash(token),
        expires_at=now + timedelta(days=ns.link_days), created_by=by,
    )  # fmt: skip
    return link, link_url(token)


def send_link(patient, *, by=None) -> PatientLink:
    """Send her a fresh link on WhatsApp (outbox; the URL is masked in what is kept)."""
    from apps.notifications import services as outbox
    from apps.notifications.models import Event

    ns = OnlineSettings.for_org(patient.organization)
    if not ns.links_enabled:
        raise OnlineError(_("لينك المريض مقفول من الإعدادات."))
    if not patient.messaging_consent:
        raise OnlineError(_("المريض مش موافق على الرسايل."))
    with transaction.atomic():
        link, url = issue_link(patient, by=by)
        rows = outbox.enqueue_for_patient(
            org=patient.organization, patient=patient, event=Event.PATIENT_LINK, send_at=timezone.now(),
            context={"patient_link": url, "secret_keys": ["patient_link"]}, key=f"plink:{link.pk}", by=by,
        )  # fmt: skip
        if not rows:
            raise OnlineError(_("مفيش نص رسالة للينك (الإعدادات ← الرسايل)."))
    return link


def revoke_links(patient) -> int:
    return PatientLink.objects.filter(patient=patient, revoked_at__isnull=True).update(revoked_at=timezone.now())


def link_for(token: str) -> PatientLink | None:
    """The live link behind a token (None when unknown, revoked, expired, or the file was merged / switched off)."""
    if not token or len(token) > 100:
        return None
    link = PatientLink.objects.select_related("patient", "organization").filter(token_hash=_hash(token)).first()
    now = timezone.now()
    if link is None or link.revoked_at or link.expires_at < now:
        return None
    if not link.patient.is_active or link.patient.merged_into_id:
        return None
    if not OnlineSettings.for_org(link.organization).links_enabled:
        return None
    PatientLink.objects.filter(pk=link.pk).update(last_used_at=now)
    return link


def coming(patient):
    from apps.scheduling.models import Appointment

    return (
        Appointment.objects.filter(
            patient=patient,
            status__in=(AppointmentStatus.BOOKED, AppointmentStatus.CONFIRMED),
            start_at__gte=timezone.now() - timedelta(hours=1),
        )
        .select_related("doctor", "visit_type")
        .order_by("start_at")
    )


def can_change(appt, ns=None) -> bool:
    ns = ns or OnlineSettings.for_org(appt.organization)
    return appt.status in (AppointmentStatus.BOOKED, AppointmentStatus.CONFIRMED) and (
        appt.start_at - timezone.now() >= timedelta(hours=ns.change_min_hours)
    )


def _own(link, appt):
    if appt.patient_id != link.patient_id:
        raise OnlineError(_("الحجز ده مش ليك."))
    if not can_change(appt):
        hours = OnlineSettings.for_org(appt.organization).change_min_hours
        text = _("الحجز ده مينفعش يتغير من هنا (أقل من %(n)s ساعات على الميعاد). كلّم العيادة.")
        raise OnlineError(text % {"n": hours})


def patient_cancel(link, appt):
    _own(link, appt)
    booking.cancel(appt, by=None, reason=_("المريض لغى من اللينك"))


def patient_move(link, appt, key: str):
    _own(link, appt)
    ns = OnlineSettings.for_org(appt.organization)
    choice = find_choice(appt.visit_type, key, ns=ns)
    try:
        if choice.is_queue:
            return booking.reschedule(appt, by=None, new_day=choice.day, new_period_key=choice.period_key,
                                      reason=_("المريض غيّر من اللينك"))  # fmt: skip
        return booking.reschedule(appt, by=None, new_start_at=choice.start_at, reason=_("المريض غيّر من اللينك"))
    except booking.BookingError as e:
        raise OnlineError(_("الميعاد ده اتحجز في نفس اللحظة، اختار ميعاد تاني.")) from e


# --- housekeeping ---------------------------------------------------------------------------------------------------

KEEP_DAYS = 30


def purge(now=None) -> int:
    """Booking codes and WhatsApp booking conversations older than `KEEP_DAYS` are deleted (they hold a phone and a
    name for a moment of booking; the booking itself is the record). Run daily by the scheduler."""
    from .models import BotSession

    cutoff = (now or timezone.now()) - timedelta(days=KEEP_DAYS)
    codes = BookingCode.objects.filter(created_at__lt=cutoff).delete()[0]
    chats = BotSession.objects.filter(created_at__lt=cutoff).delete()[0]
    return codes + chats
