"""Infertility follow-up (docs/plan/15-enhancements.md §3.5): treatment cycles, the folliculometry scans of each one
(follicles per ovary, endometrium) with their chart, and the trigger / IUI / transfer dates that date the pregnancy
when one follows.

Dating a pregnancy from a cycle: a transfer uses the IVF method (transfer day + embryo age); an IUI or, without one,
the trigger (ovulation about a day and a half later, taken as the next day) is the day of conception, written as the
equivalent last period two weeks before it, the usual convention.
"""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from apps.core.arabic import to_western_digits

from . import services
from .charts import Point, build
from .models import CycleOutcome, EddMethod, FertilityCycle, FollicleScan

MAX_FOLLICLES = 30
FOLLICLE_MIN_MM, FOLLICLE_MAX_MM = 2, 40
READY_MM = 18  # a leading follicle this size: time to think about the trigger
ENDOMETRIUM_OK_MM = 7


class FertilityError(Exception):
    pass


def open_cycle(patient) -> FertilityCycle | None:
    return FertilityCycle.objects.filter(patient=patient, outcome=CycleOutcome.ONGOING).first()


def cycles_of(patient):
    return FertilityCycle.objects.filter(patient=patient).prefetch_related("scans").order_by("-started_on", "-id")


def parse_sizes(raw: str) -> list[int]:
    """'18 16, 12-11' → [18, 16, 12, 11] (Arabic digits and any separator). Sizes outside 2-40 mm are refused."""
    text = to_western_digits(raw or "")
    sizes = []
    for token in re.findall(r"\d+(?:\.\d+)?", text):
        value = round(float(token))
        if not (FOLLICLE_MIN_MM <= value <= FOLLICLE_MAX_MM):
            raise FertilityError(_("مقاس البويضة %(v)s مم مش منطقي (من 2 لـ40).") % {"v": token})
        sizes.append(value)
    if len(sizes) > MAX_FOLLICLES:
        raise FertilityError(_("عدد البويضات كتير أوي في مبيض واحد."))
    return sorted(sizes, reverse=True)


def _decimal(raw):
    text = to_western_digits(str(raw or "")).strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation as e:
        raise FertilityError(_("رقم مش مفهوم: %(v)s") % {"v": raw}) from e


@transaction.atomic
def start_cycle(patient, *, kind, started_on: date, by, doctor=None, protocol="") -> FertilityCycle:
    if not services.applies_to(patient):
        raise FertilityError(_("متابعة الخصوبة للمريضات بس."))
    if open_cycle(patient):
        raise FertilityError(_("فيه دورة علاج مفتوحة بالفعل: اقفلها الأول."))
    if started_on > services.today():
        raise FertilityError(_("أول يوم في الدورة لسه ماجاش."))
    try:
        with transaction.atomic():
            return FertilityCycle.objects.create(
                organization=patient.organization, patient=patient, doctor=doctor, kind=kind,
                started_on=started_on, protocol=protocol[:300], created_by=by,
            )  # fmt: skip
    except IntegrityError as e:  # two tabs at once
        raise FertilityError(_("فيه دورة علاج مفتوحة بالفعل: اقفلها الأول.")) from e


DATE_FIELDS = ("trigger_on", "iui_on", "retrieval_on", "transfer_on")


@transaction.atomic
def update_cycle(cycle: FertilityCycle, **data) -> FertilityCycle:
    cycle = FertilityCycle.objects.select_for_update().get(pk=cycle.pk)
    if not cycle.is_open:
        raise FertilityError(_("الدورة دي اتقفلت."))
    for name in DATE_FIELDS:
        day = data.get(name)
        if day is not None and day < cycle.started_on:
            raise FertilityError(_("التاريخ قبل أول يوم في الدورة."))
    for name in (*DATE_FIELDS, "kind", "protocol", "embryo_age_days", "embryos_transferred", "notes"):
        if name in data:
            setattr(cycle, name, data[name])
    cycle.save()
    return cycle


@transaction.atomic
def add_scan(cycle, *, scanned_on: date, right="", left="", endometrium="", notes="", by=None) -> FollicleScan:
    if not cycle.is_open:
        raise FertilityError(_("الدورة دي اتقفلت."))
    if scanned_on < cycle.started_on:
        raise FertilityError(_("التاريخ قبل أول يوم في الدورة."))
    if scanned_on > services.today():
        raise FertilityError(_("تاريخ السونار لسه ماجاش."))
    right_mm, left_mm, endo = parse_sizes(right), parse_sizes(left), _decimal(endometrium)
    if endo is not None and not (1 <= endo <= 30):
        raise FertilityError(_("سمك البطانة لازم يكون من 1 لـ30 مم."))
    if not (right_mm or left_mm or endo is not None or notes.strip()):
        raise FertilityError(_("اكتب مقاسات البويضات أو البطانة."))
    return FollicleScan.objects.create(
        organization=cycle.organization, cycle=cycle, scanned_on=scanned_on, right_mm=right_mm, left_mm=left_mm,
        endometrium_mm=endo, notes=notes.strip()[:200], recorded_by=by,
    )  # fmt: skip


def remove_scan(scan: FollicleScan) -> FollicleScan:
    """Hide a scan entered by mistake (never deleted)."""
    if not scan.cycle.is_open:
        raise FertilityError(_("الدورة دي اتقفلت."))
    scan.is_removed = True
    scan.save(update_fields=["is_removed", "updated_at"])
    return scan


@transaction.atomic
def close_cycle(cycle: FertilityCycle, outcome: str, *, on=None) -> FertilityCycle:
    cycle = FertilityCycle.objects.select_for_update().get(pk=cycle.pk)
    if not cycle.is_open:
        raise FertilityError(_("الدورة دي اتقفلت."))
    if outcome not in (CycleOutcome.NEGATIVE, CycleOutcome.CANCELLED, CycleOutcome.PREGNANT):
        raise FertilityError(_("اختار النتيجة."))
    cycle.outcome = outcome
    cycle.closed_on = on or services.today()
    cycle.save(update_fields=["outcome", "closed_on", "updated_at"])
    return cycle


def conception_day(cycle) -> date | None:
    """The day a pregnancy from this cycle started: the IUI, else the day after the trigger."""
    if cycle.iui_on:
        return cycle.iui_on
    if cycle.trigger_on:
        return cycle.trigger_on + timedelta(days=1)
    return None


def dating_for(cycle) -> services.Dating | None:
    if cycle.transfer_on:
        return services.Dating(
            method=EddMethod.IVF, transfer_date=cycle.transfer_on, embryo_age_days=cycle.embryo_age_days
        )
    day = conception_day(cycle)
    if day is None:
        return None
    return services.Dating(method=EddMethod.LMP, lmp=day - timedelta(days=14), cycle_days=28)


@transaction.atomic
def start_pregnancy(cycle: FertilityCycle, *, by, doctor=None, fetuses=1):
    """Follow the pregnancy this cycle gave, dated from its transfer / IUI / trigger, and close the cycle as
    'pregnant'."""
    cycle = FertilityCycle.objects.select_for_update().get(pk=cycle.pk)
    if not cycle.is_open:
        raise FertilityError(_("الدورة دي اتقفلت."))
    dating = dating_for(cycle)
    if dating is None:
        raise FertilityError(_("اكتب تاريخ نقل الأجنة أو الحقن أو حقنة التفجير الأول."))
    try:
        pregnancy = services.start_pregnancy(
            cycle.patient, dating, by=by, doctor=doctor or cycle.doctor, fetuses=fetuses
        )
    except services.ObstetricError as e:
        raise FertilityError(str(e)) from e
    if dating.method == EddMethod.LMP:
        source = _("الحقن (IUI)") if cycle.iui_on else _("حقنة التفجير")
        note = _("الحساب من تاريخ %(s)s في دورة العلاج.") % {"s": source}
        pregnancy.notes = (pregnancy.notes + "\n" + note).strip()
        pregnancy.save(update_fields=["notes", "updated_at"])
    cycle.pregnancy = pregnancy
    cycle.outcome = CycleOutcome.PREGNANT
    cycle.closed_on = services.today()
    cycle.save(update_fields=["pregnancy", "outcome", "closed_on", "updated_at"])
    return pregnancy


# --- what the screen shows -------------------------------------------------------------------------------------


@dataclass
class CycleView:
    cycle: FertilityCycle
    scans: list
    charts: list
    can_date: bool


def view(cycle: FertilityCycle) -> CycleView:
    scans = [s for s in cycle.scans.all() if not s.is_removed]
    scans.sort(key=lambda s: (s.scanned_on, s.pk))
    charts = []

    def day_label(s):
        return _("يوم %(d)s") % {"d": s.day}

    leading = []
    for s in scans:
        if s.leading_mm:
            ready = f" ({_('جاهزة')})" if s.leading_mm >= READY_MM else ""
            leading.append(Point(s.day, s.leading_mm, f"{day_label(s)}: {s.leading_mm} mm{ready}"))
    endo = [
        Point(s.day, float(s.endometrium_mm), f"{day_label(s)}: {s.endometrium_mm} mm")
        for s in scans
        if s.endometrium_mm is not None
    ]
    days = [p.x for p in leading + endo]
    if days:
        x0, x1 = max(1, min(days) - 1), max(days) + 1
        if x1 - x0 < 6:
            x1 = x0 + 6
        follicles = build(
            "follicle", _("أكبر بويضة"), "mm", leading, x_range=(x0, x1), refs=[(READY_MM, f"{READY_MM}")],
            x_step=2, x_label=lambda d: _("يوم %(d)s") % {"d": d}, y_floor=0,
        )  # fmt: skip
        lining = build(
            "endometrium", _("سمك بطانة الرحم"), "mm", endo, x_range=(x0, x1),
            refs=[(ENDOMETRIUM_OK_MM, f"{ENDOMETRIUM_OK_MM}")], x_step=2,
            x_label=lambda d: _("يوم %(d)s") % {"d": d}, y_floor=0,
        )  # fmt: skip
        charts = [c for c in (follicles, lining) if c is not None]
    return CycleView(cycle, scans, charts, cycle.is_open and dating_for(cycle) is not None)
