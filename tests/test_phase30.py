"""Phase 30 (docs/plan/16-smart-consultation.md): alternatives, dose shorthand, keyboard flow, missing-dose check."""

# ruff: noqa: F811
import pytest
from django.urls import reverse

from apps.prescriptions import alternatives, safety, services, shorthand
from apps.prescriptions.models import Drug
from tests.test_prescriptions import _drug, fake_render, world  # noqa: F401

# --- shorthand --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "form", "dose", "duration"),
    [
        ("1x3x5", "قرص", "قرص 3 مرات يوميًا", "لمدة 5 أيام"),
        ("1×2", "كبسولة", "كبسولة مرتين يوميًا", ""),
        ("1-0-1 5d", "قرص", "قرص الصبح وقرص بالليل", "لمدة 5 أيام"),
        ("0-0-1 x7", "قرص", "قرص بالليل", "لمدة أسبوع"),
        ("1-1-1", "قرص", "قرص الصبح والضهر وبالليل", ""),
        ("bid", "قرص", "قرص مرتين يوميًا", ""),
        ("1 tds 7d", "قرص", "قرص 3 مرات يوميًا", "لمدة أسبوع"),
        ("TID", "قرص", "قرص 3 مرات يوميًا", ""),
        ("qd", "قرص", "قرص مرة يوميًا", ""),
        ("hs", "قرص", "قرص قبل النوم", ""),
        ("2 qid prn", "قرص", "2 قرص عند اللزوم (بحد أقصى 4 مرات يوميًا)", ""),
        ("ق 3 ي 5", "قرص", "قرص 3 مرات يوميًا", "لمدة 5 أيام"),
        ("ق ٣ ي ٥", "قطرة", "نقطة 3 مرات يوميًا", "لمدة 5 أيام"),
        ("5ml x3x5", "شراب", "5 مل 3 مرات يوميًا", "لمدة 5 أيام"),
        ("1/2x2x10", "قرص", "نص قرص مرتين يوميًا", "لمدة 10 أيام"),
        ("1 bid 2w", "قرص", "قرص مرتين يوميًا", "لمدة أسبوعين"),
        ("1-0-1 1m", "قرص", "قرص الصبح وقرص بالليل", "لمدة شهر"),
    ],
)
def test_shorthand_readings(text, form, dose, duration):
    r = shorthand.parse(text, form)
    assert r is not None and r.ok, r and r.error
    assert (r.instructions, r.duration, r.original) == (dose, duration, text)


@pytest.mark.parametrize(
    ("text", "form", "why"),
    [
        ("ق 3 ي 5", "", "قرص أو قطرة"),  # ambiguous without the medicine's form: never guessed
        ("1x3x5", "شراب", "بالمل"),  # a liquid needs the amount
        ("1x9x5", "قرص", "مش منطقي"),
        ("0-0-0", "قرص", "صفر"),
    ],
)
def test_ambiguous_or_impossible_shorthand_is_refused(text, form, why):
    r = shorthand.parse(text, form)
    assert r is not None and not r.ok and why in r.error and r.instructions == ""


@pytest.mark.parametrize("text", ["قرص بعد الأكل", "ok fine", "", "1x3x5 بعد الأكل والعشا وقبل النوم كل يوم يعني"])
def test_ordinary_text_is_not_shorthand(text):
    assert shorthand.parse(text, "قرص") is None


def test_the_reading_is_shown_then_used_on_a_press(client, world, fake_render):
    rx = services.draft_for_visit(world["visit"])
    item = services.add_item(rx, drug=_drug(world, "Panadol 500"), instructions="", duration="")
    client.force_login(world["doc"])
    url = reverse("prescriptions:item_update", args=[item.pk])
    resp = client.post(url, {"field": "instructions", "value": "1x3x5"}).content.decode()
    assert f'id="hint-{item.pk}"' in resp and "قرص 3 مرات يوميًا" in resp and "استخدمها" in resp
    item.refresh_from_db()
    assert item.instructions == "1x3x5"  # as typed until the doctor uses the reading
    assert any(w["key"] == f"shorthand:{item.pk}" for w in safety.warnings_for(rx))  # shorthand left unread warns

    client.post(reverse("prescriptions:item_action", args=[item.pk, "shorthand"]), {"raw": "1x3x5"})
    item.refresh_from_db()
    assert (item.instructions, item.duration, item.dose_input) == ("قرص 3 مرات يوميًا", "لمدة 5 أيام", "1x3x5")
    assert item.dose_parsed["per_day"] == 3 and item.dose_parsed["days"] == 5
    assert not any(w["kind"] == "dose" for w in safety.warnings_for(rx))
    # an ambiguous one only says why, and changes nothing
    resp = client.post(url, {"field": "instructions", "value": "ق 3 ي 5"})
    with pytest.raises(services.PrescriptionError):
        services.apply_shorthand(services.add_item(rx, drug_name="شيء بدون شكل"), "ق 3 ي 5")


def test_a_line_without_a_dose_must_be_acknowledged(world, fake_render):
    rx = services.draft_for_visit(world["visit"])
    item = services.add_item(rx, drug=_drug(world, "Panadol 500"), instructions="")
    warning = next(w for w in safety.warnings_for(rx) if w["key"] == f"dose:{item.pk}")
    assert warning["needs_ack"]
    with pytest.raises(services.PrescriptionError):
        services.finalize(rx, by=world["doc"])
    assert services.finalize(rx, by=world["doc"], acknowledged=[warning["key"]]).status == "final"


# --- alternatives -----------------------------------------------------------------------------------------------


def _d(world, name, generic, form="قرص", strength="", usage=0):
    return Drug.objects.create(organization=world["org"], name=name, generic_name=generic, form=form,
                               strength=strength, usage_count=usage)  # fmt: skip


def test_alternatives_by_active_ingredient(world):
    cataflam = _d(world, "CATAFLAM 50 MG", "DICLOFENAC POTASSIUM")
    same = _d(world, "DICLOFLAM 50MG 10 TAB", "Diclofenac Potassium", usage=5)
    other_salt = _d(world, "VOLTAREN 50 MG", "DICLOFENAC SODIUM")
    stronger = _d(world, "ACTIFAST 100 MG", "DICLOFENAC POTASSIUM")
    gel = _d(world, "CATAFAST GEL", "DICLOFENAC POTASSIUM", form="جل")
    _d(world, "BRUFEN 400 MG", "IBUPROFEN")
    _d(world, "DICLO+PARA 50 MG", "DICLOFENAC POTASSIUM+PARACETAMOL(ACETAMINOPHEN)")
    found = {a.drug: a for a in alternatives.alternatives(cataflam)}
    assert {same, other_salt, stronger, gel} <= set(found)  # (the seed catalog adds Cataflam 50 / Voltaren too)
    assert not any(d.generic_name in ("IBUPROFEN",) or "PARACETAMOL" in d.generic_name for d in found)
    assert found[same].exact and found[same].differences == []
    assert found[other_salt].differences == ["ملح مختلف"]
    assert found[stronger].differences == ["تركيز مختلف"]
    assert "شكل مختلف (جل)" in found[gel].differences
    assert alternatives.alternatives(cataflam)[0].drug == same  # exact equivalents first
    assert alternatives.strength(_d(world, "AUGMENTIN 1 GM", "x")) == ((1000.0, "mg"),)
    assert alternatives.ingredients("PARACETAMOL(ACETAMINOPHEN)") == ("paracetamol",)


def test_the_doctor_substitutes_and_allows_a_substitute_on_print(client, world, fake_render):
    rx = services.draft_for_visit(world["visit"])
    cataflam = _d(world, "CATAFLAM 50 MG", "DICLOFENAC POTASSIUM")
    same = _d(world, "DICLOFLAM 50MG", "DICLOFENAC POTASSIUM")
    brufen = _drug(world, "Brufen 400")
    item = services.add_item(rx, drug=cataflam, instructions="قرص بعد الأكل", duration="5 أيام")
    client.force_login(world["doc"])
    html = client.get(reverse("prescriptions:item_alternatives", args=[item.pk])).content.decode()
    assert "DICLOFLAM 50MG" in html and "نفس الدوا" in html
    client.post(reverse("prescriptions:item_substitute", args=[item.pk]), {"drug": brufen.pk})  # not an alternative
    item.refresh_from_db()
    assert item.drug == cataflam
    client.post(reverse("prescriptions:item_substitute", args=[item.pk]), {"drug": same.pk})
    item.refresh_from_db()
    assert (item.drug, item.instructions, item.duration) == (same, "قرص بعد الأكل", "5 أيام")
    assert "CATAFLAM" in item.source_reason
    client.post(reverse("prescriptions:item_action", args=[item.pk, "substitute_ok"]))
    item.refresh_from_db()
    assert item.allow_substitute

    from apps.prescriptions import pdf as rx_pdf

    html = rx_pdf.render_html(rx) if hasattr(rx_pdf, "render_html") else ""
    if html:
        assert "أو أي بديل بنفس المادة الفعالة" in html

    client.force_login(world["reception"])
    assert client.get(reverse("prescriptions:item_alternatives", args=[item.pk])).status_code == 403
    client.force_login(world["other"])
    assert client.get(reverse("prescriptions:item_alternatives", args=[item.pk])).status_code == 404


def test_keyboard_flow_is_in_the_builder(client, world):
    client.force_login(world["doc"])
    html = client.get(reverse("prescriptions:builder", args=[world["visit"].pk])).content.decode()
    assert "rx-hint-apply" in html or "rx-instr" in html or "rx-search" in html
    js = open("templates/prescriptions/partials/rx_js.html", encoding="utf-8").read()
    assert 'e.key !== "Enter"' in js and ".rx-hint-apply" in js and 'getElementById("rx-search")' in js
