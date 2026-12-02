"""Phase 35 (docs/plan/17-review-2026-12.md B): a child's follow-up. Growth read against the WHO standards, the
Ministry of Health vaccination schedule with what is done / due / late, the parents' reminders, the screens."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time

from apps.children import growth, services
from apps.children.models import ChildSettings, GrowthMeasurement, VaccinationRecord, Vaccine
from apps.clinical.models import Vitals
from apps.notifications.models import Event, ScheduledMessage
from apps.obstetrics import charts
from apps.patients import services as patient_services
from apps.patients.models import Gender, Patient
from tests import test_obstetrics

ob, _visit = test_obstetrics.ob, test_obstetrics._visit
NOW, TODAY = test_obstetrics.NOW, test_obstetrics.TODAY  # 2026-06-10, 13:00 in Cairo
BORN = date(2026, 1, 20)  # 4 months and 3 weeks on TODAY


@pytest.fixture
def kid(ob):
    child = Patient.objects.create(
        organization=ob["org"], full_name="ليلى محمود", phone="+201001234567", gender=Gender.FEMALE, file_number=2,
        date_of_birth=BORN, mother=ob["patient"], messaging_consent=True,
    )  # fmt: skip
    return child


def _dose(org, months, name_start):
    return Vaccine.objects.get(organization=org, due_months=months, name__startswith=name_start)


# --- the WHO arithmetic ---------------------------------------------------------------------------------------------


def test_the_medians_of_the_who_tables_are_the_50th_percentile():
    for indicator, sex, months, median in [
        ("weight", "male", 0, 3.3464), ("weight", "female", 12, 8.9481), ("length", "male", 24, 87.8161),
        ("head", "female", 6, 42.1995), ("weight", "female", 60, 18.2193),
    ]:  # fmt: skip
        r = growth.assess(indicator, sex, BORN, BORN + timedelta(days=round(months * growth.DAYS_PER_MONTH)), median)
        assert abs(r.z) < 0.02 and r.centile_label == "50", (indicator, months)


def test_cut_offs_and_the_restricted_z_beyond_three():
    born_boy = growth.assess("weight", "male", BORN, BORN, 2.5)  # WHO: -2 SD at birth is 2.5 kg (rounded)
    assert round(born_boy.z, 1) == -1.9 and born_boy.flag == ""
    low = growth.assess("weight", "male", BORN, BORN, 2.3)
    assert low.flag == "warn" and "نقص وزن" in low.note
    tiny = growth.assess("weight", "male", BORN, BORN, 1.5)
    assert tiny.flag == "danger" and tiny.centile_label == "< 0.1"
    # beyond -3 the step between the 2 and 3 SD lines is the unit (WHO restricted method), never the raw LMS z
    params = growth.lms("weight", "male", 0)
    sd3, sd2 = growth.value_at(params, -3), growth.value_at(params, -2)
    assert growth.zscore(params, 1.5) == pytest.approx(-3 + (1.5 - sd3) / (sd2 - sd3))
    head = growth.assess("head", "female", BORN, BORN + timedelta(days=183), 47)
    assert head.flag == "danger"  # far above: a big head is flagged too
    assert growth.assess("weight", "male", BORN, BORN + timedelta(days=365 * 6), 20).z is None  # past 5 years
    lines = growth.reference("weight", "female", 0, 2)
    assert list(lines) == ["3", "15", "50", "85", "97"] and len(lines["50"]) == 3
    assert lines["3"][0][1] < lines["50"][0][1] < lines["97"][0][1]


def test_percentile_curves_are_drawn_as_plain_coordinates():
    pts = [charts.Point(1, 4.5, "a"), charts.Point(3, 6.0, "b", True)]
    c = charts.build("w", "t", "kg", pts, x_range=(0, 6), x_step=1, curves=[("50", [(0, 3.2), (3, 5.8), (6, 7.3)])])
    assert len(c.curves) == 1 and c.curves[0][1] == "50" and "٫" not in c.curves[0][0]


# --- the schedule ---------------------------------------------------------------------------------------------------


@freeze_time(NOW)
def test_the_ministry_schedule_is_seeded_once_and_laid_over_the_child(ob, kid):
    org = ob["org"]
    services.ensure_vaccines(org)
    services.ensure_vaccines(org)
    assert Vaccine.objects.filter(organization=org).count() == len(services.DEFAULT_SCHEDULE) == 27
    assert _dose(org, 0, "الالتهاب الكبدي").grace_days == 1  # the birth dose: in the first 24 hours

    services.record_vaccination(kid, by=ob["reception"], given_on=BORN, vaccine=_dose(org, 0, "الدرن"))
    sched = services.schedule_for(kid)
    by_age = {g.months: g for g in sched.groups}
    assert [g.label for g in sched.groups][:6] == ["عند الولادة", "شهرين", "4 شهور", "6 شهور", "9 شهور", "سنة"]
    assert {d.vaccine.name: d.status for d in by_age[0].doses}["الدرن (BCG)"] == "done"
    assert by_age[0].status == "overdue" and by_age[2].status == "overdue"
    assert by_age[4].status == "due" and by_age[4].due_on == date(2026, 5, 20)
    assert by_age[6].status == "upcoming" and sched.next_group == by_age[0]
    assert services.schedule_for(kid, on=date(2026, 7, 10)).groups[3].status == "soon"  # 6 months on July 20
    assert len(sched.overdue) == 2 + 3  # hepatitis B and polio at birth, the three of 2 months

    # the clinic switches a dose off: it leaves every child's schedule
    Vaccine.objects.filter(organization=org, due_months=6, name__startswith="فيتامين").update(is_active=False)
    assert len({g.months: g for g in services.schedule_for(kid).groups}[6].doses) == 3


@freeze_time(NOW)
def test_a_dose_is_written_once_and_never_in_the_future_or_before_birth(ob, kid):
    org, by = ob["org"], ob["reception"]
    services.ensure_vaccines(org)
    penta = _dose(org, 2, "الخماسي")
    rec = services.record_vaccination(kid, by=by, given_on="2026-03-22", vaccine=penta, lot="A12")
    assert rec.name == "الخماسي الجرعة الأولى" and rec.place == "office"
    with pytest.raises(services.ChildError, match="متسجلة قبل كده"):
        services.record_vaccination(kid, by=by, given_on="2026-03-23", vaccine=penta)
    with pytest.raises(services.ChildError, match="لسه ماجاش"):
        services.record_vaccination(kid, by=by, given_on=TODAY + timedelta(days=1), vaccine=_dose(org, 4, "الخماسي"))
    with pytest.raises(services.ChildError, match="قبل الولادة"):
        services.record_vaccination(kid, by=by, given_on="2025-12-01", name="روتا")
    with pytest.raises(services.ChildError, match="اختار التطعيم"):
        services.record_vaccination(kid, by=by, given_on=TODAY)
    with pytest.raises(services.ChildError, match="اختار المكان"):
        services.record_vaccination(kid, by=by, given_on=TODAY, name="روتا", place="moon")
    services.ensure_vaccines(ob["theirs"].organization)
    with pytest.raises(services.ChildError, match="مش في جدول"):
        services.record_vaccination(
            kid, by=by, given_on=TODAY, vaccine=Vaccine.objects.filter(organization=ob["theirs"].organization).first()
        )
    extra = services.record_vaccination(kid, by=by, given_on="٢٠٢٦-٠٤-٠١", name="الروتا", place="clinic")
    assert extra.given_on == date(2026, 4, 1) and services.schedule_for(kid).extra == [extra]

    # a mistake is hidden, never deleted, and the dose is due again
    services.remove_vaccination(rec, by=by)
    rec.refresh_from_db()
    assert rec.is_removed and rec.removed_by == by
    assert {d.vaccine.pk: d.status for g in services.schedule_for(kid).groups for d in g.doses}[penta.pk] == "overdue"
    assert VaccinationRecord.objects.filter(patient=kid).count() == 2
    services.record_vaccination(kid, by=by, given_on="2026-03-22", vaccine=penta)  # written again, right


# --- growth -------------------------------------------------------------------------------------------------------


@freeze_time(NOW)
def test_measurements_visits_and_birth_weight_are_one_series(ob, kid):
    by = ob["reception"]
    with pytest.raises(services.ChildError, match="اكتب الوزن"):
        services.add_measurement(kid, by=by, measured_on=TODAY)
    with pytest.raises(services.ChildError, match="رقم"):
        services.add_measurement(kid, by=by, measured_on=TODAY, weight_kg="تقيل")
    with pytest.raises(services.ChildError):
        services.add_measurement(kid, by=by, measured_on=TODAY, length_cm="900")
    with pytest.raises(services.ChildError, match="قبل الولادة"):
        services.add_measurement(kid, by=by, measured_on="2025-01-01", weight_kg="3")

    first = services.add_measurement(kid, by=by, measured_on="2026-02-20", weight_kg="٤٫٥", length_cm="54",
                                     head_cm="37")  # fmt: skip
    assert first.weight_kg == Decimal("4.500")
    services.add_measurement(kid, by=by, measured_on="2026-04-20", weight_kg="6.4")
    visit = _visit(ob, kid)  # a visit today: her weight and height from the vitals count too
    Vitals.objects.create(organization=ob["org"], visit=visit, weight_kg=Decimal("5.6"), height_cm=Decimal("62"))

    rows = services.readings(kid)
    weights = [r for r in rows if r.indicator == "weight"]
    assert [r.value for r in weights] == [4.5, 6.4, 5.6]
    assert weights[-1].source == "قياسات الزيارة" and weights[0].ref == first.pk
    # 6.4 kg at 3 months then 5.6 kg at 4.7 months: fell across two lines though still "normal" for the age
    assert weights[-1].flag == "warn" and "نزل" in weights[-1].note and weights[-1].z > -2
    f = services.child_file(kid)
    assert f.latest["weight"].value == 5.6 and f.flags == [weights[-1]]
    assert [t.on for t in f.table] == [TODAY, date(2026, 4, 20), date(2026, 2, 20)]
    assert f.table[-1].length.value == 54 and f.table[-1].head.value == 37
    drawn = services.charts(kid, rows)
    assert [c.key for c in drawn] == ["weight", "length", "head"]
    assert [label for _pts, label, *_xy in drawn[0].curves] == ["15", "50", "85"] and drawn[0].band
    assert drawn[0].flagged == 1

    services.remove_measurement(first, by=by)
    assert GrowthMeasurement.objects.get(pk=first.pk).is_removed
    assert [r.value for r in services.readings(kid) if r.indicator == "weight"] == [6.4, 5.6]


def _delivery(ob):
    """A delivery booked for the mother (her baby's birth weight lives on its newborn row)."""
    from apps.theatre import services as theatre
    from apps.theatre.models import ProcedureType, Room, RoomKind

    theatre.ensure_defaults(ob["org"])
    proc = ProcedureType.objects.filter(organization=ob["org"], delivery="vaginal").first()
    room = Room.objects.filter(organization=ob["org"], kind=RoomKind.DELIVERY).first()
    return theatre.book_operation(
        org=ob["org"], patient=ob["patient"], procedure=proc, room=room, surgeon=ob["doctor"],
        start=timezone.now() + timedelta(days=1), by=ob["doc"],
    )  # fmt: skip


@freeze_time(NOW)
def test_the_birth_weight_comes_from_the_delivery(ob, kid):
    from apps.theatre.models import Newborn

    Newborn.objects.create(organization=ob["org"], operation=_delivery(ob), sex="female", weight_g=2200, patient=kid,
                           born_at=timezone.now() - timedelta(days=141))  # fmt: skip
    r = services.readings(kid)[0]
    assert (r.indicator, r.value, r.source, r.on) == ("weight", 2.2, "وزن الولادة", BORN)
    assert r.flag == "warn"  # 2.2 kg for a girl at birth is below -2 (WHO: -2 SD is about 2.4)


# --- reminders ------------------------------------------------------------------------------------------------------


@freeze_time(NOW)
def test_the_parents_are_reminded_once_per_age(ob, kid):
    from apps.notifications.management.commands.seed_notifications import seed_org_notifications

    seed_org_notifications(ob["org"])
    assert services.notify_due() == 1 and services.notify_due() == 1  # the second run finds the row there
    rows = ScheduledMessage.objects.filter(organization=ob["org"], event=Event.VACCINE_DUE)
    row = rows.get()
    assert row.dedupe_key.startswith(f"vacc:{kid.pk}:4:") and row.patient == kid
    assert "الخماسي" in row.context["vaccines"] and "مايو" in row.context["due_date"]

    # every dose of 4 months written: nothing more for that age; switched off: nothing at all
    for v in Vaccine.objects.filter(organization=ob["org"], due_months=4):
        services.record_vaccination(kid, by=ob["reception"], given_on=TODAY, vaccine=v)
    rows.delete()
    assert services.notify_due() == 0
    with freeze_time("2026-07-18 07:00:00"):  # 2 days before 6 months
        ChildSettings.objects.filter(organization=ob["org"]).update(reminders_enabled=False)
        assert services.notify_due() == 0
        ChildSettings.objects.filter(organization=ob["org"]).update(reminders_enabled=True)
        assert services.notify_due() == 1
        # past the age the clinic follows: no messages
        ChildSettings.objects.filter(organization=ob["org"]).update(follow_until_years=1)
        Patient.objects.filter(pk=kid.pk).update(date_of_birth=date(2024, 7, 20))
        assert services.notify_due() == 0


@freeze_time(NOW)
def test_children_with_late_doses_are_listed(ob, kid):
    services.ensure_vaccines(ob["org"])
    rows = services.overdue_children(ob["org"])
    assert [c for c, _late in rows] == [kid]  # the mother (born 1996) is not a child
    for v in Vaccine.objects.filter(organization=ob["org"], due_months__lte=2):
        services.record_vaccination(kid, by=ob["reception"], given_on=TODAY, vaccine=v)
    assert services.overdue_children(ob["org"]) == []


# --- screens --------------------------------------------------------------------------------------------------------


@freeze_time(NOW)
def test_reception_follows_a_child_from_her_page(client, ob, kid):
    client.force_login(ob["reception"])
    page = client.get(reverse("patients:detail", args=[kid.pk])).content.decode()
    assert "متابعة الطفل" in page and "جرعات متأخرة" in page
    assert "متابعة الطفل" not in client.get(reverse("patients:detail", args=[ob["patient"].pk])).content.decode()

    html = client.get(reverse("children:file", args=[kid.pk])).content.decode()
    assert "عند الولادة" in html and "ميعاده دلوقتي" in html and "اطبع كارت التطعيمات" in html
    resp = client.post(reverse("children:measure", args=[kid.pk]),
                       {"measured_on": "2026-06-09", "weight_kg": "6.1", "length_cm": "61"},
                       HTTP_HX_REQUEST="true")  # fmt: skip
    assert resp.status_code == 200 and 'id="child-file"' in resp.content.decode()
    assert GrowthMeasurement.objects.filter(patient=kid).count() == 1
    bcg = _dose(ob["org"], 0, "الدرن")
    resp = client.post(reverse("children:vaccinate", args=[kid.pk]),
                       {"vaccine": bcg.pk, "given_on": "2026-01-25", "place": "office", "panel": "1"})  # fmt: skip
    assert VaccinationRecord.objects.get(patient=kid).vaccine == bcg
    again = client.post(reverse("children:vaccinate", args=[kid.pk]), {"vaccine": bcg.pk, "given_on": "2026-01-26"})
    assert "متسجلة قبل كده" in again.content.decode()
    assert client.get(reverse("children:overdue")).status_code == 200
    assert client.get(reverse("children:settings")).status_code == 403


@freeze_time(NOW)
def test_who_may_see_and_write(client, ob, kid, make_member):
    m = services.add_measurement(kid, by=ob["reception"], measured_on=TODAY, weight_kg="6")
    client.force_login(ob["viewer"])
    assert client.get(reverse("children:file", args=[kid.pk])).status_code == 403  # the viewer role: bookings only
    assert client.post(reverse("children:measure", args=[kid.pk]), {"weight_kg": "6"}).status_code == 403
    assert client.post(reverse("children:measurement_remove", args=[m.pk])).status_code == 403
    client.force_login(ob["other"])  # another clinic
    for url in (reverse("children:file", args=[kid.pk]), reverse("children:panel", args=[kid.pk])):
        assert client.get(url).status_code == 404
    assert client.post(reverse("children:measurement_remove", args=[m.pk])).status_code == 404
    assert client.post(reverse("children:measure", args=[kid.pk]), {"weight_kg": "6"}).status_code == 404


@freeze_time(NOW)
def test_the_doctor_sees_it_in_the_visit_drawer(client, ob, kid):
    visit = _visit(ob, kid)
    client.force_login(ob["doc"])
    page = client.get(reverse("clinical:visit", args=[visit.pk])).content.decode()
    assert reverse("children:panel", args=[kid.pk]) in page
    body = client.get(reverse("children:panel", args=[kid.pk])).content.decode()
    assert 'name="panel" value="1"' in body and "<html" not in body
    grown_up = _visit(ob)
    assert (
        reverse("children:panel", args=[ob["patient"].pk])
        not in client.get(reverse("clinical:visit", args=[grown_up.pk])).content.decode()
    )


@freeze_time(NOW)
def test_the_owner_edits_the_schedule(client, ob, make_member):
    owner = make_member(ob["org"], "owner")
    client.force_login(owner)
    html = client.get(reverse("children:settings")).content.decode()
    assert "الخماسي" in html and "تذكير الأهل" in html
    resp = client.post(reverse("children:vaccine_new"), {"name": "الروتا", "dose": "الجرعة الأولى", "due_months": "2",
                                                        "grace_days": "30", "order": "0"})  # fmt: skip
    assert resp.status_code == 302
    rota = Vaccine.objects.get(organization=ob["org"], name="الروتا")
    assert not rota.compulsory
    client.post(reverse("children:vaccine_toggle", args=[rota.pk]))
    rota.refresh_from_db()
    assert not rota.is_active
    client.post(reverse("children:settings"), {"remind_days_before": "5", "follow_until_years": "12",
                                               "reminders_enabled": "on"})  # fmt: skip
    assert ChildSettings.for_org(ob["org"]).remind_days_before == 5
    client.force_login(ob["other"])
    assert client.get(reverse("children:vaccine_edit", args=[rota.pk])).status_code in (403, 404)


@freeze_time(NOW)
def test_the_card_prints(client, ob, kid):
    services.add_measurement(kid, by=ob["reception"], measured_on=TODAY, weight_kg="6.2")
    client.force_login(ob["reception"])
    resp = client.get(reverse("children:card", args=[kid.pk]))
    assert resp.status_code == 200 and resp["Content-Type"] == "application/pdf" and resp.content[:5] == b"%PDF-"


@freeze_time(NOW)
def test_a_merge_brings_the_shots_and_measurements(ob, kid):
    dup = Patient.objects.create(organization=ob["org"], full_name="ليلى محمود", phone="+201001234567",
                                 gender=Gender.FEMALE, file_number=3, date_of_birth=BORN)  # fmt: skip
    services.add_measurement(dup, by=ob["reception"], measured_on=TODAY, weight_kg="6")
    services.record_vaccination(dup, by=ob["reception"], given_on=BORN, name="الروتا")
    patient_services.merge_patients(kid, dup, by=ob["doc"])
    assert GrowthMeasurement.objects.filter(patient=kid).count() == 1
    assert VaccinationRecord.objects.filter(patient=kid).count() == 1
