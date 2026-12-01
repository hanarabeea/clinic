"""Fetal growth and the mother's curves: pure arithmetic, no database (docs/plan/15-enhancements.md §3.1, §3.2).

References (published formulas, so every number here can be checked by hand):

- Estimated fetal weight by gestational age: Hadlock FP et al., "In utero analysis of fetal growth: a sonographic
  weight standard", Radiology 1991;181:129-133. Mean weight ln(g) = 0.578 + 0.332·GA − 0.00354·GA² (GA in weeks),
  standard deviation 12.7 % of the mean, so the 10th percentile is the mean × 0.837 and the 90th × 1.163.
- Estimated fetal weight from the four measurements, when the machine's EFW was not written: Hadlock 1985,
  log10(g) = 1.3596 − 0.00386·AC·FL + 0.0064·HC + 0.00061·BPD·AC + 0.0424·AC + 0.174·FL (cm).
- The age each measurement fits ("size age"): Hadlock 1984 regressions (cm → weeks).
- Weight gain: Institute of Medicine 2009, by the BMI before the pregnancy (single pregnancy).
- Fundal height: centimetres ≈ weeks from 20 to 36 weeks, ±3 cm.

INTERGROWTH-21st was the plan's other choice; its fetal standards are not a closed formula that can be checked here,
so this module uses Hadlock. Every reference value is shown on screen as "Hadlock" so nobody reads it as another.
A doctor should look over the thresholds before go-live.
"""

import math
from dataclasses import dataclass
from decimal import Decimal

EFW_SD_FRACTION = 0.127  # Hadlock 1991: one standard deviation = 12.7 % of the mean weight
Z10 = 1.2816  # the 10th / 90th percentile in standard deviations
EFW_FROM_WEEK, EFW_TO_WEEK = 20, 42  # outside these weeks no percentile is given
LOW_CENTILE, HIGH_CENTILE = 10, 90


def efw_mean(ga_weeks: float) -> float:
    """Hadlock 1991: the 50th percentile weight in grams at `ga_weeks` (decimal weeks)."""
    return math.exp(0.578 + 0.332 * ga_weeks - 0.00354 * ga_weeks**2)


def efw_band(ga_weeks: float) -> tuple[float, float, float]:
    """(10th, 50th, 90th) percentile weights in grams."""
    mean = efw_mean(ga_weeks)
    return mean * (1 - Z10 * EFW_SD_FRACTION), mean, mean * (1 + Z10 * EFW_SD_FRACTION)


def _phi(z: float) -> float:
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def efw_percentile(ga_days: int, efw_g) -> int | None:
    """The percentile (1-99) of a fetal weight for the age it was measured at, or None outside 20-42 weeks."""
    if efw_g in (None, "") or ga_days is None:
        return None
    weeks = ga_days / 7
    if not (EFW_FROM_WEEK <= weeks <= EFW_TO_WEEK) or float(efw_g) <= 0:
        return None
    z = (float(efw_g) / efw_mean(weeks) - 1) / EFW_SD_FRACTION
    return max(1, min(99, round(_phi(z) * 100)))


def efw_from_biometry(bpd_mm, hc_mm, ac_mm, fl_mm) -> int | None:
    """Hadlock 1985 four-measurement weight in grams, or None when any measurement is missing."""
    if any(v in (None, "") for v in (bpd_mm, hc_mm, ac_mm, fl_mm)):
        return None
    bpd, hc, ac, fl = (float(v) / 10 for v in (bpd_mm, hc_mm, ac_mm, fl_mm))
    log10 = 1.3596 - 0.00386 * ac * fl + 0.0064 * hc + 0.00061 * bpd * ac + 0.0424 * ac + 0.174 * fl
    return round(10**log10)


# Hadlock 1984: weeks from the measurement in cm
SIZE_AGE = {
    "bpd_mm": lambda cm: 9.54 + 1.482 * cm + 0.1676 * cm**2,
    "hc_mm": lambda cm: 8.96 + 0.540 * cm + 0.0003 * cm**3,
    "ac_mm": lambda cm: 8.14 + 0.753 * cm + 0.0036 * cm**2,
    "fl_mm": lambda cm: 10.35 + 2.460 * cm + 0.170 * cm**2,
}
BIOMETRY_LABELS = {"bpd_mm": "BPD", "hc_mm": "HC", "ac_mm": "AC", "fl_mm": "FL"}


def size_age_days(name: str, mm) -> int | None:
    """The gestational age (days) that a measurement fits, Hadlock 1984."""
    if mm in (None, "") or name not in SIZE_AGE:
        return None
    return round(SIZE_AGE[name](float(mm) / 10) * 7)


def size_tolerance_days(ga_days: int) -> int:
    """How far a measurement may sit from the dates before it is worth a look: about two standard deviations of
    Hadlock's own spread, two weeks before 30 weeks and three after."""
    return 14 if ga_days < 30 * 7 else 21


@dataclass
class Measurement:
    key: str
    label: str
    mm: int
    fits_days: int
    diff_days: int  # positive: bigger than the dates
    off: bool  # more than the tolerance away

    @property
    def fits_label(self) -> str:
        return f"{self.fits_days // 7}+{self.fits_days % 7}"


def biometry(sheet) -> list[Measurement]:
    """Each measurement of an antenatal sheet against the age on its day."""
    out = []
    for key, label in BIOMETRY_LABELS.items():
        mm = getattr(sheet, key, None)
        fits = size_age_days(key, mm)
        if fits is None:
            continue
        diff = fits - sheet.ga_days
        out.append(Measurement(key, label, mm, fits, diff, abs(diff) > size_tolerance_days(sheet.ga_days)))
    return out


@dataclass
class Growth:
    """What the sheet says about the baby's size on its day."""

    efw_g: int | None
    efw_computed: bool  # True when the weight is ours (Hadlock 1985), not the machine's
    percentile: int | None
    measurements: list

    @property
    def cells(self) -> list:
        """The four measurements in table order (None where not measured)."""
        by_key = {m.key: m for m in self.measurements}
        return [by_key.get(key) for key in BIOMETRY_LABELS]

    @property
    def flag(self) -> str:
        """small / large / "" for the weight."""
        if self.percentile is None:
            return ""
        if self.percentile < LOW_CENTILE:
            return "small"
        return "large" if self.percentile > HIGH_CENTILE else ""


def growth(sheet) -> Growth:
    efw, computed = sheet.efw_g, False
    if efw is None:
        efw = efw_from_biometry(sheet.bpd_mm, sheet.hc_mm, sheet.ac_mm, sheet.fl_mm)
        computed = efw is not None
    return Growth(efw, computed, efw_percentile(sheet.ga_days, efw), biometry(sheet))


# --- the mother -----------------------------------------------------------------------------------------------

# IOM 2009 (single pregnancy): BMI class → (total gain kg low, high, weekly gain in the 2nd / 3rd trimester low, high)
IOM = {
    "under": (Decimal("12.5"), Decimal("18"), 0.44, 0.58),
    "normal": (Decimal("11.5"), Decimal("16"), 0.35, 0.50),
    "over": (Decimal("7"), Decimal("11.5"), 0.23, 0.33),
    "obese": (Decimal("5"), Decimal("9"), 0.17, 0.27),
}
BMI_LABELS = {"under": "نحافة", "normal": "طبيعي", "over": "زيادة وزن", "obese": "سمنة"}
FIRST_TRIMESTER_GAIN = (0.5, 2.0)  # kg by the end of week 13
FIRST_TRIMESTER_END = 13


def bmi(weight_kg, height_cm) -> float | None:
    if not weight_kg or not height_cm:
        return None
    m = float(height_cm) / 100
    return round(float(weight_kg) / (m * m), 1)


def bmi_class(value: float | None) -> str | None:
    if value is None:
        return None
    if value < 18.5:
        return "under"
    if value < 25:
        return "normal"
    return "over" if value < 30 else "obese"


def gain_range(cls: str, ga_weeks: float) -> tuple[float, float]:
    """The recommended gain (kg, low and high) by `ga_weeks` for a BMI class: the first-trimester gain spread over
    13 weeks, then the weekly rate."""
    first_low, first_high = FIRST_TRIMESTER_GAIN
    if ga_weeks <= FIRST_TRIMESTER_END:
        share = max(0.0, ga_weeks) / FIRST_TRIMESTER_END
        return first_low * share, first_high * share
    _total_low, _total_high, rate_low, rate_high = IOM[cls]
    extra = ga_weeks - FIRST_TRIMESTER_END
    return first_low + rate_low * extra, first_high + rate_high * extra


def gain_position(cls: str, ga_days: int, gain_kg: float) -> str:
    """below / within / above the recommended range on that day."""
    low, high = gain_range(cls, ga_days / 7)
    if gain_kg < low - 0.05:
        return "below"
    return "above" if gain_kg > high + 0.05 else "within"


# blood pressure and protein: the warning signs of pre-eclampsia after 20 weeks
PE_FROM_DAYS = 20 * 7
HIGH_SYSTOLIC, HIGH_DIASTOLIC = 140, 90
PROTEIN_POSITIVE = ("1", "2", "3")  # urine albumin + or more (trace is not counted)


def high_bp(systolic, diastolic) -> bool:
    return bool((systolic and systolic >= HIGH_SYSTOLIC) or (diastolic and diastolic >= HIGH_DIASTOLIC))


# fundal height: centimetres ≈ weeks between 20 and 36 weeks
FUNDAL_FROM_WEEK, FUNDAL_TO_WEEK, FUNDAL_TOLERANCE_CM = 20, 36, 3


def fundal_off(ga_days: int, cm) -> int:
    """How many centimetres outside the expected ±3 cm (signed: negative = small), 0 when inside or outside the
    weeks the rule is used for."""
    if cm in (None, ""):
        return 0
    weeks = ga_days / 7
    if not (FUNDAL_FROM_WEEK <= weeks <= FUNDAL_TO_WEEK):
        return 0
    diff = float(cm) - weeks
    if abs(diff) <= FUNDAL_TOLERANCE_CM:
        return 0
    return round(diff)
