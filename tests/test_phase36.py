"""Phase 36 (plan 17 C): buy by the box, keep and issue by the piece; purchase orders that become a purchase invoice
when the goods arrive. A pack line is priced exactly as the supplier billed it (per box) and goes on the shelf in the
item's own unit; an order moves no money and no stock, receiving it is an ordinary posted invoice, and nothing can be
received beyond what was ordered."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.inventory import services as stock
from apps.inventory.models import ItemUnit, StockBalance, StockItem
from apps.inventory.services import StockError
from apps.ledger import verify
from apps.ledger.models import JournalEntry
from apps.organizations.models import Membership
from apps.purchasing import orders
from apps.purchasing import services as purchasing
from apps.purchasing.models import OrderStatus, PurchaseInvoice, PurchaseLine, PurchaseOrder
from apps.purchasing.orders import OrderLineIn
from apps.purchasing.services import LineIn, PurchaseError
from tests import test_inventory, test_purchasing

D = Decimal
TODAY = test_inventory.TODAY
clock = test_inventory.clock
world = test_inventory.world
_acc = test_purchasing._acc
_cc = test_purchasing._cc

pytestmark = pytest.mark.usefixtures("clock")


@pytest.fixture
def gloves(world):
    item = StockItem.objects.create(organization=world["org"], name="جوانتي معقم", unit="قطعة", reorder_level=D("50"))
    box = stock.save_unit(item, name="علبة", factor="100", by=world["owner"], is_default=True)
    return item, box


def _entries(org):
    return JournalEntry.objects.filter(organization=org).count()


def _order(world, gloves, boxes="5", price="80", service=True, warehouse="main"):
    item, box = gloves
    lines = [OrderLineIn(quantity=boxes, unit_price=price, item=item, unit=box)]
    if service:
        lines.append(
            OrderLineIn(
                quantity="1", unit_price="200", description="صيانة جهاز التعقيم",
                account=_acc(world, "sundry_expenses"), cost_center=_cc(world, "admin"),
            )
        )  # fmt: skip
    return orders.create_order(
        world["org"], supplier=world["supplier"], date=TODAY, lines=lines, by=world["owner"],
        warehouse=world[warehouse] if warehouse else None,
    )  # fmt: skip


def _status(order):
    return PurchaseOrder.objects.get(pk=order.pk).status


# ================================================================ packs


def test_a_pack_line_is_priced_per_box_and_stocked_in_pieces(world, gloves):
    item, box = gloves
    vat = world["taxes"]["vat14"]
    invoice = purchasing.create_invoice(
        world["org"], supplier=world["supplier"], date=TODAY, by=world["owner"],
        lines=[LineIn("", None, "3", "85.50", item=item, warehouse=world["main"], unit=box, tax_code=vat)],
    )  # fmt: skip
    line = invoice.lines.get()
    # what the supplier billed: 3 boxes x 85.50 = 256.50 + 14% = 35.91 (VAT not recoverable: part of the cost)
    assert (line.net, line.vat_amount, line.total) == (D("256.50"), D("35.91"), D("292.41"))
    assert (invoice.subtotal, invoice.total) == (D("256.50"), D("292.41"))
    # the shelf counts pieces
    assert line.quantity == D("300") and line.unit_price == D("0.8550")
    assert (line.pack_unit, line.pack_factor, line.pack_quantity, line.pack_price) == ("علبة", 100, 3, D("85.5"))
    held = StockBalance.objects.get(item=item, warehouse=world["main"])
    assert (held.quantity, held.value) == (D("300"), D("292.41"))
    assert stock.describe(item, held.quantity) == "3 علبة"
    # returns are counted in pieces too, and a whole line returned comes back to exactly its amounts
    ret = purchasing.create_return(invoice, quantities={line.pk: "300"}, reason="تالف", by=world["owner"])
    assert ret.total == D("292.41")
    assert StockBalance.objects.get(item=item, warehouse=world["main"]).quantity == 0


def test_a_pack_must_be_the_items_own_and_switched_on(world, gloves):
    item, box = gloves
    other = stock.save_unit(world["gauze"], name="كرتونة", factor="10", by=world["owner"])
    line = lambda unit: LineIn("", None, "1", "10", item=item, warehouse=world["main"], unit=unit)  # noqa: E731
    buy = lambda unit: purchasing.create_invoice(  # noqa: E731
        world["org"], supplier=world["supplier"], date=TODAY, by=world["owner"], lines=[line(unit)]
    )
    with pytest.raises(PurchaseError, match="مش من وحدات الصنف"):
        buy(other)
    stock.remove_unit(box, by=world["owner"])
    box.refresh_from_db()
    with pytest.raises(PurchaseError, match="متوقفة"):
        buy(box)
    with pytest.raises(PurchaseError, match="مش من وحدات الصنف"):  # a pack on a line that is not a stock item
        purchasing.create_invoice(
            world["org"], supplier=world["supplier"], date=TODAY, by=world["owner"],
            lines=[LineIn("بند", _acc(world, "rent"), "1", "10", _cc(world, "admin"), unit=other)],
        )  # fmt: skip


def test_pack_rules(world, gloves):
    item, box = gloves
    owner = world["owner"]
    with pytest.raises(StockError, match="أكتر من"):
        stock.save_unit(item, name="شريط", factor="1", by=owner)
    with pytest.raises(StockError, match="وحدة الصنف نفسها"):
        stock.save_unit(item, name="قطعة", factor="5", by=owner)
    with pytest.raises(StockError, match="اسم الوحدة"):
        stock.save_unit(item, name="  ", factor="5", by=owner)
    carton = stock.save_unit(item, name="كرتونة", factor="1000", by=owner, is_default=True)
    box.refresh_from_db()
    assert carton.is_default and not box.is_default  # one usual pack per item
    assert [u.name for u in stock.units_for(item)] == ["علبة", "كرتونة"]
    assert stock.default_unit(item) == carton
    # a pack's size can change until something was bought in it
    stock.save_unit(item, name="علبة", factor="50", by=owner)
    stock.save_unit(item, name="علبة", factor="100", by=owner)
    purchasing.create_invoice(
        world["org"], supplier=world["supplier"], date=TODAY, by=owner,
        lines=[LineIn("", None, "1", "80", item=item, warehouse=world["main"], unit=ItemUnit.objects.get(pk=box.pk))],
    )  # fmt: skip
    with pytest.raises(StockError, match="اعمل وحدة باسم تاني"):
        stock.save_unit(item, name="علبة", factor="120", by=owner)
    stock.save_unit(item, name="علبة", factor="100", by=owner, is_default=True)  # same size: fine
    # reading a quantity in the biggest pack
    assert stock.describe(item, D("2350")) == "2 كرتونة و350 قطعة"
    assert stock.describe(item, D("30")) == "30 قطعة"
    stock.remove_unit(carton, by=owner)
    assert stock.describe(item, D("250")) == "2 علبة و50 قطعة"
    assert [u.name for u in stock.units_for(item)] == ["علبة"]


# ================================================================ orders


def test_an_order_moves_no_money_and_no_stock(world, gloves):
    before = _entries(world["org"])
    order = _order(world, gloves)
    assert order.label == "PO-2026-00001" and order.status == OrderStatus.OPEN
    assert _entries(world["org"]) == before
    assert not StockBalance.objects.filter(item=gloves[0]).exists()
    assert orders.order_totals(order) == {"net": D("600.00"), "vat": D("0"), "total": D("600.00")}
    second = _order(world, gloves, service=False)
    assert second.label == "PO-2026-00002"


def test_receiving_in_steps_never_beyond_the_order(world, gloves):
    item, box = gloves
    order = _order(world, gloves)
    box_line, service_line = order.lines.order_by("position")
    first = orders.receive(
        order, by=world["owner"], date=TODAY, quantities={box_line.pk: "2"}, prices={box_line.pk: "82"},
        supplier_ref="A-1",
    )  # fmt: skip
    line = first.lines.get()
    assert line.order_line == box_line and line.quantity == D("200") and line.pack_price == D("82")
    assert first.total == D("164.00") and first.supplier_ref == "A-1"
    assert _status(order) == OrderStatus.PARTIAL
    assert StockBalance.objects.get(item=item, warehouse=world["main"]).quantity == D("200")
    rest = {r.line.pk: r for r in orders.remaining(order)}
    assert (rest[box_line.pk].left, rest[box_line.pk].left_in_unit) == (D("300"), D("3"))

    with pytest.raises(PurchaseError, match="فاضل 3 علبة"):
        orders.receive(order, by=world["owner"], date=TODAY, quantities={box_line.pk: "4"})
    # entered straight as an invoice against the order line: refused the same way, nothing kept
    count = PurchaseInvoice.objects.count()
    with pytest.raises(PurchaseError, match="أكتر من المطلوب"):
        purchasing.create_invoice(
            world["org"], supplier=world["supplier"], date=TODAY, by=world["owner"],
            lines=[LineIn("", None, "4", "80", item=item, warehouse=world["main"], unit=box, order_line=box_line)],
        )  # fmt: skip
    assert PurchaseInvoice.objects.count() == count
    with pytest.raises(PurchaseError, match="اكتب الكمية"):
        orders.receive(order, by=world["owner"], date=TODAY, quantities={box_line.pk: "0"})

    orders.receive(
        order, by=world["owner"], date=TODAY + timedelta(days=2), quantities={box_line.pk: "3", service_line.pk: "1"}
    )
    assert _status(order) == OrderStatus.RECEIVED
    assert StockBalance.objects.get(item=item, warehouse=world["main"]).quantity == D("500")
    with pytest.raises(PurchaseError, match="اتستلم كله"):
        orders.receive(order, by=world["owner"], date=TODAY, quantities={box_line.pk: "1"})
    assert verify.verify(world["org"]) == []


def test_an_order_line_belongs_to_its_supplier_and_item(world, gloves):
    item, box = gloves
    order = _order(world, gloves, service=False)
    box_line = order.lines.get()
    other = purchasing.save_supplier(world["org"], by=world["owner"], name="مورد تاني")
    with pytest.raises(PurchaseError, match="مش من أمر شراء للمورد ده"):
        purchasing.create_invoice(
            world["org"], supplier=other, date=TODAY, by=world["owner"],
            lines=[LineIn("", None, "1", "80", item=item, warehouse=world["main"], unit=box, order_line=box_line)],
        )  # fmt: skip
    with pytest.raises(PurchaseError, match="مش نفس صنف"):
        purchasing.create_invoice(
            world["org"], supplier=world["supplier"], date=TODAY, by=world["owner"],
            lines=[LineIn("", None, "1", "80", item=world["gauze"], warehouse=world["main"], order_line=box_line)],
        )  # fmt: skip


def test_cancelling_the_receiving_invoice_makes_the_goods_wait_again(world, gloves):
    order = orders.create_order(
        world["org"], supplier=world["supplier"], date=TODAY, by=world["owner"],
        lines=[OrderLineIn(quantity="1", unit_price="300", description="معايرة جهاز", account=_acc(world, "rent"),
                           cost_center=_cc(world, "admin"))],
    )  # fmt: skip
    line = order.lines.get()
    invoice = orders.receive(order, by=world["owner"], date=TODAY, quantities={line.pk: "1"})
    assert _status(order) == OrderStatus.RECEIVED
    purchasing.cancel_invoice(invoice, by=world["owner"], reason="فاتورة غلط")
    assert _status(order) == OrderStatus.OPEN
    assert orders.remaining(order)[0].left == D("1")


def test_close_and_cancel(world, gloves):
    order = _order(world, gloves, service=False)
    box_line = order.lines.get()
    with pytest.raises(PurchaseError, match="سبب"):
        orders.cancel_order(order, by=world["owner"], reason=" ")
    orders.receive(order, by=world["owner"], date=TODAY, quantities={box_line.pk: "1"})
    with pytest.raises(PurchaseError, match="اقفله بدل ما تلغيه"):
        orders.cancel_order(order, by=world["owner"], reason="غلط")
    with pytest.raises(PurchaseError, match="سبب القفل"):
        orders.close_order(order, by=world["owner"], reason="")
    orders.close_order(order, by=world["owner"], reason="المورد مش هيوفّر الباقي")
    order.refresh_from_db()
    assert order.status == OrderStatus.CLOSED and order.ended_by == world["owner"]
    with pytest.raises(PurchaseError, match="اتقفل"):
        orders.receive(order, by=world["owner"], date=TODAY, quantities={box_line.pk: "1"})
    with pytest.raises(PurchaseError, match="اتقفل"):
        orders.close_order(order, by=world["owner"], reason="تاني")

    mistake = _order(world, gloves, service=False)
    orders.cancel_order(mistake, by=world["owner"], reason="اتعمل مرتين")
    assert _status(mistake) == OrderStatus.CANCELLED
    with pytest.raises(PurchaseError, match="ملغي"):
        orders.receive(mistake, by=world["owner"], date=TODAY, quantities={mistake.lines.get().pk: "1"})


def test_what_an_order_refuses(world, gloves):
    item, box = gloves
    make = lambda lines, **kw: orders.create_order(  # noqa: E731
        world["org"],
        supplier=kw.pop("supplier", world["supplier"]),
        date=TODAY,
        lines=lines,
        by=world["owner"],
        warehouse=kw.pop("warehouse", world["main"]),
        **kw,
    )
    ok = OrderLineIn(quantity="1", item=item, unit=box)
    with pytest.raises(PurchaseError, match="مورد"):
        make([ok], supplier=None)
    with pytest.raises(PurchaseError, match="سطر واحد"):
        make([])
    with pytest.raises(PurchaseError, match="مكرر"):
        make([ok, OrderLineIn(quantity="2", item=item)])
    with pytest.raises(PurchaseError, match="مش من وحدات الصنف"):
        make([OrderLineIn(quantity="1", item=world["gauze"], unit=box)])
    with pytest.raises(PurchaseError, match="المخزن"):
        make([ok], warehouse=None)
    with pytest.raises(PurchaseError, match="اختار الحساب"):
        make([OrderLineIn(quantity="1", description="بند من غير حساب")])
    with pytest.raises(PurchaseError, match="أكبر من صفر"):
        make([OrderLineIn(quantity="0", item=item)])
    with pytest.raises(PurchaseError, match="ميعاد التوريد"):
        make([ok], expected_date=TODAY - timedelta(days=1))


def test_suggestions_from_low_stock(world):
    gauze = world["gauze"]  # counted in boxes, reorder level 5
    carton = stock.save_unit(gauze, name="كرتونة", factor="10", by=world["owner"], is_default=True)
    test_inventory._buy(world, gauze, "2", "31")  # the last price: 31 a box
    [s] = orders.suggest_from_low_stock(world["org"])
    # up to twice the reorder level: 10 - 2 = 8 boxes = 1 carton (whole cartons, rounded up), at 10 x 31
    assert (s.item, s.held, s.expected, s.unit, s.quantity, s.price) == (gauze, D("2"), D("0"), carton, 1, D("310"))
    orders.create_order(
        world["org"], supplier=world["supplier"], date=TODAY, by=world["owner"], warehouse=world["main"],
        lines=[OrderLineIn(quantity="1", unit_price="310", item=gauze, unit=carton)],
    )  # fmt: skip
    assert orders.on_order(world["org"]) == {gauze.pk: D("10")}
    assert orders.suggest_from_low_stock(world["org"]) == []  # already on its way


# ================================================================ screens and permissions


def test_screens(client, world, gloves, monkeypatch):
    item, box = gloves
    org = world["org"]
    client.force_login(world["owner"])
    test_inventory._buy(world, world["gauze"], "1", "30")  # low: 1 of 5
    assert client.get(reverse("purchasing:orders")).status_code == 200
    page = client.get(reverse("purchasing:order_new") + "?suggest=1")
    assert page.status_code == 200 and "شاش معقم" in page.content.decode()
    row = {"item": [str(item.pk)], "unit": [str(box.pk)], "description": [""], "account": [""],
           "cost_center": [""], "quantity": ["2"], "unit_price": ["80"], "tax_code": [""]}  # fmt: skip
    resp = client.post(
        reverse("purchasing:order_new"),
        {"supplier": world["supplier"].pk, "date": TODAY.isoformat(), "warehouse": world["main"].pk, **row},
    )
    order = PurchaseOrder.objects.get(organization=org)
    assert resp.status_code == 302 and resp["Location"] == reverse("purchasing:order", args=[order.pk])
    detail = client.get(reverse("purchasing:order", args=[order.pk])).content.decode()
    assert order.label in detail and "استلام بفاتورة" in detail
    line = order.lines.get()
    assert client.get(reverse("purchasing:order_receive", args=[order.pk])).status_code == 200
    resp = client.post(
        reverse("purchasing:order_receive", args=[order.pk]),
        {"date": TODAY.isoformat(), "supplier_ref": "R-9", "warehouse": world["main"].pk,
         f"qty_{line.pk}": "2", f"price_{line.pk}": "80"},
    )  # fmt: skip
    assert resp.status_code == 302 and _status(order) == OrderStatus.RECEIVED
    invoice = PurchaseInvoice.objects.get(supplier_ref="R-9")
    shown = client.get(reverse("purchasing:invoice", args=[invoice.pk])).content.decode()
    assert order.label in shown and "علبة" in shown
    monkeypatch.setattr("apps.documents.pdf.render_pdf", lambda html, **kw: b"%PDF-" + html.encode()[:0])
    pdf = client.get(reverse("purchasing:order_pdf", args=[order.pk]))
    assert pdf.status_code == 200 and pdf["Content-Type"] == "application/pdf"

    other = _order(world, gloves, service=False)
    client.post(reverse("purchasing:order_close", args=[other.pk]), {"reason": "مش محتاجينه"})
    assert _status(other) == OrderStatus.CLOSED

    # packs on the item card
    card = client.get(reverse("inventory:item", args=[item.pk])).content.decode()
    assert "وحدات الشراء" in card and "2 علبة" in card
    client.post(reverse("inventory:unit_save", args=[item.pk]), {"name": "كرتونة", "factor": "1000"})
    carton = ItemUnit.objects.get(item=item, name="كرتونة")
    client.post(reverse("inventory:unit_remove", args=[item.pk, carton.pk]))
    carton.refresh_from_db()
    assert not carton.is_active

    # the ordinary purchase invoice form takes a pack too
    resp = client.post(
        reverse("purchasing:invoice_new"),
        {"supplier": world["supplier"].pk, "date": TODAY.isoformat(), "warehouse": world["main"].pk,
         "item": [str(item.pk)], "unit": [str(box.pk)], "expiry": [""], "description": [""], "account": [""],
         "cost_center": [""], "quantity": ["1"], "unit_price": ["79"], "discount": [""], "tax_code": [""]},
    )  # fmt: skip
    assert resp.status_code == 302
    assert PurchaseLine.objects.filter(item=item, pack_quantity=1, quantity=100).exists()
    items_page = client.get(reverse("inventory:items")).content.decode()
    assert "اعمل أمر شراء" in items_page


def test_who_may_order_and_receive(client, world, gloves, make_member):
    order = _order(world, gloves, service=False)
    clerk = make_member(world["org"], "viewer", email="clerk@example.com")
    Membership.objects.filter(user=clerk).update(granted_permissions=["purchase.order"])
    client.force_login(clerk)
    assert client.get(reverse("purchasing:orders")).status_code == 200
    assert client.get(reverse("purchasing:order_new")).status_code == 200
    assert client.get(reverse("purchasing:order", args=[order.pk])).status_code == 200
    assert client.get(reverse("purchasing:order_receive", args=[order.pk])).status_code == 403  # purchase.manage
    client.force_login(world["reception"])
    assert client.get(reverse("purchasing:orders")).status_code == 403
    assert client.post(reverse("purchasing:order_close", args=[order.pk]), {"reason": "x"}).status_code == 403
    unit_url = reverse("inventory:unit_save", args=[gloves[0].pk])
    assert client.post(unit_url, {"name": "x", "factor": "2"}).status_code == 403
    client.force_login(world["other_owner"])
    assert client.get(reverse("purchasing:order", args=[order.pk])).status_code == 404
    assert client.get(reverse("purchasing:order_receive", args=[order.pk])).status_code == 404
    unit_url = reverse("inventory:unit_save", args=[gloves[0].pk])
    assert client.post(unit_url, {"name": "x", "factor": "2"}).status_code == 404
