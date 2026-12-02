"""The patient's medication schedule (docs/plan/16 phase 32): the approved prescription, line by line, in plain Arabic,
with morning / midday / night only where the prescription says so. A time is never invented: "مرتين يوميًا" stays
"مرتين يوميًا"; the times come from a shorthand read as `1-0-1` or from words the doctor wrote (الصبح، الضهر، بالليل،
قبل النوم).
"""

from dataclasses import dataclass, field

from apps.core.arabic import normalize_arabic

SLOT_WORDS = {
    "morning": ("الصبح", "صباحا", "صباحًا", "الفطار", "على الريق"),
    "noon": ("الضهر", "الظهر", "الغدا", "الغداء"),
    "night": ("بالليل", "مساء", "مساءً", "قبل النوم", "العشا", "العشاء", "ليلا"),
}
SLOT_LABEL = {"morning": "الصبح", "noon": "الضهر", "night": "بالليل"}


@dataclass
class Row:
    name: str
    dose: str
    duration: str
    slots: list = field(default_factory=list)  # ["morning", "night"] only when the prescription says so
    as_needed: bool = False
    substitute: bool = False


def _slots(item) -> list:
    parsed = item.dose_parsed or {}
    if parsed.get("slots"):
        return [s for s in ("morning", "noon", "night") if parsed["slots"].get(s)]
    text = normalize_arabic(item.instructions or "")
    return [s for s, words in SLOT_WORDS.items() if any(normalize_arabic(w) in text for w in words)]


def rows(rx) -> list[Row]:
    out = []
    for it in rx.items.all():
        text = it.instructions or ""
        out.append(Row(
            name=it.drug_name, dose=text, duration=it.duration or "", slots=_slots(it),
            as_needed="عند اللزوم" in text or bool((it.dose_parsed or {}).get("prn")), substitute=it.allow_substitute,
        ))  # fmt: skip
    return out


def text(rx) -> str:
    """The schedule as a WhatsApp message body (inserted as {schedule})."""
    lines = []
    for n, r in enumerate(rows(rx), 1):
        line = f"{n}) {r.name}: {r.dose}" if r.dose else f"{n}) {r.name}"
        if r.duration:
            line += f"، {r.duration}"
        lines.append(line)
        if r.slots:
            lines.append("   " + " / ".join(SLOT_LABEL[s] for s in r.slots))
        if r.substitute:
            lines.append("   (أو أي بديل بنفس المادة الفعالة)")
    if rx.advice:
        lines.append(f"نصايح: {rx.advice}")
    if rx.next_visit_date:
        lines.append(f"الزيارة الجاية: {rx.next_visit_date:%d/%m/%Y}")
    return "\n".join(lines)
