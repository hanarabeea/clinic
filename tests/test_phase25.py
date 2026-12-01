"""Phase 25 (docs/plan/15-enhancements.md §3.1, §3.2, §3.4, §3.5): fetal growth against Hadlock, the mother's curves,
the gynaecology file with its reminders, and infertility cycles with their follicle scans."""

# ruff: noqa: F811
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from freezegun import freeze_time

from apps.clinical.models import Vitals
from apps.obstetrics import charts, curves, fertility, growth, gyn, services
from apps.obstetrics.models import (
    AntenatalVisit,
    Contraception,
    CycleKind,
    CycleOutcome,
    EddMethod,
    FertilityCycle,
    FollicleScan,
    ObstetricSettings,
    Pregnancy,
)
from apps.organizations.models import OrganizationSettings
from apps.patients.models import Gender, Patient
from tests.test_obstetrics import EDD, NOW, TODAY, _pregnant, _visit, ob  # noqa: F401

# --- the arithmetic ----------------------------------------------------------------------------------------------


def test_hadlock_weight_standard_matches_the_published_table():
    """Radiology 1991;181:129: the 10th / 50th / 90th percentiles at 20, 28 and 40 weeks."""
    assert [round(v) for v in growth.efw_band(20)] == [277, 331, 385]
    assert [round(v) for v in growth.efw_band(28)] == [1013, 1210, 1407]
    assert [round(v) for v in growth.efw_band(40)] == [3030, 3619, 4208]
    assert growth.efw_percentile(28 * 7, 1210) == 50
    assert growth.efw_percentile(28 * 7, 1000) == 9  # below the 10th
    assert growth.efw_percentile(28 * 7, 1450) == 94  # above the 90th
    assert growth.efw_percentile(18 * 7, 200) is None  # before 20 weeks no percentile is given
    assert growth.efw_percentile(28 * 7, None) is None


def test_weight_from_the_four_measurements_and_the_age_each_one_fits():
    assert growth.efw_from_biometry(90, 320, 330, 70) == 2959  # Hadlock 1985
    assert growth.efw_from_biometry(90, 320, None, 70) is None
    assert divmod(growth.size_age_days("bpd_mm", 90), 7) == (36, 3)
    assert divmod(growth.size_age_days("fl_mm", 70), 7) == (35, 6)
    assert growth.size_tolerance_days(25 * 7) == 14 and growth.size_tolerance_days(32 * 7) == 21

    sheet = AntenatalVisit(ga_days=36 * 7, bpd_mm=90, hc_mm=None, ac_mm=250, fl_mm=70)
    g = growth.growth(sheet)
    assert g.efw_g is None and g.percentile is None  # three of four measurements: no weight
    by_key = {m.key: m for m in g.measurements}
    assert not by_key["bpd_mm"].off and by_key["ac_mm"].off and by_key["ac_mm"].diff_days < -21
    assert [m.key if m else None for m in g.cells] == ["bpd_mm", None, "ac_mm", "fl_mm"]


def test_weight_gain_range_by_bmi_and_fundal_height():
    assert growth.bmi(60, 165) == 22.0 and growth.bmi_class(22.0) == "normal"
    assert growth.bmi_class(17.9) == "under" and growth.bmi_class(27) == "over" and growth.bmi_class(31) == "obese"
    assert growth.gain_range("normal", 13) == (0.5, 2.0)
    low, high = growth.gain_range("normal", 33)
    assert (round(low, 2), round(high, 2)) == (7.5, 12.0)
    assert growth.gain_position("obese", 33 * 7, 15) == "above"
    assert growth.gain_position("normal", 33 * 7, 9) == "within"
    assert growth.fundal_off(28 * 7, 28) == 0 and growth.fundal_off(28 * 7, 33) == 5
    assert growth.fundal_off(28 * 7, 23) == -5 and growth.fundal_off(38 * 7, 30) == 0  # rule used 20 to 36 weeks
    assert growth.high_bp(140, 80) and growth.high_bp(120, 90) and not growth.high_bp(139, 89)


def test_a_chart_is_plain_coordinates_and_says_what_is_outside():
    pts = [charts.Point(24, 600, "24", False), charts.Point(28, 900, "28", True)]
    c = charts.build("efw", "t", "g", pts, x_range=(20, 30), band=[(20, 300, 400), (30, 1400, 1700)])
    assert c.flagged == 1 and c.band.startswith("M") and c.line.count(",") == 2
    assert all("." in x and "٫" not in x for x, *_rest in c.dots)
    assert charts.build("x", "t", "u", [], x_range=(0, 4)) is None
    readings = [charts.Point(22, 120, "a", y2=80), charts.Point(23, 150, "b", True, y2=95)]
    bp = charts.build("bp", "t", "mmHg", readings, x_range=(20, 24), refs=[(140, "")])
    assert len(bp.bars) == 2 and not bp.dots
    ticks = {label: float(y) for y, label in bp.y_ticks}
    scale = (ticks["80"] - ticks["100"]) / 20  # px per mmHg
    for (_x, upper, lower, *_rest), (sys_, dia) in zip(bp.bars, [(120, 80), (150, 95)], strict=True):
        # every bar on the same scale (a bug once moved every bar after the first)
        assert abs(float(upper) - (ticks["100"] - (sys_ - 100) * scale)) < 0.2
        assert abs(float(lower) - (ticks["100"] - (dia - 100) * scale)) < 0.2


# --- the pregnancy's curves ---------------------------------------------------------------------------------------


def _vitals(visit, **kw):
    Vitals.objects.update_or_create(visit=visit, defaults={"organization": visit.organization, **kw})


@freeze_time(NOW)
def test_scan_values_show_their_percentile_on_the_sheet_and_flag_the_file(client, ob):
    _pregnant(ob)  # 24+3 today
    visit = _visit(ob)
    client.force_login(ob["doc"])
    url = reverse("obstetrics:antenatal_field", args=[visit.pk])
    resp = client.post(url, {"field": "efw_g", "value": "520"}, HTTP_HX_REQUEST="true")
    html = resp.content.decode()
    assert resp.status_code == 200 and 'id="an-growth"' in html and 'hx-swap-oob="true"' in html
    assert "P" in html and "أقل من 10%" in html  # 520 g at 24+3 is small (Hadlock 10th ≈ 590 g)
    assert any("أقل من 10%" in f for f in curves_flags(ob))
    client.post(url, {"field": "efw_g", "value": "700"}, HTTP_HX_REQUEST="true")
    assert not any("10%" in f or "90%" in f for f in curves_flags(ob))
    resp = client.post(url, {"field": "placenta", "value": "أمامية"}, HTTP_HX_REQUEST="true")
    assert "an-growth" not in resp.content.decode()  # only the growth fields re-draw the line
    page = client.get(reverse("obstetrics:antenatal", args=[visit.pk])).content.decode()
    assert 'id="an-growth"' in page and "P" in page


def curves_flags(ob):
    patient = Patient.objects.get(pk=ob["patient"].pk)
    p = services.active_pregnancy(patient)
    profile = services.profile_for(patient)
    return services.risk_flags(patient, p, profile, services.gpal(patient), TODAY)


def test_the_panel_draws_the_curves_and_pre_eclampsia_signs_are_flagged(client, ob):
    p = _pregnant(ob)
    with freeze_time("2026-05-13 10:00"):  # 20+3
        first = _visit(ob)
        _vitals(first, weight_kg=Decimal("66"), height_cm=Decimal("160"), bp_systolic=118, bp_diastolic=76)
        services.save_antenatal_field(first, "fundal_height_cm", "20")
        services.save_antenatal_field(first, "efw_g", "360")
    with freeze_time(NOW):  # 24+3
        second = _visit(ob)
        _vitals(second, weight_kg=Decimal("68"), bp_systolic=150, bp_diastolic=95)
        services.save_antenatal_field(second, "fundal_height_cm", "30")  # 6 cm more than the weeks
        services.save_antenatal_field(second, "urine_albumin", "2")
        services.save_antenatal_field(second, "efw_g", "650")

        out = curves.for_pregnancy(p)
        assert [c.key for c in out.charts] == ["efw", "bp", "fundal"] and out.needs_baseline  # no weight before yet
        services.update_details(p, fetuses=1, risk_level="low", risk_notes="", notes="",
                                pre_pregnancy_weight_kg=Decimal("59"))  # fmt: skip
        out = curves.for_pregnancy(Pregnancy.objects.get(pk=p.pk))
        assert [c.key for c in out.charts] == ["efw", "gain", "bp", "fundal"]
        assert out.bmi == 23.0 and out.bmi_class == "normal" and out.gain == 9.0 and out.gain_position == "above"
        bp = next(c for c in out.charts if c.key == "bp")
        assert bp.flagged == 1 and next(c for c in out.charts if c.key == "fundal").flagged == 1

        flags = curves_flags(ob)
        assert "ضغط 150/95 بعد 20 أسبوع" in flags and any("زلال" in f for f in flags)

        client.force_login(ob["doc"])
        html = client.get(reverse("obstetrics:panel", args=[ob["patient"].pk])).content.decode()
        for key in ("efw", "gain", "bp", "fundal"):
            assert f'data-chart="{key}"' in html, key
        assert "BMI 23.0" in html and "+9.0 kg" in html and "<svg" in html and "Hadlock" in html
        band = client.get(reverse("obstetrics:band", args=[ob["patient"].pk])).content.decode()
        assert "ضغط 150/95" in band


@freeze_time(NOW)
def test_a_blood_pressure_before_20_weeks_is_not_a_pre_eclampsia_sign(ob):
    _pregnant(ob, lmp=TODAY - timedelta(days=15 * 7))
    visit = _visit(ob)
    _vitals(visit, bp_systolic=145, bp_diastolic=92)
    services.save_antenatal_field(visit, "urine_albumin", "3")
    assert not any("ضغط" in f or "زلال" in f for f in curves_flags(ob))


# --- the gynaecology file -----------------------------------------------------------------------------------------


@freeze_time(NOW)
def test_due_dates_are_worked_out_and_a_typed_one_is_kept(ob):
    profile = services.profile_for(ob["patient"])
    gyn.save_profile(profile, {"contraception_method": Contraception.COPPER_IUD,
                               "contraception_started": date(2020, 3, 1)},
                     changed={"contraception_method", "contraception_started"})  # fmt: skip
    assert profile.contraception_until == date(2030, 2, 27)  # ten years
    gyn.save_profile(profile, {"contraception_method": Contraception.INJECTION, "contraception_started": TODAY},
                     changed={"contraception_method", "contraception_started"})  # fmt: skip
    assert profile.contraception_until == TODAY + timedelta(weeks=12)
    gyn.save_profile(profile, {"contraception_until": date(2026, 8, 1)}, changed={"contraception_until"})
    assert profile.contraception_until == date(2026, 8, 1)  # the doctor's date wins
    gyn.save_profile(profile, {"contraception_method": Contraception.PILLS}, changed={"contraception_method"})
    assert profile.contraception_until is None  # pills: nothing to change on a date

    gyn.save_profile(profile, {"last_pap_on": date(2025, 2, 1)}, changed={"last_pap_on"})
    assert profile.screening_due_on == date(2028, 2, 1)
    ObstetricSettings.objects.filter(organization=ob["org"]).update(pap_interval_years=5)
    gyn.save_profile(profile, {"last_pap_on": date(2024, 2, 29)}, changed={"last_pap_on"})
    assert profile.screening_due_on == date(2029, 2, 28)

    profile.screening_due_on = date(2026, 6, 1)
    profile.contraception_method, profile.contraception_until = Contraception.IMPLANT, date(2026, 6, 25)
    profile.save()
    assert [(r.kind, r.state) for r in gyn.reminders(profile, TODAY)] == [
        ("contraception", "soon"), ("screening", "overdue"),
    ]  # fmt: skip


@freeze_time(NOW)
def test_reminders_go_out_once_per_due_date(ob):
    from apps.notifications.management.commands.seed_notifications import seed_org_notifications
    from apps.notifications.models import Event, ScheduledMessage

    seed_org_notifications(ob["org"])
    Patient.objects.filter(pk=ob["patient"].pk).update(messaging_consent=True)
    profile = services.profile_for(ob["patient"])
    profile.contraception_method = Contraception.COPPER_IUD
    profile.contraception_until = TODAY + timedelta(days=10)
    profile.screening_due_on = TODAY - timedelta(days=3)
    profile.save()

    assert gyn.notify_due() == 2 and gyn.notify_due() == 2  # the second run finds the rows already there
    rows = ScheduledMessage.objects.filter(organization=ob["org"])
    assert rows.filter(event=Event.CONTRACEPTION_DUE).count() == 1
    assert rows.filter(event=Event.SCREENING_DUE).count() == 1
    row = rows.get(event=Event.CONTRACEPTION_DUE)
    assert row.context["method_name"] == "لولب نحاس" and row.dedupe_key.startswith(f"contra:{profile.pk}:")

    # a new date gets its own message; too far ahead, or switched off, or a general clinic: nothing
    profile.contraception_until = TODAY + timedelta(days=30)
    profile.save()
    gyn.notify_due()
    assert rows.filter(event=Event.CONTRACEPTION_DUE).count() == 1
    profile.contraception_until = TODAY + timedelta(days=14)
    profile.save()
    gyn.notify_due()
    assert rows.filter(event=Event.CONTRACEPTION_DUE).count() == 2
    profile.contraception_until = TODAY + timedelta(days=13)
    profile.save()
    ObstetricSettings.objects.filter(organization=ob["org"]).update(reminders_enabled=False)
    assert gyn.notify_due() == 0
    ObstetricSettings.objects.filter(organization=ob["org"]).update(reminders_enabled=True)
    OrganizationSettings.objects.filter(organization=ob["org"]).update(specialty="general")
    assert gyn.notify_due() == 0


@freeze_time(NOW)
def test_no_screening_message_during_a_pregnancy(ob):
    from apps.notifications.management.commands.seed_notifications import seed_org_notifications

    seed_org_notifications(ob["org"])
    _pregnant(ob)
    profile = services.profile_for(ob["patient"])
    profile.screening_due_on = TODAY
    profile.save()
    assert gyn.notify_due() == 0


@freeze_time(NOW)
def test_the_doctor_fills_the_gyn_file_from_the_panel(client, ob, make_member):
    client.force_login(ob["doc"])
    resp = client.post(
        reverse("obstetrics:profile", args=[ob["patient"].pk]),
        {"last_period": "2026-05-28", "cycle_days": "30", "flow": "heavy", "contraception_method": "hormonal_iud",
         "contraception_started": "2026-01-10", "last_pap_on": "2025-11-01", "last_pap_result": "normal",
         "hpv_result": "negative", "blood_group": "O+"},
        HTTP_HX_REQUEST="true",
    )  # fmt: skip
    html = resp.content.decode()
    assert resp.status_code == 200 and 'id="gyn-file"' in html
    profile = services.profile_for(ob["patient"])
    assert profile.contraception_until == date(2031, 1, 9) and profile.screening_due_on == date(2028, 11, 1)
    assert (profile.flow, profile.cycle_days, profile.blood_group) == ("heavy", 30, "O+")
    assert "مسحة عنق الرحم" in html

    owner = make_member(ob["org"], "owner")
    client.force_login(owner)
    page = client.get(reverse("obstetrics:milestones")).content.decode()
    assert "تذكيرات النسا" in page
    data = {"pap_interval_years": "5", "contraception_remind_days": "21", "reminders_enabled": "on"}
    resp = client.post(reverse("obstetrics:gyn_settings"), data)
    assert resp.status_code == 302
    assert ObstetricSettings.for_org(ob["org"]).pap_interval_years == 5
    client.force_login(ob["doc"])  # settings.manage is not the doctor's
    assert client.post(reverse("obstetrics:gyn_settings"), {"pap_interval_years": "1"}).status_code == 403


# --- infertility --------------------------------------------------------------------------------------------------


def test_follicle_sizes_are_read_from_how_they_are_typed():
    assert fertility.parse_sizes("18 16, 12-11") == [18, 16, 12, 11]
    assert fertility.parse_sizes("١٨ ١٤٫٥") == [18, 14]  # Arabic digits, 14.5 rounds to even
    assert fertility.parse_sizes("") == []
    with pytest.raises(fertility.FertilityError):
        fertility.parse_sizes("18 55")


@freeze_time(NOW)
def test_a_cycle_its_scans_and_the_pregnancy_it_dates(ob):
    patient = ob["patient"]
    start = TODAY - timedelta(days=20)
    cycle = fertility.start_cycle(patient, kind=CycleKind.IVF, started_on=start, by=ob["doc"])
    with pytest.raises(fertility.FertilityError):
        fertility.start_cycle(patient, kind=CycleKind.IUI, started_on=start, by=ob["doc"])  # one open at a time
    with pytest.raises(fertility.FertilityError):
        fertility.add_scan(cycle, scanned_on=start - timedelta(days=1), right="10")
    s1 = fertility.add_scan(cycle, scanned_on=start + timedelta(days=7), right="12 10", left="11", endometrium="6.5")
    s2 = fertility.add_scan(cycle, scanned_on=start + timedelta(days=11), right="19 17", left="16 14", endometrium="9")
    wrong = fertility.add_scan(cycle, scanned_on=start + timedelta(days=11), right="9")
    fertility.remove_scan(wrong)
    assert (s1.day, s1.leading_mm, s2.leading_mm) == (8, 12, 19)
    v = fertility.view(FertilityCycle.objects.get(pk=cycle.pk))
    assert [s.pk for s in v.scans] == [s1.pk, s2.pk] and [c.key for c in v.charts] == ["follicle", "endometrium"]
    assert not v.can_date and FollicleScan.objects.filter(cycle=cycle).count() == 3  # hidden, never deleted

    with pytest.raises(fertility.FertilityError):
        fertility.start_pregnancy(cycle, by=ob["doc"])  # no transfer / IUI / trigger date yet
    fertility.update_cycle(cycle, trigger_on=start + timedelta(days=12), transfer_on=start + timedelta(days=17),
                           embryo_age_days=5)  # fmt: skip
    pregnancy = fertility.start_pregnancy(FertilityCycle.objects.get(pk=cycle.pk), by=ob["doc"])
    transfer = start + timedelta(days=17)
    assert pregnancy.edd_method == EddMethod.IVF and pregnancy.edd == transfer + timedelta(days=266 - 5)
    cycle.refresh_from_db()
    assert cycle.outcome == CycleOutcome.PREGNANT and cycle.pregnancy == pregnancy and not cycle.is_open
    with pytest.raises(fertility.FertilityError):
        fertility.add_scan(cycle, scanned_on=TODAY, right="10")  # closed


@freeze_time(NOW)
def test_iui_and_trigger_date_the_pregnancy_from_conception(ob):
    patient = ob["patient"]
    cycle = fertility.start_cycle(patient, kind=CycleKind.IUI, started_on=TODAY - timedelta(days=30), by=ob["doc"])
    fertility.update_cycle(cycle, trigger_on=TODAY - timedelta(days=17))
    assert fertility.dating_for(FertilityCycle.objects.get(pk=cycle.pk)).lmp == TODAY - timedelta(days=30)
    fertility.update_cycle(cycle, iui_on=TODAY - timedelta(days=15))
    p = fertility.start_pregnancy(FertilityCycle.objects.get(pk=cycle.pk), by=ob["doc"])
    assert p.edd == TODAY - timedelta(days=15) + timedelta(days=266) and "IUI" in p.notes

    other = fertility.start_cycle(patient, kind=CycleKind.INDUCTION, started_on=TODAY, by=ob["doc"])
    fertility.update_cycle(other, trigger_on=TODAY)
    with pytest.raises(fertility.FertilityError):
        fertility.start_pregnancy(FertilityCycle.objects.get(pk=other.pk), by=ob["doc"])  # already followed
    fertility.close_cycle(other, CycleOutcome.NEGATIVE)
    assert FertilityCycle.objects.get(pk=other.pk).closed_on == TODAY


@freeze_time(NOW)
def test_the_doctor_runs_a_cycle_from_the_panel(client, ob):
    patient = ob["patient"]
    client.force_login(ob["doc"])

    def post(name, pk, data):
        return client.post(reverse(f"obstetrics:{name}", args=[pk]), data, HTTP_HX_REQUEST="true")

    html = post("cycle_start", patient.pk, {"kind": "iui", "started_on": "2026-05-28", "protocol": "Clomid 50"})
    assert 'id="fertility"' in html.content.decode()
    cycle = FertilityCycle.objects.get(patient=patient)
    html = post("scan_add", cycle.pk, {"scanned_on": "2026-06-08", "right": "18 15", "left": "", "endometrium": "8"})
    assert 'data-chart="follicle"' in html.content.decode()
    html = post("scan_add", cycle.pk, {"scanned_on": "2026-06-09", "right": "77"}).content.decode()
    assert "مش منطقي" in html and FollicleScan.objects.filter(cycle=cycle).count() == 1
    post("cycle_update", cycle.pk, {"kind": "iui", "iui_on": "2026-06-10", "embryo_age_days": "5"})
    assert FertilityCycle.objects.get(pk=cycle.pk).iui_on == TODAY
    resp = post("cycle_pregnancy", cycle.pk, {})
    assert "ob-changed" in resp["HX-Trigger"] and services.active_pregnancy(patient).edd == TODAY + timedelta(days=266)


@freeze_time(NOW)
def test_another_clinic_and_reception_never_reach_a_cycle(client, ob):
    cycle = fertility.start_cycle(ob["patient"], kind=CycleKind.IUI, started_on=TODAY, by=ob["doc"])
    scan = fertility.add_scan(cycle, scanned_on=TODAY, right="12")
    for who, code in ((ob["other"], 404), (ob["reception"], 403)):
        client.force_login(who)
        targets = [("cycle_update", cycle.pk), ("scan_add", cycle.pk), ("cycle_close", cycle.pk),
                   ("cycle_pregnancy", cycle.pk), ("scan_remove", scan.pk),
                   ("cycle_start", ob["patient"].pk)]  # fmt: skip
        for name, pk in targets:
            assert client.post(reverse(f"obstetrics:{name}", args=[pk]), {"outcome": "negative"}).status_code == code
    assert FertilityCycle.objects.get(pk=cycle.pk).is_open and not FollicleScan.objects.get(pk=scan.pk).is_removed


@freeze_time(NOW)
def test_merging_moves_the_cycles_and_refuses_two_open_ones(ob):
    from apps.patients.services import MergeError, merge_patients

    org = ob["org"]
    twin = Patient.objects.create(organization=org, full_name="منى سعيد", phone="+201001234567", gender=Gender.FEMALE,
                                  file_number=2)  # fmt: skip
    fertility.start_cycle(ob["patient"], kind=CycleKind.IUI, started_on=TODAY, by=ob["doc"])
    mine = fertility.start_cycle(twin, kind=CycleKind.IUI, started_on=TODAY, by=ob["doc"])
    with pytest.raises(MergeError):
        merge_patients(ob["patient"], twin)
    fertility.close_cycle(mine, CycleOutcome.CANCELLED)
    merge_patients(ob["patient"], twin)
    assert FertilityCycle.objects.filter(patient=ob["patient"]).count() == 2


def test_new_templates_and_scheduler_job(org_a):
    from apps.notifications.defaults import LATER_EVENTS
    from apps.notifications.management.commands.run_scheduler import JOBS
    from apps.notifications.models import Event

    assert {Event.CONTRACEPTION_DUE, Event.SCREENING_DUE} <= set(LATER_EVENTS)
    assert "gyn_reminders" in {name for name, _interval, _fn in JOBS}
