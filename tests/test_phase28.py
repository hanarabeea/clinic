"""Phase 28: two-step sign-in (plan 15 §5.1), clean-up of booking codes and chats, the newborn's own file (§3.7) and
installing the site on a phone (§5.4)."""

# ruff: noqa: F811
import time
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts import twofactor
from apps.accounts.models import TwoFactor
from apps.online import services as online
from apps.online.models import BookingCode, BotSession
from apps.organizations.models import ClinicRole
from apps.patients.models import Patient
from apps.theatre import services as theatre
from apps.theatre.models import NewbornStatus, OperationStatus
from tests.test_theatre import _book, _tick_all, clock, world  # noqa: F401

RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32 of "12345678901234567890" (RFC 6238 appendix B)


# --- the algorithm ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("at", "code"), [(59, "94287082"), (1111111109, "07081804"), (1234567890, "89005924"), (2000000000, "69279037")]
)
def test_totp_matches_the_rfc_test_vectors(at, code):
    assert twofactor.totp(RFC_SECRET, at=at, digits=8) == code
    assert twofactor.totp(RFC_SECRET, at=at) == code[-6:]


def test_one_step_either_side_is_accepted_and_nothing_further():
    now = 1_700_000_000
    assert twofactor.matching_step(RFC_SECRET, twofactor.totp(RFC_SECRET, at=now - 30), at=now) is not None
    assert twofactor.matching_step(RFC_SECRET, twofactor.totp(RFC_SECRET, at=now + 30), at=now) is not None
    assert twofactor.matching_step(RFC_SECRET, twofactor.totp(RFC_SECRET, at=now - 90), at=now) is None
    assert twofactor.setup_uri("ABC", "sara", "عيادة").startswith("otpauth://totp/")
    assert twofactor.grouped("ABCDEFGHIJ") == "ABCD EFGH IJ"


# --- signing in with it ----------------------------------------------------------------------------------------


def _turn_on(client, user):
    client.force_login(user)
    client.post(reverse("accounts:two_factor"), {"action": "begin"})
    secret = twofactor.secret_of(TwoFactor.objects.get(user=user))
    page = client.post(reverse("accounts:two_factor"), {"action": "confirm", "code": twofactor.totp(secret)})
    codes = page.context["recovery_codes"]
    assert len(codes) == 8 and TwoFactor.objects.get(user=user).is_on
    return secret, codes


def test_after_the_password_the_code_is_asked_once_per_session(client, world):
    user = world["doctor_user"]
    secret, codes = _turn_on(client, user)
    assert client.get(reverse("theatre:board")).status_code == 200  # this session already proved it

    client.logout()
    client.force_login(user)  # a new sign-in with the password
    resp = client.get(reverse("theatre:board"))
    assert resp.status_code == 302 and resp["Location"].startswith(reverse("accounts:two_factor_verify"))
    htmx = client.get(reverse("theatre:board"), HTTP_HX_REQUEST="true")
    assert htmx.status_code == 204 and "two-factor/verify" in htmx["HX-Redirect"]
    assert client.post(reverse("accounts:logout")).status_code in (200, 302)  # signing out is always allowed

    client.force_login(user)
    verify = reverse("accounts:two_factor_verify")
    assert "الكود غلط" in client.post(verify, {"code": "000000"}, follow=True).content.decode()
    # the code shown now (taken one step back, so it differs from the one used at set-up)
    code = twofactor.totp(secret, at=time.time() + 30)
    resp = client.post(verify, {"code": code, "next": reverse("theatre:board")})
    assert resp.status_code == 302 and resp["Location"] == reverse("theatre:board")
    assert client.get(reverse("theatre:board")).status_code == 200

    client.logout()
    client.force_login(user)
    assert not twofactor.check(user, code)  # the same code never works twice
    resp = client.post(verify, {"code": codes[0].lower()})  # a recovery code, typed in small letters
    assert resp.status_code == 302 and len(TwoFactor.objects.get(user=user).recovery_hashes) == 7
    assert not twofactor.check(user, codes[0])  # once only


def test_too_many_wrong_codes_sign_the_session_out(client, world):
    user = world["doctor_user"]
    _turn_on(client, user)
    client.logout()
    client.force_login(user)
    verify = reverse("accounts:two_factor_verify")
    for _ in range(twofactor.MAX_TRIES - 1):
        client.post(verify, {"code": "111111"})
    resp = client.post(verify, {"code": "111111"})
    assert resp["Location"] == reverse("accounts:login")
    assert "_auth_user_id" not in client.session


def test_a_role_can_require_it_and_an_admin_can_switch_it_off(client, world, make_member):
    org = world["org"]
    role = ClinicRole.objects.create(organization=org, name="حسابات", permissions=["ledger.view"],
                                     require_two_factor=True)  # fmt: skip
    clerk = make_member(org, "reception", email="clerk@example.com")
    clerk.memberships.update(clinic_role=role, role="member")
    client.force_login(clerk)
    resp = client.get(reverse("dashboard:home"))
    assert resp.status_code == 302 and resp["Location"].startswith(reverse("accounts:two_factor"))
    page = client.get(reverse("accounts:two_factor")).content.decode()
    assert "لازم يكون عليه التحقق بخطوتين" in page
    secret, _codes = _turn_on(client, clerk)
    assert client.get(reverse("dashboard:home")).status_code == 200
    # the role requires it: it can't be switched off by its owner
    code = twofactor.totp(secret, at=time.time() + 30)
    client.post(reverse("accounts:two_factor"), {"action": "off", "password": "pw", "code": code})
    assert TwoFactor.objects.filter(user=clerk).exists()

    owner = make_member(org, "owner")
    client.force_login(owner)
    membership = clerk.memberships.get()
    resp = client.post(reverse("accounts:member_two_factor_off", args=[membership.pk]))
    assert resp.status_code == 302 and not TwoFactor.objects.filter(user=clerk).exists()
    client.force_login(world["reception"])
    assert client.post(reverse("accounts:member_two_factor_off", args=[membership.pk])).status_code == 403


def test_switching_it_off_needs_the_password_and_a_code(client, world):
    user = world["doctor_user"]
    user.set_password("Very-secret-1")
    user.save()
    secret, _codes = _turn_on(client, user)
    code = twofactor.totp(secret, at=time.time() + 30)
    client.post(reverse("accounts:two_factor"), {"action": "off", "password": "wrong", "code": code})
    assert TwoFactor.objects.filter(user=user).exists()  # a wrong password: the code is not even looked at
    client.post(reverse("accounts:two_factor"), {"action": "off", "password": "Very-secret-1", "code": code})
    assert not TwoFactor.objects.filter(user=user).exists()


def test_people_without_it_are_not_slowed_or_held(client, world, django_assert_max_num_queries):
    client.force_login(world["reception"])
    assert client.get(reverse("dashboard:home")).status_code in (200, 302)
    assert client.session.get(twofactor.STATE_KEY) == "off"


# --- clean-up ----------------------------------------------------------------------------------------------------


def test_old_booking_codes_and_chats_are_deleted(world):
    org = world["org"]
    old = BookingCode.objects.create(organization=org, phone="+201000000000", code_hash="x",
                                     expires_at=timezone.now())  # fmt: skip
    BookingCode.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=31))
    BookingCode.objects.create(organization=org, phone="+201000000001", code_hash="y", expires_at=timezone.now())
    chat = BotSession.objects.create(organization=org, phone="+201000000000", step="time",
                                     expires_at=timezone.now())  # fmt: skip
    BotSession.objects.filter(pk=chat.pk).update(created_at=timezone.now() - timedelta(days=40))
    assert online.purge() == 2
    assert BookingCode.objects.count() == 1 and not BotSession.objects.exists()


# --- the newborn's own file --------------------------------------------------------------------------------------


def test_a_newborn_gets_her_own_file_linked_to_her_mother(client, world):
    user = world["doctor_user"]
    mother = world["patients"][0]
    op = _book(world, mother, hour=11, procedure=world["cs"])
    op = theatre.transition(op, OperationStatus.ADMITTED, by=user)
    _tick_all(op, user)
    op = theatre.transition(op, OperationStatus.IN_THEATRE, by=user)
    baby = theatre.add_newborn(op, sex="female", weight_g=3100, by=user)
    stillborn = theatre.add_newborn(op, sex="male", status=NewbornStatus.STILLBORN, by=user)

    client.force_login(world["reception"])
    page = client.get(reverse("theatre:operation", args=[op.pk])).content.decode()
    resp = client.post(reverse("theatre:newborn_file", args=[baby.pk]), {"name": "  ليلى  "})
    child = Patient.objects.get(mother=mother)
    assert resp["Location"] == reverse("patients:detail", args=[child.pk])
    assert (child.full_name, child.gender, child.phone, child.messaging_consent) == (
        "ليلى", "female", mother.phone, mother.messaging_consent,
    )  # fmt: skip
    assert child.date_of_birth == timezone.localtime(baby.born_at).date() and child.file_number
    baby.refresh_from_db()
    assert baby.patient == child
    with pytest.raises(theatre.TheatreError):
        theatre.open_newborn_file(baby, by=user)  # once only
    with pytest.raises(theatre.TheatreError):
        theatre.open_newborn_file(stillborn, by=user)
    assert "افتح ملف للمولود" in page
    html = client.get(reverse("patients:detail", args=[mother.pk])).content.decode()
    assert "ليلى" in html and "الأطفال" in html

    client.force_login(world["viewer"])
    assert client.post(reverse("theatre:newborn_file", args=[stillborn.pk])).status_code == 403
    client.force_login(world["other_owner"])
    assert client.post(reverse("theatre:newborn_file", args=[stillborn.pk])).status_code == 404


# --- install on a phone --------------------------------------------------------------------------------------------


def test_the_site_can_be_installed_on_a_phone(client):
    m = client.get("/manifest.webmanifest")
    assert m.status_code == 200 and m["Content-Type"] == "application/manifest+json"
    data = m.json()
    assert data["display"] == "standalone" and {i["sizes"] for i in data["icons"]} == {"192x192", "512x512"}
    sw = client.get("/sw.js")
    assert sw.status_code == 200 and sw["Service-Worker-Allowed"] == "/" and b"caches" not in sw.content
    assert 'rel="manifest"' in client.get(reverse("accounts:login")).content.decode()
