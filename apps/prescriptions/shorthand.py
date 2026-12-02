"""Dose shorthand (docs/plan/16 phase 30): what a doctor types fast → readable Arabic for the patient.

    1x3x5       → قرص 3 مرات يوميًا لمدة 5 أيام
    1x2         → قرص مرتين يوميًا
    1-0-1 5d    → قرص الصبح وقرص بالليل لمدة 5 أيام
    bid / bd    → مرتين يوميًا       tid / tds → 3 مرات يوميًا      qid / qds → 4 مرات يوميًا
    qd / od     → مرة يوميًا         hs → قبل النوم                   prn → عند اللزوم
    ق 3 ي 5     → قرص 3 مرات يوميًا لمدة 5 أيام   ("ق" = قرص or قطرة: decided by the medicine's form, never guessed)

Rules that keep it safe: only whole, known patterns are read (anything else is left exactly as typed); the unit comes
from the medicine's form (a syrup needs the amount in ml); nothing missing is filled in; the doctor sees the reading and
presses to use it, and the original text is kept on the line.
"""

import re
from dataclasses import dataclass, field

from apps.core.arabic import normalize_arabic, to_western_digits

FREQ_CODES = {
    "qd": 1, "od": 1, "daily": 1,
    "bid": 2, "bd": 2,
    "tid": 3, "tds": 3,
    "qid": 4, "qds": 4,
}  # fmt: skip
TIME_CODES = {"hs": "night", "mane": "morning", "nocte": "night"}

# a medicine's form → the word for one unit of it; None = the amount must be written (liquids)
UNIT_BY_FORM = {
    "قرص": "قرص", "كبسولة": "كبسولة", "كيس": "كيس", "لبوس": "لبوسة", "أقراص استحلاب": "قرص استحلاب",
    "قطرة": "نقطة", "بخاخ": "بخة", "حقن": "حقنة", "شراب": None, "معلق": None, "كريم": "دهان", "مرهم": "دهان",
    "جل": "دهان", "لوشن": "دهان",
}  # fmt: skip
TOPICAL = {"كريم", "مرهم", "جل", "لوشن"}
TIMES_AR = {1: "مرة يوميًا", 2: "مرتين يوميًا", 3: "3 مرات يوميًا", 4: "4 مرات يوميًا"}
SLOTS = ("morning", "noon", "night")
SLOT_AR = {"morning": "الصبح", "noon": "الضهر", "night": "بالليل"}


@dataclass
class Reading:
    ok: bool
    original: str
    instructions: str = ""  # the dose, in Arabic (printed)
    duration: str = ""  # "لمدة 5 أيام" (printed in the duration column)
    error: str = ""  # why it was not read (shown, nothing changed)
    structure: dict = field(default_factory=dict)  # qty, unit, per_day, slots, days, prn (kept on the line)


def _clean(text: str) -> str:
    text = to_western_digits(text or "").strip().lower()
    return re.sub(r"\s+", " ", text.replace("×", "x").replace("*", "x"))


def _days_text(days: int) -> str:
    if days == 1:
        return "لمدة يوم"
    if days == 2:
        return "لمدة يومين"
    if days % 30 == 0 and days >= 30:
        n = days // 30
        return "لمدة شهر" if n == 1 else ("لمدة شهرين" if n == 2 else f"لمدة {n} شهور")
    if days % 7 == 0 and days >= 7:
        n = days // 7
        return "لمدة أسبوع" if n == 1 else ("لمدة أسبوعين" if n == 2 else f"لمدة {n} أسابيع")
    return f"لمدة {days} أيام" if days <= 10 else f"لمدة {days} يوم"


DURATION = re.compile(
    r"(?:x|for|لمدة|مدة|ي)?\s*(\d{1,3})\s*(d|day|days|w|wk|week|weeks|m|month|months|يوم|ايام|أيام|اسبوع|أسبوع|اسابيع|أسابيع|شهر|شهور)?$"
)
_UNIT_DAYS = {"w": 7, "wk": 7, "week": 7, "weeks": 7, "اسبوع": 7, "أسبوع": 7, "اسابيع": 7, "أسابيع": 7,
              "m": 30, "month": 30, "months": 30, "شهر": 30, "شهور": 30}  # fmt: skip


def _days(token: str) -> int | None:
    """ "5", "5d", "x5", "2w", "1m", "ي 5", "5 ايام" → days."""
    m = DURATION.fullmatch(token.strip())
    if not m:
        return None
    n = int(m.group(1))
    return n * _UNIT_DAYS.get(m.group(2) or "", 1) if 0 < n <= 365 else None


def _unit(form: str, letter: str = "") -> tuple[str | None, str]:
    """The unit word for one dose, and an error ("" when fine)."""
    form = (form or "").strip()
    if letter == "ق":
        if form == "قطرة":
            return "نقطة", ""
        if form in ("قرص", ""):
            return (
                ("قرص", "")
                if form == "قرص"
                else (None, "«ق» تتقري قرص أو قطرة: اختار الدوا الأول أو اكتب الجرعة كاملة.")
            )
    if letter == "ك":
        return ("كبسولة", "") if form in ("كبسولة", "") else (None, "«ك» مش مناسبة لشكل الدوا ده.")
    if form in UNIT_BY_FORM:
        unit = UNIT_BY_FORM[form]
        if unit is None:
            return None, "للشراب اكتب الكمية بالمل، مثلًا: 5ml x3x5"
        return unit, ""
    return "", ""  # unknown form: the amount is written without a unit word ("1 ... 3 مرات")


def _qty_text(qty: str, unit: str) -> str:
    if unit == "دهان":
        return "دهان"
    if qty in ("1", "") and unit:
        return unit
    if qty == "0.5" or qty == "1/2":
        return f"نص {unit}".strip()
    return f"{qty} {unit}".strip()


def _finish(original, qty, unit, per_day=None, slots=None, days=None, prn=False, ml=None) -> Reading:
    amount = f"{ml} مل" if ml else _qty_text(qty, unit)
    if prn:
        dose = f"{amount} عند اللزوم".strip()
        if per_day:
            dose += f" (بحد أقصى {per_day} مرات يوميًا)" if per_day > 2 else f" (بحد أقصى {TIMES_AR[per_day]})"
    elif slots:
        taken = [s for s in SLOTS if slots.get(s)]
        if len(taken) == 3 and len({slots[s] for s in taken}) == 1:
            dose = f"{amount} الصبح والضهر وبالليل"
        else:
            parts = []
            for s in taken:
                n = slots[s]
                parts.append(f"{_qty_text(str(n), unit) if not ml else amount} {SLOT_AR[s]}")
            dose = " و".join(parts)
    elif per_day == 1 and unit == "دهان":
        dose = "دهان مرة يوميًا"
    else:
        dose = f"{amount} {TIMES_AR.get(per_day, f'{per_day} مرات يوميًا')}".strip()
    structure = {"qty": qty or "1", "unit": unit or "", "ml": ml or "", "per_day": per_day, "slots": slots or {},
                 "days": days, "prn": prn}  # fmt: skip
    return Reading(True, original, dose, _days_text(days) if days else "", "", structure)


def parse(text: str, form: str = "") -> Reading | None:
    """A reading of `text` as shorthand, or None when it isn't shorthand at all (then nothing is offered)."""
    original = (text or "").strip()
    t = _clean(original)
    if not t or len(t) > 40:
        return None

    # "5ml x3x5" / "5 مل 3x5" (liquids: amount in ml)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:ml|مل)\s*x?\s*(\d)(?:\s*x\s*(\d{1,3}))?", t)
    if m:
        return _finish(original, "", "", per_day=int(m.group(2)), days=int(m.group(3)) if m.group(3) else None,
                       ml=m.group(1))  # fmt: skip

    # "1x3x5", "1x3", "1/2x2x10"
    m = re.fullmatch(r"(\d(?:\.5)?|1/2)\s*x\s*(\d)(?:\s*x\s*(\d{1,3}))?", t)
    if m:
        unit, error = _unit(form)
        if error:
            return Reading(False, original, error=error)
        if not 1 <= int(m.group(2)) <= 6:
            return Reading(False, original, error="عدد المرات في اليوم مش منطقي.")
        return _finish(original, m.group(1), unit, per_day=int(m.group(2)),
                       days=int(m.group(3)) if m.group(3) else None)  # fmt: skip

    # "1-0-1", "1-1-1 5d", "0-0-1 x7", "1-0-1 2w"
    m = re.fullmatch(r"(\d(?:\.5)?)-(\d(?:\.5)?)-(\d(?:\.5)?)(?:\s+(.+))?", t)
    if m:
        counts = [m.group(1), m.group(2), m.group(3)]
        if all(c in ("0", "0.0") for c in counts):
            return Reading(False, original, error="كل الأوقات صفر.")
        days = None
        if m.group(4):
            days = _days(m.group(4))
            if days is None:
                return None
        unit, error = _unit(form)
        if error:
            return Reading(False, original, error=error)
        slots = {s: (int(float(c)) if float(c).is_integer() else float(c)) for s, c in zip(SLOTS, counts, strict=True)
                 if float(c) > 0}  # fmt: skip
        per_day = sum(1 for c in counts if float(c) > 0)
        return _finish(original, "1", unit, per_day=per_day, slots=slots, days=days)

    # Latin codes: "bid", "1 tid 5d", "1 tab bid x7", "prn", "1 hs", "2 qid prn"
    words = t.split()
    if words and any(w in FREQ_CODES or w in TIME_CODES or w == "prn" for w in words):
        qty, per_day, slot, prn, days = "1", None, None, False, None
        rest = []
        for w in words:
            if w in FREQ_CODES:
                per_day = FREQ_CODES[w]
            elif w in TIME_CODES:
                slot = TIME_CODES[w]
            elif w == "prn":
                prn = True
            elif re.fullmatch(r"\d(?:\.5)?|1/2", w) and qty == "1" and not rest and per_day is None:
                qty = w
            elif w in ("tab", "tabs", "cap", "caps"):
                continue
            else:
                rest.append(w)
        if rest:
            days = _days(" ".join(rest))
            if days is None:
                return None  # something else in there: not ours to read
        unit, error = _unit(form)
        if error:
            return Reading(False, original, error=error)
        if slot and per_day is None:
            reading = _finish(original, qty, unit, slots={slot: 1}, days=days)
            if slot == "night":
                reading.instructions = f"{_qty_text(qty, unit)} قبل النوم".strip()
            return reading
        if per_day is None and not prn:
            return None
        return _finish(original, qty, unit, per_day=per_day, days=days, prn=prn)

    # Arabic: "ق 3 ي 5", "ك 2 ي 7", "3 ي 5" (times a day, days)
    a = normalize_arabic(t)
    m = re.fullmatch(r"(?:([قك])\s*)?(\d)\s*(?:مرات|مره|مرة)?\s*ي\s*(\d{1,3})", a)
    if m:
        unit, error = _unit(form, m.group(1) or "")
        if error:
            return Reading(False, original, error=error)
        return _finish(original, "1", unit, per_day=int(m.group(2)), days=int(m.group(3)))
    return None


def looks_like(text: str) -> bool:
    """True when the text is (or tries to be) shorthand: the dose cell offers a reading for it."""
    return parse(text) is not None
