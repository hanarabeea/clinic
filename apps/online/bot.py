"""The WhatsApp booking assistant (docs/plan/15-enhancements.md §4.2). A patient writes "احجز": which patient (when
the number has several files) → which visit (when the clinic opened more than one online) → the next free times,
numbered → her number books it through the same engine as reception (`services.book_choice`, source WhatsApp).

Only numbers the clinic already knows can book here (a new patient gets the booking page link instead). Every answer
is an outbox row sent at once (`notifications.services.send_text`). A conversation ends after `IDLE_MINUTES` of quiet,
with "خروج", or with the booking. Messages it answered never wait in the reception inbox.
"""

import logging
import re
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.arabic import normalize_arabic
from apps.doctors.models import BookingMode
from apps.patients.models import Patient

from . import services
from .models import BotSession, BotStep, OnlineSettings

logger = logging.getLogger(__name__)

IDLE_MINUTES = 30
PAGE = 6
TRIGGERS = {"احجز", "حجز", "عايز احجز", "عايزه احجز", "عاوز احجز", "عاوزه احجز", "احجزلي", "ميعاد", "كشف", "book"}
EXIT = {"خروج", "الغاء", "لا", "0 0", "exit", "stop"}
MORE = {"0", "تاني", "غيرهم", "مواعيد تانيه"}
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def _clean(body: str) -> str:
    text = normalize_arabic((body or "").translate(_DIGITS).lower())
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def wants_booking(body: str) -> bool:
    return _clean(body) in {normalize_arabic(t) for t in TRIGGERS}


def _number(text: str) -> int | None:
    return int(text) if text.isdigit() and len(text) <= 2 else None


def active_session(org, phone, now=None):
    now = now or timezone.now()
    return (
        BotSession.objects.filter(organization=org, phone=phone, closed_at__isnull=True, expires_at__gt=now)
        .order_by("-created_at")
        .first()
    )


def handle(msg, now=None) -> bool:
    """True when the assistant took this message (an open conversation, or "احجز"). Errors are logged and the
    message is left for reception."""
    try:
        with transaction.atomic():
            return _handle(msg, now or timezone.now())
    except Exception:
        logger.exception("booking assistant failed for inbound %s", msg.pk)
        return False


def _handle(msg, now) -> bool:
    org = msg.organization
    ns = OnlineSettings.for_org(org)
    if not ns.bot_enabled:
        return False
    session = active_session(org, msg.from_number, now)
    text = _clean(msg.body)
    if session is None:
        if not wants_booking(msg.body):
            return False
        _start(msg, ns, now)
    elif text in {normalize_arabic(e) for e in EXIT}:
        _close(session, now)
        _say(msg, _('تمام، لغينا الحجز. لو احتجت تحجز ابعت "احجز".'))
    else:
        _answer(msg, session, text, ns, now)
    _mark(msg, now)
    return True


def _mark(msg, now):
    from apps.notifications.models import ReplyAction

    msg.action, msg.handled_at = ReplyAction.BOT, now
    msg.save(update_fields=["action", "handled_at", "updated_at"])


def _say(msg, body):
    from apps.notifications import services as outbox

    key = f"bot:{msg.pk}:{uuid.uuid4().hex[:8]}"  # one inbound message can get two answers
    outbox.send_text(msg.organization, phone=msg.from_number, body=body, key=key, patient=msg.patient)


def _close(session, now):
    session.closed_at = now
    session.save(update_fields=["closed_at", "updated_at"])


def _files(org, phone):
    files = Patient.objects.for_org(org).filter(is_active=True, merged_into__isnull=True)
    return list((files.filter(phone=phone) | files.filter(whatsapp=phone)).distinct().order_by("id"))


def _start(msg, ns, now):
    org = msg.organization
    files = _files(org, msg.from_number)
    if not files:
        if ns.booking_enabled:
            url = f"{settings.SITE_URL.rstrip('/')}{reverse('online:book', args=[org.slug])}"
            _say(msg, _("أهلًا بيك! أول حجز بيكون من اللينك ده:\n%(url)s") % {"url": url})
        else:
            from apps.notifications.templating import patient_ctx

            phone = patient_ctx(org, None).get("clinic_phone", "")
            _say(msg, _("أهلًا بيك! للحجز كلّم العيادة على %(p)s.") % {"p": phone})
        return
    session = BotSession.objects.create(
        organization=org, phone=msg.from_number, step=BotStep.PATIENT, data={"files": [p.pk for p in files]},
        expires_at=now + timedelta(minutes=IDLE_MINUTES),
    )  # fmt: skip
    if len(files) == 1:
        _choose_patient(msg, session, files[0], ns, now)
        return
    lines = "\n".join(f"{i}. {p.full_name}" for i, p in enumerate(files, 1))
    _say(msg, _("أهلًا! الحجز لمين؟ ابعت الرقم:\n%(lines)s") % {"lines": lines})


def _choose_patient(msg, session, patient, ns, now):
    session.patient = patient
    types = list(services.bookable_types(msg.organization))
    if not types:
        _close(session, now)
        _say(msg, _("مفيش حجز من الواتساب دلوقتي. كلّم العيادة."))
        return
    session.data["types"] = [vt.pk for vt in types]
    if len(types) == 1:
        _choose_type(msg, session, types[0], ns, now)
        return
    session.step = BotStep.VISIT_TYPE
    session.expires_at = now + timedelta(minutes=IDLE_MINUTES)
    session.save()
    lines = "\n".join(f"{i}. {vt.name_ar} ({vt.doctor})" for i, vt in enumerate(types, 1))
    _say(msg, _("حجز لـ%(name)s. نوع الزيارة؟ ابعت الرقم:\n%(lines)s") % {"name": patient.full_name.split()[0],
                                                                        "lines": lines})  # fmt: skip


def _choose_type(msg, session, vt, ns, now, offset=0):
    from apps.notifications.templating import fmt_date, fmt_time

    picks = []
    for day, _count in services.days_with_room(vt, ns=ns):
        picks += services.choices(vt, day, ns=ns)
        if len(picks) >= offset + PAGE:
            break
    page = picks[offset : offset + PAGE]
    if not page:
        _close(session, now)
        _say(msg, _("مفيش مواعيد فاضية في الأيام الجاية. كلّم العيادة أو جرّب بعدين."))
        return
    session.step = BotStep.TIME
    session.data.update({"visit_type": vt.pk, "keys": [c.key for c in page], "offset": offset})
    session.expires_at = now + timedelta(minutes=IDLE_MINUTES)
    session.save()

    def label(c):
        if vt.doctor.booking_mode == BookingMode.QUEUE:
            return _("%(d)s، رقم %(n)s تقريبًا الساعة %(t)s") % {"d": fmt_date(c.day), "n": c.number,
                                                                "t": fmt_time(c.start_at)}  # fmt: skip
        return f"{fmt_date(c.day)}، {fmt_time(c.start_at)}"

    lines = "\n".join(f"{i}. {label(c)}" for i, c in enumerate(page, 1))
    _say(msg, _("المواعيد الفاضية (%(vt)s):\n%(lines)s\nابعت رقم الميعاد، أو 0 لمواعيد تانية، أو \"خروج\".")
         % {"vt": vt.name_ar, "lines": lines})  # fmt: skip


def _answer(msg, session, text, ns, now):
    org = msg.organization
    number = _number(text)
    if session.step == BotStep.PATIENT:
        files = session.data.get("files", [])
        if number and 1 <= number <= len(files):
            patient = Patient.objects.for_org(org).filter(pk=files[number - 1]).first()
            if patient:
                _choose_patient(msg, session, patient, ns, now)
                return
        _say(msg, _('ابعت رقم من الأرقام اللي فوق، أو "خروج".'))
        return
    if session.step == BotStep.VISIT_TYPE:
        types = session.data.get("types", [])
        if number and 1 <= number <= len(types):
            vt = services.bookable_types(org).filter(pk=types[number - 1]).first()
            if vt:
                _choose_type(msg, session, vt, ns, now)
                return
        _say(msg, _('ابعت رقم نوع الزيارة، أو "خروج".'))
        return
    # choosing a time
    vt = services.bookable_types(org).filter(pk=session.data.get("visit_type")).first()
    if vt is None or session.patient is None:
        _close(session, now)
        _say(msg, _('حصلت مشكلة. ابعت "احجز" تاني.'))
        return
    if text in {normalize_arabic(m) for m in MORE}:
        _choose_type(msg, session, vt, ns, now, offset=session.data.get("offset", 0) + PAGE)
        return
    keys = session.data.get("keys", [])
    if not (number and 1 <= number <= len(keys)):
        _say(msg, _('ابعت رقم الميعاد، أو 0 لمواعيد تانية، أو "خروج".'))
        return
    try:
        choice = services.find_choice(vt, keys[number - 1], ns=ns)
        appt = services.book_choice(session.patient, vt, choice, source=services.BookingSource.WHATSAPP)
    except services.OnlineError:
        _say(msg, _("الميعاد ده لسه متحجز. دي المواعيد الفاضية دلوقتي:"))
        _choose_type(msg, session, vt, ns, now)
        return
    patient = session.patient
    if not patient.messaging_consent:  # she booked on WhatsApp: the booking's messages may follow
        patient.messaging_consent = True
        patient.save()
    _close(session, now)
    from apps.notifications.templating import fmt_date, fmt_time

    _say(msg, _("تمام، اتحجز لـ%(name)s: %(vt)s يوم %(d)s، %(t)s. هتوصلك رسالة التأكيد.")
         % {"name": patient.full_name.split()[0], "vt": vt.name_ar, "d": fmt_date(appt.date),
            "t": fmt_time(appt.start_at)})  # fmt: skip
