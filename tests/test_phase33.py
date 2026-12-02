"""Phase 33 (docs/plan/16-smart-consultation.md): the pregnancy schedule reviewed by a doctor, the review before
finishing a visit, the prescription's states and one draft per visit."""

# ruff: noqa: F811
import pytest
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time

from apps.clinical import workspace
from apps.notifications.models import MessageStatus, NotificationSettings, ScheduledMessage
from apps.obstetrics import context as ob_context
from apps.obstetrics import services as ob_services
from apps.obstetrics.models import Milestone
from apps.prescriptions import services
from apps.prescriptions.models import Prescription, PrescriptionItem
from tests.test_obstetrics import NOW, _pregnant, _visit, ob  # noqa: F401
from tests.test_prescriptions import _drug, fake_render, world  # noqa: F401

# --- the pregnancy schedule, reviewed by a doctor ------------------------------------------------------------------


def _gtt(org):
    ob_services.ensure_milestones(org)
    return Milestone.objects.get(organization=org, name__startswith="منحنى السكر")


def test_a_note_reaches_the_band_only_after_a_doctor_reviewed_it(client, ob):
    _pregnant(ob)
    gtt = _gtt(ob["org"])
    gtt.doctor_note = "اطلب منحنى السكر 75 جم لو مش متعمل"
    gtt.save()
    with freeze_time(NOW):
        ctx = ob_context.overview(ob["patient"])
        assert ctx["ob_unreviewed"] and gtt.pk in [m.milestone.pk for m in ctx["ob_due"]]
        client.force_login(ob["doc"])
        band = client.get(reverse("obstetrics:band", args=[ob["patient"].pk])).content.decode()
        assert "منحنى السكر" in band and "75 جم" not in band and "لسه ما اتراجعش" in band

        page = client.get(reverse("obstetrics:protocol_review")).content.decode()
        assert "راجعتها كلها" in page and "75 جم" in page
        client.post(reverse("obstetrics:protocol_review"))
        gtt.refresh_from_db()
        assert gtt.is_reviewed and gtt.reviewed_by == ob["doc"]
        assert ob_services.unreviewed_count(ob["org"]) == 0
        band = client.get(reverse("obstetrics:band", args=[ob["patient"].pk])).content.decode()
        assert "75 جم" in band and "لسه ما اتراجعش" not in band


def test_changing_a_reviewed_row_takes_the_review_off(client, ob, make_member):
    gtt = _gtt(ob["org"])
    ob_services.review_milestones(ob["org"], by=ob["doc"], pks=[gtt.pk])
    gtt.refresh_from_db()
    assert gtt.is_reviewed
    owner = make_member(ob["org"], "owner")
    client.force_login(owner)
    data = {"name": gtt.name, "kind": gtt.kind, "from_week": 24, "to_week": 28, "doctor_note": "", "is_active": "on"}
    client.post(reverse("obstetrics:milestone_edit", args=[gtt.pk]), data)
    gtt.refresh_from_db()
    assert gtt.is_reviewed  # nothing changed

    data["to_week"] = 29
    client.post(reverse("obstetrics:milestone_edit", args=[gtt.pk]), data)
    gtt.refresh_from_db()
    assert gtt.to_week == 29 and not gtt.is_reviewed
    html = client.get(reverse("obstetrics:milestones")).content.decode()
    assert "لسه ما اتراجعتش" in html


def test_only_doctors_review_and_only_in_an_obgyn_clinic(client, ob):
    ob_services.ensure_milestones(ob["org"])
    client.force_login(ob["reception"])
    assert client.get(reverse("obstetrics:protocol_review")).status_code == 403
    client.force_login(ob["other"])  # the other clinic is OB/GYN too: it reviews its own rows only
    client.post(reverse("obstetrics:protocol_review"))
    assert ob_services.unreviewed_count(ob["org"]) == len(ob_services.DEFAULT_MILESTONES)
    ob["org"].settings.specialty = ""
    ob["org"].settings.save()
    client.force_login(ob["doc"])
    assert client.get(reverse("obstetrics:protocol_review")).status_code == 404


# --- the review before finishing --------------------------------------------------------------------------------------


def test_the_finish_review_shows_what_will_be_signed(client, world, fake_render):
    visit = world["visit"]
    review = workspace.finish_review(visit)
    assert review.rx is None and not Prescription.objects.filter(visit=visit).exists()  # reading creates nothing
    assert "التشخيص" in [str(m) for m in review.missing]

    for name, value in (("diagnosis", "التهاب حلق"), ("plan", "راحة"), ("chief_complaint", "كحة")):
        setattr(visit, name, value)
    visit.followup_after_days = 7
    visit.save()
    rx = services.draft_for_visit(visit)
    services.add_item(rx, drug=_drug(world, "Augmentin 1g"), instructions="قرص كل 12 ساعة", duration="5 أيام")
    services.add_item(rx, drug=_drug(world, "Panadol 500"), instructions="", duration="")
    services.add_request(rx, "CBC")
    Prescription.objects.filter(pk=rx.pk).update(advice="اشرب سوايل")
    NotificationSettings.objects.filter(organization=world["org"]).update(send_prescription_after_visit=True)

    client.force_login(world["doc"])
    html = client.get(reverse("clinical:finish_review", args=[visit.pk])).content.decode()
    assert "التهاب حلق" in html and "راحة" in html
    assert "Augmentin 1g" in html and "5 أيام" in html and "هتتعتمد وتتطبع" in html
    assert "من غير جرعة" in html and "CBC" in html and "اشرب سوايل" in html
    assert "الروشتة (PDF)" in html
    assert "تحذيرات محتاجة تأكيد" in html  # the missing dose needs a tick

    services.update_item(rx.items.get(drug_name="Panadol 500"), "instructions", "قرص")
    rx = services.finalize(rx, by=world["doc"])
    html = client.get(reverse("clinical:finish_review", args=[visit.pk])).content.decode()
    assert "معتمدة" in html and "هتتعتمد" not in html

    client.force_login(world["reception"])
    assert client.get(reverse("clinical:finish_review", args=[visit.pk])).status_code == 403
    client.force_login(world["other"])
    assert client.get(reverse("clinical:finish_review", args=[visit.pk])).status_code == 404


def test_the_visit_page_asks_for_the_review(client, world, fake_render):
    client.force_login(world["doc"])
    html = client.get(reverse("clinical:visit", args=[world["visit"].pk])).content.decode()
    assert reverse("clinical:finish_review", args=[world["visit"].pk]) in html


# --- states ---------------------------------------------------------------------------------------------------------


def test_the_states_of_a_prescription(client, world, fake_render):
    rx = services.draft_for_visit(world["visit"])
    assert rx.state == "draft"
    item = services.add_item(rx, drug=_drug(world, "Panadol 500"), instructions="قرص")
    PrescriptionItem.objects.filter(pk=item.pk).update(needs_review=True)
    assert Prescription.objects.get(pk=rx.pk).state == "review"
    PrescriptionItem.objects.filter(pk=item.pk).update(needs_review=False)
    rx = services.finalize(rx, by=world["doc"])
    assert rx.state == "approved" and rx.state_label == "معتمدة"
    services.mark_printed(rx)
    rx.refresh_from_db()
    assert rx.state == "printed"
    services.send_schedule(rx)
    ScheduledMessage.objects.filter(dedupe_key__startswith=f"rxsched:{rx.pk}:").update(status=MessageStatus.SENT)
    assert Prescription.objects.get(pk=rx.pk).state == "sent"

    client.force_login(world["doc"])
    html = client.get(reverse("prescriptions:patient_list", args=[world["patient"].pk])).content.decode()
    assert "اتبعتت للمريض" in html
    listed = services.with_states(Prescription.objects.filter(pk=rx.pk))
    assert listed[0].state == "sent"
    services.void(rx, reason="غلط", by=world["doc"])
    assert services.with_states(Prescription.objects.filter(pk=rx.pk))[0].state == "voided"


def test_the_builder_shows_the_state(client, world, fake_render):
    rx = services.draft_for_visit(world["visit"])
    services.add_item(rx, drug=_drug(world, "Panadol 500"), instructions="قرص")
    services.finalize(rx, by=world["doc"])
    client.force_login(world["doc"])
    html = client.get(reverse("prescriptions:builder", args=[world["visit"].pk])).content.decode()
    assert 'data-state="approved"' in html


# --- one draft, no edits after approval -------------------------------------------------------------------------------


def test_one_draft_per_visit_and_a_stale_tab_cannot_edit_an_approved_prescription(world, fake_render):
    first = services.draft_for_visit(world["visit"])
    assert services.draft_for_visit(world["visit"]).pk == first.pk
    stale = Prescription.objects.get(pk=first.pk)  # a second tab still holding the draft
    services.add_item(first, drug=_drug(world, "Panadol 500"), instructions="قرص")
    services.finalize(first, by=world["doc"])
    assert stale.status == "draft"
    with pytest.raises(services.PrescriptionError, match="شاشة تانية"):
        services.add_item(stale, drug=_drug(world, "Brufen 400"), instructions="قرص")
    with pytest.raises(services.PrescriptionError):
        services.update_fields(stale, advice="تعديل")
    assert Prescription.objects.get(pk=first.pk).items.count() == 1
    assert Prescription.objects.filter(visit=world["visit"], status="draft").count() == 0
    assert timezone.now()
