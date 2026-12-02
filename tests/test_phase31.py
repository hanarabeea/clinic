"""Phase 31 (docs/plan/16-smart-consultation.md): visit reason, first-visit workspace, pre-visit questionnaire
(reported vs confirmed), and the visit comparison."""

# ruff: noqa: F811
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.clinical import intake, workspace
from apps.clinical import services as clinical
from apps.clinical.models import AnswerSource, IntakeAnswer, IntakeQuestion, Vitals
from apps.organizations.models import OrganizationSettings
from apps.patients.models import Allergy, ChronicCondition, CurrentMedication, Gender, PastHistoryItem, Patient
from apps.scheduling import services as booking
from apps.scheduling.models import AppointmentStatus
from tests.test_prescriptions import world  # noqa: F401


def _visit(world, patient, reason=""):
    appt = booking.book(patient=patient, doctor=world["doctor"], visit_type=world["vt"], by=world["reception"],
                        start_at=timezone.now() + timedelta(hours=1), overbook=True, notify=False,
                        reason=reason)  # fmt: skip
    booking.transition(appt, AppointmentStatus.ARRIVED, by=world["reception"])
    return clinical.start_visit(appt, by=world["doc"])


def _q(world, key):
    intake.ensure_questions(world["org"])
    return IntakeQuestion.objects.get(organization=world["org"], key=key)


@pytest.fixture
def woman(world):
    OrganizationSettings.objects.filter(organization=world["org"]).update(specialty="obgyn")
    world["org"].settings.refresh_from_db()
    return Patient.objects.create(organization=world["org"], full_name="سلمى حسن", phone="+201005556667",
                                  gender=Gender.FEMALE, file_number=50)  # fmt: skip


# --- the reason for the visit --------------------------------------------------------------------------------


def test_reception_writes_the_reason_and_it_follows_a_reschedule(client, world):
    appt = booking.book(patient=world["patient"], doctor=world["doctor"], visit_type=world["vt"],
                        by=world["reception"], start_at=timezone.now() + timedelta(days=1), overbook=True,
                        notify=False, reason="  كحة ورشح ")  # fmt: skip
    assert appt.reason == "كحة ورشح"
    # to the next real free slot: "a day later at the same hour" is outside the working hours when the clock is late
    moved = booking.reschedule_to_suggestion(appt, by=world["reception"])
    assert moved.reason == "كحة ورشح" and moved.version == 1
    client.force_login(world["reception"])
    resp = client.post(reverse("scheduling:appointment_reason", args=[moved.pk]), HTTP_HX_PROMPT="متابعة نتيجة")
    moved.refresh_from_db()
    assert resp.status_code == 200 and moved.reason == "متابعة نتيجة"
    assert booking.common_reasons(world["org"]) == ["متابعة نتيجة", "كحة ورشح"]
    client.force_login(world["other"])
    assert client.post(reverse("scheduling:appointment_reason", args=[moved.pk])).status_code == 404


# --- the questionnaire ---------------------------------------------------------------------------------------


def test_questions_follow_the_clinic_and_the_patient(world, woman):
    keys = {q.key for q in intake.questions_for(woman)}
    assert {"allergy", "meds", "lmp", "pregnancies"} <= keys
    assert "lmp" not in {q.key for q in intake.questions_for(world["patient"])}  # a man: no women's questions
    OrganizationSettings.objects.filter(organization=world["org"]).update(specialty="general")
    woman.organization.settings.refresh_from_db()
    assert "lmp" not in {q.key for q in intake.questions_for(woman)}  # not an OB/GYN clinic


def test_answers_are_reported_until_the_doctor_confirms_and_then_land_in_the_file(world, woman):
    data = {
        _q(world, "allergy").pk: "بنسلين، سلفا",
        _q(world, "meds").pk: "Eltroxin 50",
        _q(world, "chronic").pk: "غدة",
        _q(world, "surgery").pk: "زايدة 2015",
        _q(world, "lmp").pk: str(date.today() - timedelta(days=20)),
        _q(world, "pregnancies").pk: "٢",
    }
    assert intake.save_answers(woman, data, by=world["reception"]) == 6
    assert not Allergy.objects.filter(patient=woman).exists()  # nothing is written into the file yet
    assert all(not a.is_confirmed and a.source == AnswerSource.RECEPTION for a in IntakeAnswer.objects.all())
    assert _q(world, "allergy").pk not in {q.pk for q in intake.unanswered(woman)}  # never asked twice

    assert intake.confirm_all(woman, by=world["doc"]) == 6
    assert sorted(Allergy.objects.filter(patient=woman).values_list("name", flat=True)) == ["بنسلين", "سلفا"]
    assert CurrentMedication.objects.get(patient=woman).name == "Eltroxin 50"
    assert ChronicCondition.objects.get(patient=woman).name == "غدة"
    assert PastHistoryItem.objects.get(patient=woman).text == "زايدة 2015"
    from apps.obstetrics.services import profile_for

    assert profile_for(woman).last_period == date.today() - timedelta(days=20)
    assert IntakeAnswer.objects.get(question__key="pregnancies").value == "2"
    intake.confirm_all(woman, by=world["doc"])  # confirming again writes nothing twice
    assert Allergy.objects.filter(patient=woman).count() == 2

    # a changed answer is reported again
    intake.save_answers(woman, {_q(world, "meds").pk: "Eltroxin 100"}, by=world["reception"])
    assert not IntakeAnswer.objects.get(question__key="meds").is_confirmed


def test_wrong_answers_are_refused_and_no_allergy_is_recorded_as_such(world, woman):
    with pytest.raises(intake.IntakeError, match="رقم"):
        intake.save_answers(woman, {_q(world, "pregnancies").pk: "كتير"})
    with pytest.raises(intake.IntakeError, match="لسه ماجاش"):
        intake.save_answers(woman, {_q(world, "lmp").pk: str(date.today() + timedelta(days=3))})
    with pytest.raises(intake.IntakeError, match="اختار"):
        intake.save_answers(woman, {_q(world, "smoking").pk: "ساعات"})
    intake.save_answers(woman, {_q(world, "allergy").pk: "لا"}, source=AnswerSource.DOCTOR, by=world["doc"])
    woman.refresh_from_db()
    assert woman.no_known_allergies_at is not None and not Allergy.objects.filter(patient=woman).exists()


# --- the first visit -------------------------------------------------------------------------------------------


def test_a_first_visit_shows_what_is_known_and_what_is_missing(client, world, woman):
    visit = _visit(world, woman, reason="متابعة حمل")
    fv = intake.first_visit(visit, is_first=True)
    assert fv.is_first and fv.reason == "متابعة حمل"
    assert {"الحساسية", "أمراض مزمنة", "أدوية مستمرة", "عمليات سابقة", "تاريخ عائلي", "آخر دورة"} <= set(fv.missing)
    assert fv.known == []  # nothing invented
    intake.save_answers(woman, {_q(world, "allergy").pk: "بنسلين"}, source=AnswerSource.PATIENT)

    client.force_login(world["doc"])
    html = client.get(reverse("clinical:visit", args=[visit.pk])).content.decode()
    assert 'id="first-visit"' in html and "أول زيارة" in html and "متابعة حمل" in html and "قالها: المريض" in html
    answer = IntakeAnswer.objects.get(patient=woman)
    html = client.post(reverse("clinical:intake_confirm", args=[visit.pk, answer.pk])).content.decode()
    assert "متأكد" in html and Allergy.objects.filter(patient=woman, name="بنسلين").exists()

    second = Patient.objects.create(organization=world["org"], full_name="هدى", phone="+201005556668",
                                    gender=Gender.FEMALE, file_number=51)  # fmt: skip
    visit2 = _visit(world, second)
    client.post(reverse("clinical:intake_nka", args=[visit2.pk]))
    second.refresh_from_db()
    assert second.no_known_allergies_at is not None
    html = client.get(reverse("clinical:visit", args=[visit2.pk])).content.decode()
    assert "مفيش حساسية معروفة" in html

    client.force_login(world["reception"])
    assert client.post(reverse("clinical:intake_confirm_all", args=[visit.pk])).status_code == 403
    client.force_login(world["other"])
    assert client.post(reverse("clinical:intake_confirm", args=[visit.pk, answer.pk])).status_code == 404


def test_reception_fills_the_questionnaire_and_the_patient_from_her_link(client, world, woman):
    client.force_login(world["reception"])
    url = reverse("patients:intake", args=[woman.pk])
    page = client.get(url).content.decode()
    assert "أول يوم في آخر دورة" in page
    q = _q(world, "meds")
    resp = client.post(url, {f"q_{q.pk}": "Glucophage 500"})
    assert resp.status_code == 302 and IntakeAnswer.objects.get(patient=woman, question=q).value == "Glucophage 500"
    assert "Glucophage" not in client.get(url).content.decode()  # answered: not asked again
    assert client.get(url + "?all=1").content.decode().count("Glucophage 500") == 1
    client.force_login(world["viewer"] if "viewer" in world else world["other"])
    assert client.get(url).status_code in (403, 404)

    from apps.online import services as online
    from apps.online.models import OnlineSettings

    OnlineSettings.objects.filter(organization=world["org"]).delete()
    ns = OnlineSettings.for_org(world["org"])
    ns.links_enabled = True
    ns.save()
    booking.book(patient=woman, doctor=world["doctor"], visit_type=world["vt"], by=world["reception"],
                 start_at=timezone.now() + timedelta(days=2), overbook=True, notify=False)  # fmt: skip
    _link, url_ = online.issue_link(woman)
    token = url_.rstrip("/").rsplit("/", 1)[-1]
    client.logout()
    page = client.get(reverse("online:portal", args=[token])).content.decode()
    assert "قبل زيارتك" in page
    smoking = _q(world, "smoking")
    client.post(reverse("online:portal_intake", args=[token]), {f"q_{smoking.pk}": "لا"})
    answer = IntakeAnswer.objects.get(patient=woman, question=smoking)
    assert answer.source == AnswerSource.PATIENT and not answer.is_confirmed


# --- the comparison --------------------------------------------------------------------------------------------


def test_the_comparison_separates_change_from_missing(world):
    first = _visit(world, world["patient"])
    Vitals.objects.create(organization=world["org"], visit=first, weight_kg=Decimal("80.0"), bp_systolic=120,
                          bp_diastolic=80, pulse=72)  # fmt: skip
    clinical.finish_visit(first, by=world["doc"])
    first.refresh_from_db()
    now = _visit(world, world["patient"])
    Vitals.objects.create(organization=world["org"], visit=now, weight_kg=Decimal("82.5"), bp_systolic=120,
                          bp_diastolic=80, blood_glucose=140)  # fmt: skip
    rows = {r.label: r for r in workspace.comparison(now, workspace.previous_visit(now))}
    assert (rows["الوزن"].before, rows["الوزن"].now, rows["الوزن"].state) == ("80", "82.5", "changed")
    assert rows["الضغط"].state == "same"
    assert rows["النبض"].state == "missing_now" and rows["السكر"].state == "missing_before"
    assert "الحرارة" not in rows  # recorded neither time: not shown
    assert workspace.comparison(first, None) == []


def test_merging_keeps_both_files_answers_without_doubling(world, woman):
    from apps.patients.services import merge_patients

    twin = Patient.objects.create(organization=world["org"], full_name="سلمى حسن", phone="+201005556667",
                                  gender=Gender.FEMALE, file_number=52)  # fmt: skip
    intake.save_answers(woman, {_q(world, "meds").pk: "A"})
    intake.save_answers(twin, {_q(world, "meds").pk: "B", _q(world, "chronic").pk: "ضغط"})
    merge_patients(woman, twin)
    assert sorted(IntakeAnswer.objects.filter(patient=woman).values_list("value", flat=True)) == ["A", "ضغط"]
