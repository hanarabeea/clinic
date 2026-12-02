"""Phase 34 (plan 17 A, plan 15 §3.6): the labour record. Readings over time, read the way the WHO partograph reads
them (alert line from the first 4 cm at 1 cm an hour, action line 4 hours later), what needs attention and what is
due, the delivery summary, and the birth written to the pregnancy file with how she really delivered."""

from datetime import timedelta

import pytest
from django.urls import reverse

from apps.obstetrics.models import Outcome, PregnancyHistory
from apps.theatre import labour
from apps.theatre import services as theatre
from apps.theatre.labour import LabourError
from apps.theatre.models import (
    LabourMode,
    LabourObservation,
    LabourRecord,
    Liquor,
    OperationStatus,
    ProcedureType,
)
from apps.theatre.services import TheatreError
from tests import test_theatre
from tests.test_theatre import _book, _pregnant, _tick_all, at

clock, world = test_theatre.clock, test_theatre.world  # the theatre tests' fixtures


def _vaginal(w):
    return ProcedureType.objects.get(organization=w["org"], name_ar="ولادة طبيعية")


def _labour(w, patient=None, start_hour=1):
    """A vaginal delivery booked in the delivery room, with its labour record started at `start_hour` today."""
    op = _book(w, patient, hour=10, procedure=_vaginal(w), room=w["delivery_room"])
    rec = labour.start(op, by=w["doctor_user"], at=at(start_hour))
    return op, rec


def _read(w, rec, hour, minute=0, **values):
    return labour.record(rec, by=w["doctor_user"], at=at(hour, minute), **values)


def _deliver(w, op):
    """scheduled → admitted → in theatre, so newborns can be written."""
    user = w["doctor_user"]
    op = theatre.transition(op, OperationStatus.ADMITTED, by=user)
    _tick_all(op, user)
    return theatre.transition(op, OperationStatus.IN_THEATRE, by=user)


# ================================================================ the partograph


def test_progress_against_the_alert_and_action_lines(world):
    _op, rec = _labour(world)
    _read(world, rec, 1, dilation_cm=3)  # latent phase: no lines yet
    v = labour.view(rec)
    assert v.active_start is None and v.progress == "" and labour.partograph(v).alert is None

    _read(world, rec, 2, dilation_cm=4, fetal_heart_rate=140)  # the active phase starts here
    _read(world, rec, 4, dilation_cm=6)  # exactly on the alert line (4 + 2 h)
    v = labour.view(rec)
    assert v.active_start.at == at(2) and v.progress == "on" and not v.flags

    _read(world, rec, 6, dilation_cm=7)  # the alert line is at 8 cm by now
    v = labour.view(rec)
    assert v.progress == "alert" and [f.level for f in v.flags] == ["warn"] and "التنبيه" in v.flags[0].text

    _read(world, rec, 8, 30, dilation_cm=7)  # action line at 4 + 6.5 - 4 = 6.5 cm: still between the lines
    assert labour.view(rec).progress == "alert"
    _read(world, rec, 9, dilation_cm=7)  # action line at 7 cm: 7 is on it, not past it
    assert labour.view(rec).progress == "alert"
    obs = _read(world, rec, 9, 2, dilation_cm=7)
    v = labour.view(rec)
    assert v.progress == "action" and v.flags[0].level == "danger" and "الإجراء" in v.flags[0].text

    g = labour.partograph(v)
    assert g.alert and g.action and len(g.marks) == 7
    late = [m for m in g.marks if m[3]]
    assert len(late) == 4 and "أبطأ من خط التنبيه" in late[0][2]
    # a reading taken back no longer counts
    labour.remove(obs, by=world["doctor_user"])
    assert labour.view(rec).progress == "alert"
    assert LabourObservation.objects.filter(pk=obs.pk, is_removed=True).exists()


def test_every_reading_is_checked_against_its_limits(world):
    _op, rec = _labour(world)
    _read(world, rec, 2, fetal_heart_rate=100, pulse=125, bp_systolic=150, bp_diastolic=95)
    _read(world, rec, 3, fetal_heart_rate=150, temperature_c="38.2", liquor=Liquor.MECONIUM, contractions_per_10=6)
    _read(world, rec, 4, bp_systolic=165, bp_diastolic=100, moulding=3, liquor=Liquor.BLOOD)
    v = labour.view(rec)
    danger = {f.text for f in v.flags if f.level == "danger"}
    warn = {f.text for f in v.flags if f.level == "warn"}
    assert any("نبض الجنين 100" in t for t in danger) and any("نبض الأم 125" in t for t in danger)
    assert any("165/100" in t for t in danger) and any("+++" in t for t in danger) and any("دم" in t for t in danger)
    assert any("150/95" in t for t in warn) and any("38.2" in t for t in warn) and any("عقي" in t for t in warn)
    assert any("6 في 10" in t for t in warn)
    assert v.flags[0].level == "danger"  # the dangerous ones come first
    # the waters were seen: the membranes broke at the latest at that reading
    rec.refresh_from_db()
    assert rec.membranes_ruptured_at == at(3)
    charts = {c.key: c for c in labour.small_charts(v)}
    assert set(charts) == {"fhr", "bp", "pulse"} and charts["fhr"].flagged == 1 and charts["bp"].flagged == 2


def test_what_is_due(world):
    _op, rec = _labour(world, start_hour=7)
    now = at(9)
    _read(world, rec, 8, 15, fetal_heart_rate=140, contractions_per_10=3, pulse=80, dilation_cm=5)
    v = labour.view(rec, now=now)
    due = dict(v.due)
    assert due == {"نبض الجنين": 15, "الانقباضات": 15, "نبض الأم": 15}  # BP / temperature: 2 h since 07:00 is fine
    _read(world, rec, 8, 50, dilation_cm=10, fetal_heart_rate=145)  # full: the baby's heart every 15 minutes
    assert "نبض الجنين" not in dict(labour.view(rec, now=now).due)
    assert dict(labour.view(rec, now=now).due)["الانقباضات"] == 15
    assert dict(labour.view(rec, now=at(9, 10)).due)["نبض الجنين"] == 5
    assert dict(labour.view(rec, now=at(11, 30)).due)["الحرارة"] == 150  # started 07:00, every 2 h


def test_a_reading_is_refused_when_it_cannot_be_right(world):
    op, rec = _labour(world)
    user = world["doctor_user"]
    with pytest.raises(LabourError, match="قراءة واحدة"):
        labour.record(rec, by=user, at=at(2))
    with pytest.raises(LabourError, match="الاتنين"):
        labour.record(rec, by=user, at=at(2), bp_systolic=120)
    with pytest.raises(LabourError, match="أعلى"):
        labour.record(rec, by=user, at=at(2), bp_systolic=80, bp_diastolic=90)
    with pytest.raises(LabourError, match="ماجاش"):
        labour.record(rec, by=user, at=at(11), pulse=80)
    with pytest.raises(LabourError, match="قبل بداية"):
        labour.record(rec, by=user, at=at(1) - timedelta(hours=2), pulse=80)
    with pytest.raises(LabourError):
        labour.record(rec, by=user, at=at(2), fetal_heart_rate=400)
    with pytest.raises(LabourError, match="رقم"):
        labour.record(rec, by=user, at=at(2), pulse="سريع")
    obs = labour.record(rec, by=user, at=at(2), fetal_heart_rate="١٤٠", temperature_c="٣٧٫٢", dilation_cm="5")
    assert (obs.fetal_heart_rate, str(obs.temperature_c)) == (140, "37.2")
    with pytest.raises(LabourError, match="أقل من القراءة اللي قبلها"):
        labour.record(rec, by=user, at=at(3), dilation_cm=4)
    assert labour.start(op, by=user) == rec  # a second start returns the same record
    with pytest.raises(LabourError, match="للولادات"):
        labour.start(_book(world, world["patients"][1], hour=14), by=user)


# ================================================================ the summary and the pregnancy file


def test_the_summary_and_the_birth_in_the_pregnancy_file(world):
    user, mother = world["doctor_user"], world["patients"][0]
    pregnancy, _edd = _pregnant(world, mother)
    op, rec = _labour(world, mother)
    _read(world, rec, 2, dilation_cm=4)
    _read(world, rec, 6, dilation_cm=10)
    with pytest.raises(LabourError, match="سجّل المولود"):
        labour.close(rec, by=user, delivery_mode=LabourMode.VACUUM)
    op = _deliver(world, op)
    theatre.add_newborn(op, sex="female", weight_g=3100, apgar_1=8, apgar_5=9, born_at=at(8), by=user)
    op = theatre.transition(op, OperationStatus.RECOVERY, by=user)
    with pytest.raises(TheatreError, match="ملخص الولادة"):
        theatre.transition(op, OperationStatus.DONE, by=user)
    with pytest.raises(LabourError, match="طريقة"):
        labour.close(rec, by=user, delivery_mode="")
    with pytest.raises(LabourError, match="بعد المولود"):
        labour.close(rec, by=user, delivery_mode=LabourMode.VACUUM, placenta_at=at(7, 50))
    rec = labour.close(rec, by=user, delivery_mode=LabourMode.VACUUM, placenta_at=at(8, 40), placenta_complete=True,
                       blood_loss_ml="٦٠٠", perineum="episiotomy")  # fmt: skip
    v = labour.view(rec)
    assert dict((label, (length, long)) for label, length, long in v.stages) == {
        "المرحلة الأولى (من 4 سم)": ("4 س 0 د", False),
        "المرحلة التانية": ("2 س 0 د", False),  # her first baby: up to 3 hours
        "المرحلة التالتة": ("40 دقيقة", True),  # over 30 minutes
    }
    assert v.flags[0].level == "warn" and "600" in v.flags[0].text and not v.due
    with pytest.raises(LabourError, match="اتقفلت"):
        labour.record(rec, by=user, at=at(9), pulse=80)

    op = theatre.transition(op, OperationStatus.DONE, by=user)
    row = PregnancyHistory.objects.get(pregnancy=pregnancy)
    assert row.outcome == Outcome.VAGINAL and "شفاط" in row.complications and "600" in row.complications
    with pytest.raises(LabourError, match="ملف الحمل"):
        labour.reopen(rec, by=user)


def test_a_labour_that_ends_in_a_cesarean_is_written_as_one(world):
    user, mother = world["doctor_user"], world["patients"][1]
    pregnancy, _edd = _pregnant(world, mother)
    op, rec = _labour(world, mother)
    _read(world, rec, 2, dilation_cm=5)
    op = _deliver(world, op)
    theatre.add_newborn(op, sex="male", weight_g=3600, born_at=at(8), by=user)
    labour.close(rec, by=user, delivery_mode=LabourMode.CESAREAN)
    rec = labour.reopen(rec, by=user)  # a correction before the operation is finished
    assert rec.is_open
    labour.close(rec, by=user, delivery_mode=LabourMode.CESAREAN, blood_loss_ml=800)
    op = theatre.transition(op, OperationStatus.RECOVERY, by=user)
    theatre.transition(op, OperationStatus.DONE, by=user)
    assert PregnancyHistory.objects.get(pregnancy=pregnancy).outcome == Outcome.CESAREAN


# ================================================================ screens and permissions


def test_the_labour_screens(client, world, monkeypatch):
    user = world["doctor_user"]
    op, _rec = _labour(world)
    LabourRecord.objects.filter(operation=op).delete()  # start from the screen instead
    client.force_login(user)
    page = client.get(reverse("theatre:operation", args=[op.pk])).content.decode()
    assert "متابعة الولادة" in page and "ابدأ متابعة الولادة" in page
    resp = client.post(reverse("theatre:labour_start", args=[op.pk]), {"at": "01:00"})
    assert resp.status_code == 200 and "قراءة جديدة" in resp.content.decode()
    rec = LabourRecord.objects.get(operation=op)
    url = reverse("theatre:labour_add", args=[rec.pk])
    client.post(url, {"at": "02:00", "dilation_cm": "4", "fetal_heart_rate": "140", "bp_systolic": "120",
                      "bp_diastolic": "80"})  # fmt: skip
    resp = client.post(url, {"at": "07:00", "dilation_cm": "6", "fetal_heart_rate": "95"})
    html = resp.content.decode()
    assert "أبطأ من خط التنبيه" in html and "نبض الجنين 95" in html and "<svg" in html
    resp = client.post(url, {"at": "07:30"})
    assert "قراءة واحدة" in resp.content.decode()
    obs = rec.observations.order_by("-at").first()
    client.post(reverse("theatre:labour_remove", args=[obs.pk]))
    obs.refresh_from_db()
    assert obs.is_removed
    client.post(reverse("theatre:labour_membranes", args=[rec.pk]), {"at": "03:00"})
    rec.refresh_from_db()
    assert rec.membranes_ruptured_at == at(3)
    # the board lists her as in labour
    board = client.get(reverse("theatre:board")).content.decode()
    assert "في الولادة دلوقتي" in board and op.patient.full_name in board
    # the summary needs the baby
    resp = client.post(reverse("theatre:labour_close", args=[rec.pk]), {"delivery_mode": "spontaneous"})
    assert "سجّل المولود" in resp.content.decode()
    op = _deliver(world, op)
    theatre.add_newborn(op, sex="female", weight_g=3000, born_at=at(8, 30), by=user)
    resp = client.post(reverse("theatre:labour_close", args=[rec.pk]),
                       {"delivery_mode": "spontaneous", "placenta_at": "08:40", "placenta_complete": "yes",
                        "blood_loss_ml": "300", "perineum": "intact"})  # fmt: skip
    assert "افتح الملخص تاني" in resp.content.decode()
    rec.refresh_from_db()
    assert not rec.is_open and rec.placenta_complete is True and rec.blood_loss_ml == 300

    monkeypatch.setattr("apps.documents.pdf.render_pdf", lambda html, **kw: b"%PDF-" + html.encode()[:0])
    resp = client.get(reverse("theatre:labour_pdf", args=[rec.pk]))
    assert resp.status_code == 200 and resp["Content-Type"] == "application/pdf"


def test_who_may_see_and_write_the_labour_record(client, world):
    op, rec = _labour(world)
    _read(world, rec, 2, dilation_cm=4)
    client.force_login(world["reception"])  # reception books and admits, the labour record is clinical
    page = client.get(reverse("theatre:operation", args=[op.pk])).content.decode()
    assert "متابعة الولادة" not in page and "/theatre/labour/" not in page
    assert client.post(reverse("theatre:labour_add", args=[rec.pk]), {"pulse": "80"}).status_code == 403
    assert client.get(reverse("theatre:labour_pdf", args=[rec.pk])).status_code == 403
    board = client.get(reverse("theatre:board")).content.decode()
    assert "في الولادة دلوقتي" not in board
    client.force_login(world["other_owner"])
    assert client.post(reverse("theatre:labour_add", args=[rec.pk]), {"pulse": "80"}).status_code == 404
    obs = rec.observations.first()
    assert client.post(reverse("theatre:labour_remove", args=[obs.pk])).status_code == 404
    assert client.post(reverse("theatre:labour_start", args=[op.pk])).status_code == 404


def test_the_theatre_nurse_role_records_labour():
    from apps.accounts.permissions import EXTRA_ROLE_PERMISSIONS, ROLE_PERMISSIONS, with_implied
    from apps.organizations.models import Role

    assert "labour.record" in EXTRA_ROLE_PERMISSIONS["theatre_nurse"]
    assert "labour.record" in ROLE_PERMISSIONS[Role.DOCTOR] and "labour.record" in ROLE_PERMISSIONS[Role.OWNER]
    assert "labour.record" not in ROLE_PERMISSIONS[Role.RECEPTION]
    assert {"theatre.view", "pregnancy.view_basic"} <= with_implied({"labour.record"})
