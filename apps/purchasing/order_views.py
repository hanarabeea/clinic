"""Purchase-order screens: ask a supplier for goods, receive them with the supplier's invoice, close what will not
come. Thin views: purchasing.orders does the work."""

from decimal import Decimal

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.accounts.permissions import require_perm
from apps.audit import services as audit
from apps.inventory import services as stock
from apps.inventory.models import ItemUnit, StockItem, Warehouse
from apps.ledger import chart
from apps.ledger import services as ledger
from apps.ledger.models import Account, CostCenter
from apps.ledger.views import _parse_date
from apps.treasury.models import Treasury

from . import orders, services
from .models import OrderStatus, PurchaseInvoice, PurchaseOrder, Supplier, TaxCode, TaxKind

COLUMNS = ("item", "unit", "description", "account", "cost_center", "quantity", "unit_price", "tax_code")


def _order(request, pk):
    return get_object_or_404(
        PurchaseOrder.objects.for_org(request.organization).select_related(
            "supplier", "fiscal_year", "warehouse", "created_by", "ended_by"
        ),
        pk=pk,
    )


@require_perm("purchase.view")
def order_list(request):
    org = request.organization
    show = request.GET.get("status", "open")
    rows = (
        PurchaseOrder.objects.for_org(org).select_related("supplier", "fiscal_year").prefetch_related("lines__tax_code")
    )
    if show == "open":
        rows = rows.filter(status__in=[OrderStatus.OPEN, OrderStatus.PARTIAL])
    rows = list(rows[:300])
    for r in rows:
        r.totals = orders.order_totals(r)
    ctx = {"rows": rows, "show": show, "tab": "orders"}
    return render(request, "purchasing/orders.html", ctx)


def _form_lists(org) -> dict:
    services.ensure_defaults(org)
    chart.ensure(org)
    stock.ensure_defaults(org)
    treasury_accounts = Treasury.objects.for_org(org).values("account_id")
    items = list(StockItem.objects.for_org(org).filter(is_active=True))
    return {
        "accounts": list(
            Account.objects.for_org(org)
            .filter(is_group=False, is_active=True)
            .exclude(pk__in=treasury_accounts)
            .exclude(system_key__in=chart.CONTROL_KEYS)
            .order_by("code")
        ),
        "centers": list(CostCenter.objects.for_org(org).filter(is_active=True)),
        "taxes": list(TaxCode.objects.for_org(org).filter(kind=TaxKind.VAT, is_active=True)),
        "stock_items": items,
        "units": list(ItemUnit.objects.for_org(org).filter(is_active=True, item__in=items).select_related("item")),
        "stores": list(Warehouse.objects.for_org(org).filter(is_active=True)),
    }


def _typed(post) -> list[dict]:
    columns = [post.getlist(n) for n in COLUMNS]
    return [dict(zip(COLUMNS, values, strict=True)) for values in zip(*columns, strict=False)]


def _n(value) -> str:
    return f"{Decimal(value).normalize():f}" if value not in (None, "") else ""


@require_perm("purchase.order")
def order_new(request):
    """A new order. `?suggest=1` fills it with what is at its reorder level (less what is already on its way),
    `?item=<pk>` with one item."""
    org = request.organization
    lists = _form_lists(org)
    by_pk = lambda rows: {str(r.pk): r for r in rows}  # noqa: E731
    suppliers = Supplier.objects.for_org(org).filter(is_active=True)
    post, error = request.POST, ""
    if request.method == "POST":
        accounts, centers, taxes = by_pk(lists["accounts"]), by_pk(lists["centers"]), by_pk(lists["taxes"])
        items, units = by_pk(lists["stock_items"]), by_pk(lists["units"])
        lines = [
            orders.OrderLineIn(
                item=items.get(row["item"]), unit=units.get(row["unit"]), description=row["description"],
                account=accounts.get(row["account"]), cost_center=centers.get(row["cost_center"]),
                quantity=row["quantity"], unit_price=row["unit_price"], tax_code=taxes.get(row["tax_code"]),
            )
            for row in _typed(post)
            if row["item"] or row["description"].strip()
        ]  # fmt: skip
        try:
            order = orders.create_order(
                org, supplier=suppliers.filter(pk=post.get("supplier") or 0).first(),
                date=_parse_date(post.get("date"), None), expected_date=_parse_date(post.get("expected_date"), None),
                warehouse=by_pk(lists["stores"]).get(post.get("warehouse", "")), lines=lines, by=request.user,
                notes=post.get("notes", ""),
            )  # fmt: skip
        except services.PurchaseError as e:
            error = str(e)
        else:
            audit.log("purchase.order", request=request, target=order, summary=order.label)
            messages.success(request, _("أمر الشراء %(o)s اتعمل.") % {"o": order.label})
            return redirect("purchasing:order", pk=order.pk)
        rows = _typed(post)
    else:
        rows = []
        if request.GET.get("suggest"):
            for s in orders.suggest_from_low_stock(org):
                rows.append({
                    "item": str(s.item.pk), "unit": str(s.unit.pk) if s.unit else "", "quantity": _n(s.quantity),
                    "unit_price": _n(s.price) if s.price else "", "note": _("عندك %(h)s، جاي %(c)s")
                    % {"h": stock.describe(s.item, s.held), "c": stock.describe(s.item, s.expected)},
                })  # fmt: skip
            if not rows:
                messages.info(request, _("مفيش أصناف محتاجة طلب (أو اللي ناقص جاي على أوامر مفتوحة)."))
        elif request.GET.get("item", "").isdigit():
            item = get_object_or_404(StockItem.objects.for_org(org), pk=request.GET["item"])
            unit = stock.default_unit(item)
            rows.append({"item": str(item.pk), "unit": str(unit.pk) if unit else "", "quantity": "1"})
    blank = dict.fromkeys(COLUMNS, "")
    rows = [{**blank, **r} for r in rows]
    while len(rows) < 3:
        rows.append({**blank, "quantity": "1"})
    ctx = {
        **lists, "suppliers": suppliers, "rows": rows, "error": error, "post": post, "today": ledger.today(),
        "chosen": post.get("supplier") or request.GET.get("supplier", ""), "tab": "orders",
    }  # fmt: skip
    return render(request, "purchasing/order_new.html", ctx)


def _received_invoices(order):
    return (
        PurchaseInvoice.objects.filter(lines__order_line__order=order)
        .distinct()
        .select_related("fiscal_year")
        .order_by("date", "id")
    )


@require_perm("purchase.view")
def order_detail(request, pk):
    order = _order(request, pk)
    rest = orders.remaining(order)
    ctx = {
        "order": order,
        "rest": rest,
        "totals": orders.order_totals(order),
        "invoices": _received_invoices(order),
        "can_cancel": order.status != OrderStatus.CANCELLED and not any(r.received for r in rest),
        "tab": "orders",
    }
    return render(request, "purchasing/order.html", ctx)


@require_perm("purchase.manage")
def order_receive(request, pk):
    """Enter the supplier's invoice for what arrived: each line starts at what is still expected and the order's
    price; the invoice is posted and the goods go on the shelves like any purchase invoice."""
    order = _order(request, pk)
    if not order.is_open:
        messages.error(request, _("أمر الشراء ده %(s)s.") % {"s": order.get_status_display()})
        return redirect("purchasing:order", pk=order.pk)
    org = request.organization
    rest = [r for r in orders.remaining(order) if r.left > 0]
    stores = list(Warehouse.objects.for_org(org).filter(is_active=True))
    post, error = request.POST, ""
    if request.method == "POST":
        pick = lambda prefix: {k[len(prefix) :]: v for k, v in post.items() if k.startswith(prefix)}  # noqa: E731
        expiry = {k: _parse_date(v, None) for k, v in pick("expiry_").items()}
        store = next((s for s in stores if str(s.pk) == post.get("warehouse")), None)
        try:
            with transaction.atomic():
                invoice = orders.receive(
                    order, by=request.user, date=_parse_date(post.get("date"), None), quantities=pick("qty_"),
                    prices=pick("price_"), expiry=expiry, lots=pick("lot_"), supplier_ref=post.get("supplier_ref", ""),
                    due_date=_parse_date(post.get("due_date"), None), warehouse=store,
                    prices_include_vat=post.get("prices_include_vat") == "on", scan=request.FILES.get("scan"),
                )  # fmt: skip
        except services.PurchaseError as e:
            error = str(e)
        except IntegrityError:
            error = _("فاتورة المورد دي متسجلة قبل كده.")
        else:
            audit.log("purchase.order_received", request=request, target=order, summary=invoice.label)
            messages.success(request, _("%(i)s اتسجلت واترحّلت، والأصناف دخلت المخزن.") % {"i": invoice.label})
            return redirect("purchasing:order", pk=order.pk)
    for r in rest:
        key = str(r.line.pk)
        r.qty = post.get(f"qty_{key}", _n(r.left_in_unit)) if post else _n(r.left_in_unit)
        r.price = post.get(f"price_{key}", _n(r.line.unit_price)) if post else _n(r.line.unit_price)
        r.expiry = post.get(f"expiry_{key}", "")
        r.lot = post.get(f"lot_{key}", "")
    ctx = {
        "order": order, "rest": rest, "stores": stores, "error": error, "post": post, "today": ledger.today(),
        "has_items": any(r.line.item_id for r in rest), "tab": "orders",
    }  # fmt: skip
    return render(request, "purchasing/order_receive.html", ctx)


@require_POST
@require_perm("purchase.order")
def order_close(request, pk):
    order = _order(request, pk)
    try:
        orders.close_order(order, by=request.user, reason=request.POST.get("reason", ""))
    except services.PurchaseError as e:
        messages.error(request, str(e))
    else:
        audit.log("purchase.order_closed", request=request, target=order, summary=order.label)
        messages.success(request, _("أمر الشراء %(o)s اتقفل.") % {"o": order.label})
    return redirect("purchasing:order", pk=order.pk)


@require_POST
@require_perm("purchase.order")
def order_cancel(request, pk):
    order = _order(request, pk)
    try:
        orders.cancel_order(order, by=request.user, reason=request.POST.get("reason", ""))
    except services.PurchaseError as e:
        messages.error(request, str(e))
    else:
        audit.log("purchase.order_cancelled", request=request, target=order, summary=order.label)
        messages.success(request, _("أمر الشراء %(o)s اتلغى.") % {"o": order.label})
    return redirect("purchasing:order", pk=order.pk)


@require_perm("purchase.view")
def order_pdf(request, pk):
    """The order as it goes to the supplier: items, packs, quantities and the prices agreed, no internal accounts."""
    from apps.documents.pdf import font_css, logo_uri, render_pdf

    order = _order(request, pk)
    org_settings = getattr(request.organization, "settings", None)
    ctx = {
        "order": order, "lines": order.lines.select_related("item", "tax_code"), "totals": orders.order_totals(order),
        "org": request.organization, "settings": org_settings, "font_css": font_css(),
        "logo_uri": logo_uri(org_settings),
        "show_prices": request.GET.get("prices") != "0",
    }  # fmt: skip
    html = render_to_string("pdf/purchase_order.html", ctx)
    resp = HttpResponse(render_pdf(html, format="A4", print_background=True), content_type="application/pdf")
    resp["Content-Disposition"] = f'inline; filename="{order.label}.pdf"'
    return resp
