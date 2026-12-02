"""Phase 37 (plan 17 D): the fixed-assets register, straight-line depreciation posted month by month through the
ledger, and disposal. The schedule always lands exactly on cost less salvage, a month posted late catches up, a
reversed month can be posted again, and selling or scrapping an asset takes all of it off the books with the gain or
loss. After every step the accumulated-depreciation account equals the register (the books verify)."""

from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse
from freezegun import freeze_time

from apps.assets import services as assets
from apps.assets.models import AssetStatus, DepreciationRun, DisposalKind, FixedAsset, RunStatus
from apps.assets.services import AssetError
from apps.ledger import chart, verify
from apps.ledger import services as ledger
from apps.organizations.models import Membership
from apps.purchasing import services as purchasing
from apps.purchasing.services import LineIn
from apps.treasury import services as treasury

D = Decimal
NOW = "2026-06-15 12:00:00+03:00"
TODAY = date(2026, 6, 15)


@pytest.fixture
def clock():
    with freeze_time(NOW, tick=True):
        yield


pytestmark = pytest.mark.usefixtures("clock")


@pytest.fixture
def world(org_a, org_b, make_member, clock):
    chart.ensure(org_a)
    treasury.ensure(org_a)
    purchasing.ensure_defaults(org_a)
    owner = make_member(org_a, "owner")
    return {
        "org": org_a,
        "owner": owner,
        "reception": make_member(org_a, "reception"),
        "other_owner": make_member(org_b, "owner"),
        "equipment": chart.account(org_a, "fixed_medical_equipment"),
        "furniture": chart.account(org_a, "fixed_furniture"),
        "theatre": chart.cost_center(org_a, "theatre"),
        "outpatient": chart.cost_center(org_a, "outpatient"),
        "safe": treasury.treasury(org_a, "main_safe"),
        "supplier": purchasing.save_supplier(org_a, by=owner, name="شركة الأجهزة الطبية"),
    }


def _bal(world, key):
    return ledger.balance_of(chart.account(world["org"], key))


def _lines(source, event=""):
    entry = ledger.entry_for(source, event)
    assert entry is not None, f"no entry for {source} / {event!r}"
    return sorted(
        (line.account.system_key, line.debit, line.credit, line.cost_center.system_key if line.cost_center_id else "")
        for line in entry.lines.select_related("account", "cost_center")
    )


def _clean(world):
    problems = verify.verify(world["org"])
    assert problems == [], [p.message for p in problems]


def _bought(world, price="120000", qty="1", account=None):
    """An ultrasound machine bought on a purchase invoice in January (the invoice debits the asset account)."""
    invoice = purchasing.create_invoice(
        world["org"], supplier=world["supplier"], date=date(2026, 1, 2), by=world["owner"], supplier_ref="SONO-1",
        lines=[LineIn(description="جهاز سونار", account=account or world["equipment"], quantity=qty,
                      unit_price=price)],
    )  # fmt: skip
    return invoice.lines.get()


# --- the schedule --------------------------------------------------------------------------------------------------


def test_the_schedule_lands_exactly_on_cost_less_salvage(world):
    asset = assets.register(
        world["org"], name="سرير كشف", account=world["furniture"], cost_center=world["outpatient"], cost="10000",
        salvage_value="1000", useful_life_months=7, in_service_on=date(2026, 6, 1), by=world["owner"],
    )  # fmt: skip
    rows = assets.schedule(asset)
    assert len(rows) == 7 and sum(r.amount for r in rows) == D("9000.00")
    assert rows[-1].accumulated == D("9000.00") and rows[-1].book_value == D("1000.00")
    assert {r.amount for r in rows} <= {D("1285.71"), D("1285.72")}  # never a stranded piaster
    # in service this month: nothing before the program, so nothing posted yet
    assert ledger.entry_for(asset, "opening") is not None and asset.opening_accumulated == 0
    assert _lines(asset, "opening") == [
        ("fixed_furniture", D("10000.00"), 0, ""),
        ("opening_balances", 0, D("10000.00"), ""),
    ]
    _clean(world)


def test_an_asset_the_clinic_already_had_comes_in_with_what_was_depreciated_before(world):
    asset = assets.register(
        world["org"], name="جهاز تخدير", account=world["equipment"], cost_center=world["theatre"], cost="60000",
        useful_life_months=60, in_service_on=date(2025, 1, 10), by=world["owner"], serial_number="AN-77",
    )  # fmt: skip
    # Jan 2025 .. May 2026 = 17 months of 1000 each, worked out by the program
    assert asset.opening_through == date(2026, 5, 31) and asset.opening_accumulated == D("17000.00")
    assert _lines(asset, "opening") == [
        ("accumulated_depreciation", 0, D("17000.00"), ""),
        ("fixed_medical_equipment", D("60000.00"), 0, ""),
        ("opening_balances", 0, D("43000.00"), ""),
    ]
    assert assets.book_value(asset) == D("43000.00")
    assert assets.due_months(world["org"]) == []  # June is not finished
    _clean(world)

    # a figure typed from the old books is kept as typed; the rest is spread over the months left
    typed = assets.register(
        world["org"], name="مونيتور", account=world["equipment"], cost_center=world["theatre"], cost="12000",
        useful_life_months=24, in_service_on=date(2025, 6, 1), opening_through=date(2026, 5, 31),
        opening_accumulated="7000", by=world["owner"],
    )  # fmt: skip
    assert typed.opening_accumulated == D("7000") and assets.monthly(typed) == D("416.67")  # 5000 over 12 months
    assert assets.schedule(typed)[-1].accumulated == D("12000.00")
    with pytest.raises(AssetError, match="خلص عمره"):
        assets.register(world["org"], name="قديم", account=world["equipment"], cost_center=world["theatre"],
                        cost="1000", useful_life_months=6, in_service_on=date(2024, 1, 1), opening_accumulated="500",
                        opening_through=date(2026, 5, 31), by=world["owner"])  # fmt: skip
    _clean(world)


def test_wrong_registrations_are_refused(world):
    base = {
        "name": "جهاز", "account": world["equipment"], "cost_center": world["theatre"], "cost": "1000",
        "useful_life_months": 12, "in_service_on": date(2026, 6, 1), "by": world["owner"],
    }  # fmt: skip
    for change, message in [
        ({"cost": "0"}, "أكبر من صفر"),
        ({"salvage_value": "1000"}, "أقل من التكلفة"),
        ({"useful_life_months": "0"}, "العمر"),
        ({"account": chart.account(world["org"], "cash_main")}, "نوع الأصل"),
        ({"cost": "abc"}, "بالأرقام"),
        ({"acquired_on": date(2026, 6, 5)}, "قبل تاريخ الشراء"),
        ({"name": "  "}, "اسم"),
    ]:
        with pytest.raises(AssetError, match=message):
            assets.register(world["org"], **{**base, **change})
    assert not FixedAsset.objects.exists()


# --- bought on a purchase invoice and depreciated month by month ----------------------------------------------------


def test_a_purchase_line_becomes_assets_and_months_catch_up(world):
    line = _bought(world, price="36000", qty="3")
    assert list(assets.unregistered_lines(world["org"])) == [line]
    made = assets.register_from_purchase(
        line, count=3, cost_center=world["theatre"], useful_life_months=36, in_service_on=date(2026, 3, 5),
        by=world["owner"], serial_numbers=["A", "B"],
    )  # fmt: skip
    assert [a.cost for a in made] == [D("36000.00")] * 3 and [a.serial_number for a in made] == ["A", "B", ""]
    assert made[0].supplier == world["supplier"] and not ledger.entry_for(made[0], "opening")  # the invoice posted it
    assert list(assets.unregistered_lines(world["org"])) == []
    with pytest.raises(AssetError, match="متسجل"):
        assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=36,
                                      in_service_on=date(2026, 3, 5), by=world["owner"])  # fmt: skip
    _clean(world)

    assert assets.due_months(world["org"]) == [date(2026, 3, 1), date(2026, 4, 1), date(2026, 5, 1)]
    runs = assets.run_due(world["org"], by=world["owner"])
    assert [r.label for r in runs] == ["DEP-2026-03", "DEP-2026-04", "DEP-2026-05"]
    assert all(r.total == D("3000.00") for r in runs)  # 1000 a month each
    assert _lines(runs[0]) == [
        ("accumulated_depreciation", 0, D("3000.00"), ""),
        ("depreciation", D("3000.00"), 0, "theatre"),
    ]
    assert ledger.entry_for(runs[0]).date == date(2026, 3, 31)
    assert _bal(world, "accumulated_depreciation") == D("-9000.00")
    assert assets.book_value(made[0]) == D("33000.00")
    assert assets.due_months(world["org"]) == []
    with pytest.raises(AssetError, match="لسه ما خلصش"):
        assets.run_month(world["org"], date(2026, 6, 1), by=world["owner"])
    with pytest.raises(AssetError, match="قبل كده"):
        assets.run_month(world["org"], date(2026, 4, 1), by=world["owner"])
    _clean(world)


def test_a_month_posted_late_catches_up_and_the_latest_month_can_be_reversed(world):
    line = _bought(world, price="12000")
    assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=12,
                                  in_service_on=date(2026, 3, 1), by=world["owner"])  # fmt: skip
    may = assets.run_month(world["org"], date(2026, 5, 1), by=world["owner"])  # March and April were skipped
    assert may.total == D("3000.00") and assets.due_months(world["org"]) == []
    with pytest.raises(AssetError, match="قبل كده"):
        assets.run_month(world["org"], date(2026, 3, 1), by=world["owner"])  # one after the other

    assets.reverse_run(may, by=world["owner"])
    may.refresh_from_db()
    assert may.status == RunStatus.REVERSED and _bal(world, "accumulated_depreciation") == 0
    assert ledger.entry_for(may, "cancel").date == date(2026, 5, 31)
    with pytest.raises(AssetError, match="اتعكس"):
        assets.reverse_run(may, by=world["owner"])
    _clean(world)
    again = assets.run_due(world["org"], by=world["owner"])
    assert [r.total for r in again] == [D("1000.00")] * 3
    with pytest.raises(AssetError, match="اعكس الشهور اللي بعده"):
        assets.reverse_run(again[0], by=world["owner"])
    _clean(world)


def test_the_scheduler_posts_finished_months_only_where_it_is_on(world):
    line = _bought(world, price="12000")
    assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=12,
                                  in_service_on=date(2026, 5, 20), by=world["owner"])  # fmt: skip
    settings = assets.AssetSettings.for_org(world["org"])
    settings.auto_depreciate = False
    settings.save()
    assert assets.run_all() == 0
    settings.auto_depreciate = True
    settings.save()
    assert assets.run_all() == 1 and assets.run_all() == 0
    run = DepreciationRun.objects.get()
    assert run.automatic and run.created_by is None and run.total == D("1000.00")


def test_a_closed_month_stops_the_run(world):
    line = _bought(world, price="12000")
    assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=12,
                                  in_service_on=date(2026, 3, 1), by=world["owner"])  # fmt: skip
    for month in (1, 2, 3):
        ledger.close_period(ledger.period_for(world["org"], date(2026, month, 1)), by=world["owner"])
    with pytest.raises(AssetError):
        assets.run_month(world["org"], date(2026, 3, 1), by=world["owner"])
    assert not DepreciationRun.objects.exists()  # nothing half-made
    run = assets.run_month(world["org"], date(2026, 4, 1), by=world["owner"])  # catches March up in April
    assert run.total == D("2000.00")
    _clean(world)


# --- disposal --------------------------------------------------------------------------------------------------------


def test_selling_an_asset_posts_the_months_left_and_the_gain(world):
    line = _bought(world, price="12000")
    (asset,) = assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=12,
                                             in_service_on=date(2026, 1, 10), by=world["owner"])  # fmt: skip
    assets.run_month(world["org"], date(2026, 3, 1), by=world["owner"])  # Jan..Mar = 3000
    sold = assets.dispose(asset, date=date(2026, 5, 20), kind=DisposalKind.SOLD, proceeds="9000",
                          treasury=world["safe"], reason="اتباع لعيادة تانية", by=world["owner"])  # fmt: skip
    # April and May (2000) go with the sale; book value 12000 - 5000 = 7000, sold for 9000: gain 2000
    assert sold.status == AssetStatus.DISPOSED and sold.disposal_depreciation == D("2000.00")
    assert _lines(sold, "dispose:1") == [
        ("accumulated_depreciation", 0, D("2000.00"), ""),
        ("accumulated_depreciation", D("5000.00"), 0, ""),
        ("asset_disposal", 0, D("2000.00"), "theatre"),
        ("cash_main", D("9000.00"), 0, ""),
        ("depreciation", D("2000.00"), 0, "theatre"),
        ("fixed_medical_equipment", 0, D("12000.00"), ""),
    ]
    assert _bal(world, "accumulated_depreciation") == 0 and _bal(world, "fixed_medical_equipment") == 0
    assert assets.book_value(sold) == 0
    assert assets.preview(world["org"], date(2026, 5, 1)) == []  # it left: no more depreciation
    _clean(world)
    with pytest.raises(AssetError, match="اتباع"):
        assets.dispose(sold, date=TODAY, kind=DisposalKind.SCRAPPED, reason="x", by=world["owner"])

    # undone (entered by mistake), then scrapped for nothing: a loss of the whole book value
    assets.undo_disposal(sold, by=world["owner"])
    sold.refresh_from_db()
    assert sold.status == AssetStatus.ACTIVE and _bal(world, "accumulated_depreciation") == D("-3000.00")
    _clean(world)
    scrapped = assets.dispose(sold, date=date(2026, 5, 31), kind=DisposalKind.SCRAPPED, reason="عطل",
                              by=world["owner"])  # fmt: skip
    assert ("asset_disposal", D("7000.00"), 0, "theatre") in _lines(scrapped, "dispose:2")
    _clean(world)


def test_disposal_refusals(world):
    line = _bought(world, price="12000")
    (asset,) = assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=12,
                                             in_service_on=date(2026, 1, 10), by=world["owner"])  # fmt: skip
    assets.run_due(world["org"], by=world["owner"])  # Jan..May
    kw = {"kind": DisposalKind.SOLD, "by": world["owner"], "reason": "بيع"}
    with pytest.raises(AssetError, match="مش في المستقبل"):
        assets.dispose(asset, date=date(2026, 7, 1), **kw)
    with pytest.raises(AssetError, match="لحد"):
        assets.dispose(asset, date=date(2026, 4, 30), **kw)  # May is already posted with it
    with pytest.raises(AssetError, match="الخزينة"):
        assets.dispose(asset, date=TODAY, proceeds="100", **kw)
    with pytest.raises(AssetError, match="السبب"):
        assets.dispose(asset, date=TODAY, kind=DisposalKind.SCRAPPED, by=world["owner"])
    sold = assets.dispose(asset, date=date(2026, 5, 31), proceeds="5000", treasury=world["safe"], **kw)
    assert sold.disposal_depreciation == 0
    with pytest.raises(AssetError, match="رجّع البيع"):
        assets.reverse_run(DepreciationRun.objects.filter(status=RunStatus.POSTED).first(), by=world["owner"])
    _clean(world)


def test_cancelling_an_asset_registered_by_mistake(world):
    asset = assets.register(
        world["org"], name="غلط", account=world["equipment"], cost_center=world["theatre"], cost="5000",
        useful_life_months=10, in_service_on=date(2026, 1, 1), by=world["owner"],
    )  # fmt: skip
    assets.cancel(asset, by=world["owner"], reason="اتسجل مرتين")
    asset.refresh_from_db()
    assert asset.status == AssetStatus.CANCELLED and _bal(world, "fixed_medical_equipment") == 0
    _clean(world)

    line = _bought(world, price="12000")
    (bought,) = assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=12,
                                              in_service_on=date(2026, 5, 1), by=world["owner"])  # fmt: skip
    assets.run_due(world["org"], by=world["owner"])
    with pytest.raises(AssetError, match="اترحّل عليه إهلاك"):
        assets.cancel(bought, by=world["owner"], reason="x")
    assets.reverse_run(DepreciationRun.objects.get(status=RunStatus.POSTED), by=world["owner"])
    assets.cancel(bought, by=world["owner"], reason="غلط في العمر")
    assert list(assets.unregistered_lines(world["org"])) == [line]  # can be registered again
    again = assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=60,
                                          in_service_on=date(2026, 5, 1), by=world["owner"])  # fmt: skip
    assert again[0].number == 3
    _clean(world)


def test_verification_names_a_register_that_disagrees_with_the_books(world):
    line = _bought(world, price="12000")
    (asset,) = assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=12,
                                             in_service_on=date(2026, 3, 1), by=world["owner"])  # fmt: skip
    assets.run_due(world["org"], by=world["owner"])
    FixedAsset.objects.filter(pk=asset.pk).update(opening_accumulated=D("500"))  # someone edits the register
    assert "control.mismatch" in {p.code for p in verify.verify(world["org"])}


# --- screens ----------------------------------------------------------------------------------------------------------


def test_screens_register_run_and_dispose(client, world):
    client.force_login(world["owner"])
    resp = client.post(reverse("assets:new"), {
        "name": "جهاز سونار 4D", "account": world["equipment"].pk, "cost_center": world["outpatient"].pk,
        "cost": "250000", "salvage_value": "10000", "useful_life_months": "60", "acquired_on": "2025-12-20",
        "in_service_on": "2026-01-01", "location": "عيادة 2", "serial_number": "VOL-E10",
    })  # fmt: skip
    asset = FixedAsset.objects.get()
    assert resp.status_code == 302 and resp["Location"] == reverse("assets:asset", args=[asset.pk])
    assert asset.opening_accumulated == D("20000.00")  # Jan..May, 4000 a month
    page = client.get(reverse("assets:asset", args=[asset.pk])).content.decode()
    assert "VOL-E10" in page and "FA-00001" in page and "230,000.00" in page

    listing = client.get(reverse("assets:list")).content.decode()
    assert "جهاز سونار 4D" in listing
    assert client.get(reverse("assets:list") + "?format=xlsx")["Content-Type"].startswith("application/vnd")

    line = _bought(world, price="9000")
    page = client.get(reverse("purchasing:invoice", args=[line.invoice_id])).content.decode()
    assert reverse("assets:from_purchase", args=[line.pk]) in page
    resp = client.post(reverse("assets:from_purchase", args=[line.pk]), {
        "name": "مونيتور", "count": "1", "cost_center": world["theatre"].pk, "useful_life_months": "36",
        "in_service_on": "2026-03-02",
    })  # fmt: skip
    assert resp.status_code == 302 and FixedAsset.objects.count() == 2

    runs = client.get(reverse("assets:runs")).content.decode()
    assert "DEP" not in runs and "2026" in runs  # March..May waiting
    resp = client.post(reverse("assets:run_post"), {"month": "2026-03-01"})
    assert resp.status_code == 302 and DepreciationRun.objects.get().total == D("250.00")
    run = DepreciationRun.objects.get()
    assert "DEP-2026-03" in client.get(reverse("assets:run", args=[run.pk])).content.decode()
    client.post(reverse("assets:run_reverse", args=[run.pk]))
    run.refresh_from_db()
    assert run.status == RunStatus.REVERSED

    resp = client.post(reverse("assets:dispose", args=[asset.pk]), {
        "date": "2026-06-10", "kind": "sold", "proceeds": "200000", "treasury": world["safe"].pk, "reason": "تحديث",
    })  # fmt: skip
    asset.refresh_from_db()
    assert resp.status_code == 302 and asset.status == AssetStatus.DISPOSED
    resp = client.post(reverse("assets:dispose", args=[asset.pk]), {"date": "2026-06-10", "kind": "sold"})
    assert "الأصل ده" in resp.content.decode()  # refused with a message, not a crash
    _clean(world)


def test_permissions_and_other_clinics(client, world):
    asset = assets.register(
        world["org"], name="سرير", account=world["furniture"], cost_center=world["outpatient"], cost="5000",
        useful_life_months=60, in_service_on=date(2026, 6, 1), by=world["owner"],
    )  # fmt: skip
    client.force_login(world["reception"])
    for url in (reverse("assets:list"), reverse("assets:asset", args=[asset.pk]), reverse("assets:runs")):
        assert client.get(url).status_code == 403
    m = Membership.objects.get(user=world["reception"])
    m.granted_permissions = ["asset.view"]
    m.save()
    assert client.get(reverse("assets:asset", args=[asset.pk])).status_code == 200
    assert client.post(reverse("assets:run_post"), {"month": "2026-05-01"}).status_code == 403
    assert "تسجيل أصل" not in client.get(reverse("assets:list")).content.decode()
    client.force_login(world["other_owner"])
    assert client.get(reverse("assets:asset", args=[asset.pk])).status_code == 404
    assert client.post(reverse("assets:dispose", args=[asset.pk]), {"kind": "scrapped"}).status_code == 404


def test_a_registered_purchase_cannot_be_cancelled_or_returned_under_the_register(world):
    line = _bought(world, price="12000")
    (asset,) = assets.register_from_purchase(line, cost_center=world["theatre"], useful_life_months=12,
                                             in_service_on=date(2026, 3, 1), by=world["owner"])  # fmt: skip
    with pytest.raises(purchasing.PurchaseError, match="سجل الأصول"):
        purchasing.cancel_invoice(line.invoice, by=world["owner"], reason="غلط")
    with pytest.raises(purchasing.PurchaseError, match="سجل الأصول"):
        purchasing.create_return(line.invoice, quantities={line.pk: "1"}, reason="عيب", by=world["owner"])
    assets.cancel(asset, by=world["owner"], reason="اتسجل بالغلط")
    purchasing.cancel_invoice(line.invoice, by=world["owner"], reason="غلط")
    _clean(world)
