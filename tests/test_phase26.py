"""Phase 26 (docs/plan/15-enhancements.md §4.1-4.4): the clinic's booking page with a WhatsApp code, the WhatsApp
booking assistant, the patient's own link, and recall campaigns."""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time

from apps.core.timeutils import CAIRO, local_dt
from apps.doctors.models import Doctor, VisitType, WorkingPeriod
from apps.messaging.models import Delivery
from apps.notifications import services as outbox
from apps.notifications.management.commands.seed_notifications import seed_org_notifications
from apps.notifications.models import Event, InboundMessage, MessageStatus, ReplyAction, ScheduledMessage
from apps.online import bot, services
from apps.online.models import BookingCode, BotSession, OnlineSettings, PatientLink
from apps.patients.models import Gender, Patient
from apps.recalls import services as recalls
from apps.recalls.models import RecallKind, RecallRecipient
from apps.scheduling import services as booking
from apps.scheduling.models import Appointment, AppointmentStatus, BookingSource
from tests.test_notifications import FakeGateway

NOW = datetime(2026, 1, 2, 10, 0, tzinfo=CAIRO)  # Friday morning
SATURDAY = date(2026, 1, 3)


def at(hour, minute=0, day=SATURDAY):
    return local_dt(day, datetime.min.time().replace(hour=hour, minute=minute))


@pytest.fixture(autouse=True)
def clock():
    with freeze_time(NOW) as frozen:
        yield frozen


@pytest.fixture
def gateway(settings):
    import httpx

    gw = FakeGateway()
    settings.WA_GATEWAY_TRANSPORT = httpx.MockTransport(gw.handler)
    return gw


@pytest.fixture
def clinic(org_a, make_member, gateway):
    seed_org_notifications(org_a)
    doctor = Doctor.objects.create(organization=org_a, name_ar="سارة علي", title_ar="د.", slot_minutes=30)
    for weekday in range(7):
        WorkingPeriod.objects.create(
            organization=org_a, doctor=doctor, weekday=weekday, start_time="09:00", end_time="12:00"
        )
    vt = VisitType.objects.create(organization=org_a, doctor=doctor, name_ar="كشف", duration_minutes=30,
                                  price=Decimal("300"), bookable_online=True)  # fmt: skip
    hidden = VisitType.objects.create(organization=org_a, doctor=doctor, name_ar="سونار", duration_minutes=30,
                                      price=Decimal("400"))  # fmt: skip
    from apps.patients.models import PatientSequence

    PatientSequence.objects.update_or_create(organization=org_a, defaults={"last_value": 20})
    ns = OnlineSettings.for_org(org_a)
    ns.booking_enabled = ns.bot_enabled = ns.links_enabled = True
    ns.save()
    mona = Patient.objects.create(organization=org_a, full_name="منى سعيد علي", phone="+201001234567",
                                  gender=Gender.FEMALE, file_number=1, messaging_consent=True)  # fmt: skip
    return {
        "org": org_a, "doctor": doctor, "vt": vt, "hidden": hidden, "ns": ns, "mona": mona,
        "staff": make_member(org_a, "reception"), "viewer": make_member(org_a, "viewer"),
        "owner": make_member(org_a, "owner"),
    }  # fmt: skip


def _codes(gateway):
    return [m for m in (re.findall(r"\b(\d{6})\b", s.get("caption", "")) for s in gateway.sent) if m]


# --- what a patient may pick ---------------------------------------------------------------------------------------


def test_only_the_types_opened_online_with_the_clinics_notice(clinic):
    org, vt = clinic["org"], clinic["vt"]
    assert list(services.bookable_types(org)) == [vt]
    friday = services.choices(vt, NOW.date())  # today: 10:00 now, two hours' notice → 12:00 is past the period
    assert friday == []
    sat = services.choices(vt, SATURDAY)
    assert [c.start_at for c in sat] == [at(9), at(9, 30), at(10), at(10, 30), at(11), at(11, 30)]
    days = services.days_with_room(vt)
    assert days[0] == (SATURDAY, 6) and len(days) == 14  # 14 days ahead by default
    assert services.choices(vt, NOW.date() + timedelta(days=15)) == []
    with pytest.raises(services.OnlineError):
        services.find_choice(vt, "s:2026-01-03T07:15:00+00:00")  # not a slot
    with pytest.raises(services.OnlineError):
        services.find_choice(vt, "nonsense")


# --- the booking page --------------------------------------------------------------------------------------------


def test_the_page_is_off_until_the_clinic_opens_it(client, clinic):
    OnlineSettings.objects.filter(pk=clinic["ns"].pk).update(booking_enabled=False)
    assert client.get(reverse("online:book", args=[clinic["org"].slug])).status_code == 404
    assert client.get(reverse("online:book", args=["no-such-clinic"])).status_code == 404


def test_booking_with_the_whatsapp_code(client, clinic, gateway, django_capture_on_commit_callbacks):
    org, vt = clinic["org"], clinic["vt"]
    slug = org.slug
    page = client.get(reverse("online:book", args=[slug]))
    assert page.status_code == 200 and "كشف" in page.content.decode() and "سونار" not in page.content.decode()
    assert page["X-Robots-Tag"] == "noindex, nofollow"
    days = client.get(reverse("online:book_days", args=[slug]), {"visit_type": vt.pk}).content.decode()
    assert "السبت 3 يناير" in days
    times = client.get(reverse("online:book_times", args=[slug]), {"visit_type": vt.pk, "day": "2026-01-03"})
    assert "9:00 ص" in times.content.decode()
    key = services.choices(vt, SATURDAY)[0].key
    assert client.get(reverse("online:book_days", args=[slug]), {"visit_type": clinic["hidden"].pk}).status_code == 404

    data = {"visit_type": vt.pk, "choice": key, "name": "هدى  فؤاد", "phone": "01009998887", "gender": "female",
            "consent": "on"}  # fmt: skip
    with django_capture_on_commit_callbacks(execute=True):
        resp = client.post(reverse("online:book_details", args=[slug]), data, HTTP_HX_REQUEST="true")
    assert resp.status_code == 200 and "اكتب الكود" in resp.content.decode()
    (code,) = _codes(gateway)[-1]
    bc = BookingCode.objects.get()
    assert bc.phone == "+201009998887" and code not in bc.code_hash
    # the code went, and is kept nowhere
    row = ScheduledMessage.objects.get(event=Event.SYSTEM)
    assert row.status == MessageStatus.SENT and code not in row.rendered_text and code not in str(row.context)
    assert code not in Delivery.objects.get(scheduled_message=row).message_text

    verify = reverse("online:book_verify", args=[slug])
    bad = client.post(verify, {"code_id": bc.pk, "code": "000000" if code != "000000" else "111111"})
    assert "فاضل 4 محاولات" in bad.content.decode() and bad["HX-Retarget"] == "#code-msg"
    with django_capture_on_commit_callbacks(execute=True):
        ok = client.post(verify, {"code_id": bc.pk, "code": code})
    assert "اتحجز" in ok.content.decode()
    appt = Appointment.objects.get()
    assert (appt.start_at, appt.source, appt.booked_by) == (at(9), BookingSource.ONLINE, None)
    assert appt.patient.full_name == "هدى فؤاد" and appt.patient.messaging_consent
    assert ScheduledMessage.objects.filter(appointment=appt, event=Event.BOOKING_CONFIRMED).exists()
    again = client.post(verify, {"code_id": bc.pk, "code": code})
    assert "خلص" in again.content.decode() and Appointment.objects.count() == 1  # used once


def test_an_existing_file_is_found_by_phone_and_name_never_by_phone_alone(clinic):
    org, mona = clinic["org"], clinic["mona"]
    assert services.patient_for(org, phone=mona.phone, name="منى  سعيد") == mona
    assert services.patient_for(org, phone=mona.phone, name="مني سعيد") == mona  # ى / ي written either way
    daughter = services.patient_for(org, phone=mona.phone, name="سلمى سعيد", gender="female")
    assert daughter != mona and daughter.phone == mona.phone and daughter.file_number


def test_code_limits(client, clinic, gateway, django_capture_on_commit_callbacks, clock):
    org, vt = clinic["org"], clinic["vt"]
    key = services.choices(vt, SATURDAY)[0].key
    payload = {"visit_type": vt.pk, "choice": key, "name": "هدى فؤاد", "gender": "female", "consent": True}
    with django_capture_on_commit_callbacks(execute=True):
        codes = [services.request_code(org, phone_raw="01009998887", payload=payload) for _ in range(3)]
    with pytest.raises(services.OnlineError, match="أكواد كتير"):
        services.request_code(org, phone_raw="01009998887", payload=payload)
    with pytest.raises(services.OnlineError, match="مش صحيح"):
        services.request_code(org, phone_raw="123", payload=payload)

    bc = codes[0]
    for _ in range(services.CODE_TRIES):
        with pytest.raises(services.OnlineError):
            services.confirm_code(org, bc.pk, "999999x")
    real = _codes(gateway)[0][0]
    with pytest.raises(services.OnlineError, match="انتهى"):
        services.confirm_code(org, bc.pk, real)  # five wrong tries end it

    clock.tick(timedelta(minutes=11))
    real = _codes(gateway)[1][0]
    with pytest.raises(services.OnlineError, match="انتهى"):
        services.confirm_code(org, codes[1].pk, real)  # ten minutes passed
    assert not Appointment.objects.exists()


def test_a_time_taken_while_the_code_travels(clinic, gateway, django_capture_on_commit_callbacks):
    org, vt = clinic["org"], clinic["vt"]
    key = services.choices(vt, SATURDAY)[0].key
    payload = {"visit_type": vt.pk, "choice": key, "name": "هدى فؤاد", "gender": "female", "consent": True}
    with django_capture_on_commit_callbacks(execute=True):
        bc = services.request_code(org, phone_raw="01009998887", payload=payload)
    booking.book(patient=clinic["mona"], doctor=clinic["doctor"], visit_type=vt, by=clinic["staff"], start_at=at(9),
                 notify=False)  # fmt: skip
    with pytest.raises(services.OnlineError, match="اتحجز"):
        services.confirm_code(org, bc.pk, _codes(gateway)[0][0])
    assert Appointment.objects.count() == 1


# --- the WhatsApp booking assistant -------------------------------------------------------------------------------


def _say(clinic, body, phone="201001234567", n=[0]):  # noqa: B006 (a counter for unique message ids)
    n[0] += 1
    return outbox.record_inbound(clinic["org"].pk, provider_message_id=f"bot-{n[0]}", from_number=phone, body=body)


def _last(gateway):
    return gateway.sent[-1]["caption"]


def test_the_assistant_books_on_whatsapp(clinic, gateway, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        first = _say(clinic, "احجز")
    assert first.action == ReplyAction.BOT and first.handled_at  # never waits in the inbox
    text = _last(gateway)
    assert "1. السبت 3 يناير، 9:00 ص" in text and "6." in text  # one visit type: straight to the times
    with django_capture_on_commit_callbacks(execute=True):
        _say(clinic, "١٢")  # not on the list
    assert "ابعت رقم الميعاد" in _last(gateway)
    with django_capture_on_commit_callbacks(execute=True):
        _say(clinic, "0")  # the next times
    assert "1. السبت 3 يناير، 12:00" not in _last(gateway) and "الأحد 4 يناير" in _last(gateway)
    with django_capture_on_commit_callbacks(execute=True):
        _say(clinic, "2")
    appt = Appointment.objects.get()
    assert appt.source == BookingSource.WHATSAPP and appt.patient == clinic["mona"]
    assert "اتحجز لـمنى" in _last(gateway)
    assert not BotSession.objects.filter(closed_at__isnull=True).exists()
    assert InboundMessage.objects.filter(handled_at__isnull=True).count() == 0


def test_a_family_number_asks_who_and_a_new_number_gets_the_page(clinic, gateway, django_capture_on_commit_callbacks):
    Patient.objects.create(organization=clinic["org"], full_name="سلمى سعيد", phone="+201001234567",
                           gender=Gender.FEMALE, file_number=2)  # fmt: skip
    VisitType.objects.filter(pk=clinic["hidden"].pk).update(bookable_online=True)
    with django_capture_on_commit_callbacks(execute=True):
        _say(clinic, "عايزه احجز")
    assert "الحجز لمين" in _last(gateway) and "2. سلمى سعيد" in _last(gateway)
    with django_capture_on_commit_callbacks(execute=True):
        _say(clinic, "2")
    assert "نوع الزيارة" in _last(gateway) and "2. سونار" in _last(gateway)
    with django_capture_on_commit_callbacks(execute=True):
        _say(clinic, "خروج")
    assert "لغينا" in _last(gateway) and not BotSession.objects.filter(closed_at__isnull=True).exists()

    with django_capture_on_commit_callbacks(execute=True):
        _say(clinic, "احجز", phone="201112223334")
    assert reverse("online:book", args=[clinic["org"].slug]) in _last(gateway)
    assert not Appointment.objects.exists()


def test_without_the_assistant_messages_go_to_reception_and_answers_still_work(
    clinic, gateway, django_capture_on_commit_callbacks
):
    OnlineSettings.objects.filter(pk=clinic["ns"].pk).update(bot_enabled=False)
    with django_capture_on_commit_callbacks(execute=True):
        msg = _say(clinic, "احجز")
    assert msg.handled_at is None and not gateway.sent
    # with it on, a "1" answering a confirmation (no conversation open) is still a confirmation
    OnlineSettings.objects.filter(pk=clinic["ns"].pk).update(bot_enabled=True)
    with django_capture_on_commit_callbacks(execute=True):
        appt = booking.book(patient=clinic["mona"], doctor=clinic["doctor"], visit_type=clinic["vt"],
                            by=clinic["staff"], start_at=at(10))  # fmt: skip
    ScheduledMessage.objects.filter(appointment=appt).update(status=MessageStatus.SENT, sent_at=timezone.now())
    with django_capture_on_commit_callbacks(execute=True):
        msg = _say(clinic, "1")
    assert msg.action == ReplyAction.CONFIRMED
    assert Appointment.objects.get(pk=appt.pk).status == AppointmentStatus.CONFIRMED
    assert bot.wants_booking("  احجز!! ") and not bot.wants_booking("ممكن اعرف الاسعار")


# --- the patient's link ------------------------------------------------------------------------------------------


def _link(clinic, gateway, capture):
    with capture(execute=True):
        services.send_link(clinic["mona"], by=clinic["staff"])
    row = ScheduledMessage.objects.filter(event=Event.PATIENT_LINK).latest("id")
    from apps.notifications import dispatcher

    dispatcher.send_now(row)
    url = re.search(r"https?://\S+/p/(\S+)/", _last(gateway))
    row.refresh_from_db()
    assert url and url.group(1) not in row.rendered_text and url.group(1) not in str(row.context)
    return url.group(1)


def test_the_link_shows_her_bookings_and_lets_her_cancel_or_move(client, clinic, gateway,
                                                                 django_capture_on_commit_callbacks):  # fmt: skip
    mona, vt = clinic["mona"], clinic["vt"]
    with django_capture_on_commit_callbacks(execute=True):
        appt = booking.book(patient=mona, doctor=clinic["doctor"], visit_type=vt, by=clinic["staff"],
                            start_at=at(10))  # fmt: skip
        soon = booking.book(patient=mona, doctor=clinic["doctor"], visit_type=vt, by=clinic["staff"],
                            start_at=local_dt(NOW.date(), datetime.min.time().replace(hour=11, minute=30)),
                            overbook=True)  # fmt: skip
    token = _link(clinic, gateway, django_capture_on_commit_callbacks)
    page = client.get(reverse("online:portal", args=[token]))
    html = page.content.decode()
    assert page.status_code == 200 and "منى سعيد علي" in html and "السبت 3 يناير" in html
    assert page["Cache-Control"] == "no-store"
    # a booking in 1.5 hours can't be changed from the link (3 hours' notice by default)
    resp = client.post(reverse("online:portal_cancel", args=[token, soon.pk]))
    assert "مينفعش" in resp.content.decode()
    assert Appointment.objects.get(pk=soon.pk).status == AppointmentStatus.BOOKED

    move = reverse("online:portal_move", args=[token, appt.pk])
    assert "الأحد 4 يناير" in client.get(move).content.decode()
    key = services.choices(vt, date(2026, 1, 4))[0].key
    with django_capture_on_commit_callbacks(execute=True):
        client.post(move, {"choice": key})
    assert Appointment.objects.get(pk=appt.pk).status == AppointmentStatus.RESCHEDULED
    new = Appointment.objects.filter(patient=mona, status=AppointmentStatus.BOOKED).latest("id")
    assert new.date == date(2026, 1, 4)
    assert ScheduledMessage.objects.filter(appointment=new, event=Event.RESCHEDULED).exists()
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("online:portal_cancel", args=[token, new.pk]))
    assert Appointment.objects.get(pk=new.pk).status == AppointmentStatus.CANCELLED

    # someone else's booking, a wrong token, an old token
    other = Patient.objects.create(organization=clinic["org"], full_name="هدى", phone="+201009998887",
                                   gender=Gender.FEMALE, file_number=9)  # fmt: skip
    theirs = booking.book(patient=other, doctor=clinic["doctor"], visit_type=vt, by=clinic["staff"],
                          start_at=at(11), notify=False)  # fmt: skip
    assert client.post(reverse("online:portal_cancel", args=[token, theirs.pk])).status_code == 404
    assert client.get(reverse("online:portal", args=["x" * 32])).status_code == 404
    new_token = _link(clinic, gateway, django_capture_on_commit_callbacks)
    assert client.get(reverse("online:portal", args=[token])).status_code == 404  # a new link stops the old one
    assert client.get(reverse("online:portal", args=[new_token])).status_code == 200
    assert client.get(reverse("online:portal_prescription", args=[new_token, 999])).status_code == 404


def test_a_link_ends(client, clinic, gateway, django_capture_on_commit_callbacks, clock):
    token = _link(clinic, gateway, django_capture_on_commit_callbacks)
    clock.tick(timedelta(days=31))
    assert client.get(reverse("online:portal", args=[token])).status_code == 404
    token = _link(clinic, gateway, django_capture_on_commit_callbacks)
    OnlineSettings.objects.filter(pk=clinic["ns"].pk).update(links_enabled=False)
    assert client.get(reverse("online:portal", args=[token])).status_code == 404


def test_reception_sends_and_stops_the_link(client, clinic, org_b, make_member):
    mona = clinic["mona"]
    client.force_login(clinic["staff"])
    page = client.get(reverse("patients:detail", args=[mona.pk])).content.decode()
    assert "ابعت لينك المريض" in page
    assert client.post(reverse("online:send_link", args=[mona.pk])).status_code == 302
    assert PatientLink.objects.filter(patient=mona, revoked_at__isnull=True).count() == 1
    client.post(reverse("online:revoke_link", args=[mona.pk]))
    assert not PatientLink.objects.filter(patient=mona, revoked_at__isnull=True).exists()
    Patient.objects.filter(pk=mona.pk).update(messaging_consent=False)
    client.post(reverse("online:send_link", args=[mona.pk]))
    assert PatientLink.objects.filter(patient=mona).count() == 1  # no consent: nothing sent

    client.force_login(clinic["viewer"])
    assert client.post(reverse("online:send_link", args=[mona.pk])).status_code == 403
    client.force_login(make_member(org_b, "reception"))
    assert client.post(reverse("online:send_link", args=[mona.pk])).status_code == 404

    client.force_login(clinic["owner"])
    assert client.get(reverse("online:settings")).status_code == 200
    client.post(reverse("online:settings"), {"days_ahead": "7", "min_notice_hours": "1", "change_min_hours": "3",
                                             "link_days": "30", "online_types": [clinic["hidden"].pk]})  # fmt: skip
    ns = OnlineSettings.for_org(clinic["org"])
    assert not ns.booking_enabled and ns.days_ahead == 7
    assert list(services.bookable_types(clinic["org"])) == [clinic["hidden"]]
    client.force_login(clinic["staff"])
    assert client.get(reverse("online:settings")).status_code == 403


# --- recalls -----------------------------------------------------------------------------------------------------


def _completed(clinic, patient, day):
    appt = Appointment.objects.create(
        organization=clinic["org"], patient=patient, doctor=clinic["doctor"], visit_type=clinic["vt"], date=day,
        start_at=local_dt(day, datetime.min.time().replace(hour=9)),
        end_at=local_dt(day, datetime.min.time().replace(hour=9, minute=30)), status=AppointmentStatus.COMPLETED,
        price=Decimal("300"),
    )  # fmt: skip
    return appt


def test_recall_lists_and_sending_once(client, clinic, gateway, django_capture_on_commit_callbacks):
    org = clinic["org"]
    mona = clinic["mona"]
    old = Patient.objects.create(organization=org, full_name="سامية حسن", phone="+201005556667",
                                 gender=Gender.FEMALE, file_number=3, messaging_consent=False)  # fmt: skip
    coming = Patient.objects.create(organization=org, full_name="نادية", phone="+201005556668",
                                    gender=Gender.FEMALE, file_number=4, messaging_consent=True)  # fmt: skip
    for p in (mona, old, coming):
        _completed(clinic, p, date(2024, 11, 1))
    _completed(clinic, clinic["mona"], date(2024, 11, 1))
    booking.book(patient=coming, doctor=clinic["doctor"], visit_type=clinic["vt"], by=clinic["staff"],
                 start_at=at(9), notify=False)  # fmt: skip

    people = recalls.candidates(org, RecallKind.LAPSED)
    assert [c.patient for c in people] == [mona, old]  # coming has a booking ahead
    assert [c.can_message for c in people] == [True, False]
    assert [k for k, _l in recalls.kinds_for(org)] == ["followup", "lapsed"]  # a general clinic: no OB/GYN lists

    client.force_login(clinic["staff"])
    assert client.get(reverse("recalls:home")).status_code == 200
    url = reverse("recalls:kind", args=["lapsed"])
    assert "سامية حسن" in client.get(url).content.decode()
    resp = client.post(url, {"patients": [mona.pk, old.pk], "body": "أهلًا {first_name}، وحشتنا. {clinic_phone}"})
    assert resp.status_code == 302
    rows = ScheduledMessage.objects.filter(event=Event.RECALL)
    assert [r.patient for r in rows] == [mona]  # no consent: not sent
    from apps.notifications import dispatcher

    dispatcher.send_now(rows[0])
    assert _last(gateway).startswith("أهلًا منى، وحشتنا.")
    assert RecallRecipient.objects.count() == 1
    assert [c.patient for c in recalls.candidates(org, RecallKind.LAPSED)] == [old]  # not twice in 30 days
    bad = client.post(url, {"patients": [old.pk], "body": "{who}"})
    assert bad.status_code == 200 and ScheduledMessage.objects.filter(event=Event.RECALL).count() == 1

    client.force_login(clinic["viewer"])
    assert client.get(reverse("recalls:home")).status_code == 403
    assert client.get(reverse("recalls:kind", args=["postpartum"])).status_code in (403, 404)


def test_merging_moves_links_and_recalls(clinic):
    from apps.patients.services import merge_patients

    org = clinic["org"]
    twin = Patient.objects.create(organization=org, full_name="منى سعيد", phone="+201001234567",
                                  gender=Gender.FEMALE, file_number=5)  # fmt: skip
    services.issue_link(twin)
    merge_patients(clinic["mona"], twin)
    assert PatientLink.objects.filter(patient=clinic["mona"]).count() == 1
