"""Purchase orders: what the clinic asked a supplier for, and how much of it has arrived.

An order moves no money and no stock. The goods arrive with the supplier's invoice, entered from the order
(`receive`), which is an ordinary purchase invoice (`services.create_invoice`, posted and put on the shelves there)
whose lines point back at the order lines. "Received" is always counted from those posted invoice lines, so cancelling
such an invoice makes the goods wait again. Over-receiving a line is refused.
"""

import math
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.inventory import services as stock
from apps.inventory.models import ItemUnit, StockItem
from apps.ledger import services as ledger

from .models import (
    DocKind,
    DocStatus,
    OrderStatus,
    PurchaseLine,
    PurchaseOrder,
    PurchaseOrderLine,
    TaxKind,
)
from .services import MAX_LINES, LineIn, PurchaseError, _check_line_account, _dec, _next_number, create_invoice

QTY = Decimal("0.001")


@dataclass
class OrderLineIn:
    """A line as typed: quantity and unit_price are per `unit` (a pack of the item), or per the item's own unit when
    `unit` is None. A line without an item is a non-stock purchase and needs its account."""

    quantity: object
    unit_price: object = 0
    item: object = None
    unit: object = None
    description: str = ""
    tax_code: object = None
    account: object = None
    cost_center: object = None


@transaction.atomic
def create_order(org, *, supplier, date, lines, by, expected_date=None, warehouse=None, notes="") -> PurchaseOrder:
    if supplier is None or supplier.organization_id != org.pk or not supplier.is_active:
        raise PurchaseError(_("اختار مورد شغال."))
    if date is None:
        raise PurchaseError(_("اكتب تاريخ الأمر."))
    if expected_date is not None and expected_date < date:
        raise PurchaseError(_("ميعاد التوريد قبل تاريخ الأمر."))
    lines = list(lines)
    if not lines:
        raise PurchaseError(_("أمر الشراء محتاج سطر واحد على الأقل."))
    if len(lines) > MAX_LINES:
        raise PurchaseError(_("الأمر أكبر من %(n)s سطر. قسّمه.") % {"n": MAX_LINES})
    rows, items_seen = [], set()
    for raw in lines:
        what = " ".join((raw.description or "").split())
        if raw.item is not None:
            what = what or raw.item.name
            if raw.item.organization_id != org.pk or not raw.item.is_active:
                raise PurchaseError(_("الصنف «%(w)s» مش متاح.") % {"w": what})
            if raw.item.pk in items_seen:
                raise PurchaseError(_("الصنف «%(w)s» مكرر في الأمر. اجمع الكمية في سطر واحد.") % {"w": what})
            items_seen.add(raw.item.pk)
            if raw.unit is not None and (
                raw.unit.organization_id != org.pk or raw.unit.item_id != raw.item.pk or not raw.unit.is_active
            ):
                raise PurchaseError(_("الوحدة اللي في سطر «%(w)s» مش من وحدات الصنف ده.") % {"w": what})
            account = center = None
        else:
            if not what:
                raise PurchaseError(_("اكتب البيان في كل سطر."))
            if raw.unit is not None:
                raise PurchaseError(_("الوحدات للأصناف بس (سطر «%(w)s»).") % {"w": what})
            _check_line_account(org, raw.account, raw.cost_center, what)
            account, center = raw.account, raw.cost_center
        quantity = _dec(raw.quantity, _("الكمية")).quantize(QTY)
        price = _dec(raw.unit_price, _("السعر")).quantize(Decimal("0.0001"))
        if quantity <= 0 or price < 0:
            raise PurchaseError(_("الكمية لازم تكون أكبر من صفر والسعر مش بالسالب (سطر «%(w)s»).") % {"w": what})
        tax = raw.tax_code
        if tax is not None and (tax.organization_id != org.pk or tax.kind != TaxKind.VAT or not tax.is_active):
            raise PurchaseError(_("اختار ضريبة قيمة مضافة شغالة في سطر «%(w)s».") % {"w": what})
        rows.append((what, raw, quantity, price, tax, account, center))
    if items_seen and (warehouse is None or warehouse.organization_id != org.pk or not warehouse.is_active):
        raise PurchaseError(_("اختار المخزن اللي الأصناف هتدخله."))
    fiscal_year = ledger.fiscal_year_for(org, date)
    order = PurchaseOrder.objects.create(
        organization=org, supplier=supplier, fiscal_year=fiscal_year,
        number=_next_number(org, fiscal_year, DocKind.ORDER), date=date, expected_date=expected_date,
        warehouse=warehouse if items_seen else None, notes=(notes or "")[:300], created_by=by,
    )  # fmt: skip
    PurchaseOrderLine.objects.bulk_create(
        PurchaseOrderLine(
            organization=org, order=order, position=i, item=raw.item, description=what[:200], unit=raw.unit,
            unit_name=raw.unit.name if raw.unit else "", factor=raw.unit.factor if raw.unit else 1,
            quantity=quantity, unit_price=price, tax_code=tax, account=account, cost_center=center,
        )
        for i, (what, raw, quantity, price, tax, account, center) in enumerate(rows, start=1)
    )  # fmt: skip
    return order


# --- what has arrived --------------------------------------------------------------------------------------------


def received_map(order) -> dict:
    """{order line pk: base quantity received} from posted invoices."""
    rows = (
        PurchaseLine.objects.filter(order_line__order=order, invoice__status=DocStatus.POSTED)
        .values("order_line")
        .annotate(q=Sum("quantity"))
    )
    return {r["order_line"]: r["q"] or Decimal(0) for r in rows}


@dataclass
class Remaining:
    line: PurchaseOrderLine
    ordered: Decimal  # in the item's own unit
    received: Decimal
    left: Decimal
    left_in_unit: Decimal  # in the order line's unit (packs), rounded down to what can still be received whole

    @property
    def unit_label(self) -> str:
        if self.line.unit_name:
            return self.line.unit_name
        return self.line.item.unit if self.line.item_id else ""


def remaining(order) -> list[Remaining]:
    got = received_map(order)
    out = []
    for line in order.lines.select_related("item", "unit", "tax_code", "account", "cost_center"):
        ordered = line.base_quantity
        received = got.get(line.pk, Decimal(0))
        left = max(ordered - received, Decimal(0))
        out.append(Remaining(line, ordered, received, left, (left / line.factor).quantize(QTY)))
    return out


def check_and_refresh(order_ids) -> None:
    """Called after an invoice received against (or a cancelled invoice gave back to) these orders, inside its
    transaction: lock each order, refuse a line received beyond what was ordered, then set the status."""
    for order in PurchaseOrder.objects.select_for_update(of=("self",)).filter(pk__in=order_ids).order_by("pk"):
        rest = remaining(order)
        for r in rest:
            if r.received > r.ordered:
                raise PurchaseError(
                    _("«%(d)s»: المستلم أكتر من المطلوب في أمر الشراء (المطلوب %(q)s %(u)s).")
                    % {"d": r.line.description, "q": stock._n(r.line.quantity), "u": r.unit_label}
                )
        _set_status(order, rest)


def _set_status(order, rest) -> None:
    if order.status in (OrderStatus.CLOSED, OrderStatus.CANCELLED):
        return
    if all(r.left == 0 for r in rest):
        status = OrderStatus.RECEIVED
    elif any(r.received > 0 for r in rest):
        status = OrderStatus.PARTIAL
    else:
        status = OrderStatus.OPEN
    if status != order.status:
        order.status = status
        order.save(update_fields=["status", "updated_at"])


@transaction.atomic
def receive(
    order, *, by, date, quantities: dict, prices=None, expiry=None, lots=None, supplier_ref="", due_date=None,
    prices_include_vat=False, notes="", scan=None, warehouse=None,
):  # fmt: skip
    """Enter the supplier's invoice for what arrived. `quantities` = {order line pk: quantity in the line's unit};
    `prices` the same for prices (default: the order's price). Returns the purchase invoice."""
    order = PurchaseOrder.objects.select_for_update(of=("self",)).select_related("supplier").get(pk=order.pk)
    if not order.is_open:
        raise PurchaseError(_("أمر الشراء ده %(s)s.") % {"s": order.get_status_display()})
    prices, expiry, lots = prices or {}, expiry or {}, lots or {}
    store = warehouse or order.warehouse
    lines = []
    for r in remaining(order):
        line = r.line
        qty = _dec(_pick(quantities, line.pk) or 0, _("الكمية")).quantize(QTY)
        if qty == 0:
            continue
        if qty < 0 or (qty * line.factor).quantize(QTY) > r.left:
            raise PurchaseError(
                _("«%(d)s»: فاضل %(q)s %(u)s بس على الأمر.")
                % {"d": line.description, "q": stock._n(r.left_in_unit), "u": r.unit_label}
            )
        price = _pick(prices, line.pk)
        lines.append(
            LineIn(
                description=line.description, account=line.account, cost_center=line.cost_center, quantity=qty,
                unit_price=line.unit_price if price in (None, "") else price, tax_code=line.tax_code,
                item=line.item, warehouse=store if line.item_id else None, unit=line.unit,
                expiry_date=_pick(expiry, line.pk) or None, lot=_pick(lots, line.pk) or "", order_line=line,
            )
        )  # fmt: skip
    if not lines:
        raise PurchaseError(_("اكتب الكمية اللي وصلت في سطر واحد على الأقل."))
    notes = notes or _("استلام أمر الشراء %(n)s") % {"n": order.label}
    return create_invoice(
        order.organization, supplier=order.supplier, date=date, lines=lines, by=by, supplier_ref=supplier_ref,
        due_date=due_date, prices_include_vat=prices_include_vat, notes=notes, scan=scan,
    )  # fmt: skip


def _pick(d: dict, pk):
    return d.get(pk, d.get(str(pk)))


@transaction.atomic
def cancel_order(order, *, by, reason) -> PurchaseOrder:
    """Made by mistake: only while nothing was received against it."""
    order = PurchaseOrder.objects.select_for_update(of=("self",)).get(pk=order.pk)
    if order.status == OrderStatus.CANCELLED:
        return order
    if not (reason or "").strip():
        raise PurchaseError(_("اكتب سبب الإلغاء."))
    if any(received_map(order).values()):
        raise PurchaseError(_("فيه بضاعة اتستلمت على الأمر ده. اقفله بدل ما تلغيه."))
    return _end(order, OrderStatus.CANCELLED, by, reason)


@transaction.atomic
def close_order(order, *, by, reason) -> PurchaseOrder:
    """The rest will not come: what arrived stays, nothing more can be received."""
    order = PurchaseOrder.objects.select_for_update(of=("self",)).get(pk=order.pk)
    if not order.is_open:
        raise PurchaseError(_("أمر الشراء ده %(s)s.") % {"s": order.get_status_display()})
    if not (reason or "").strip():
        raise PurchaseError(_("اكتب سبب القفل."))
    return _end(order, OrderStatus.CLOSED, by, reason)


def _end(order, status, by, reason) -> PurchaseOrder:
    order.status, order.ended_by, order.ended_at = status, by, timezone.now()
    order.end_reason = reason.strip()[:200]
    order._history_user = by
    order.save(update_fields=["status", "ended_by", "ended_at", "end_reason", "updated_at"])
    return order


# --- helpers for the screens -------------------------------------------------------------------------------------


def order_totals(order) -> dict:
    """Expected value of the order (before tax and with it), from the typed prices. Display only."""
    net = vat = Decimal(0)
    for line in order.lines.all():
        value = line.value
        net += value
        if line.tax_code_id:
            vat += (value * line.tax_code.rate / 100).quantize(Decimal("0.01"))
    return {"net": net, "vat": vat, "total": net + vat}


def on_order(org) -> dict:
    """{item pk: base quantity still expected on open orders}."""
    out: dict = {}
    open_orders = PurchaseOrder.objects.filter(
        organization=org, status__in=[OrderStatus.OPEN, OrderStatus.PARTIAL]
    ).prefetch_related("lines")
    for order in open_orders:
        for r in remaining(order):
            if r.line.item_id and r.left > 0:
                out[r.line.item_id] = out.get(r.line.item_id, Decimal(0)) + r.left
    return out


def last_price(item):
    """(unit, price per that unit) of the last time the item was bought: the pack it came in, else its own unit."""
    line = (
        PurchaseLine.objects.filter(item=item, invoice__status=DocStatus.POSTED)
        .order_by("-invoice__date", "-id")
        .first()
    )
    if line is None:
        return None, None
    if line.pack_unit:
        unit = ItemUnit.objects.filter(item=item, name=line.pack_unit).first()
        if unit is not None and unit.factor == line.pack_factor:
            return unit, line.pack_price
    return None, line.unit_price


@dataclass
class Suggestion:
    item: StockItem
    held: Decimal
    expected: Decimal
    unit: object  # ItemUnit or None
    quantity: Decimal  # in `unit`
    price: Decimal


def suggest_from_low_stock(org) -> list[Suggestion]:
    """Items at or under their reorder level, less what is already on its way: enough to reach twice the reorder
    level, in the item's usual pack (whole packs, rounded up)."""
    expected = on_order(org)
    out = []
    for item in stock.low_stock(org):
        coming = expected.get(item.pk, Decimal(0))
        need = item.reorder_level * 2 - item.held - coming
        if need <= 0:
            continue
        last_unit, last = last_price(item)
        unit = stock.default_unit(item) or last_unit
        factor = unit.factor if unit else Decimal(1)
        qty = Decimal(max(1, math.ceil(need / factor)))
        if last is not None and last_unit is not None and unit is not None and last_unit.pk != unit.pk:
            last = (last / last_unit.factor * factor).quantize(Decimal("0.0001"))
        elif last is not None and last_unit is None and unit is not None:
            last = (last * factor).quantize(Decimal("0.0001"))
        elif last is not None and last_unit is not None and unit is None:
            last = (last / last_unit.factor).quantize(Decimal("0.0001"))
        out.append(Suggestion(item, item.held, coming, unit, qty, last or Decimal(0)))
    return out
