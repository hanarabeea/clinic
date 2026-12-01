"""The gynaecology file of a woman who isn't (only) pregnant (docs/plan/15-enhancements.md §3.4): menstrual history,
contraception with the date it has to be changed, cervical screening with its recall date, menopause; and the two
reminders that follow from them, through the outbox.

The dates are filled in from the clinic's rules and stay editable: the doctor's date always wins.
"""

from dataclasses import dataclass
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.timeutils import CAIRO
from apps.patients.models import Gender

from . import services
from .models import CONTRACEPTION_DAYS, Contraception, ObstetricProfile, ObstetricSettings

DUE_SOON_DAYS = 30


def add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February
        return day.replace(year=day.year + years, day=28)


def contraception_until(method: str, started: date | None) -> date | None:
    """When a method has to be changed or repeated, from the day it was started (None for pills, condoms...)."""
    days = CONTRACEPTION_DAYS.get(method)
    if not days or started is None:
        return None
    return started + timedelta(days=days)


def screening_due(org, last_pap: date | None) -> date | None:
    if last_pap is None:
        return None
    return add_years(last_pap, ObstetricSettings.for_org(org).pap_interval_years)


@transaction.atomic
def save_profile(profile: ObstetricProfile, data: dict, *, changed: set) -> ObstetricProfile:
    """Write the gynaecology part of the file. A due date left empty is worked out (or follows a changed start / last
    test); one the doctor typed is kept."""
    for name, value in data.items():
        setattr(profile, name, value)
    method_changed = changed & {"contraception_method", "contraception_started"}
    if (method_changed and "contraception_until" not in changed) or not profile.contraception_until:
        profile.contraception_until = contraception_until(profile.contraception_method, profile.contraception_started)
    if profile.contraception_method in ("", Contraception.NONE):
        profile.contraception_until = None
    if ("last_pap_on" in changed and "screening_due_on" not in changed) or not profile.screening_due_on:
        profile.screening_due_on = screening_due(profile.organization, profile.last_pap_on)
    profile.save()
    return profile


@dataclass
class Reminder:
    kind: str  # contraception / screening
    label: str
    due: date
    state: str  # overdue / soon / later


def reminders(profile: ObstetricProfile | None, on: date | None = None) -> list[Reminder]:
    """What the file is waiting for, for the panel and the band."""
    if profile is None:
        return []
    on = on or services.today()
    out = []

    def state(due):
        if due < on:
            return "overdue"
        return "soon" if (due - on).days <= DUE_SOON_DAYS else "later"

    if profile.contraception_until and profile.contraception_method not in ("", Contraception.NONE):
        out.append(
            Reminder(
                "contraception",
                _("تغيير %(m)s") % {"m": profile.get_contraception_method_display()},
                profile.contraception_until,
                state(profile.contraception_until),
            )
        )
    if profile.screening_due_on:
        due = profile.screening_due_on
        out.append(Reminder("screening", _("مسحة عنق الرحم"), due, state(due)))
    return out


# --- messages ------------------------------------------------------------------------------------------------

REMIND_HOUR = 11


def _at(day):
    from datetime import datetime, time

    return datetime.combine(day, time(REMIND_HOUR, 0), tzinfo=CAIRO)


def notify_due(now=None) -> int:
    """The scheduler's job: a woman whose contraception has to be changed within the clinic's notice gets one message
    about it, and one whose cervical screening is due (that day or overdue). Idempotent per due date: a new date
    (changed, repeated) gets its own message. Returns the number of reminders queued."""
    from apps.notifications import services as outbox
    from apps.notifications.models import Event

    on = timezone.localtime(now or timezone.now(), CAIRO).date()
    queued = 0
    profiles = ObstetricProfile.objects.select_related("patient", "organization").filter(
        patient__is_active=True, patient__gender=Gender.FEMALE
    )
    settings_by_org = {}
    for profile in profiles.filter(contraception_until__isnull=False) | profiles.filter(screening_due_on__isnull=False):
        org = profile.organization
        if not services.enabled(org):
            continue
        ns = settings_by_org.setdefault(org.pk, ObstetricSettings.for_org(org))
        if not ns.reminders_enabled:
            continue
        until = profile.contraception_until
        if (
            until
            and profile.contraception_method not in ("", Contraception.NONE)
            and on <= until <= on + timedelta(days=ns.contraception_remind_days)
        ):
            rows = outbox.enqueue_for_patient(
                org=org, patient=profile.patient, event=Event.CONTRACEPTION_DUE, send_at=_at(on),
                key=f"contra:{profile.pk}:{until:%Y%m%d}",
                context={"method_name": profile.get_contraception_method_display(), "due_date": _fmt(until)},
            )  # fmt: skip
            queued += 1 if rows else 0
        due = profile.screening_due_on
        if due and due <= on and (on - due).days <= 60 and services.active_pregnancy(profile.patient) is None:
            rows = outbox.enqueue_for_patient(
                org=org, patient=profile.patient, event=Event.SCREENING_DUE, send_at=_at(on),
                key=f"pap:{profile.pk}:{due:%Y%m%d}", context={"due_date": _fmt(due)},
            )  # fmt: skip
            queued += 1 if rows else 0
    return queued


def _fmt(day):
    from apps.notifications.templating import fmt_date

    return fmt_date(day)
