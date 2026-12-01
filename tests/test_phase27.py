"""Phase 27 (docs/plan/15-enhancements.md §2.7, §5.5, §5.6): what happened since the last visit, waiting times, and
the owner's nightly summary."""

# ruff: noqa: F811
from datetime import datetime, timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from apps.clinical import workspace
from apps.clinical.models import Visit, VisitStatus
from apps.core.timeutils import CAIRO
from apps.dashboard import digest, services
from apps.doctors.models import Doctor
from apps.notifications.models import Event, InboundMessage, NotificationSettings, ScheduledMessage
from apps.patients.models import Allergy, CurrentMedication
from apps.results.models import LabResult
from apps.scheduling.models import Appointment, AppointmentStatus
from tests.test_phase26 import NOW, clinic, clock, gateway  # noqa: F401


def _appt(clinic, start, status=AppointmentStatus.COMPLETED, doctor=None, **times):
    doctor = doctor or clinic["doctor"]
    return Appointment.objects.create(
        organization=clinic["org"], patient=clinic["mona"], doctor=doctor, visit_type=clinic["vt"],
        date=timezone.localtime(start, CAIRO).date(), start_at=start, end_at=start + timedelta(minutes=30),
        status=status, price=Decimal("300"), **times,
    )  # fmt: skip


def _visit(clinic, start, finished=True, doctor=None, **fields):
    appt = _appt(clinic, start, doctor=doctor)
    return Visit.objects.create(
        organization=clinic["org"], appointment=appt, patient=clinic["mona"], doctor=doctor or clinic["doctor"],
        started_at=start, finished_at=start + timedelta(minutes=20) if finished else None,
        status=VisitStatus.FINISHED if finished else VisitStatus.OPEN, **fields,
    )  # fmt: skip


# --- since the last visit ------------------------------------------------------------------------------------------


def test_what_happened_since_the_last_visit(client, clinic, clock):
    org, mona = clinic["org"], clinic["mona"]
    clock.move_to(NOW - timedelta(days=30))
    first = _visit(clinic, NOW - timedelta(days=30))
    assert workspace.since_last(first, None) == []

    clock.move_to(NOW - timedelta(days=20))
    other_doctor = Doctor.objects.create(organization=org, name_ar="هالة", title_ar="د.")
    _visit(clinic, NOW - timedelta(days=20), doctor=other_doctor, diagnosis="التهاب لوز")
    clock.move_to(NOW - timedelta(days=10))
    _appt(clinic, NOW - timedelta(days=10), status=AppointmentStatus.NO_SHOW)
    clock.move_to(NOW)
    Allergy.objects.create(organization=org, patient=mona, name="أسبرين")
    CurrentMedication.objects.create(organization=org, patient=mona, name="Eltroxin 50")
    LabResult.objects.create(organization=org, patient=mona, name="Hemoglobin", taken_on=NOW.date(),
                             value_num=Decimal("8.9"), flag="low")  # fmt: skip
    LabResult.objects.create(organization=org, patient=mona, name="TSH", taken_on=NOW.date(), value_num=Decimal("2"))
    InboundMessage.objects.create(organization=org, patient=mona, from_number=mona.phone, body="عندي صداع من امبارح",
                                  provider_message_id="x1")  # fmt: skip
    today = _visit(clinic, NOW, finished=False)

    assert workspace.previous_visit(today).doctor == other_doctor  # the snapshot's "last visit": any doctor
    since = workspace.snapshot(today)["since"]  # measured from her last visit with this doctor
    texts = [s.text for s in since]
    assert texts[0] == "حساسية جديدة: أسبرين" and since[0].tone == "danger"  # the most important first
    assert "نتايج برة الطبيعي: Hemoglobin" in texts  # TSH is normal: not listed
    assert "غابت عن 1 ميعاد" in texts
    assert any(t.startswith("كشف عند د. هالة") and "التهاب لوز" in t for t in texts)
    assert "دوا مستمر جديد: Eltroxin 50" in texts
    assert "بعتت للعيادة: عندي صداع من امبارح" in texts

    client.force_login(clinic["owner"])
    html = client.get(reverse("clinical:visit", args=[today.pk])).content.decode()
    assert 'id="since-last"' in html and "أسبرين" in html


# --- waiting times -------------------------------------------------------------------------------------------------


def test_waiting_times_per_doctor_and_hour(client, clinic):
    org = clinic["org"]
    day = NOW.date()
    base = datetime(2026, 1, 2, 9, 0, tzinfo=CAIRO)
    for start_min, late, wait, consult in ((0, 5, 10, 15), (30, 0, 20, 15), (60, -5, 30, 25)):
        start = base + timedelta(minutes=start_min)
        arrived = start + timedelta(minutes=late)
        called = arrived + timedelta(minutes=wait)
        _appt(clinic, start, arrived_at=arrived, called_at=called, completed_at=called + timedelta(minutes=consult))
    _appt(clinic, base + timedelta(hours=2), status=AppointmentStatus.NO_SHOW)  # not counted

    total, by_doctor, by_hour = services.waiting_times(org, day, day)
    assert total.visits == 3 and total.wait_avg == 20 and total.wait_median == 20
    assert round(total.consult_avg, 1) == 18.3
    assert total.late_avg == 2.5  # the one who came early is not "late" by a negative number
    assert [d.label for d in by_doctor] == ["د. سارة علي"]
    assert [(h.label, h.visits) for h in by_hour] == [("9:00 AM", 3)]  # arrived 9:05, 9:30, 9:55

    client.force_login(clinic["owner"])
    html = client.get(reverse("dashboard:report_waiting"), {"from": "2026-01-02", "to": "2026-01-02"}).content.decode()
    assert "أوقات الانتظار" in html and "9:00 AM" in html
    client.force_login(clinic["staff"])
    assert client.get(reverse("dashboard:report_waiting")).status_code == 403


# --- the owner's nightly summary -------------------------------------------------------------------------------------


def test_the_nightly_summary_goes_once_and_names_nobody(clinic, gateway, clock):
    org = clinic["org"]
    owner = clinic["owner"]
    owner.email = "owner@example.com"
    owner.save()
    base = datetime(2026, 1, 2, 9, 0, tzinfo=CAIRO)
    _appt(clinic, base, arrived_at=base, called_at=base + timedelta(minutes=12),
          completed_at=base + timedelta(minutes=30))  # fmt: skip
    LabResult.objects.create(organization=org, patient=clinic["mona"], name="Hemoglobin", taken_on=NOW.date(),
                             value_num=Decimal("8.9"), flag="low")  # fmt: skip

    text = digest.build(org, NOW.date())
    assert "الزيارات: 1" in text and "متوسط الانتظار: 12 دقيقة" in text
    assert "نتايج برة الطبيعي مستنية الدكتور: 1" in text
    assert "منى" not in text and clinic["mona"].phone not in text

    ns = NotificationSettings.for_org(org)
    assert digest.send_due() == 0  # switched off by default
    ns.digest_enabled, ns.digest_whatsapp, ns.digest_hour = True, "+201112223334", 22
    ns.save()
    assert digest.send_due() == 0  # 10 in the morning: not yet
    clock.move_to(datetime(2026, 1, 2, 22, 5, tzinfo=CAIRO))
    assert digest.send_due() == 2  # WhatsApp + the owner's e-mail
    assert digest.send_due() == 0  # once a day
    rows = ScheduledMessage.objects.filter(event=Event.SYSTEM, dedupe_key__startswith="digest:")
    assert {r.channel for r in rows} == {"whatsapp", "email"}
    assert gateway.sent[-1]["caption"].startswith("ملخص")
    clock.move_to(datetime(2026, 1, 3, 22, 5, tzinfo=CAIRO))
    assert digest.send_due() == 2  # the next day: a new one
