"""Phase 32 (docs/plan/16-smart-consultation.md): the patient's medication schedule and the QR verification page."""

# ruff: noqa: F811
from datetime import date, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.notifications.management.commands.seed_notifications import seed_org_notifications
from apps.notifications.models import Event, ScheduledMessage
from apps.patients.models import Patient
from apps.prescriptions import pdf as rx_pdf
from apps.prescriptions import schedule, services
from apps.prescriptions.models import Prescription, PrescriptionSettings
from tests.test_prescriptions import _drug, fake_render, world  # noqa: F401


def _final(world, lines, **fields):
    rx = services.draft_for_visit(world["visit"])
    for name, dose, duration in lines:
        services.add_item(rx, drug=_drug(world, name), instructions=dose, duration=duration)
    if fields:
        Prescription.objects.filter(pk=rx.pk).update(**fields)
        rx.refresh_from_db()
    return services.finalize(rx, by=world["doc"])


# --- the schedule ---------------------------------------------------------------------------------------------


def test_the_schedule_states_times_only_where_the_prescription_does(world, fake_render):
    rx = services.draft_for_visit(world["visit"])
    a = services.add_item(rx, drug=_drug(world, "Augmentin 1g"), instructions="", duration="")
    services.apply_shorthand(a, "1-0-1 5d")
    services.add_item(rx, drug=_drug(world, "Nexium 40"), instructions="قرص قبل الفطار", duration="شهر")
    services.add_item(rx, drug=_drug(world, "Panadol 500"), instructions="قرص مرتين يوميًا", duration="")
    services.add_item(rx, drug=_drug(world, "Brufen 400"), instructions="قرص عند اللزوم", duration="")
    Prescription.objects.filter(pk=rx.pk).update(advice="اشرب مية كتير", next_visit_date=date(2027, 1, 5))
    rx = services.finalize(rx, by=world["doc"])
    rows = {r.name: r for r in schedule.rows(rx)}
    assert rows["Augmentin 1g"].slots == ["morning", "night"]
    assert rows["Nexium 40"].slots == ["morning"]
    assert rows["Panadol 500"].slots == []  # "twice a day": no time is invented
    assert rows["Brufen 400"].as_needed
    text = schedule.text(rx)
    assert "1) Augmentin 1g: قرص الصبح وقرص بالليل، لمدة 5 أيام" in text and "الصبح / بالليل" in text
    assert "نصايح: اشرب مية كتير" in text and "05/01/2027" in text


def test_the_schedule_is_sent_once_after_approval_with_consent(client, world, fake_render):
    seed_org_notifications(world["org"])
    draft = services.draft_for_visit(world["visit"])
    services.add_item(draft, drug=_drug(world, "Panadol 500"), instructions="قرص الصبح")
    with pytest.raises(services.PrescriptionError):
        services.send_schedule(draft)  # not approved yet
    rx = services.finalize(draft, by=world["doc"])
    client.force_login(world["doc"])
    html = client.get(reverse("prescriptions:builder", args=[world["visit"].pk])).content.decode()
    assert 'id="rx-schedule"' in html and "ابعته للمريض" in html
    client.post(reverse("prescriptions:send_schedule", args=[rx.pk]))
    client.post(reverse("prescriptions:send_schedule", args=[rx.pk]))
    rows = ScheduledMessage.objects.filter(event=Event.RX_SCHEDULE, patient=world["patient"])
    assert rows.count() == 1 and "Panadol 500" in rows.get().context["schedule"]
    Patient.objects.filter(pk=world["patient"].pk).update(messaging_consent=False)
    rx.patient.refresh_from_db()
    with pytest.raises(services.PrescriptionError, match="موافق"):
        services.send_schedule(rx)
    client.force_login(world["reception"])
    assert client.post(reverse("prescriptions:send_schedule", args=[rx.pk])).status_code == 403


# --- verification -----------------------------------------------------------------------------------------------


def test_the_printed_qr_verifies_without_patient_data(client, world, fake_render):
    rx = _final(world, [("Panadol 500", "قرص", "")])
    assert len(rx.verify_token) >= 12
    html = rx_pdf.render_html(rx)
    assert "<svg" in html and "امسح الكود" in html
    page = client.get(reverse("prescriptions:verify", args=[rx.verify_token]))
    text = page.content.decode()
    assert page.status_code == 200 and "روشتة سليمة" in text and rx.display_number in text
    assert world["patient"].full_name not in text and "Panadol" not in text  # no patient, no medicines
    assert page["X-Robots-Tag"] == "noindex, nofollow"
    assert client.get(reverse("prescriptions:verify", args=["nope"])).status_code == 404

    services.void(rx, reason="غلط", by=world["doc"])
    assert "اتلغت" in client.get(reverse("prescriptions:verify", args=[rx.verify_token])).content.decode()


def test_a_revised_prescription_says_a_newer_one_exists_and_old_ones_expire(client, world, fake_render):
    rx = _final(world, [("Panadol 500", "قرص", "")])
    rev = services.revise(rx, by=world["doc"])
    rev = services.finalize(rev, by=world["doc"])
    assert rev.verify_token != rx.verify_token
    assert services.verification(rx.verify_token)[1] == "replaced"
    assert services.verification(rev.verify_token)[1] == "valid"
    PrescriptionSettings.objects.filter(organization=world["org"]).update(verify_days=30)
    Prescription.objects.filter(pk=rev.pk).update(issued_at=timezone.now() - timedelta(days=31))
    assert services.verification(rev.verify_token)[1] == "expired"
    PrescriptionSettings.objects.filter(organization=world["org"]).update(verify_days=0)
    assert services.verification(rev.verify_token)[1] == "valid"


def test_printing_is_recorded_and_the_qr_can_be_switched_off(client, world, fake_render):
    rx = _final(world, [("Panadol 500", "قرص", "")])
    client.force_login(world["doc"])
    client.get(reverse("prescriptions:pdf", args=[rx.pk]) + "?mode=print")
    rx.refresh_from_db()
    assert rx.printed_at is not None
    PrescriptionSettings.objects.filter(organization=world["org"]).update(qr_on_print=False)
    assert "<svg" not in rx_pdf.render_html(rx)
    old = _final(world, [("Brufen 400", "قرص", "")])
    Prescription.objects.filter(pk=old.pk).update(verify_token="")  # from before phase 32
    old.refresh_from_db()
    assert services.ensure_verify_token(old) and services.verification(old.verify_token)[1] == "valid"
