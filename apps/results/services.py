"""The results loop (plan 15 §2.2): asked for → waiting → entered (flagged) → reviewed by the doctor.

- `pending(org)`: the lab / imaging requests on final prescriptions of the last `PENDING_DAYS` days with no result row
  (not even "not done"): what reception chases and the doctor waits for.
- `record()`: one row per value, flagged against the catalog's range (the pregnancy range when she had a followed
  pregnancy on that day), optional scan attached; a blood group result also fills the obstetric profile when empty.
- `to_review(org)`: entered and not yet seen by a doctor, abnormal first. `review()` marks them seen.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.timeutils import CAIRO

from . import catalog
from .models import LabResult

PENDING_DAYS = 120
TREND_POINTS = 8


class ResultError(Exception):
    pass


def today() -> date:
    return timezone.localtime(timezone.now(), CAIRO).date()


def _pregnant_on(patient, day) -> bool:
    from apps.obstetrics.models import Pregnancy, PregnancyStatus

    if patient.gender != "female":
        return False
    for p in Pregnancy.objects.filter(patient=patient).exclude(status=PregnancyStatus.TRANSFERRED):
        start = p.edd - timedelta(days=280)
        end = p.ended_on or p.edd + timedelta(days=21)
        if start <= day <= end:
            return True
    return False


# --- what is waiting ------------------------------------------------------------------------------------------


def pending(org, *, patient=None, doctor=None, days=PENDING_DAYS):
    from apps.prescriptions.models import PrescriptionRequest, RxStatus

    since = timezone.now() - timedelta(days=days)
    qs = (
        PrescriptionRequest.objects.filter(
            organization=org,
            prescription__status=RxStatus.FINAL,
            prescription__issued_at__gte=since,
            results__isnull=True,
        )
        .select_related("prescription", "prescription__patient", "prescription__doctor")
        .order_by("prescription__issued_at", "order", "id")
    )
    if patient is not None:
        qs = qs.filter(prescription__patient=patient)
    if doctor is not None:
        qs = qs.filter(prescription__doctor=doctor)
    return qs


def to_review(org, *, patient=None):
    qs = LabResult.objects.for_org(org).filter(reviewed_at__isnull=True, is_removed=False)
    if patient is not None:
        qs = qs.filter(patient=patient)
    abnormal_first = Case(When(flag="", then=Value(1)), default=Value(0), output_field=IntegerField())
    return qs.select_related("patient", "request").order_by(abnormal_first, "-taken_on", "id")


# --- entering ---------------------------------------------------------------------------------------------------


@dataclass
class Entry:
    test: str  # catalog key, or "" for a free result
    name: str = ""
    raw: str = ""  # what was typed / picked


def _number(raw: str):
    text = (raw or "").strip().replace(",", ".").translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789."))
    if not text:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() and abs(value) < Decimal("1000000") else None


@transaction.atomic
def record(patient, values, *, by, request=None, taken_on=None, attachment=None, notes="") -> list[LabResult]:
    """Save the values of one result paper. `values` = [Entry]; an empty one is skipped. A paper with no value at all
    needs a scan (`attachment`) to be worth saving."""
    if request is not None:
        if request.prescription.patient_id != patient.pk:
            raise ResultError(_("الطلب ده مش لنفس المريض."))
        if request.results.exists():
            raise ResultError(_("النتيجة دي متسجلة قبل كده."))
    taken_on = taken_on or today()
    if taken_on > today():
        raise ResultError(_("تاريخ التحليل مينفعش يكون في المستقبل."))
    pregnant = _pregnant_on(patient, taken_on)
    rows = []
    for v in values:
        raw = (v.raw or "").strip()
        if not raw:
            continue
        test = catalog.TESTS.get(v.test)
        row = LabResult(
            organization=patient.organization, patient=patient, request=request, test=test.key if test else "",
            name=(test.name if test else (v.name or (request.name if request else ""))).strip()[:150],
            taken_on=taken_on, attachment=attachment, notes=notes.strip()[:300], entered_by=by,
        )  # fmt: skip
        if not row.name:
            raise ResultError(_("اكتب اسم التحليل."))
        if test is not None and test.qualitative:
            if raw not in test.choices:
                raise ResultError(_("%(t)s: اختار من الاختيارات.") % {"t": test.name})
            row.value_text = raw
        elif test is not None:
            number = _number(raw)
            if number is None:
                raise ResultError(_("%(t)s: اكتب رقم.") % {"t": test.name})
            row.value_num, row.unit = number, test.unit
            row.ref_low, row.ref_high = test.range(pregnant)
        else:  # a free result: a number when it is one, else the text as written
            number = _number(raw)
            if number is not None:
                row.value_num = number
            else:
                row.value_text = raw[:300]
        row.flag = catalog.flag(test, row.value_num, row.value_text, pregnant) if test else ""
        rows.append(row)
    if not rows:
        if attachment is None:
            raise ResultError(_("اكتب النتيجة أو ارفع صورتها."))
        rows.append(LabResult(
            organization=patient.organization, patient=patient, request=request,
            name=(request.name if request else _("نتيجة مرفقة"))[:150], taken_on=taken_on, attachment=attachment,
            value_text=_("في المرفق"), notes=notes.strip()[:300], entered_by=by,
        ))  # fmt: skip
    LabResult.objects.bulk_create(rows)
    _fill_blood_group(patient, rows)
    return rows


def _fill_blood_group(patient, rows) -> None:
    from apps.obstetrics.models import ObstetricProfile

    group = next((r.value_text for r in rows if r.test == "blood_group"), "")
    if group and patient.gender == "female":
        profile, _created = ObstetricProfile.objects.get_or_create(
            patient=patient, defaults={"organization": patient.organization}
        )
        if not profile.blood_group:
            profile.blood_group = group
            profile.save(update_fields=["blood_group", "updated_at"])


@transaction.atomic
def not_done(request, *, by, reason="") -> LabResult:
    if request.results.exists():
        raise ResultError(_("النتيجة دي متسجلة قبل كده."))
    return LabResult.objects.create(
        organization=request.organization, patient=request.prescription.patient, request=request, name=request.name,
        taken_on=today(), not_done=True, notes=(reason or "").strip()[:300], entered_by=by, reviewed_by=by,
        reviewed_at=timezone.now(),
    )  # fmt: skip


def remove(result, *, by=None) -> None:
    """A row entered by mistake, before the doctor saw it: hidden (the request is waiting again if it was its last)."""
    if result.reviewed_at is not None and not result.not_done:
        raise ResultError(_("الدكتور شاف النتيجة دي. اكتب الصح كنتيجة جديدة."))
    result.is_removed = True
    result.save(update_fields=["is_removed", "updated_at"])
    if result.request_id and not result.request.results.filter(is_removed=False).exists():
        # nothing left for this request: free it (removed rows keep their history, the link goes)
        LabResult.objects.filter(request=result.request, is_removed=True).update(request=None)


def review(results, *, by, note="") -> int:
    ids = [r.pk for r in results]
    return LabResult.objects.filter(pk__in=ids, reviewed_at__isnull=True).update(
        reviewed_by=by, reviewed_at=timezone.now(), review_note=(note or "").strip()[:300], updated_at=timezone.now()
    )


# --- reading ----------------------------------------------------------------------------------------------------


@dataclass
class Trend:
    key: str
    name: str
    unit: str
    points: list  # newest first

    @property
    def latest(self):
        return self.points[0] if self.points else None


def trends(patient) -> list[Trend]:
    """Every test this patient has values for, newest value first, a few earlier ones for the trend."""
    rows = LabResult.objects.filter(patient=patient, is_removed=False, not_done=False).order_by("-taken_on", "-id")
    groups: dict[str, Trend] = {}
    for r in rows:
        key = r.test or f"free:{r.name.lower()}"
        trend = groups.get(key)
        if trend is None:
            trend = groups[key] = Trend(key=key, name=r.name, unit=r.unit, points=[])
        if len(trend.points) < TREND_POINTS:
            trend.points.append(r)
    return sorted(groups.values(), key=lambda t: (not any(p.flag for p in t.points[:1]), t.name.lower()))


def for_window(patient, keys, start: date) -> dict:
    """{test key: latest result taken on or after `start`} for the pregnancy schedule."""
    rows = LabResult.objects.filter(patient=patient, test__in=keys, taken_on__gte=start, is_removed=False,
                                    not_done=False).order_by("-taken_on", "-id")  # fmt: skip
    out = {}
    for r in rows:
        out.setdefault(r.test, r)
    return out
