"""A child's follow-up: the vaccination schedule with what is done / due / late, the shots and the measurements, the
growth readings against the WHO standards, and the reminders to the parents. The only way to change these records.

The default schedule is Egypt's routine childhood schedule as printed on the Ministry of Health card published by
UNICEF Egypt (2024, "الجدول الزمني لتطعيمات الطفولة" + "جدول التطعيم المدرسي"). The clinic can edit it (Settings →
التطعيمات); a row is switched off, never deleted. The amount is left blank where the card's figure could not be
confirmed (the hepatitis B birth dose).
"""

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from itertools import pairwise

from dateutil.relativedelta import relativedelta
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.arabic import to_western_digits
from apps.core.timeutils import CAIRO

from . import growth
from .models import ChildSettings, GrowthMeasurement, VaccinationRecord, Vaccine

REMIND_HOUR = 11
SOON_DAYS = 14
OPV = "شلل الأطفال (بالفم)"
IPV = "شلل الأطفال (حقن)"
PENTA = "الخماسي"
PENTA_PROTECTS = "الدفتيريا والسعال الديكي والتيتانوس والالتهاب الكبدي ب والمستدمية النزلية (Hib)"
VIT_A = "فيتامين أ"
MMR = "الحصبة والنكاف والحصبة الألمانية (MMR)"
ORAL = "بالفم"
THIGH_R, THIGH_L = "حقن بالعضل بالفخذ اليمين", "حقن بالعضل بالفخذ الشمال"
# (months, name, dose, protects, amount, route, grace days)
DEFAULT_SCHEDULE = [
    (0, "الالتهاب الكبدي الفيروسي ب", "الجرعة الصفرية (أول 24 ساعة)", "الالتهاب الكبدي ب", "", THIGH_R, 1),
    (0, OPV, "الجرعة الصفرية", "شلل الأطفال", "نقطتين", ORAL, 30),
    (0, "الدرن (BCG)", "الجرعة الصفرية", "الدرن (السل)", "0.05 مل", "حقن في الجلد بالكتف الشمال", 30),
    (2, OPV, "الجرعة الأولى", "شلل الأطفال", "نقطتين", ORAL, 30),
    (2, IPV, "الجرعة الأولى", "شلل الأطفال", "0.5 مل", THIGH_R, 30),
    (2, PENTA, "الجرعة الأولى", PENTA_PROTECTS, "0.5 مل", THIGH_L, 30),
    (4, OPV, "الجرعة التانية", "شلل الأطفال", "نقطتين", ORAL, 30),
    (4, IPV, "الجرعة التانية", "شلل الأطفال", "0.5 مل", THIGH_R, 30),
    (4, PENTA, "الجرعة التانية", PENTA_PROTECTS, "0.5 مل", THIGH_L, 30),
    (6, OPV, "الجرعة التالتة", "شلل الأطفال", "نقطتين", ORAL, 30),
    (6, IPV, "الجرعة التالتة", "شلل الأطفال", "0.5 مل", THIGH_R, 30),
    (6, PENTA, "الجرعة التالتة", PENTA_PROTECTS, "0.5 مل", THIGH_L, 30),
    (6, VIT_A, "", "نقص فيتامين أ", "100 ألف وحدة", ORAL, 30),
    (9, OPV, "الجرعة الرابعة", "شلل الأطفال", "نقطتين", ORAL, 30),
    (12, OPV, "جرعة السنة", "شلل الأطفال", "نقطتين", ORAL, 30),
    (12, MMR, "الجرعة الأولى", "الحصبة والنكاف والحصبة الألمانية", "0.5 مل", "حقن تحت الجلد بالدراع اليمين", 30),
    (12, VIT_A, "", "نقص فيتامين أ", "200 ألف وحدة", ORAL, 30),
    (18, OPV, "الجرعة المنشطة", "شلل الأطفال", "نقطتين", ORAL, 30),
    (18, "الثلاثي (DTP)", "الجرعة المنشطة", "الدفتيريا والسعال الديكي والتيتانوس", "0.5 مل", THIGH_L, 30),
    (18, MMR, "الجرعة التانية", "الحصبة والنكاف والحصبة الألمانية", "0.5 مل", "حقن تحت الجلد بالدراع اليمين", 30),
    (18, VIT_A, "", "نقص فيتامين أ", "200 ألف وحدة", ORAL, 30),
    (48, "الالتهاب السحائي", "جرعة المدرسة (4 سنين)", "الالتهاب السحائي", "0.5 مل", "حقن بالعضل بالدراع الشمال", 90),
    (72, "الالتهاب السحائي", "جرعة المدرسة (6 سنين)", "الالتهاب السحائي", "0.5 مل", "حقن بالعضل بالدراع الشمال", 90),
    (84, "الثنائي (DT)", "جرعة المدرسة (7 سنين)", "الدفتيريا والتيتانوس", "0.5 مل", "حقن بالعضل بالدراع الشمال", 90),
    (120, "الثنائي (DT)", "جرعة المدرسة (10 سنين)", "الدفتيريا والتيتانوس", "0.5 مل", "حقن بالعضل بالدراع الشمال", 90),
    (144, "الالتهاب السحائي", "جرعة المدرسة (12 سنة)", "الالتهاب السحائي", "0.5 مل", "حقن بالعضل بالدراع الشمال", 90),
    (180, "الالتهاب السحائي", "جرعة المدرسة (15 سنة)", "الالتهاب السحائي", "0.5 مل", "حقن بالعضل بالدراع الشمال", 90),
]


class ChildError(Exception):
    """A refused change, with a message for the screen."""


def today() -> date:
    return timezone.localtime(timezone.now(), CAIRO).date()


def ensure_vaccines(org) -> None:
    """Seed the Ministry of Health schedule the first time (never again once the clinic has any row)."""
    if Vaccine.objects.filter(organization=org).exists():
        return
    rows = []
    for i, (m, name, dose, protects, amount, route, grace) in enumerate(DEFAULT_SCHEDULE):
        v = Vaccine(
            organization=org, due_months=m, name=name, dose=dose, protects=protects, amount=amount, route=route,
            grace_days=grace, order=i,
        )  # fmt: skip
        rows.append(v)
    Vaccine.objects.bulk_create(rows)


def applies_to(patient, child_settings=None) -> bool:
    """A child the clinic follows: a known birth date, younger than the clinic's limit."""
    if not patient.date_of_birth or not patient.is_active:
        return False
    ns = child_settings or ChildSettings.for_org(patient.organization)
    return patient.date_of_birth > today() - relativedelta(years=ns.follow_until_years)


def age_label(months: int) -> str:
    if months == 0:
        return _("عند الولادة")
    if months < 24 and months != 12 and months != 18:
        if months == 1:
            return _("شهر")
        if months == 2:
            return _("شهرين")
        if months <= 10:
            return _("%(n)s شهور") % {"n": months}
        return _("%(n)s شهر") % {"n": months}
    if months == 12:
        return _("سنة")
    if months == 18:
        return _("سنة ونص")
    years, rest = divmod(months, 12)
    if rest:
        return _("%(y)s سنة و%(m)s شهور") % {"y": years, "m": rest}
    if years == 2:
        return _("سنتين")
    return _("%(n)s سنين") % {"n": years} if years <= 10 else _("%(n)s سنة") % {"n": years}


def child_age(born: date, on: date | None = None) -> str:
    """ "3 شهور و12 يوم" / "سنة و4 شهور" / "5 سنين"."""
    on = on or today()
    d = relativedelta(on, born)
    if d.years == 0 and d.months == 0:
        return _("%(n)s يوم") % {"n": d.days}
    if d.years == 0:
        return _("%(m)s شهور و%(d)s يوم") % {"m": d.months, "d": d.days} if d.days else age_label(d.months)
    if d.years < 5 and d.months:
        return _("%(y)s و%(m)s شهور") % {"y": age_label(d.years * 12), "m": d.months}
    return age_label(d.years * 12)


# --- the vaccination schedule -------------------------------------------------------------------------------------


@dataclass
class Dose:
    vaccine: Vaccine
    due_on: date
    status: str  # done / overdue / due / soon / upcoming
    record: VaccinationRecord | None = None

    @property
    def status_label(self) -> str:
        return {
            "done": _("اتاخد"), "overdue": _("متأخر"), "due": _("ميعاده دلوقتي"), "soon": _("قرّب"),
            "upcoming": _("لسه"),
        }[self.status]  # fmt: skip


@dataclass
class AgeGroup:
    months: int
    label: str
    due_on: date
    doses: list = field(default_factory=list)

    @property
    def status(self) -> str:
        order = ("overdue", "due", "soon", "upcoming", "done")
        return min((d.status for d in self.doses), key=order.index) if self.doses else "done"


@dataclass
class Schedule:
    groups: list
    extra: list  # shots that are not in the clinic's schedule

    @property
    def overdue(self) -> list:
        return [d for g in self.groups for d in g.doses if d.status == "overdue"]

    @property
    def near(self) -> list:
        """What is done or due, and the next two ages still ahead (the rest is folded away on screen)."""
        ahead = [i for i, g in enumerate(self.groups) if g.status == "upcoming"]
        cut = ahead[1] + 1 if len(ahead) > 1 else len(self.groups)
        return self.groups[:cut]

    @property
    def later(self) -> list:
        return self.groups[len(self.near) :]

    @property
    def next_group(self):
        return next((g for g in self.groups if g.status in ("overdue", "due", "soon", "upcoming")), None)


def _dose_status(due: date, grace: int, on: date) -> str:
    if on > due + timedelta(days=grace):
        return "overdue"
    if on >= due:
        return "due"
    if on >= due - timedelta(days=SOON_DAYS):
        return "soon"
    return "upcoming"


def schedule_for(patient, *, on=None, vaccines=None, records=None) -> Schedule:
    """Every dose of the clinic's schedule for this child, grouped by age, with its state."""
    on = on or today()
    born = patient.date_of_birth
    if vaccines is None:
        ensure_vaccines(patient.organization)
        vaccines = list(Vaccine.objects.filter(organization=patient.organization, is_active=True))
    if records is None:
        records = list(VaccinationRecord.objects.filter(patient=patient, is_removed=False))
    by_vaccine = {}
    for r in sorted(records, key=lambda r: (r.given_on, r.pk)):
        if r.vaccine_id:
            by_vaccine.setdefault(r.vaccine_id, r)
    used = {r.pk for r in by_vaccine.values()}
    groups: dict[int, AgeGroup] = {}
    for v in sorted(vaccines, key=lambda v: (v.due_months, v.order, v.pk)):
        due = born + relativedelta(months=v.due_months)
        rec = by_vaccine.get(v.pk)
        status = "done" if rec else _dose_status(due, v.grace_days, on)
        group = groups.setdefault(v.due_months, AgeGroup(v.due_months, age_label(v.due_months), due))
        group.doses.append(Dose(v, due, status, rec))
    extra = [r for r in records if r.pk not in used]
    return Schedule(groups=list(groups.values()), extra=sorted(extra, key=lambda r: r.given_on))


def _clean_day(value, born) -> date:
    if not value:
        raise ChildError(_("اكتب اليوم."))
    if isinstance(value, str):
        try:
            value = date.fromisoformat(to_western_digits(value).strip())
        except ValueError as e:
            raise ChildError(_("اكتب التاريخ صح.")) from e
    if value > today():
        raise ChildError(_("اليوم ده لسه ماجاش."))
    if born and value < born:
        raise ChildError(_("اليوم ده قبل الولادة."))
    return value


@transaction.atomic
def record_vaccination(patient, *, by, given_on, vaccine=None, name="", place=VaccinationRecord.Place.HEALTH_OFFICE,
                       lot="", notes="") -> VaccinationRecord:  # fmt: skip
    """A shot she got: a dose of the schedule (once), or an extra vaccine by name."""
    if vaccine is not None and vaccine.organization_id != patient.organization_id:
        raise ChildError(_("التطعيم ده مش في جدول العيادة."))
    name = (name or "").strip()[:120]
    if vaccine is None and not name:
        raise ChildError(_("اختار التطعيم أو اكتب اسمه."))
    if place not in VaccinationRecord.Place.values:
        raise ChildError(_("اختار المكان."))
    given_on = _clean_day(given_on, patient.date_of_birth)
    if vaccine is not None:
        live = VaccinationRecord.objects.select_for_update().filter(patient=patient, vaccine=vaccine, is_removed=False)
        if live.exists():
            raise ChildError(_("الجرعة دي متسجلة قبل كده."))
    rec = VaccinationRecord(
        organization=patient.organization, patient=patient, vaccine=vaccine,
        name=name or f"{vaccine.name} {vaccine.dose}".strip(), given_on=given_on, place=place,
        lot=(lot or "").strip()[:40], notes=(notes or "").strip()[:200], recorded_by=by,
    )  # fmt: skip
    rec._history_user = by
    rec.save()
    return rec


@transaction.atomic
def remove_vaccination(rec, *, by) -> None:
    rec = VaccinationRecord.objects.select_for_update().get(pk=rec.pk)
    if rec.is_removed:
        return
    rec.is_removed, rec.removed_at, rec.removed_by = True, timezone.now(), by
    rec._history_user = by
    rec.save(update_fields=["is_removed", "removed_at", "removed_by", "updated_at"])


# --- growth ----------------------------------------------------------------------------------------------------------


def _decimal(value, label):
    if value in (None, ""):
        return None
    try:
        return Decimal(to_western_digits(str(value)).strip().replace(",", "."))
    except InvalidOperation as e:
        raise ChildError(_("اكتب %(what)s رقم.") % {"what": label}) from e


@transaction.atomic
def add_measurement(patient, *, by, measured_on, weight_kg=None, length_cm=None, head_cm=None, notes=""):
    m = GrowthMeasurement(
        organization=patient.organization, patient=patient, recorded_by=by,
        measured_on=_clean_day(measured_on, patient.date_of_birth),
        weight_kg=_decimal(weight_kg, _("الوزن")), length_cm=_decimal(length_cm, _("الطول")),
        head_cm=_decimal(head_cm, _("محيط الرأس")), notes=(notes or "").strip()[:200],
    )  # fmt: skip
    if m.weight_kg is None and m.length_cm is None and m.head_cm is None:
        raise ChildError(_("اكتب الوزن أو الطول أو محيط الرأس."))
    from django.core.exceptions import ValidationError

    try:
        m.full_clean(exclude=["organization", "patient", "recorded_by", "removed_by"])
    except ValidationError as e:
        raise ChildError(" ".join(msg for msgs in e.message_dict.values() for msg in msgs)) from e
    m._history_user = by
    m.save()
    return m


@transaction.atomic
def remove_measurement(m, *, by) -> None:
    m = GrowthMeasurement.objects.select_for_update().get(pk=m.pk)
    if m.is_removed:
        return
    m.is_removed, m.removed_at, m.removed_by = True, timezone.now(), by
    m._history_user = by
    m.save(update_fields=["is_removed", "removed_at", "removed_by", "updated_at"])


SOURCES = {"measure": _("قياس"), "visit": _("قياسات الزيارة"), "birth": _("وزن الولادة")}


def readings(patient) -> list:
    """Every weight / length / head circumference on record, oldest first, each read against the WHO standards:
    the child's own measurements, the weight / height taken at her visits, and her birth weight."""
    born, sex = patient.date_of_birth, patient.gender
    if not born:
        return []
    raw = []  # (indicator, day, value, source, measurement pk)
    for m in GrowthMeasurement.objects.filter(patient=patient, is_removed=False):
        for indicator, value in (("weight", m.weight_kg), ("length", m.length_cm), ("head", m.head_cm)):
            if value is not None:
                raw.append((indicator, m.measured_on, float(value), "measure", m.pk))
    from apps.clinical.models import Vitals

    for v in Vitals.objects.filter(visit__patient=patient).select_related("visit"):
        day = timezone.localtime(v.visit.started_at or v.recorded_at, CAIRO).date()
        if v.weight_kg:
            raw.append(("weight", day, float(v.weight_kg), "visit", None))
        if v.height_cm:
            raw.append(("length", day, float(v.height_cm), "visit", None))
    baby = _newborn(patient)
    if baby is not None and baby.weight_g and baby.born_at:
        raw.append(("weight", timezone.localtime(baby.born_at, CAIRO).date(), baby.weight_g / 1000, "birth", None))
    raw.sort(key=lambda r: (r[1], r[0]))
    seen = set()
    out = []
    for indicator, day, value, source, ref in raw:
        if (indicator, day, round(value, 3)) in seen:  # the same reading written twice (visit + measurement)
            continue
        seen.add((indicator, day, round(value, 3)))
        r = growth.assess(indicator, sex, born, day, value, source=str(SOURCES[source]))
        r.ref = ref
        out.append(r)
    weights = [r for r in out if r.indicator == "weight" and r.z is not None]
    for prev, cur in pairwise(weights):
        if prev.z - cur.z > growth.FALTERING_Z_DROP and not cur.flag:
            cur.flag, cur.note = "warn", _("الوزن نزل عن منحناه (عدّى خطين)")
    return out


def _newborn(patient):
    from apps.theatre.models import Newborn

    return Newborn.objects.filter(patient=patient, is_removed=False).first()


@dataclass
class TableRow:
    on: date
    source: str
    ref: int | None
    cells: dict  # indicator → Reading

    @property
    def weight(self):
        return self.cells.get("weight")

    @property
    def length(self):
        return self.cells.get("length")

    @property
    def head(self):
        return self.cells.get("head")


def table(rows) -> list:
    """The readings as one line per day and source, newest first (the text view of the charts)."""
    lines: dict = {}
    for r in rows:
        key = (r.on, r.source, r.ref)
        lines.setdefault(key, TableRow(r.on, r.source, r.ref, {}))
        lines[key].cells[r.indicator] = r
    return sorted(lines.values(), key=lambda t: (t.on, t.ref or 0), reverse=True)


def charts(patient, rows=None) -> list:
    """Weight, length and head circumference for age with the WHO percentile lines (birth to 5 years)."""
    from apps.obstetrics.charts import Point, build

    rows = readings(patient) if rows is None else rows
    sex = patient.gender
    out = []
    for indicator, (title, unit) in growth.INDICATORS.items():
        series = [r for r in rows if r.indicator == indicator and r.z is not None]
        if not series:
            continue
        last = max(r.months for r in series)
        end = min(growth.MAX_MONTHS, max(6, math.ceil(last) + (2 if last < 12 else 6)))
        ref = growth.reference(indicator, sex, 0, end)
        band = [(m, lo, hi) for (m, lo), (_m, hi) in zip(ref["3"], ref["97"], strict=True)]
        curves = [(label, ref[label]) for label in ("15", "50", "85")]
        points = [
            Point(r.months, r.value, _("%(v)s %(u)s، %(age)s، النسبة المئوية %(c)s") % {
                "v": _num(r.value), "u": unit, "age": child_age(patient.date_of_birth, r.on), "c": r.centile_label,
            } + (f" ({r.note})" if r.note else ""), bool(r.flag))
            for r in series
        ]  # fmt: skip
        step = 1 if end <= 12 else 3 if end <= 24 else 6
        chart = build(indicator, title, unit, points, x_range=(0, end), band=band, x_step=step,
                      band_label=_("من 3 لـ 97 في المية (منظمة الصحة العالمية)"), curves=curves,
                      x_label=lambda m: str(m), note=_("بالشهور"))  # fmt: skip
        if chart:
            out.append(chart)
    return out


def _num(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".") if v % 1 else f"{v:.0f}"


# --- the child's file in one read -------------------------------------------------------------------------------


@dataclass
class ChildFile:
    patient: object
    age: str
    schedule: Schedule
    readings: list
    latest: dict  # indicator → Reading
    flags: list
    table: list


def child_file(patient) -> ChildFile:
    rows = readings(patient)
    latest = {}
    for r in rows:
        latest[r.indicator] = r
    flags = [r for r in latest.values() if r.flag]
    return ChildFile(
        patient=patient, age=child_age(patient.date_of_birth), schedule=schedule_for(patient), readings=rows,
        latest=latest, flags=flags, table=table(rows),
    )  # fmt: skip


# --- reminders ------------------------------------------------------------------------------------------------------


def _at(day):
    return datetime.combine(day, time(REMIND_HOUR, 0), tzinfo=CAIRO)


def notify_due(now=None) -> int:
    """The scheduler's job: the parents of a child whose next vaccines fall within the clinic's notice get one message
    per age (`vacc:<patient>:<months>`), until the doses are written or the grace period ends."""
    from apps.notifications import services as outbox
    from apps.notifications.models import Event
    from apps.notifications.templating import fmt_date
    from apps.patients.models import Patient

    on = timezone.localtime(now or timezone.now(), CAIRO).date()
    queued = 0
    settings_by_org, vaccines_by_org = {}, {}
    oldest = on - relativedelta(years=18)
    children = (
        Patient.objects.filter(is_active=True, date_of_birth__gt=oldest)
        .select_related("organization")
        .prefetch_related("vaccinations")
    )
    for child in children:
        org = child.organization
        ns = settings_by_org.get(org.pk) or settings_by_org.setdefault(org.pk, ChildSettings.for_org(org))
        if not ns.reminders_enabled or not applies_to(child, ns):
            continue
        if org.pk not in vaccines_by_org:
            ensure_vaccines(org)
            vaccines_by_org[org.pk] = list(Vaccine.objects.filter(organization=org, is_active=True))
        records = [r for r in child.vaccinations.all() if not r.is_removed]
        schedule = schedule_for(child, on=on, vaccines=vaccines_by_org[org.pk], records=records)
        for group in schedule.groups:
            missing = [d for d in group.doses if d.status != "done"]
            if not missing:
                continue
            grace = max(d.vaccine.grace_days for d in missing)
            if not group.due_on - timedelta(days=ns.remind_days_before) <= on <= group.due_on + timedelta(days=grace):
                continue
            names = "، ".join(dict.fromkeys(d.vaccine.name for d in missing))
            rows = outbox.enqueue_for_patient(
                org=org, patient=child, event=Event.VACCINE_DUE, send_at=_at(max(on, group.due_on - timedelta(
                    days=ns.remind_days_before))), key=f"vacc:{child.pk}:{group.months}",
                context={"vaccines": names, "due_date": fmt_date(group.due_on)},
            )  # fmt: skip
            queued += 1 if rows else 0
    return queued


def overdue_children(org, *, on=None, limit=300) -> list:
    """Children of the clinic with a dose of the schedule overdue (the recall list): [(patient, [Dose])]."""
    from apps.patients.models import Patient

    on = on or today()
    ns = ChildSettings.for_org(org)
    ensure_vaccines(org)
    vaccines = list(Vaccine.objects.filter(organization=org, is_active=True))
    oldest = on - relativedelta(years=ns.follow_until_years)
    out = []
    kids = (
        Patient.objects.for_org(org)
        .filter(is_active=True, date_of_birth__gt=oldest)
        .order_by("date_of_birth")
        .prefetch_related("vaccinations")
    )
    for child in kids:
        records = [r for r in child.vaccinations.all() if not r.is_removed]
        late = schedule_for(child, on=on, vaccines=vaccines, records=records).overdue
        if late:
            out.append((child, late))
        if len(out) >= limit:
            break
    return out
