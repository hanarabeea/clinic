"""WHO Child Growth Standards (2006), birth to 5 years: where a child's weight, length and head circumference sit for
her age and sex. Pure arithmetic over `data/who_growth.csv` (see the README there). Nothing here touches the database.

- Age in months = days / 30.4375 (WHO's average month); the L, M, S of the monthly table are interpolated linearly
  between completed months (WHO's own tables are by day; the difference is far below what a scale or a tape shows).
- z = ((X / M) ** L - 1) / (L * S). For weight (L not 1) beyond ±3 the WHO's restricted method is used: the distance
  between the 2 and 3 SD lines is the unit past 3 SD, so an extreme reading is not exaggerated.
- Percentile = the normal distribution of z. The chart lines are WHO's: P3, P15, P50, P85, P97.

What is flagged (WHO cut-offs, plus one common rule; **a doctor should review them before go-live**): weight-for-age
below -2 (underweight) / -3 (severely); length below -2 (stunted) / -3; head circumference beyond ±2 / ±3; and a weight
that dropped more than one z (crossing two percentile lines) since the previous reading.
"""

import csv
import math
from dataclasses import dataclass
from datetime import date
from functools import cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data" / "who_growth.csv"
DAYS_PER_MONTH = 30.4375
MAX_MONTHS = 60
INDICATORS = {
    "weight": ("الوزن", "كجم"),
    "length": ("الطول", "سم"),
    "head": ("محيط الرأس", "سم"),
}
LINES = ((-1.881, "3"), (-1.036, "15"), (0.0, "50"), (1.036, "85"), (1.881, "97"))
FALTERING_Z_DROP = 1.0


@cache
def _table() -> dict:
    """{(indicator, sex): [(L, M, S) for month 0..60]}"""
    out: dict = {}
    with DATA.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            key = (row["indicator"], row["sex"])
            out.setdefault(key, {})[int(row["month"])] = (float(row["L"]), float(row["M"]), float(row["S"]))
    return {key: [months[m] for m in sorted(months)] for key, months in out.items()}


def age_months(born: date, on: date) -> float:
    return (on - born).days / DAYS_PER_MONTH


def lms(indicator: str, sex: str, months: float) -> tuple[float, float, float] | None:
    """The L, M, S at this age (None outside birth to 5 years, or for a sex the tables do not have)."""
    rows = _table().get((indicator, sex))
    if rows is None or months < 0 or months > MAX_MONTHS:
        return None
    low = math.floor(months)
    if low >= MAX_MONTHS:
        return rows[MAX_MONTHS]
    t = months - low
    a, b = rows[low], rows[low + 1]
    return tuple(x + (y - x) * t for x, y in zip(a, b, strict=True))


def value_at(params, z: float) -> float:
    lam, mu, sigma = params
    if lam == 0:
        return mu * math.exp(sigma * z)
    return mu * (1 + lam * sigma * z) ** (1 / lam)


def zscore(params, x: float) -> float:
    lam, mu, sigma = params
    z = math.log(x / mu) / sigma if lam == 0 else ((x / mu) ** lam - 1) / (lam * sigma)
    if abs(lam - 1) > 1e-9 and abs(z) > 3:  # WHO restricted method (weight)
        sign = 1 if z > 0 else -1
        sd3, sd2 = value_at(params, 3 * sign), value_at(params, 2 * sign)
        z = sign * 3 + (x - sd3) / abs(sd3 - sd2)
    return z


def percentile(z: float) -> float:
    return 50 * (1 + math.erf(z / math.sqrt(2)))


@dataclass
class Reading:
    indicator: str
    on: date
    value: float
    months: float
    z: float | None = None
    centile: float | None = None
    flag: str = ""  # "", "warn", "danger"
    note: str = ""
    source: str = ""
    ref: int | None = None  # the GrowthMeasurement row it came from (None: a visit's vitals, the birth weight)

    @property
    def centile_label(self) -> str:
        if self.centile is None:
            return ""
        if self.centile < 0.1:
            return "< 0.1"
        if self.centile > 99.9:
            return "> 99.9"
        return f"{self.centile:.0f}" if self.centile >= 1 else f"{self.centile:.1f}"


def assess(indicator: str, sex: str, born: date, on: date, value: float, *, source: str = "") -> Reading:
    months = age_months(born, on)
    r = Reading(indicator=indicator, on=on, value=value, months=months, source=source)
    params = lms(indicator, sex, months)
    if params is None or value <= 0:
        return r
    r.z = zscore(params, value)
    r.centile = percentile(r.z)
    z = r.z
    if indicator == "weight":
        if z < -3:
            r.flag, r.note = "danger", "نقص وزن شديد (أقل من -3)"
        elif z < -2:
            r.flag, r.note = "warn", "نقص وزن (أقل من -2)"
        elif z > 3:
            r.flag, r.note = "warn", "الوزن عالي جدًا للسن (أعلى من +3)"
    elif indicator == "length":
        if z < -3:
            r.flag, r.note = "danger", "قِصر شديد (أقل من -3)"
        elif z < -2:
            r.flag, r.note = "warn", "قِصر (أقل من -2)"
    elif indicator == "head":
        if abs(z) > 3:
            r.flag, r.note = "danger", "محيط الرأس برة المعدل جدًا (±3)"
        elif abs(z) > 2:
            r.flag, r.note = "warn", "محيط الرأس برة المعدل (±2)"
    return r


def faltering(readings: list[Reading]) -> Reading | None:
    """The latest weight reading when it fell more than one z since the one before it (crossing two lines)."""
    weights = [r for r in readings if r.indicator == "weight" and r.z is not None]
    if len(weights) < 2:
        return None
    before, last = weights[-2], weights[-1]
    if before.z - last.z > FALTERING_Z_DROP:
        return last
    return None


def reference(indicator: str, sex: str, start: float, end: float) -> dict:
    """The WHO lines between two ages: {"P3": [(months, value)], ...} one point per month (and the ends)."""
    months = sorted({start, end, *[m for m in range(math.ceil(start), math.floor(end) + 1)]})
    out = {label: [] for _z, label in LINES}
    for m in months:
        params = lms(indicator, sex, m)
        if params is None:
            continue
        for z, label in LINES:
            out[label].append((m, value_at(params, z)))
    return out
