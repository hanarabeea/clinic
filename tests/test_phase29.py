"""Phase 29 (docs/plan/16-smart-consultation.md): prescription preparation. Suggestions come only from the doctor's
approved prescriptions, are never added without a press, carry their source, and pass the usual safety checks."""

# ruff: noqa: F811
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.clinical import services as clinical
from apps.patients import services as patient_services
from apps.patients.models import Allergy, CurrentMedication, Gender, Patient
from apps.prescriptions import prep, safety, services
from apps.prescriptions.models import ItemSource, PrescribingPreference, PrescriptionItem, RxStatus
from apps.scheduling import services as booking
from apps.scheduling.models import AppointmentStatus
from tests.test_prescriptions import _drug, fake_render, world  # noqa: F401


def _visit(world, patient, diagnosis=""):
    appt = booking.book(patient=patient, doctor=world["doctor"], visit_type=world["vt"], by=world["reception"],
                        start_at=timezone.now() + timedelta(hours=1), overbook=True, notify=False)  # fmt: skip
    booking.transition(appt, AppointmentStatus.ARRIVED, by=world["reception"])
    visit = clinical.start_visit(appt, by=world["doc"])
    if diagnosis:
        clinical.save_field(visit, "diagnosis", diagnosis, by=world["doc"])
        visit.refresh_from_db()
    return visit


def _approved(world, patient, diagnosis, lines):
    """A finished visit with an approved prescription: lines = [(drug name, dose, duration)]."""
    visit = _visit(world, patient, diagnosis)
    rx = services.draft_for_visit(visit)
    for name, dose, duration in lines:
        services.add_item(rx, drug=_drug(world, name), instructions=dose, duration=duration)
    rx = services.finalize(rx, by=world["doc"], acknowledged=[w["key"] for w in safety.warnings_for(rx)])
    clinical.finish_visit(visit, by=world["doc"])
    return rx


def _patient(world, n, gender=Gender.FEMALE):
    from apps.patients.models import PatientSequence

    seq, _created = PatientSequence.objects.get_or_create(organization=world["org"])
    if seq.last_value < 10:  # the fixture's patient took number 1 by hand
        PatientSequence.objects.filter(pk=seq.pk).update(last_value=10)
    return patient_services.create_patient(
        world["org"], Patient(full_name=f"مريضة {n}", phone=f"+2010000{n:05d}", gender=gender)
    )


def _history(world, times=3):
    """The doctor treated tonsillitis `times` times the same way, and once differently."""
    for n in range(times):
        _approved(world, _patient(world, 100 + n), "التهاب لوز", [
            ("Augmentin 1g", "قرص كل 12 ساعة", "7 أيام"), ("Panadol 500", "قرص عند اللزوم", ""),
        ])  # fmt: skip
    _approved(world, _patient(world, 200), "التهاب لوز", [("Zithromax 500", "قرص يوميا", "3 أيام")])


def _texts(group):
    return [s.drug_name for s in group]


# --- learning ---------------------------------------------------------------------------------------------------


def test_nothing_is_suggested_without_enough_approved_history(world, fake_render):
    for n in range(2):  # twice is not a pattern
        _approved(world, _patient(world, 300 + n), "التهاب لوز", [("Augmentin 1g", "قرص كل 12 ساعة", "7 أيام")])
    visit = _visit(world, _patient(world, 1), "التهاب لوز")
    box = prep.suggestions(services.draft_for_visit(visit))
    assert not box.any and not box.enough_history


def test_a_first_visit_gets_the_doctors_usual_treatment_for_the_diagnosis(world, fake_render):
    _history(world)
    new = _patient(world, 1)
    visit = _visit(world, new, "التهاب لوز، كحة")
    rx = services.draft_for_visit(visit)
    box = prep.suggestions(rx)
    assert box.previous == []  # a first visit: nothing of hers to repeat
    assert _texts(box.diagnosis) == ["Augmentin 1g", "Panadol 500"]  # Zithromax: once in 4, below the share
    aug = box.diagnosis[0]
    assert (aug.instructions, aug.duration, aug.support) == ("قرص كل 12 ساعة", "7 أيام", 3)
    assert "3 من 4" in aug.reason and "التهاب لوز" in aug.reason
    assert rx.items.count() == 0  # proposals only: nothing was added

    item = prep.accept(rx, aug.token, by=world["doc"])
    assert (item.source, item.drug.name, item.instructions) == (ItemSource.DIAGNOSIS, "Augmentin 1g", "قرص كل 12 ساعة")
    assert item.source_reason == aug.reason and rx.status == RxStatus.DRAFT  # the doctor still approves it
    box = prep.suggestions(rx)
    assert "Augmentin 1g" not in _texts(box.diagnosis + box.paired)  # never twice
    assert prep.accept(rx, aug.token) is None  # pressing again adds nothing
    assert rx.items.count() == 1


def test_usually_prescribed_together(world, fake_render):
    _history(world)
    visit = _visit(world, _patient(world, 2), "صداع")  # another diagnosis: nothing by diagnosis
    rx = services.draft_for_visit(visit)
    assert prep.suggestions(rx).diagnosis == [] and prep.suggestions(rx).paired == []
    services.add_item(rx, drug=_drug(world, "Augmentin 1g"))
    paired = prep.suggestions(rx).paired
    assert _texts(paired) == ["Panadol 500"] and "Augmentin 1g" in paired[0].reason
    assert prep.accept_all(rx, ItemSource.PAIRED) == 1
    assert rx.items.get(drug__name="Panadol 500").source == ItemSource.PAIRED


def test_a_returning_patient_gets_her_last_prescription_minus_what_she_stopped(world, fake_render):
    mona = _patient(world, 3)
    _approved(world, mona, "ضغط", [("Concor 5", "قرص الصبح", "شهر"), ("Aspocid 75", "قرص بعد الغدا", "شهر")])
    CurrentMedication.objects.create(organization=world["org"], patient=mona, name="Aspocid 75",
                                     drug=_drug(world, "Aspocid 75"), stopped_on=timezone.localdate())  # fmt: skip
    visit = _visit(world, mona, "ضغط")
    rx = services.draft_for_visit(visit)
    box = prep.suggestions(rx)
    assert _texts(box.previous) == ["Concor 5"] and box.previous[0].instructions == "قرص الصبح"
    assert rx.items.count() == 0  # never renewed without the doctor
    assert prep.accept_all(rx, ItemSource.PREVIOUS) == 1
    assert rx.items.get().source == ItemSource.PREVIOUS


def test_allergy_and_pregnancy_tags_show_before_adding_and_the_checks_run_after(world, fake_render):
    _history(world)
    sara = _patient(world, 4)
    Allergy.objects.create(organization=world["org"], patient=sara, name="بنسلين")
    visit = _visit(world, sara, "التهاب لوز")
    rx = services.draft_for_visit(visit)
    aug = next(s for s in prep.suggestions(rx).diagnosis if s.drug_name == "Augmentin 1g")
    assert any("حساسية" in f["label"] for f in aug.flags)
    prep.accept(rx, aug.token)
    assert any(w["kind"] == "allergy" for w in safety.warnings_for(rx))  # same checks as a typed line
    with pytest.raises(services.PrescriptionError):
        services.finalize(rx, by=world["doc"])  # not approved until the doctor ticks the warning


def test_only_approved_prescriptions_teach(world, fake_render):
    for n in range(3):  # three drafts and a voided one teach nothing
        visit = _visit(world, _patient(world, 400 + n), "التهاب لوز")
        services.add_item(services.draft_for_visit(visit), drug=_drug(world, "Flagyl 500"))
    rx = _approved(world, _patient(world, 410), "التهاب لوز", [("Flagyl 500", "", "")])
    services.void(rx, reason="غلط", by=world["doc"])
    assert prep.learned(world["doctor"]) == []


# --- the doctor's control ----------------------------------------------------------------------------------------


def test_the_doctor_hides_switches_off_and_resets(world, fake_render):
    _history(world)
    visit = _visit(world, _patient(world, 5), "التهاب لوز")
    rx = services.draft_for_visit(visit)
    rows = {r.drug_name: r for r in prep.learned(world["doctor"])}
    assert rows["Augmentin 1g"].count == 3 and rows["Augmentin 1g"].diagnoses == [("التهاب لوز", 3)]

    prep.hide(world["doctor"], rows["Panadol 500"].key)
    assert _texts(prep.suggestions(rx).diagnosis) == ["Augmentin 1g"]
    prep.unhide(world["doctor"], rows["Panadol 500"].key)
    prep.set_enabled(world["doctor"], False)
    assert not prep.suggestions(rx).any
    prep.set_enabled(world["doctor"], True)
    prep.reset(world["doctor"], now=timezone.now() + timedelta(seconds=1))
    assert prep.learned(world["doctor"]) == [] and not prep.suggestions(rx).any
    assert PrescriptionItem.objects.filter(drug__name="Augmentin 1g").count() == 3  # nothing was deleted


def test_screens_and_who_may_use_them(client, world, fake_render):
    _history(world)
    visit = _visit(world, _patient(world, 6), "التهاب لوز")
    client.force_login(world["doc"])
    html = client.get(reverse("prescriptions:builder", args=[visit.pk])).content.decode()
    assert 'id="rx-suggest"' in html and "Augmentin 1g" in html and "مش في الروشتة لحد ما تضيفها" in html
    rx = services.draft_for_visit(visit)
    token = prep.suggestions(rx).diagnosis[0].token
    resp = client.post(reverse("prescriptions:suggestion_add", args=[rx.pk]), {"token": token}, HTTP_HX_REQUEST="true")
    assert resp.status_code == 200 and rx.items.count() == 1
    resp = client.post(reverse("prescriptions:suggestion_add", args=[rx.pk]), {"token": "diagnosis:d999999"})
    assert "مبقاش موجود" in resp.content.decode() and rx.items.count() == 1
    # saving the diagnosis tells the box to re-read itself
    resp = client.post(reverse("clinical:visit_field", args=[visit.pk]), {"field": "diagnosis", "value": "كحة"})
    assert resp["HX-Trigger"] == "diagnosis-changed"
    assert client.get(reverse("prescriptions:suggestions", args=[rx.pk])).status_code == 200

    page = client.get(reverse("prescriptions:learned")).content.decode()
    assert "Augmentin 1g" in page and "ابدأ من جديد" in page
    client.post(reverse("prescriptions:learned"), {"action": "off"})
    assert not PrescribingPreference.for_doctor(world["doctor"]).enabled

    client.force_login(world["reception"])
    for name, args in (("suggestions", [rx.pk]), ("suggestion_add", [rx.pk]), ("learned", [])):
        assert client.get(reverse(f"prescriptions:{name}", args=args)).status_code in (403, 405)
    client.force_login(world["other"])
    assert client.post(reverse("prescriptions:suggestion_add", args=[rx.pk]), {"token": token}).status_code == 404
