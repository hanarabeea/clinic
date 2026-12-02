"""The pre-visit questionnaire and the first-visit workspace (docs/plan/16 phase 31).

Answers come from reception, the patient (her link) or the doctor; anything not given by the doctor stays visibly
"reported" until the doctor confirms it. Confirming an answer whose question has a target also writes it where it
belongs (allergies, current medicines, chronic conditions, past history, last period), never duplicating what is
there. Questions already answered are not asked again. Nothing here infers a fact that was not said.
"""

import re
from dataclasses import dataclass, field
from datetime import date

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.arabic import normalize_arabic, to_western_digits
from apps.core.timeutils import CAIRO

from .models import AnswerSource, IntakeAnswer, IntakeKind, IntakeQuestion, IntakeTarget

NEGATIVE = {"لا", "لأ", "مفيش", "ولا حاجه", "لا يوجد", "no", "none", "nil", "مش عندي", "معنديش"}
SPLIT = re.compile(r"\s*(?:،|,|;|؛|\n|\s-\s)\s*")

# key, text, kind, choices, target, specialty, women_only
DEFAULTS = [
    ("allergy", "عندك حساسية من أي دوا أو أكل؟ (اكتبها أو «لا»)", IntakeKind.TEXT, [], IntakeTarget.ALLERGY, "", False),
    ("meds", "بتاخد أدوية بانتظام؟ إيه هي؟", IntakeKind.TEXT, [], IntakeTarget.MEDICATION, "", False),
    ("chronic", "عندك أمراض مزمنة؟ (سكر، ضغط، غدة...)", IntakeKind.TEXT, [], IntakeTarget.CHRONIC, "", False),
    ("surgery", "عملت عمليات قبل كده؟", IntakeKind.TEXT, [], IntakeTarget.SURGERY, "", False),
    ("family", "حد في العيلة عنده مرض وراثي أو مزمن؟", IntakeKind.TEXT, [], IntakeTarget.FAMILY, "", False),
    ("smoking", "بتدخن؟", IntakeKind.CHOICE, ["لا", "أيوه", "بطلت"], IntakeTarget.SOCIAL, "", False),
    ("lmp", "أول يوم في آخر دورة", IntakeKind.DATE, [], IntakeTarget.LMP, "obgyn", True),
    ("pregnant", "حامل دلوقتي؟", IntakeKind.CHOICE, ["لا", "أيوه", "مش متأكدة"], IntakeTarget.NONE, "obgyn", True),
    ("pregnancies", "عدد مرات الحمل", IntakeKind.NUMBER, [], IntakeTarget.NONE, "obgyn", True),
    ("deliveries", "عدد الولادات (طبيعي وقيصري)", IntakeKind.NUMBER, [], IntakeTarget.NONE, "obgyn", True),
    ("cesareans", "منهم كام قيصري؟", IntakeKind.NUMBER, [], IntakeTarget.NONE, "obgyn", True),
    ("miscarriages", "عدد مرات الإجهاض", IntakeKind.NUMBER, [], IntakeTarget.NONE, "obgyn", True),
    ("contraception", "وسيلة منع الحمل الحالية", IntakeKind.TEXT, [], IntakeTarget.NONE, "obgyn", True),
]  # fmt: skip


class IntakeError(Exception):
    pass


def ensure_questions(org) -> None:
    """The default questionnaire, once (a clinic that has any question keeps its own)."""
    if IntakeQuestion.objects.filter(organization=org).exists():
        return
    for order, (key, text, kind, choices, target, specialty, women) in enumerate(DEFAULTS):
        IntakeQuestion.objects.create(organization=org, key=key, text=text, kind=kind, choices=choices,
                                      target=target, specialty=specialty, women_only=women, order=order)  # fmt: skip


def questions_for(patient):
    from apps.obstetrics.services import enabled
    from apps.patients.models import Gender

    org = patient.organization
    ensure_questions(org)
    qs = IntakeQuestion.objects.filter(organization=org, is_active=True)
    if not enabled(org):
        qs = qs.exclude(specialty="obgyn")
    if patient.gender != Gender.FEMALE:
        qs = qs.filter(women_only=False)
    return list(qs.order_by("order", "id"))


def answers_of(patient) -> dict:
    return {a.question_id: a for a in IntakeAnswer.objects.filter(patient=patient).select_related("question")}


def unanswered(patient) -> list:
    answered = set(answers_of(patient))
    return [q for q in questions_for(patient) if q.pk not in answered]


def is_negative(value: str) -> bool:
    return normalize_arabic((value or "").strip().lower()).rstrip(".!") in {normalize_arabic(n) for n in NEGATIVE}


def clean_value(question, raw) -> str:
    value = " ".join(to_western_digits(str(raw or "")).split())
    if not value:
        return ""
    if question.kind == IntakeKind.NUMBER:
        if not value.isdigit() or int(value) > 30:
            raise IntakeError(_("«%(q)s»: اكتب رقم.") % {"q": question.text})
    elif question.kind == IntakeKind.DATE:
        try:
            day = date.fromisoformat(value)
        except ValueError as e:
            raise IntakeError(_("«%(q)s»: التاريخ مش مفهوم.") % {"q": question.text}) from e
        if day > timezone.localtime(timezone.now(), CAIRO).date():
            raise IntakeError(_("«%(q)s»: التاريخ لسه ماجاش.") % {"q": question.text})
    elif question.kind == IntakeKind.CHOICE and value not in (question.choices or []):
        raise IntakeError(_("«%(q)s»: اختار من الاختيارات.") % {"q": question.text})
    elif question.kind == IntakeKind.YES_NO and value not in ("أيوه", "لا"):
        raise IntakeError(_("«%(q)s»: أيوه أو لا.") % {"q": question.text})
    return value[:500]


@transaction.atomic
def save_answers(patient, data: dict, *, source=AnswerSource.RECEPTION, by=None) -> int:
    """`data` = {question pk: value}. Empty values are skipped; a changed answer is no longer confirmed. Returns how
    many answers were written."""
    wanted = {q.pk: q for q in questions_for(patient)}
    existing = answers_of(patient)
    written = 0
    errors = []
    for qid, raw in data.items():
        q = wanted.get(int(qid)) if str(qid).isdigit() else None
        if q is None:
            continue
        try:
            value = clean_value(q, raw)
        except IntakeError as e:
            errors.append(str(e))
            continue
        if not value:
            continue
        a = existing.get(q.pk)
        if a is not None and a.value == value:
            continue
        if a is None:
            a = IntakeAnswer(organization=patient.organization, patient=patient, question=q)
        a.value, a.source, a.recorded_by = value, source, by
        a.confirmed_at = a.confirmed_by = None
        if source == AnswerSource.DOCTOR:
            a.confirmed_at, a.confirmed_by = timezone.now(), by
        a.save()
        if source == AnswerSource.DOCTOR:
            _apply(a, by)
        written += 1
    if errors:
        raise IntakeError(" ".join(errors))
    return written


@transaction.atomic
def confirm(answer, *, by) -> IntakeAnswer:
    answer = IntakeAnswer.objects.select_for_update().select_related("question", "patient").get(pk=answer.pk)
    if answer.is_confirmed:
        return answer
    answer.confirmed_at, answer.confirmed_by = timezone.now(), by
    answer.save(update_fields=["confirmed_at", "confirmed_by", "updated_at"])
    _apply(answer, by)
    return answer


def confirm_all(patient, *, by) -> int:
    n = 0
    for a in IntakeAnswer.objects.filter(patient=patient, confirmed_at__isnull=True):
        confirm(a, by=by)
        n += 1
    return n


def _apply(answer, by):
    """A confirmed answer goes where it belongs in the file (only what was said; nothing twice)."""
    from apps.patients import services as patients
    from apps.patients.models import Allergy, ChronicCondition, HistoryKind

    q, patient, value = answer.question, answer.patient, answer.value
    if not value or not q.target:
        return
    if q.target == IntakeTarget.LMP:
        from apps.obstetrics.services import profile_for

        profile = profile_for(patient)
        day = date.fromisoformat(value)
        if profile.last_period is None or profile.last_period < day:
            profile.last_period = day
            profile.save(update_fields=["last_period", "updated_at"])
        return
    if is_negative(value):
        if q.target == IntakeTarget.ALLERGY and not Allergy.objects.filter(patient=patient).exists():
            mark_no_known_allergies(patient, by=by)
        return
    parts = [p for p in SPLIT.split(value) if p.strip()]
    for part in parts:
        part = part.strip()[:150]
        if q.target == IntakeTarget.ALLERGY:
            if not Allergy.objects.filter(patient=patient, name__iexact=part).exists():
                Allergy.objects.create(organization=patient.organization, patient=patient, name=part, recorded_by=by)
                type(patient).objects.filter(pk=patient.pk).update(no_known_allergies_at=None)
        elif q.target == IntakeTarget.MEDICATION:
            try:
                patients.add_medication(patient, name=part, by=by)
            except patients.MedicationError:
                pass  # already on her list
        elif q.target == IntakeTarget.CHRONIC:
            if not ChronicCondition.objects.filter(patient=patient, name__iexact=part).exists():
                ChronicCondition.objects.create(organization=patient.organization, patient=patient, name=part,
                                                recorded_by=by)  # fmt: skip
        else:
            kind = {IntakeTarget.SURGERY: HistoryKind.SURGICAL, IntakeTarget.FAMILY: HistoryKind.FAMILY,
                    IntakeTarget.SOCIAL: HistoryKind.SOCIAL}[q.target]  # fmt: skip
            if not patient.past_history.filter(kind=kind, text__iexact=part, is_removed=False).exists():
                patients.add_history(patient, kind=kind, text=part, by=by)
        if q.target == IntakeTarget.SOCIAL:
            break  # "smoking: أيوه" is one line, not a list


def mark_no_known_allergies(patient, *, by=None):
    from apps.patients.models import Allergy

    if Allergy.objects.filter(patient=patient).exists():
        raise IntakeError(_("فيه حساسية متسجلة بالفعل."))
    type(patient).objects.filter(pk=patient.pk).update(no_known_allergies_at=timezone.now(), no_known_allergies_by=by)


# --- the first-visit workspace -----------------------------------------------------------------------------------


@dataclass
class FirstVisit:
    is_first: bool
    reason: str
    known: list = field(default_factory=list)  # [(label, text, confirmed)] what is recorded
    missing: list = field(default_factory=list)  # labels of what was never recorded
    answers: list = field(default_factory=list)  # IntakeAnswer, unconfirmed first
    unanswered: int = 0
    nka: bool = False
    ob: dict = field(default_factory=dict)


def first_visit(visit, *, is_first: bool) -> FirstVisit:
    """What is known and what is missing, for a first visit (and the reported answers waiting for any visit)."""
    from apps.obstetrics import services as ob
    from apps.patients.models import HistoryKind

    patient = visit.patient
    patient.refresh_from_db(fields=["no_known_allergies_at"])
    reason = visit.appointment.reason if visit.appointment_id else ""
    answers = sorted(answers_of(patient).values(), key=lambda a: (a.is_confirmed, a.question.order))
    out = FirstVisit(is_first, reason, answers=answers, unanswered=len(unanswered(patient)),
                     nka=patient.no_known_allergies_at is not None)  # fmt: skip
    if not is_first:
        return out
    allergies = [a.name for a in patient.allergies.all()]
    chronic = [c.name for c in patient.chronic_conditions.all()]
    meds = [m.name for m in patient.medications.active()]
    history = list(patient.past_history.filter(is_removed=False))
    if allergies:
        out.known.append((_("الحساسية"), "، ".join(allergies), True))
    elif out.nka:
        out.known.append((_("الحساسية"), _("مفيش حساسية معروفة"), True))
    else:
        out.missing.append(_("الحساسية"))
    for label, values in ((_("أمراض مزمنة"), chronic), (_("أدوية مستمرة"), meds)):
        if values:
            out.known.append((label, "، ".join(values), True))
        else:
            out.missing.append(label)
    for kind, label in ((HistoryKind.SURGICAL, _("عمليات سابقة")), (HistoryKind.FAMILY, _("تاريخ عائلي"))):
        items = [h.text for h in history if h.kind == kind]
        if items:
            out.known.append((label, "، ".join(items), True))
        else:
            out.missing.append(label)
    if ob.enabled(patient.organization) and ob.applies_to(patient):
        profile = ob.profile_for(patient)
        pregnancy = ob.active_pregnancy(patient)
        counts = ob.gpal(patient)
        out.ob = {"lmp": profile.last_period, "pregnancy": pregnancy,
                  "ga": pregnancy.ga(ob.today()) if pregnancy else None, "gpal": counts}  # fmt: skip
        if profile.last_period is None and pregnancy is None:
            out.missing.append(_("آخر دورة"))
    return out
