"""Ready dose phrases: the default list (times of day, after which meal), the settings screen and the builder box."""

# ruff: noqa: F811
import importlib

import pytest
from django.apps import apps as django_apps
from django.urls import reverse

from apps.prescriptions import phrases, schedule, services
from apps.prescriptions.models import DosePhrase, PhraseKind
from tests.test_prescriptions import _drug, fake_render, world  # noqa: F401


def _texts(org, kind):
    return list(DosePhrase.objects.filter(organization=org, kind=kind).values_list("text", flat=True))


def test_a_new_clinic_gets_times_of_day_and_meals(world):
    org = world["org"]  # import_drugs ran phrases.ensure
    timing = _texts(org, PhraseKind.TIMING)
    for t in ("الصبح", "الضهر", "بالليل", "بعد الفطار", "بعد الغدا", "بعد العشا", "قبل الأكل", "على الريق"):
        assert t in timing
    assert "مرتين يوميًا" in _texts(org, PhraseKind.FREQUENCY)
    assert phrases.ensure(org) == 0  # never touches a clinic that has phrases


def test_existing_clinics_get_the_new_phrases_once(org_a, org_b):
    old = {"dose": ["قرص"], "frequency": ["مرة يوميًا"], "timing": ["قبل الأكل", "بعد الأكل", "الصبح"]}
    for kind, texts in old.items():
        for i, t in enumerate(texts):
            DosePhrase.objects.create(organization=org_a, kind=kind, text=t, order=i)
    mig = importlib.import_module("apps.prescriptions.migrations.0012_more_dose_phrases")
    mig.forwards(django_apps, None)
    mig.forwards(django_apps, None)  # idempotent
    timing = _texts(org_a, PhraseKind.TIMING)
    assert timing[:3] == ["قبل الأكل", "بعد الأكل", "الصبح"]  # the clinic's own order kept, new ones after
    assert timing.count("الصبح") == 1 and "بعد الغدا" in timing
    assert "مرتين يوميًا" in _texts(org_a, PhraseKind.FREQUENCY)
    assert not DosePhrase.objects.filter(organization=org_b).exists()  # no phrases yet: ensure() gives the full list


def test_add_rename_move_remove_and_defaults(org_a):
    phrases.ensure(org_a)
    p = phrases.add(org_a, PhraseKind.TIMING, "  بعد   السحور ")
    assert p.text == "بعد السحور" and _texts(org_a, PhraseKind.TIMING)[-1] == "بعد السحور"
    with pytest.raises(phrases.PhraseError, match="موجودة"):
        phrases.add(org_a, PhraseKind.TIMING, "بعد الاكل")  # same as "بعد الأكل" (أ/ا)
    with pytest.raises(phrases.PhraseError, match="اكتب"):
        phrases.add(org_a, PhraseKind.TIMING, "   ")
    with pytest.raises(phrases.PhraseError, match="أطول"):
        phrases.add(org_a, PhraseKind.TIMING, "x" * 101)
    with pytest.raises(phrases.PhraseError, match="نوع"):
        phrases.add(org_a, "other", "شيء")
    phrases.add(org_a, PhraseKind.DOSE, "بعد السحور")  # the same words in another kind are fine

    with pytest.raises(phrases.PhraseError, match="موجودة"):
        phrases.rename(p, "الصبح")
    phrases.rename(p, "مع السحور")
    phrases.move(p, "up")
    timing = _texts(org_a, PhraseKind.TIMING)
    assert timing[-2] == "مع السحور"
    first = DosePhrase.objects.filter(organization=org_a, kind=PhraseKind.TIMING).first()
    phrases.move(first, "up")  # already first: nothing happens
    assert _texts(org_a, PhraseKind.TIMING) == timing

    gone = DosePhrase.objects.get(organization=org_a, kind=PhraseKind.TIMING, text="بعد الغدا")
    phrases.remove(gone)
    assert "بعد الغدا" not in _texts(org_a, PhraseKind.TIMING)
    assert phrases.add_missing_defaults(org_a) == 1
    assert _texts(org_a, PhraseKind.TIMING)[-1] == "بعد الغدا" and "مع السحور" in _texts(org_a, PhraseKind.TIMING)


def test_a_phrase_built_dose_feeds_the_patient_schedule(world, fake_render):
    rx = services.draft_for_visit(world["visit"])
    services.add_item(rx, drug=_drug(world, "Panadol 500"), instructions="قرص مرة يوميًا بعد الغدا", duration="")
    services.add_item(rx, drug=_drug(world, "Augmentin 1g"), instructions="قرص الصبح وقرص بالليل", duration="")
    slots = {r.name: r.slots for r in schedule.rows(rx)}
    assert slots == {"Panadol 500": ["noon"], "Augmentin 1g": ["morning", "night"]}


def test_settings_screen(client, world, org_b, make_member):
    org = world["org"]
    url = reverse("prescriptions:phrases")
    client.force_login(world["reception"])
    assert client.get(url).status_code == 403
    client.force_login(world["doc"])
    page = client.get(url).content.decode()
    assert "بعد الغدا" in page and "الجمل الجاهزة" in page

    client.post(url, {"action": "add", "kind": "timing", "text": "بعد السحور"})
    assert "بعد السحور" in _texts(org, PhraseKind.TIMING)
    resp = client.post(url, {"action": "add", "kind": "timing", "text": "بعد السحور"}, follow=True)
    assert "موجودة" in resp.content.decode()
    p = DosePhrase.objects.get(organization=org, text="بعد السحور")
    client.post(url, {"action": "rename", "phrase": p.pk, "text": "مع السحور"})
    p.refresh_from_db()
    assert p.text == "مع السحور"
    client.post(url, {"action": "remove", "phrase": p.pk})
    assert not DosePhrase.objects.filter(pk=p.pk).exists()

    other = DosePhrase.objects.create(organization=org_b, kind="timing", text="ليهم بس", order=0)
    assert client.post(url, {"action": "remove", "phrase": other.pk}).status_code == 404
    assert DosePhrase.objects.filter(pk=other.pk).exists()


def test_builder_shows_the_phrases_grouped_and_open(client, world, fake_render):
    services.draft_for_visit(world["visit"])
    client.force_login(world["doc"])
    html = client.get(reverse("prescriptions:builder", args=[world["visit"].pk])).content.decode()
    box = html[html.index('id="rx-phrases-box"') - 80 :]
    assert " open>" in box[:200]
    assert "التوقيت" in box and 'data-text="بعد الغدا"' in box and 'data-kind="duration"' in box
    assert reverse("prescriptions:phrases") in box  # the doctor may edit them (drug.manage)
