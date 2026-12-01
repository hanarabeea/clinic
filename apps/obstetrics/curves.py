"""The pregnancy's charts (docs/plan/15-enhancements.md §3.1, §3.2): the baby's estimated weight against Hadlock's
10th-90th percentiles, the mother's weight gain against the IOM range for her BMI before the pregnancy, her blood
pressure with the 140 / 90 lines, and the fundal height against the weeks. Read-only, from what was recorded.

The mother's numbers come from every visit's vitals inside the pregnancy (not only visits with an antenatal sheet);
the baby's from the antenatal sheets.
"""

from dataclasses import dataclass, field
from datetime import timedelta

from django.utils import timezone
from django.utils.translation import gettext as _

from apps.clinical.models import Vitals
from apps.core.timeutils import CAIRO

from . import calc, growth
from .charts import Point, build, weeks_range
from .models import AntenatalVisit


def ga_text(days: int) -> str:
    return f"{days // 7}+{days % 7}"


def _week_label(w):
    return f"{w}w"


@dataclass
class MotherReading:
    day: object
    ga_days: int
    weight_kg: object
    systolic: int | None
    diastolic: int | None


@dataclass
class Curves:
    charts: list = field(default_factory=list)
    bmi: float | None = None
    bmi_class: str | None = None
    gain: float | None = None  # the latest gain, kg
    gain_position: str = ""  # below / within / above
    height_cm: object = None
    needs_baseline: bool = False  # weights recorded but no weight before the pregnancy
    growth_rows: list = field(default_factory=list)  # [(sheet, Growth)] for the table

    @property
    def bmi_label(self) -> str:
        return growth.BMI_LABELS.get(self.bmi_class or "", "")


def latest_height(patient):
    row = (
        Vitals.objects.filter(visit__patient=patient, height_cm__isnull=False)
        .order_by("-visit__created_at")
        .values_list("height_cm", flat=True)
        .first()
    )
    return row


def mother_readings(pregnancy) -> list[MotherReading]:
    start = pregnancy.edd - timedelta(days=calc.TERM_DAYS)
    end = pregnancy.ended_on or (pregnancy.edd + timedelta(days=calc.MAX_REASONABLE_DAYS - calc.TERM_DAYS))
    rows = Vitals.objects.filter(visit__patient=pregnancy.patient).select_related("visit").order_by("visit__created_at")
    out = []
    for v in rows:
        day = timezone.localtime(v.visit.started_at or v.visit.created_at, CAIRO).date()
        if not (start <= day <= end):
            continue
        if v.weight_kg is None and v.bp_systolic is None:
            continue
        out.append(MotherReading(day, calc.ga_days(pregnancy.edd, day), v.weight_kg, v.bp_systolic, v.bp_diastolic))
    return out


def sheets_of(pregnancy):
    return list(AntenatalVisit.objects.filter(pregnancy=pregnancy).select_related("visit").order_by("ga_days", "id"))


def for_pregnancy(pregnancy, sheets=None) -> Curves:
    sheets = sheets_of(pregnancy) if sheets is None else sheets
    readings = mother_readings(pregnancy)
    out = Curves()
    out.growth_rows = [(s, growth.growth(s)) for s in sheets]
    for maker in (_efw_chart, _gain_chart, _bp_chart, _fundal_chart):
        chart = maker(pregnancy, sheets, readings, out)
        if chart is not None:
            out.charts.append(chart)
    return out


def _efw_chart(pregnancy, sheets, readings, out):
    points = []
    for sheet, g in out.growth_rows:
        if g.percentile is None:
            continue
        tip = f"{ga_text(sheet.ga_days)}: {g.efw_g} g, P{g.percentile}"
        if g.efw_computed:
            tip += " " + _("(محسوب من المقاسات)")
        if g.flag == "small":
            tip += " " + _("أقل من الـ10%")
        elif g.flag == "large":
            tip += " " + _("أكبر من الـ90%")
        points.append(Point(sheet.ga_days / 7, g.efw_g, tip, bool(g.flag)))
    if not points:
        return None
    x0, x1 = weeks_range([p.x for p in points], growth.EFW_FROM_WEEK, growth.EFW_TO_WEEK)
    band = []
    w = x0
    while w <= x1 + 1e-9:
        p10, _p50, p90 = growth.efw_band(w)
        band.append((w, p10, p90))
        w += 0.5
    return build(
        "efw", _("وزن الجنين التقديري"), "g", points, x_range=(x0, x1), band=band,
        band_label=_("من 10% لـ90% (Hadlock)"), x_label=_week_label, y_floor=0,
    )  # fmt: skip


def _gain_chart(pregnancy, sheets, readings, out):
    weights = [r for r in readings if r.weight_kg is not None]
    out.height_cm = latest_height(pregnancy.patient)
    base = pregnancy.pre_pregnancy_weight_kg
    if not weights:
        return None
    if base is None:
        out.needs_baseline = True
        return None
    out.bmi = growth.bmi(base, out.height_cm)
    out.bmi_class = growth.bmi_class(out.bmi)
    points = []
    for r in weights:
        gain = float(r.weight_kg) - float(base)
        position = growth.gain_position(out.bmi_class, r.ga_days, gain) if out.bmi_class else "within"
        tip = f"{ga_text(r.ga_days)}: {r.weight_kg} kg ({gain:+.1f})"
        if position == "above":
            tip += " " + _("فوق المعدل")
        elif position == "below":
            tip += " " + _("تحت المعدل")
        points.append(Point(r.ga_days / 7, round(gain, 1), tip, position != "within"))
        out.gain, out.gain_position = round(gain, 1), position
    x0, x1 = weeks_range([p.x for p in points], 0, 42)
    band = []
    if out.bmi_class:
        band = [(w, *growth.gain_range(out.bmi_class, w)) for w in range(x0, x1 + 1)]
    label = _("الزيادة المناسبة لوزنها قبل الحمل (IOM)") if band else ""
    note = "" if band else _("اكتب الطول في العلامات الحيوية عشان يظهر المعدل المناسب.")
    return build(
        "gain", _("زيادة وزن الأم"), "kg", points, x_range=(x0, x1), band=band, band_label=label,
        x_label=_week_label, note=note, y_floor=0,
    )  # fmt: skip


def _bp_chart(pregnancy, sheets, readings, out):
    points = []
    for r in readings:
        if r.systolic is None or r.diastolic is None:
            continue
        high = r.ga_days >= growth.PE_FROM_DAYS and growth.high_bp(r.systolic, r.diastolic)
        tip = f"{ga_text(r.ga_days)}: {r.systolic}/{r.diastolic}"
        if high:
            tip += " " + _("عالي بعد 20 أسبوع")
        points.append(Point(r.ga_days / 7, r.systolic, tip, high, y2=r.diastolic))
    if not points:
        return None
    x0, x1 = weeks_range([p.x for p in points], 0, 42)
    return build(
        "bp", _("ضغط الأم"), "mmHg", points, x_range=(x0, x1), x_label=_week_label,
        refs=[(growth.HIGH_SYSTOLIC, "140"), (growth.HIGH_DIASTOLIC, "90")],
    )  # fmt: skip


def _fundal_chart(pregnancy, sheets, readings, out):
    points = []
    for s in sheets:
        if s.fundal_height_cm is None:
            continue
        off = growth.fundal_off(s.ga_days, s.fundal_height_cm)
        tip = f"{ga_text(s.ga_days)}: {s.fundal_height_cm} cm"
        if off:
            tip += " " + (_("أكبر من المتوقع") if off > 0 else _("أصغر من المتوقع"))
        points.append(Point(s.ga_days / 7, float(s.fundal_height_cm), tip, bool(off)))
    if not points:
        return None
    x0, x1 = weeks_range([p.x for p in points], 16, 42)
    tol = growth.FUNDAL_TOLERANCE_CM
    lo, hi = max(x0, growth.FUNDAL_FROM_WEEK), min(x1, growth.FUNDAL_TO_WEEK)
    band = [(w, w - tol, w + tol) for w in range(lo, hi + 1)] if hi > lo else []
    return build(
        "fundal", _("ارتفاع الرحم"), "cm", points, x_range=(x0, x1), band=band,
        band_label=_("الأسابيع ± 3 سم (من 20 لـ36 أسبوع)"), x_label=_week_label,
    )  # fmt: skip


def pe_flags(pregnancy, readings=None, sheets=None) -> list[str]:
    """The warning signs of pre-eclampsia on the latest recordings after 20 weeks: blood pressure 140/90 or more, or
    protein in the urine. Only what was recorded."""
    readings = mother_readings(pregnancy) if readings is None else readings
    flags = []
    late = [r for r in readings if r.ga_days >= growth.PE_FROM_DAYS and r.systolic is not None]
    if late and growth.high_bp(late[-1].systolic, late[-1].diastolic):
        r = late[-1]
        flags.append(_("ضغط %(bp)s بعد 20 أسبوع") % {"bp": f"{r.systolic}/{r.diastolic or '-'}"})
    sheets = sheets_of(pregnancy) if sheets is None else sheets
    urine = [s for s in sheets if s.ga_days >= growth.PE_FROM_DAYS and s.urine_albumin]
    if urine and urine[-1].urine_albumin in growth.PROTEIN_POSITIVE:
        flags.append(_("زلال في البول %(v)s") % {"v": urine[-1].get_urine_albumin_display()})
    return flags
