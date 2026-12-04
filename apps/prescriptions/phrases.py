"""Ready dose phrases (الجمل الجاهزة): the chips under the prescription lines that fill the dose and duration cells.

One list per clinic, grouped by kind (dose / how often / when / how long). A click adds the phrase to the line the
doctor was on: "قرص" + "مرة يوميًا" + "بعد الغدا" → "قرص مرة يوميًا بعد الغدا". The clinic edits the list in
Settings → "الجمل الجاهزة"; phrases are plain wording, not records, so a removed one is really deleted.
"""

from dataclasses import dataclass

from django.db import transaction
from django.db.models import Max

from apps.core.arabic import normalize_arabic

from .models import DosePhrase, PhraseKind

MAX_LENGTH = 100
MAX_PER_KIND = 40

DEFAULTS = [
    (PhraseKind.DOSE, ["قرص", "½ قرص", "قرصين", "كبسولة", "5 مل", "10 مل", "نقطتين", "بخة"]),
    (PhraseKind.FREQUENCY, ["مرة يوميًا", "مرتين يوميًا", "3 مرات يوميًا", "كل 12 ساعة", "كل 8 ساعات",
                            "كل 6 ساعات", "عند اللزوم"]),
    (PhraseKind.TIMING, ["الصبح", "الضهر", "بالليل", "قبل النوم", "على الريق", "قبل الأكل", "بعد الأكل",
                         "بعد الفطار", "بعد الغدا", "بعد العشا"]),
    (PhraseKind.DURATION, ["لمدة 3 أيام", "لمدة 5 أيام", "لمدة 7 أيام", "لمدة 10 أيام", "لمدة شهر", "باستمرار"]),
]  # fmt: skip


class PhraseError(ValueError):
    pass


@dataclass
class Group:
    kind: str
    label: str
    phrases: list


def _key(text: str) -> str:
    return normalize_arabic(" ".join((text or "").split()))


def ensure(org) -> int:
    """The default list for a clinic that has no phrases yet (never touches a clinic that has some)."""
    if DosePhrase.objects.filter(organization=org).exists():
        return 0
    rows = [
        DosePhrase(organization=org, kind=kind, text=text, order=order)
        for kind, texts in DEFAULTS
        for order, text in enumerate(texts)
    ]
    DosePhrase.objects.bulk_create(rows)
    return len(rows)


def grouped(org, phrases=None) -> list[Group]:
    """Every kind in a fixed order, each with its phrases in the clinic's order (empty kinds included)."""
    rows = list(phrases if phrases is not None else DosePhrase.objects.filter(organization=org))
    return [Group(kind, label, [p for p in rows if p.kind == kind]) for kind, label in PhraseKind.choices]


def _clean(text: str) -> str:
    text = " ".join((text or "").split())
    if not text:
        raise PhraseError("اكتب الجملة.")
    if len(text) > MAX_LENGTH:
        raise PhraseError(f"الجملة أطول من {MAX_LENGTH} حرف.")
    return text


def _duplicate(org, kind, text, exclude=None) -> bool:
    qs = DosePhrase.objects.filter(organization=org, kind=kind)
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    key = _key(text)
    return any(_key(t) == key for t in qs.values_list("text", flat=True))


@transaction.atomic
def add(org, kind: str, text: str) -> DosePhrase:
    if kind not in PhraseKind.values:
        raise PhraseError("اختار نوع الجملة.")
    text = _clean(text)
    if _duplicate(org, kind, text):
        raise PhraseError("الجملة دي موجودة بالفعل.")
    qs = DosePhrase.objects.filter(organization=org, kind=kind)
    if qs.count() >= MAX_PER_KIND:
        raise PhraseError(f"الحد {MAX_PER_KIND} جملة في كل نوع.")
    last = qs.aggregate(m=Max("order"))["m"]
    return DosePhrase.objects.create(organization=org, kind=kind, text=text, order=0 if last is None else last + 1)


def rename(phrase: DosePhrase, text: str) -> DosePhrase:
    text = _clean(text)
    if _duplicate(phrase.organization, phrase.kind, text, exclude=phrase):
        raise PhraseError("الجملة دي موجودة بالفعل.")
    phrase.text = text
    phrase.save(update_fields=["text"])
    return phrase


def remove(phrase: DosePhrase) -> None:
    phrase.delete()


@transaction.atomic
def move(phrase: DosePhrase, direction: str) -> None:
    """Up / down inside its own kind; renumbers the kind so equal orders can't stick."""
    rows = list(DosePhrase.objects.select_for_update().filter(organization=phrase.organization, kind=phrase.kind))
    ids = [p.pk for p in rows]
    i = ids.index(phrase.pk)
    j = i - 1 if direction == "up" else i + 1
    if not 0 <= j < len(rows):
        return
    rows[i], rows[j] = rows[j], rows[i]
    for order, p in enumerate(rows):
        if p.order != order:
            p.order = order
            p.save(update_fields=["order"])


@transaction.atomic
def add_missing_defaults(org) -> int:
    """Puts back the default phrases the clinic doesn't have (at the end of each kind); edits are kept."""
    n = 0
    for kind, texts in DEFAULTS:
        for text in texts:
            if not _duplicate(org, kind, text):
                add(org, kind, text)
                n += 1
    return n
