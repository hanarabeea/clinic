"""Prescription preparation (docs/plan/16-smart-consultation.md, phase 29): suggestions the doctor may add with one
press. **Nothing here writes to a prescription**: `suggestions()` only reads, and `accept()` adds the one line the
doctor pressed, through the usual `services.add_item`, marked with where it came from and why.

Learned only from this doctor's **approved** prescriptions (final, not voided, not replaced by a later revision, issued
after the doctor's reset), and only patterns seen at least `MIN_SUPPORT` times: prescribing often is not proof of being
right, so a suggestion always says how often and goes through the same safety checks as a typed line.

Three kinds:
- previous: a returning patient's last approved prescription, line by line (a current medicine she stopped since is
  left out, and says so);
- diagnosis: what this doctor prescribed before for the diagnosis written in this visit;
- paired: once a line is on the prescription, what this doctor usually writes with it.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.db.models import Exists, OuterRef
from django.utils.translation import gettext as _

from apps.core.arabic import normalize_arabic

from . import safety, services
from .models import ItemSource, PrescribingPreference, Prescription, PrescriptionItem, RxStatus

MIN_SUPPORT = 3  # approved prescriptions showing the pattern
MIN_SHARE = 0.3  # of the prescriptions for that diagnosis / with that drug
HISTORY_LIMIT = 3000  # most recent approved lines looked at
PER_KIND = 6


def key_of(drug_id, drug_name) -> str:
    return f"d{drug_id}" if drug_id else "n" + " ".join(normalize_arabic((drug_name or "").lower()).split())


def norm_tag(tag: str) -> str:
    return " ".join(normalize_arabic((tag or "").lower()).split())


@dataclass
class Suggestion:
    kind: str  # ItemSource value
    key: str
    drug: object
    drug_name: str
    form: str
    instructions: str
    duration: str
    reason: str
    support: int = 0
    flags: list = field(default_factory=list)  # safety tags (allergy / pregnancy / lactation) shown on the chip

    @property
    def token(self) -> str:
        return f"{self.kind}:{self.key}"


# --- what the doctor approved ------------------------------------------------------------------------------------


def approved(doctor, pref=None):
    """This doctor's approved, still-valid prescription lines, newest first."""
    pref = pref or PrescribingPreference.for_doctor(doctor)
    replaced = Prescription.objects.filter(revision_of=OuterRef("prescription_id"), status=RxStatus.FINAL)
    qs = (
        PrescriptionItem.objects.filter(prescription__doctor=doctor, prescription__status=RxStatus.FINAL)
        .exclude(Exists(replaced))
        .select_related("drug", "prescription__visit")
        .order_by("-prescription__issued_at", "order")
    )
    if pref.learn_since:
        qs = qs.filter(prescription__issued_at__gte=pref.learn_since)
    hidden = set(pref.hidden)
    return [it for it in qs[:HISTORY_LIMIT] if key_of(it.drug_id, it.drug_name) not in hidden]


@dataclass
class Learned:
    key: str
    drug: object
    drug_name: str
    form: str
    count: int
    instructions: str  # the most used
    duration: str
    diagnoses: list  # [(tag, count)]


def _tags_of(rx) -> list:
    return (rx.visit.diagnosis_tags or []) if rx.visit_id else []


def _usual(items):
    """The most used (dose, duration) among these lines, the latest winning a tie."""
    counts = Counter((it.instructions, it.duration) for it in items)
    best = max(counts.values())
    for it in items:  # newest first
        if counts[(it.instructions, it.duration)] == best:
            return it.instructions, it.duration
    return "", ""


def learned(doctor, pref=None) -> list[Learned]:
    """Per drug: how often, the usual dose and duration, the diagnoses it went with (for the review screen)."""
    lines = approved(doctor, pref)
    by_key = defaultdict(list)
    for it in lines:
        by_key[key_of(it.drug_id, it.drug_name)].append(it)
    out = []
    for key, items in by_key.items():
        rx_count = len({it.prescription_id for it in items})
        tags = Counter(norm_tag(t) for it in items for t in _tags_of(it.prescription))
        instructions, duration = _usual(items)
        first = items[0]
        out.append(Learned(key, first.drug, first.drug_name, first.form, rx_count, instructions, duration,
                           tags.most_common(3)))  # fmt: skip
    out.sort(key=lambda x: (-x.count, x.drug_name.lower()))
    return out


# --- suggestions for one prescription ----------------------------------------------------------------------------


def _line(kind, items, reason, support):
    first = items[0]
    instructions, duration = _usual(items)
    return Suggestion(kind=kind, key=key_of(first.drug_id, first.drug_name), drug=first.drug,
                      drug_name=first.drug_name, form=first.form, instructions=instructions, duration=duration,
                      reason=reason, support=support)  # fmt: skip


def _by_rx(lines):
    by_rx = defaultdict(list)
    for it in lines:
        by_rx[it.prescription_id].append(it)
    return by_rx


def for_diagnosis(visit, lines) -> list[Suggestion]:
    tags = {norm_tag(t) for t in (visit.diagnosis_tags or []) if norm_tag(t)}
    if not tags:
        return []
    by_rx = _by_rx(lines)
    tag_sets = {pk: {norm_tag(t) for t in _tags_of(items[0].prescription)} for pk, items in by_rx.items()}
    out = {}
    for tag in tags:
        rx_ids = [
            pk for pk, items in by_rx.items() if items[0].prescription.visit_id != visit.pk and tag in tag_sets[pk]
        ]
        if len(rx_ids) < MIN_SUPPORT:
            continue
        per_drug = defaultdict(list)
        for pk in rx_ids:
            for it in by_rx[pk]:
                per_drug[key_of(it.drug_id, it.drug_name)].append(it)
        for key, items in per_drug.items():
            support = len({it.prescription_id for it in items})
            if support < MIN_SUPPORT or support / len(rx_ids) < MIN_SHARE:
                continue
            reason = _("كتبته في %(n)s من %(t)s روشتات لـ«%(d)s»") % {"n": support, "t": len(rx_ids), "d": tag}
            if key not in out or out[key].support < support:
                out[key] = _line(ItemSource.DIAGNOSIS, items, reason, support)
    return sorted(out.values(), key=lambda s: -s.support)[:PER_KIND]


def for_previous(rx) -> list[Suggestion]:
    """The patient's last approved prescription (any doctor of the clinic), line by line."""
    earlier = Prescription.objects.filter(patient=rx.patient, status=RxStatus.FINAL).exclude(pk=rx.pk)
    if rx.visit_id:
        earlier = earlier.exclude(visit_id=rx.visit_id)  # a revision of today's prescription is not "last time"
    last = (
        earlier.exclude(Exists(Prescription.objects.filter(revision_of=OuterRef("pk"), status=RxStatus.FINAL)))
        .order_by("-issued_at")
        .first()
    )
    if last is None:
        return []
    stopped = {
        key_of(m.drug_id, m.name)
        for m in rx.patient.medications.filter(stopped_on__isnull=False, stopped_on__gte=last.issued_at.date())
    }
    when = last.issued_at.date()
    out = []
    for it in last.items.select_related("drug"):
        key = key_of(it.drug_id, it.drug_name)
        if key in stopped:
            continue  # she stopped it since: not proposed again
        reason = _("في روشتة %(d)s") % {"d": when.strftime("%d/%m/%Y")}
        s = _line(ItemSource.PREVIOUS, [it], reason, 1)
        s.instructions, s.duration = it.instructions, it.duration  # exactly as it was written for her
        out.append(s)
    return out


def for_paired(rx, lines) -> list[Suggestion]:
    present = [key_of(it.drug_id, it.drug_name) for it in rx.items.all()]
    if not present:
        return []
    by_rx = _by_rx(lines)
    keysets = {pk: {key_of(it.drug_id, it.drug_name) for it in items} for pk, items in by_rx.items()}
    out = {}
    for anchor in present:
        with_anchor = [pk for pk, keys in keysets.items() if anchor in keys]
        if len(with_anchor) < MIN_SUPPORT:
            continue
        anchor_name = next(it.drug_name for it in by_rx[with_anchor[0]] if key_of(it.drug_id, it.drug_name) == anchor)
        together = defaultdict(list)
        for pk in with_anchor:
            for it in by_rx[pk]:
                k = key_of(it.drug_id, it.drug_name)
                if k != anchor:
                    together[k].append(it)
        for key, items in together.items():
            support = len({it.prescription_id for it in items})
            if support < MIN_SUPPORT or support / len(with_anchor) < MIN_SHARE:
                continue
            reason = _("بتكتبه مع %(a)s (%(n)s من %(t)s)") % {"a": anchor_name, "n": support, "t": len(with_anchor)}
            if key not in out or out[key].support < support:
                out[key] = _line(ItemSource.PAIRED, items, reason, support)
    return sorted(out.values(), key=lambda s: -s.support)[:PER_KIND]


@dataclass
class Box:
    enabled: bool
    previous: list
    diagnosis: list
    paired: list
    enough_history: bool

    @property
    def any(self) -> bool:
        return bool(self.previous or self.diagnosis or self.paired)


def suggestions(rx) -> Box:
    """Everything the suggestion box shows for this draft. Lines already on it are never suggested again."""
    pref = PrescribingPreference.for_doctor(rx.doctor)
    if not rx.is_editable or not pref.enabled:
        return Box(pref.enabled, [], [], [], True)
    lines = approved(rx.doctor, pref)
    on_rx = {key_of(it.drug_id, it.drug_name) for it in rx.items.all()}
    hidden = set(pref.hidden)
    groups = []
    for found in (for_previous(rx), for_diagnosis(rx.visit, lines) if rx.visit_id else [], for_paired(rx, lines)):
        groups.append([s for s in found if s.key not in on_rx and s.key not in hidden])
    seen = set()  # one drug once, in the first group that has it
    for group in groups:
        group[:] = [s for s in group if not (s.key in seen or seen.add(s.key))]
    previous, diagnosis, paired = groups
    _flag(rx, previous + diagnosis + paired)
    enough = len({it.prescription_id for it in lines}) >= MIN_SUPPORT
    return Box(True, previous, diagnosis, paired, enough)


def _flag(rx, found):
    """The safety tags a typed line would get, shown on the chip before it is added (the full checks run after)."""
    if not found:
        return
    state = safety.patient_state(rx.patient)
    allergy_terms = [(a.name, safety.allergy_terms(a.name)) for a in rx.patient.allergies.all()]
    for s in found:
        hay = safety.drug_haystack(PrescriptionItem(drug=s.drug, drug_name=s.drug_name))
        for name, terms in allergy_terms:
            if any(t and t in hay for t in terms):
                s.flags.append({"level": safety.AVOID, "label": _("حساسية: %(n)s") % {"n": name}})
        if s.drug is not None:
            s.flags += safety.drug_flags(s.drug, state)


def accept(rx, token: str, *, by=None):
    """The doctor pressed "أضف" on a suggestion: it is looked up again (the browser only sends which one) and added as
    a line marked with its source. Returns the new item, or None when it is no longer offered."""
    box = suggestions(rx)
    match = next((s for s in box.previous + box.diagnosis + box.paired if s.token == token), None)
    if match is None:
        return None
    return services.add_item(
        rx, drug=match.drug, drug_name=match.drug_name, instructions=match.instructions, duration=match.duration,
        form=match.form, source=match.kind, source_reason=match.reason[:200],
    )  # fmt: skip


def accept_all(rx, kind: str, *, by=None) -> int:
    box = suggestions(rx)
    group = {ItemSource.PREVIOUS: box.previous, ItemSource.DIAGNOSIS: box.diagnosis, ItemSource.PAIRED: box.paired}
    added = 0
    for s in group.get(kind, []):
        if accept(rx, s.token, by=by):
            added += 1
    return added


# --- the doctor's control over it ----------------------------------------------------------------------------------


def hide(doctor, key: str):
    pref = PrescribingPreference.for_doctor(doctor)
    if key and key not in pref.hidden:
        pref.hidden = [*pref.hidden, key]
        pref.save(update_fields=["hidden", "updated_at"])


def unhide(doctor, key: str):
    pref = PrescribingPreference.for_doctor(doctor)
    pref.hidden = [k for k in pref.hidden if k != key]
    pref.save(update_fields=["hidden", "updated_at"])


def set_enabled(doctor, enabled: bool):
    pref = PrescribingPreference.for_doctor(doctor)
    pref.enabled = enabled
    pref.save(update_fields=["enabled", "updated_at"])


def reset(doctor, now=None):
    """Forget what was learned: only approvals from now on count (nothing is deleted)."""
    from django.utils import timezone

    pref = PrescribingPreference.for_doctor(doctor)
    pref.learn_since = now or timezone.now()
    pref.hidden = []
    pref.save(update_fields=["learn_since", "hidden", "updated_at"])
