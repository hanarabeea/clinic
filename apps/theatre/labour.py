"""The labour record (plan 15 §3.6): observations of a woman in labour, read the way a partograph reads them, and the
delivery summary.

Reference: the WHO modified partograph (WHO, 2000; also the Egyptian MOHP training material): the active phase starts
at 4 cm; the **alert line** runs from the first active-phase dilation at 1 cm an hour, and the **action line** runs
4 hours to its right. A dilation to the right of (below) the alert line means slow progress; past the action line,
the doctor decides. The values below are the usual teaching thresholds. **A doctor should review them before
go-live**; change them here, never in a template.

Only `start`, `record`, `remove`, `set_membranes` and `close` change anything. Nothing derived is stored.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.arabic import to_western_digits
from apps.core.timeutils import CAIRO

from .models import (
    LabourMode,
    LabourObservation,
    LabourRecord,
    Liquor,
    Newborn,
    OperationStatus,
    Perineum,
)

ACTIVE_FROM_CM = 4
ALERT_CM_PER_HOUR = 1
ACTION_AFTER_HOURS = 4

FHR_LOW, FHR_HIGH = 110, 160
PULSE_HIGH, PULSE_VERY_HIGH, PULSE_LOW = 100, 120, 50
BP_HIGH, BP_VERY_HIGH = (140, 90), (160, 110)
FEVER = Decimal("38.0")
TACHYSYSTOLE = 5  # more than 5 contractions in 10 minutes
SECOND_STAGE_HOURS = {True: 3, False: 2}  # first baby / she gave birth before
THIRD_STAGE_MINUTES = 30
PPH_ML, SEVERE_PPH_ML = 500, 1000

# how often each value is looked at; after full dilation the fetal heart is heard more often
EVERY = {
    "fetal_heart_rate": timedelta(minutes=30),
    "contractions_per_10": timedelta(minutes=30),
    "pulse": timedelta(minutes=30),
    "dilation_cm": timedelta(hours=4),
    "bp_systolic": timedelta(hours=4),
    "temperature_c": timedelta(hours=2),
}
FHR_EVERY_SECOND_STAGE = timedelta(minutes=15)
DUE_LABELS = {
    "fetal_heart_rate": _("نبض الجنين"),
    "contractions_per_10": _("الانقباضات"),
    "pulse": _("نبض الأم"),
    "dilation_cm": _("الكشف المهبلي"),
    "bp_systolic": _("الضغط"),
    "temperature_c": _("الحرارة"),
}

INT_FIELDS = (
    "dilation_cm", "descent_fifths", "contractions_per_10", "contraction_seconds", "fetal_heart_rate", "moulding",
    "pulse", "bp_systolic", "bp_diastolic",
)  # fmt: skip
TEXT_FIELDS = ("oxytocin", "drugs", "note")
VALUE_FIELDS = (*INT_FIELDS, "temperature_c", "liquor", *TEXT_FIELDS)
OPEN_FOR_LABOUR = (OperationStatus.SCHEDULED, OperationStatus.ADMITTED, OperationStatus.IN_THEATRE)


class LabourError(Exception):
    """A refused change, with a message for the screen."""


# --- changes -----------------------------------------------------------------------------------------------------


@transaction.atomic
def start(op, *, by, at=None) -> LabourRecord:
    """Open the labour record of a delivery (once: a second press returns the same record)."""
    from .models import Operation

    op = Operation.objects.select_for_update(of=("self",)).select_related("procedure").get(pk=op.pk)
    existing = LabourRecord.objects.filter(operation=op).first()
    if existing:
        return existing
    if not op.is_delivery:
        raise LabourError(_("متابعة الولادة للولادات بس."))
    if op.status not in OPEN_FOR_LABOUR:
        raise LabourError(_("العملية دي مش مفتوحة."))
    at = at or timezone.now()
    if at > timezone.now() + timedelta(minutes=5):
        raise LabourError(_("الوقت ده لسه ماجاش."))
    rec = LabourRecord(organization=op.organization, operation=op, started_at=at, started_by=by)
    rec._history_user = by
    rec.save()
    return rec


def _open(rec) -> LabourRecord:
    """The record as it is in the database now, locked (the caller's copy may be older than its closing)."""
    rec = LabourRecord.objects.select_for_update().get(pk=rec.pk)
    if not rec.is_open:
        raise LabourError(_("متابعة الولادة دي اتقفلت."))
    return rec


def _clean_int(name, value):
    if value in (None, ""):
        return None
    try:
        return int(to_western_digits(str(value)).strip())
    except ValueError as e:
        label = LabourObservation._meta.get_field(name).verbose_name
        raise LabourError(_("اكتب %(field)s رقم.") % {"field": label}) from e


def _clean_time(rec, at):
    now = timezone.now()
    at = at or now
    if at > now + timedelta(minutes=5):
        raise LabourError(_("الوقت ده لسه ماجاش."))
    if at < rec.started_at - timedelta(hours=1):
        raise LabourError(_("الوقت ده قبل بداية المتابعة."))
    return at


@transaction.atomic
def record(rec, *, by, at=None, **values) -> LabourObservation:
    """Write one observation. Any of the values may be left out, not all of them."""
    rec = _open(rec)
    unknown = set(values) - set(VALUE_FIELDS)
    if unknown:
        raise LabourError(f"unknown fields: {sorted(unknown)}")
    obs = LabourObservation(organization=rec.organization, record=rec, at=_clean_time(rec, at), recorded_by=by)
    for name in INT_FIELDS:
        setattr(obs, name, _clean_int(name, values.get(name)))
    temp = values.get("temperature_c")
    if temp not in (None, ""):
        try:
            obs.temperature_c = Decimal(to_western_digits(str(temp)).strip())
        except InvalidOperation as e:
            raise LabourError(_("اكتب الحرارة رقم.")) from e
    liquor = values.get("liquor") or ""
    if liquor and liquor not in Liquor.values:
        raise LabourError(_("اختار حالة المية من القايمة."))
    obs.liquor = liquor
    for name in TEXT_FIELDS:
        setattr(obs, name, (values.get(name) or "").strip()[: LabourObservation._meta.get_field(name).max_length])
    if not any(getattr(obs, f) not in (None, "") for f in VALUE_FIELDS):
        raise LabourError(_("اكتب قراءة واحدة على الأقل."))
    if (obs.bp_systolic is None) != (obs.bp_diastolic is None):
        raise LabourError(_("اكتب رقمين الضغط الاتنين."))
    if obs.bp_systolic is not None and obs.bp_systolic <= obs.bp_diastolic:
        raise LabourError(_("الضغط الانقباضي لازم يكون أعلى من الانبساطي."))
    last = _last_dilation(rec, before=obs.at)
    if obs.dilation_cm is not None and last is not None and obs.dilation_cm < last.dilation_cm:
        raise LabourError(_("الفتح أقل من القراءة اللي قبلها (%(cm)s سم): راجع الرقم.") % {"cm": last.dilation_cm})
    try:
        obs.full_clean(exclude=["organization", "record", "recorded_by", "removed_by"])
    except ValidationError as e:
        raise LabourError(" ".join(m for msgs in e.message_dict.values() for m in msgs)) from e
    obs._history_user = by
    obs.save()
    if obs.liquor and obs.liquor != Liquor.INTACT and rec.membranes_ruptured_at is None:
        rec.membranes_ruptured_at = obs.at  # the waters are seen: they broke at the latest now
        rec._history_user = by
        rec.save(update_fields=["membranes_ruptured_at", "updated_at"])
    return obs


def _last_dilation(rec, *, before):
    shown = rec.observations.filter(is_removed=False, dilation_cm__isnull=False, at__lte=before)
    return shown.order_by("-at", "-id").first()


@transaction.atomic
def remove(obs, *, by) -> None:
    """Take back an observation written by mistake (kept, out of every reading)."""
    _open(obs.record)
    obs = LabourObservation.objects.select_for_update().get(pk=obs.pk)
    if obs.is_removed:
        return
    obs.is_removed, obs.removed_at, obs.removed_by = True, timezone.now(), by
    obs._history_user = by
    obs.save(update_fields=["is_removed", "removed_at", "removed_by", "updated_at"])


@transaction.atomic
def set_membranes(rec, *, at, by) -> LabourRecord:
    rec = _open(rec)
    rec.membranes_ruptured_at = _clean_time(rec, at)
    rec._history_user = by
    rec.save(update_fields=["membranes_ruptured_at", "updated_at"])
    return rec


@transaction.atomic
def close(
    rec, *, by, delivery_mode, full_dilation_at=None, placenta_at=None, placenta_complete=None,
    oxytocin_third_stage=None, blood_loss_ml=None, perineum="", summary_notes="",
) -> LabourRecord:  # fmt: skip
    """The delivery summary: how she delivered, the third stage, blood loss, the perineum. Needs the baby first (the
    newborn tab): the birth time is the first baby's. Closing fixes the record."""
    rec = _open(rec)
    if delivery_mode not in LabourMode.values:
        raise LabourError(_("اختار طريقة الولادة."))
    if perineum and perineum not in Perineum.values:
        raise LabourError(_("اختار حالة العجان من القايمة."))
    babies = _babies(rec)
    if not babies:
        raise LabourError(_("سجّل المولود الأول في تاب المولود، وبعدين اقفل متابعة الولادة."))
    birth = babies[0].born_at
    now = timezone.now()
    for when, label in ((full_dilation_at, _("الفتح الكامل")), (placenta_at, _("نزول المشيمة"))):
        if when and when > now + timedelta(minutes=5):
            raise LabourError(_("وقت %(what)s لسه ماجاش.") % {"what": label})
    if full_dilation_at and full_dilation_at > birth:
        raise LabourError(_("الفتح الكامل لازم يكون قبل الولادة."))
    if placenta_at and placenta_at < birth:
        raise LabourError(_("المشيمة بتنزل بعد المولود."))
    blood = None
    if blood_loss_ml not in (None, ""):
        try:
            blood = int(to_western_digits(str(blood_loss_ml)).strip())
        except ValueError as e:
            raise LabourError(_("اكتب الدم المفقود رقم.")) from e
        if not 0 <= blood <= 10000:
            raise LabourError(_("الدم المفقود مش منطقي."))
    rec.delivery_mode, rec.perineum = delivery_mode, perineum or ""
    rec.full_dilation_at = full_dilation_at
    rec.placenta_at, rec.placenta_complete = placenta_at, placenta_complete
    rec.oxytocin_third_stage = oxytocin_third_stage
    rec.blood_loss_ml, rec.summary_notes = blood, (summary_notes or "").strip()
    rec.closed_at, rec.closed_by = now, by
    rec._history_user = by
    rec.save()
    return rec


@transaction.atomic
def reopen(rec, *, by) -> LabourRecord:
    """Open a closed summary again to correct it, only while the birth is not yet written to the pregnancy file."""
    rec = LabourRecord.objects.select_for_update().select_related("operation").get(pk=rec.pk)
    if rec.is_open:
        return rec
    if rec.operation.delivery_closed:
        raise LabourError(_("الولادة اتسجلت في ملف الحمل خلاص."))
    rec.closed_at, rec.closed_by = None, None
    rec._history_user = by
    rec.save(update_fields=["closed_at", "closed_by", "updated_at"])
    return rec


def _babies(rec) -> list[Newborn]:
    return list(Newborn.objects.filter(operation_id=rec.operation_id, is_removed=False).order_by("born_at", "order"))


def outcome_detail(rec) -> str:
    """What the pregnancy history row says about this birth (only when it was not an ordinary vaginal birth)."""
    if rec is None or rec.is_open:
        return ""
    parts = []
    if rec.delivery_mode in (LabourMode.VACUUM, LabourMode.FORCEPS, LabourMode.BREECH):
        parts.append(rec.get_delivery_mode_display())
    if rec.blood_loss_ml and rec.blood_loss_ml >= PPH_ML:
        parts.append(_("نزيف بعد الولادة %(ml)s مل") % {"ml": rec.blood_loss_ml})
    if rec.perineum in (Perineum.THIRD, Perineum.FOURTH):
        parts.append(rec.get_perineum_display())
    return "، ".join(parts)


# --- reading it ----------------------------------------------------------------------------------------------------


@dataclass
class Flag:
    level: str  # "danger" / "warn"
    text: str
    at: object = None


@dataclass
class LabourView:
    record: LabourRecord
    observations: list
    active_start: object = None  # the first observation at 4 cm or more
    full_dilation: object = None
    birth: object = None
    flags: list = field(default_factory=list)
    due: list = field(default_factory=list)  # [(label, minutes late)]
    stages: list = field(default_factory=list)  # [(label, "3 س 20 د", flagged)]
    progress: str = ""  # "on" / "alert" / "action" / ""
    babies: list = field(default_factory=list)

    @property
    def danger(self) -> int:
        return sum(1 for f in self.flags if f.level == "danger")

    @property
    def latest_dilation(self):
        return next((o.dilation_cm for o in reversed(self.observations) if o.dilation_cm is not None), None)


def hours_between(a, b) -> float:
    return (b - a).total_seconds() / 3600


def alert_cm(active_start, at) -> float:
    """Where the alert line is at `at` (cm), from the first active-phase reading."""
    return active_start.dilation_cm + ALERT_CM_PER_HOUR * hours_between(active_start.at, at)


def action_cm(active_start, at) -> float:
    return alert_cm(active_start, at) - ALERT_CM_PER_HOUR * ACTION_AFTER_HOURS


def _clock(dt) -> str:
    return timezone.localtime(dt, CAIRO).strftime("%I:%M %p").lstrip("0")


def _duration(delta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    hours, minutes = divmod(minutes, 60)
    if hours:
        return _("%(h)s س %(m)s د") % {"h": hours, "m": minutes}
    return _("%(m)s دقيقة") % {"m": minutes}


def first_baby(rec) -> bool | None:
    """True when she never gave birth before (from her obstetric history: births before this pregnancy)."""
    from apps.obstetrics import services as obstetrics

    try:
        return obstetrics.gpal(rec.operation.patient).para == 0
    except Exception:  # the history is only used to pick a threshold
        return None


def view(rec, *, now=None) -> LabourView:
    now = now or timezone.now()
    obs = list(rec.observations.filter(is_removed=False).select_related("recorded_by").order_by("at", "id"))
    v = LabourView(record=rec, observations=obs, babies=_babies(rec))
    dil = [o for o in obs if o.dilation_cm is not None]
    v.active_start = next((o for o in dil if o.dilation_cm >= ACTIVE_FROM_CM), None)
    full = next((o for o in dil if o.dilation_cm >= 10), None)
    v.full_dilation = rec.full_dilation_at or (full.at if full else None)
    v.birth = v.babies[0].born_at if v.babies else None

    # progress against the lines (the latest cervical examination decides)
    if v.active_start and dil:
        last = dil[-1]
        if last.dilation_cm < 10 and last.at > v.active_start.at:
            if last.dilation_cm < action_cm(v.active_start, last.at):
                v.progress = "action"
            elif last.dilation_cm < alert_cm(v.active_start, last.at):
                v.progress = "alert"
            else:
                v.progress = "on"
        elif last.dilation_cm >= 10 or last.at == v.active_start.at:
            v.progress = "on"
        if rec.is_open and not v.birth and dil[-1].dilation_cm < 10:
            if v.progress == "action":
                v.flags.append(Flag("danger", _("الفتح عدّى خط الإجراء: لازم قرار من الدكتور."), last.at))
            elif v.progress == "alert":
                v.flags.append(Flag("warn", _("الفتح أبطأ من خط التنبيه (أقل من 1 سم في الساعة)."), last.at))

    # every reading against its thresholds (latest first is what the screen lists)
    for o in obs:
        if o.fetal_heart_rate is not None and not FHR_LOW <= o.fetal_heart_rate <= FHR_HIGH:
            v.flags.append(Flag("danger", _("نبض الجنين %(n)s (المعدل 110 - 160)") % {"n": o.fetal_heart_rate}, o.at))
        if o.bp_systolic is not None:
            bp = {"s": o.bp_systolic, "d": o.bp_diastolic}
            if o.bp_systolic >= BP_VERY_HIGH[0] or o.bp_diastolic >= BP_VERY_HIGH[1]:
                v.flags.append(Flag("danger", _("ضغط عالي جدًا %(s)s/%(d)s") % bp, o.at))
            elif o.bp_systolic >= BP_HIGH[0] or o.bp_diastolic >= BP_HIGH[1]:
                v.flags.append(Flag("warn", _("ضغط عالي %(s)s/%(d)s") % bp, o.at))
        if o.pulse is not None:
            if o.pulse > PULSE_VERY_HIGH or o.pulse < PULSE_LOW:
                v.flags.append(Flag("danger", _("نبض الأم %(n)s") % {"n": o.pulse}, o.at))
            elif o.pulse > PULSE_HIGH:
                v.flags.append(Flag("warn", _("نبض الأم سريع %(n)s") % {"n": o.pulse}, o.at))
        if o.temperature_c is not None and o.temperature_c >= FEVER:
            v.flags.append(Flag("warn", _("حرارة %(t)s") % {"t": o.temperature_c}, o.at))
        if o.liquor == Liquor.MECONIUM:
            v.flags.append(Flag("warn", _("المية فيها عقي"), o.at))
        elif o.liquor == Liquor.BLOOD:
            v.flags.append(Flag("danger", _("المية فيها دم"), o.at))
        if o.moulding == 3:
            v.flags.append(Flag("danger", _("تراكب عظام الرأس +++"), o.at))
        if o.contractions_per_10 is not None and o.contractions_per_10 > TACHYSYSTOLE:
            v.flags.append(Flag("warn", _("انقباضات كتير: %(n)s في 10 دقايق") % {"n": o.contractions_per_10}, o.at))
    v.flags.sort(key=lambda f: (f.level != "danger", -(f.at.timestamp() if f.at else 0)))

    # what is due (only while she is still in labour)
    if rec.is_open and not v.birth:
        for name, every in EVERY.items():
            if name == "fetal_heart_rate" and v.full_dilation:
                every = FHR_EVERY_SECOND_STAGE
            last = next((o.at for o in reversed(obs) if getattr(o, name) is not None), None)
            since = last or rec.started_at
            late = now - since - every
            if late > timedelta(0):
                v.due.append((DUE_LABELS[name], int(late.total_seconds() // 60)))

    # the stages
    if v.active_start and v.full_dilation:
        v.stages.append((_("المرحلة الأولى (من 4 سم)"), _duration(v.full_dilation - v.active_start.at), False))
    if v.full_dilation and v.birth:
        second = v.birth - v.full_dilation
        nulli = first_baby(rec)
        limit = timedelta(hours=SECOND_STAGE_HOURS[bool(nulli)])
        v.stages.append((_("المرحلة التانية"), _duration(second), second > limit))
    if v.birth and rec.placenta_at:
        third = rec.placenta_at - v.birth
        v.stages.append((_("المرحلة التالتة"), _duration(third), third > timedelta(minutes=THIRD_STAGE_MINUTES)))
    if rec.blood_loss_ml is not None and rec.blood_loss_ml >= PPH_ML:
        level = "danger" if rec.blood_loss_ml >= SEVERE_PPH_ML else "warn"
        v.flags.insert(0, Flag(level, _("نزيف بعد الولادة: %(ml)s مل") % {"ml": rec.blood_loss_ml}, rec.closed_at))
    return v


def open_records(org):
    """Women in labour now (the theatre board's "في الولادة" list)."""
    return list(
        LabourRecord.objects.for_org(org)
        .filter(closed_at__isnull=True, operation__status__in=OPEN_FOR_LABOUR)
        .select_related("operation__patient", "operation__room")
        .order_by("started_at")
    )


# --- the charts ----------------------------------------------------------------------------------------------------

PW, PH = 640, 280
PL, PR, PT, PB = 34, 12, 12, 26


def _n(v) -> str:
    return f"{v:.1f}"  # straight into the SVG, never through the template's (Arabic) number formatting


@dataclass
class Partograph:
    """The cervicograph: dilation (cm) against the hours since the record started, with the alert and action lines.
    Every coordinate is a preformatted string."""

    width: int = PW
    height: int = PH
    plot: tuple = (_n(PL), _n(PT), _n(PW - PR), _n(PH - PB))
    y_ticks: list = field(default_factory=list)  # [(py, label)]
    x_ticks: list = field(default_factory=list)  # [(px, label, major)]
    alert: tuple | None = None  # (x1, y1, x2, y2)
    action: tuple | None = None
    line: str = ""
    marks: list = field(default_factory=list)  # [(x, y, tip, flagged)]
    active_y: str = ""

    @property
    def y_label_x(self) -> str:
        return _n(PL - 5)

    @property
    def x_label_y(self) -> str:
        return _n(PH - PB + 14)


def _origin(v: LabourView):
    first = v.observations[0].at if v.observations else v.record.started_at
    start = min(v.record.started_at, first)
    local = timezone.localtime(start, CAIRO)
    return local.replace(minute=0, second=0, microsecond=0)


def _hour_label(origin, h) -> str:
    return (origin + timedelta(hours=h)).strftime("%I %p").lstrip("0")


def _span(v: LabourView, origin) -> int:
    last = max([o.at for o in v.observations] + [v.record.started_at])
    hours = int(hours_between(origin, last)) + 2
    return max(12, hours)


def partograph(v: LabourView) -> Partograph | None:
    dil = [o for o in v.observations if o.dilation_cm is not None]
    if not dil:
        return None
    origin = _origin(v)
    span = _span(v, origin)
    left, top, right, bottom = PL, PT, PW - PR, PH - PB

    def px(h):
        return left + h / span * (right - left)

    def py(cm):
        return bottom - cm / 10 * (bottom - top)

    g = Partograph()
    g.y_ticks = [(_n(py(cm)), str(cm)) for cm in range(0, 11)]
    step = 1 if span <= 16 else 2
    g.x_ticks = [(_n(px(h)), _hour_label(origin, h), h % 2 == 0) for h in range(0, span + 1, step)]
    g.active_y = _n(py(ACTIVE_FROM_CM))
    if v.active_start:
        h0 = hours_between(origin, v.active_start.at)
        d0 = v.active_start.dilation_cm
        h1 = h0 + (10 - d0) / ALERT_CM_PER_HOUR
        g.alert = (_n(px(h0)), _n(py(d0)), _n(px(h1)), _n(py(10)))
        a0 = h0 + ACTION_AFTER_HOURS
        g.action = (_n(px(a0)), _n(py(d0)), _n(px(a0 + (10 - d0) / ALERT_CM_PER_HOUR)), _n(py(10)))
    for o in dil:
        h = hours_between(origin, o.at)
        late = bool(v.active_start and o.at > v.active_start.at and o.dilation_cm < 10
                    and o.dilation_cm < alert_cm(v.active_start, o.at))  # fmt: skip
        tip = _("%(cm)s سم، الساعة %(t)s") % {"cm": o.dilation_cm, "t": _clock(o.at)}
        if late:
            tip += " " + _("(أبطأ من خط التنبيه)")
        g.marks.append((_n(px(h)), _n(py(o.dilation_cm)), tip, late))
    if len(dil) >= 2:
        g.line = " ".join(f"{x},{y}" for x, y, _tip, _f in g.marks)
    return g


def small_charts(v: LabourView) -> list:
    """Descent of the head, the fetal heart, the mother's pulse and blood pressure: the obstetric charts' builder with
    hours on the x axis."""
    from apps.obstetrics.charts import Point, build

    if not v.observations:
        return []
    origin = _origin(v)
    span = _span(v, origin)

    def x(o):
        return hours_between(origin, o.at)

    def label(h):
        return _hour_label(origin, h)

    common = {"x_range": (0, span), "x_step": 2 if span <= 16 else 4, "x_label": label}
    out = []
    descent = [Point(x(o), o.descent_fifths, _("%(n)s/5، %(t)s") % {"n": o.descent_fifths, "t": _clock(o.at)})
               for o in v.observations if o.descent_fifths is not None]  # fmt: skip
    out.append(build("descent", _("الرأس فوق الحوض"), _("أخماس"), descent, y_floor=0, **common))
    fhr = []
    for o in v.observations:
        if o.fetal_heart_rate is None:
            continue
        bad = not FHR_LOW <= o.fetal_heart_rate <= FHR_HIGH
        tip = _("%(n)s نبضة، %(t)s") % {"n": o.fetal_heart_rate, "t": _clock(o.at)}
        fhr.append(Point(x(o), o.fetal_heart_rate, tip + (" " + _("(برة المعدل)") if bad else ""), bad))
    band = [(0, FHR_LOW, FHR_HIGH), (span, FHR_LOW, FHR_HIGH)]
    normal = _("المعدل 110 - 160")
    out.append(build("fhr", _("نبض الجنين"), _("نبضة/دقيقة"), fhr, band=band, band_label=normal, **common))
    bp = []
    for o in v.observations:
        if o.bp_systolic is None:
            continue
        bad = o.bp_systolic >= BP_HIGH[0] or o.bp_diastolic >= BP_HIGH[1]
        tip = f"{o.bp_systolic}/{o.bp_diastolic}، {_clock(o.at)}"
        bp.append(Point(x(o), o.bp_systolic, tip + (" " + _("(عالي)") if bad else ""), bad, y2=o.bp_diastolic))
    out.append(build("bp", _("ضغط الأم"), "mmHg", bp, refs=[(BP_HIGH[0], "140"), (BP_HIGH[1], "90")], **common))
    pulse = []
    for o in v.observations:
        if o.pulse is None:
            continue
        bad = o.pulse > PULSE_HIGH or o.pulse < PULSE_LOW
        pulse.append(Point(x(o), o.pulse, _("%(n)s، %(t)s") % {"n": o.pulse, "t": _clock(o.at)}, bad))
    out.append(build("pulse", _("نبض الأم"), _("نبضة/دقيقة"), pulse, refs=[(PULSE_HIGH, "100")], **common))
    return [c for c in out if c is not None]
