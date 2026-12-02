# ruff: noqa: F811  (the `world` fixture is imported from test_prescriptions and used as a parameter)
"""Phase 24 (plan 15 §2.2, §3.3): the results loop and the pregnancy lab schedule."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.obstetrics import services as ob
from apps.obstetrics.models import ObstetricProfile
from apps.patients.models import Gender
from apps.prescriptions import services as rx_services
from apps.results import catalog, services
from apps.results.models import LabResult
from apps.results.services import Entry
from tests.test_prescriptions import fake_render, world  # noqa: F401  (fixtures)

pytestmark = pytest.mark.usefixtures("midday")

TODAY = date(2026, 10, 5)  # the `midday` clock


def _final_rx(world, *requests):
    rx = rx_services.draft_for_visit(world["visit"])
    rx_services.add_item(rx, drug=None, drug_name="Panadol 500", instructions="قرص عند اللزوم")
    for name in requests:
        rx_services.add_request(rx, name)
    return rx_services.finalize(rx, by=world["doc"])


def _req(rx, name):
    return rx.requests.get(name=name)


# --- the catalog ------------------------------------------------------------------------------------------------


def test_requests_map_to_their_tests():
    assert catalog.tests_for_request("CBC") == ("hb", "wbc", "plt")
    assert catalog.tests_for_request("Vitamin D (25-OH)") == ("vitd",)
    assert catalog.tests_for_request("Urine analysis") == ("urine_protein", "urine_sugar", "urine_pus")
    assert catalog.tests_for_request("MRI knee") == ()


def test_flags_follow_the_range_and_pregnancy():
    hb, tsh, rubella = catalog.TESTS["hb"], catalog.TESTS["tsh"], catalog.TESTS["rubella_igg"]
    assert catalog.flag(hb, Decimal("11.5")) == "low"
    assert catalog.flag(hb, Decimal("11.5"), pregnant=True) == ""
    assert catalog.flag(tsh, Decimal("3.5")) == "" and catalog.flag(tsh, Decimal("3.5"), pregnant=True) == "high"
    assert catalog.flag(rubella, value_text="Negative") == "abnormal"  # not immune
    assert catalog.flag(catalog.TESTS["hbsag"], value_text="Negative") == ""


# --- the loop ---------------------------------------------------------------------------------------------------


def test_waiting_entered_reviewed(world):
    rx = _final_rx(world, "CBC", "MRI knee")
    org, patient = world["org"], world["patient"]
    assert {q.name for q in services.pending(org)} == {"CBC", "MRI knee"}
    rows = services.record(patient, [Entry("hb", raw="9.8"), Entry("wbc", raw="٧٫٥"), Entry("plt", raw="")],
                           by=world["reception"], request=_req(rx, "CBC"))  # fmt: skip
    assert [(r.test, r.value_num, r.flag) for r in rows] == [("hb", Decimal("9.8"), "low"), ("wbc", Decimal("7.5"), "")]
    assert [q.name for q in services.pending(org)] == ["MRI knee"]
    services.not_done(_req(rx, "MRI knee"), by=world["reception"], reason="غالية")
    assert not services.pending(org).exists()
    review = list(services.to_review(org))
    assert [r.test for r in review] == ["hb", "wbc"]  # abnormal first; "not done" needs no review
    services.review(review, by=world["doc"])
    assert not services.to_review(org).exists()


def test_what_cannot_be_recorded(world, org_b):
    rx = _final_rx(world, "CBC", "Blood group & Rh")
    patient = world["patient"]
    with pytest.raises(services.ResultError):
        services.record(patient, [Entry("hb", raw="abc")], by=world["doc"], request=_req(rx, "CBC"))
    with pytest.raises(services.ResultError):
        services.record(
            patient, [Entry("blood_group", raw="Z+")], by=world["doc"], request=_req(rx, "Blood group & Rh")
        )
    with pytest.raises(services.ResultError):
        services.record(patient, [Entry("hb", raw="12")], by=world["doc"], taken_on=TODAY + timedelta(days=1))
    with pytest.raises(services.ResultError):
        services.record(patient, [Entry("hb", raw="")], by=world["doc"])  # nothing written, nothing attached
    services.record(patient, [Entry("hb", raw="12")], by=world["doc"], request=_req(rx, "CBC"))
    with pytest.raises(services.ResultError):
        services.record(patient, [Entry("hb", raw="12")], by=world["doc"], request=_req(rx, "CBC"))  # twice


def test_a_wrong_entry_is_removed_and_the_request_waits_again(world):
    rx = _final_rx(world, "TSH")
    (row,) = services.record(world["patient"], [Entry("tsh", raw="40")], by=world["reception"], request=_req(rx, "TSH"))
    services.remove(row, by=world["reception"])
    row.refresh_from_db()
    assert row.is_removed and LabResult.objects.count() == 1  # hidden, never deleted
    assert [q.name for q in services.pending(world["org"])] == ["TSH"]
    (again,) = services.record(
        world["patient"], [Entry("tsh", raw="4")], by=world["reception"], request=_req(rx, "TSH")
    )
    services.review([again], by=world["doc"])
    again.refresh_from_db()
    with pytest.raises(services.ResultError):
        services.remove(again)  # the doctor saw it: a correction is a new result


def test_free_results_and_trends(world):
    patient = world["patient"]
    services.record(patient, [Entry("", name="Semen analysis", raw="Normozoospermia")], by=world["doc"],
                    taken_on=TODAY - timedelta(days=40))  # fmt: skip
    services.record(patient, [Entry("hba1c", raw="8.1")], by=world["doc"], taken_on=TODAY - timedelta(days=90))
    services.record(patient, [Entry("hba1c", raw="7.2")], by=world["doc"], taken_on=TODAY)
    trends = {t.name: t for t in services.trends(patient)}
    assert [p.value_num for p in trends["HbA1c"].points] == [Decimal("7.2"), Decimal("8.1")]  # newest first
    assert trends["Semen analysis"].latest.value_text == "Normozoospermia"


def test_a_blood_group_result_fills_the_pregnancy_file(world):
    patient = world["patient"]
    patient.gender = Gender.FEMALE
    patient.save()
    services.record(patient, [Entry("blood_group", raw="O-")], by=world["doc"])
    assert ObstetricProfile.objects.get(patient=patient).blood_group == "O-"


# --- screens and permissions --------------------------------------------------------------------------------------


def test_reception_enters_results_without_seeing_the_file(client, world):
    rx = _final_rx(world, "CBC")
    req = _req(rx, "CBC")
    client.force_login(world["reception"])
    assert "CBC" in client.get(reverse("results:waiting")).content.decode()
    page = client.get(reverse("patients:detail", args=[world["patient"].pk])).content.decode()
    assert "سجّل النتيجة" in page
    assert client.get(reverse("results:enter", args=[req.pk])).status_code == 200
    r = client.post(reverse("results:enter", args=[req.pk]), {"v_hb": "13", "v_wbc": "6", "v_plt": "250",
                                                             "taken_on": TODAY.isoformat()})  # fmt: skip
    assert r.status_code == 302 and LabResult.objects.count() == 3
    for name, args in (("results:board", []), ("results:patient", [world["patient"].pk])):
        assert client.get(reverse(name, args=args)).status_code == 403
    assert client.post(reverse("results:review", args=[LabResult.objects.first().pk])).status_code == 403


def test_the_doctor_reviews_from_the_board_and_the_visit(client, world):
    rx = _final_rx(world, "TSH")
    (row,) = services.record(world["patient"], [Entry("tsh", raw="9")], by=world["reception"], request=_req(rx, "TSH"))
    client.force_login(world["doc"])
    html = client.get(reverse("results:board")).content.decode()
    assert "TSH" in html and "أعلى من الطبيعي" in html
    assert "نتيجة جديدة" in client.get(reverse("clinical:visit", args=[world["visit"].pk])).content.decode()
    r = client.post(reverse("results:review", args=[row.pk]), HTTP_HX_REQUEST="true")
    assert r.status_code == 200
    row.refresh_from_db()
    assert row.reviewed_by == world["doc"]
    assert "TSH" in client.get(reverse("results:patient", args=[world["patient"].pk])).content.decode()


def test_results_belong_to_one_clinic(client, world):
    rx = _final_rx(world, "TSH")
    (row,) = services.record(world["patient"], [Entry("tsh", raw="2")], by=world["doc"], request=_req(rx, "TSH"))
    client.force_login(world["other"])
    assert client.get(reverse("results:enter", args=[_req(rx, "TSH").pk])).status_code == 404
    assert client.get(reverse("results:patient", args=[world["patient"].pk])).status_code == 404
    assert client.post(reverse("results:review", args=[row.pk])).status_code == 404
    assert client.post(reverse("results:remove", args=[row.pk])).status_code == 404
    assert "TSH" not in client.get(reverse("results:board")).content.decode()


# --- the pregnancy schedule ---------------------------------------------------------------------------------------


def test_the_sugar_curve_milestone_is_done_by_its_results(world):
    patient = world["patient"]
    patient.gender = Gender.FEMALE
    patient.save()
    pregnancy = ob.start_pregnancy(patient, ob.Dating(lmp=TODAY - timedelta(weeks=26)), by=world["doc"])
    gtt = next(r for r in ob.milestones_for(pregnancy) if r.milestone.tests == ["ogtt_0", "ogtt_1h", "ogtt_2h"])
    assert gtt.state == "due" and [r for _n, r in gtt.results] == [None, None, None]
    # a fasting sugar from before the pregnancy's window does not count for this milestone
    services.record(patient, [Entry("ogtt_0", raw="85")], by=world["doc"], taken_on=TODAY - timedelta(weeks=10))
    services.record(patient, [Entry("ogtt_0", raw="95"), Entry("ogtt_1h", raw="170"), Entry("ogtt_2h", raw="140")],
                    by=world["doc"])  # fmt: skip
    gtt = next(r for r in ob.milestones_for(pregnancy) if r.milestone.tests == ["ogtt_0", "ogtt_1h", "ogtt_2h"])
    assert gtt.state == "done" and gtt.abnormal  # fasting 95 is above the pregnancy cut-off
    assert [r.value_num for _n, r in gtt.results] == [Decimal("95"), Decimal("170"), Decimal("140")]
