"""Fixed-assets screens: the register, an asset's card (schedule, disposal), and the monthly depreciation. Thin views:
`assets.services` does the work and posts to the books."""

from django.contrib import messages
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.accounts.permissions import require_perm
from apps.audit import services as audit
from apps.ledger import chart
from apps.ledger import services as ledger
from apps.ledger.export import Table, respond
from apps.ledger.models import CostCenter
from apps.ledger.views import _parse_date
from apps.purchasing.models import PurchaseLine, Supplier
from apps.treasury.models import Treasury

from . import services
from .models import AssetSettings, AssetStatus, DepreciationLine, DepreciationRun, DisposalKind, FixedAsset, RunStatus
from .services import AssetError

FIELDS = ("name", "account", "cost_center", "cost", "salvage_value", "useful_life_months", "acquired_on",
          "in_service_on", "location", "serial_number", "supplier", "notes", "opening_accumulated",
          "opening_through")  # fmt: skip


def _asset(request, pk):
    return get_object_or_404(
        FixedAsset.objects.for_org(request.organization).select_related(
            "account", "cost_center", "supplier", "purchase_line__invoice__fiscal_year", "disposal_treasury",
            "created_by",
        ),
        pk=pk,
    )  # fmt: skip


def _lists(org) -> dict:
    chart.ensure(org)
    return {
        "accounts": services.asset_accounts(org),
        "centers": list(CostCenter.objects.for_org(org).filter(is_active=True)),
        "suppliers": list(Supplier.objects.for_org(org).filter(is_active=True)),
    }


@require_perm("asset.view")
def asset_list(request):
    org = request.organization
    show = request.GET.get("status", "active")
    q = " ".join(request.GET.get("q", "").split())
    rows = FixedAsset.objects.for_org(org).select_related("account", "cost_center")
    if show in AssetStatus.values:
        rows = rows.filter(status=show)
    if q:
        rows = rows.filter(Q(name__icontains=q) | Q(serial_number__icontains=q) | Q(location__icontains=q))
    posted = services._posted_by_asset(org)
    rows = list(rows.order_by("number")[:500])
    for a in rows:
        a.acc = services.accumulated(a, posted.get(a.pk, 0))
        a.value = services.book_value(a, posted.get(a.pk, 0))
        a.month_amount = services.monthly(a) if a.status == AssetStatus.ACTIVE and a.value > a.salvage_value else 0
    table = Table(
        title=_("سجل الأصول الثابتة"),
        headers=[
            _("رقم"),
            _("الأصل"),
            _("النوع"),
            _("القسم"),
            _("المكان"),
            _("الرقم المسلسل"),
            _("بدأ يشتغل"),
            _("التكلفة"),
            _("الإهلاك المتراكم"),
            _("القيمة الدفترية"),
            _("الحالة"),
        ],
        rows=[
            [
                a.label,
                a.name,
                a.account.name_ar,
                a.cost_center.name_ar,
                a.location,
                a.serial_number,
                a.in_service_on.strftime("%d/%m/%Y"),
                a.cost,
                a.acc,
                a.value,
                a.get_status_display(),
            ]
            for a in rows
        ],
    )
    exported = respond(request, table, "fixed-assets")
    if exported is not None:
        return exported
    due = services.due_months(org)
    ctx = {
        "rows": rows, "show": show, "q": q, "totals": services.register_totals(org), "due": due,
        "unregistered": list(services.unregistered_lines(org)[:20]), "tab": "register",
    }  # fmt: skip
    return render(request, "assets/list.html", ctx)


def _form_values(post) -> dict:
    return {name: post.get(name, "").strip() for name in FIELDS}


@require_perm("asset.manage")
def asset_new(request):
    """An asset the clinic already had, or bought outside the purchases screens: it is put on the books against
    opening balances, with what was depreciated before."""
    org = request.organization
    lists = _lists(org)
    values, error = _form_values(request.POST), ""
    if request.method == "POST":
        by_pk = lambda rows: {str(r.pk): r for r in rows}  # noqa: E731
        try:
            in_service = _parse_date(values["in_service_on"], None)
            if in_service is None:
                raise AssetError(_("اكتب تاريخ بداية التشغيل."))
            asset = services.register(
                org, name=values["name"], account=by_pk(lists["accounts"]).get(values["account"]),
                cost_center=by_pk(lists["centers"]).get(values["cost_center"]), cost=values["cost"],
                salvage_value=values["salvage_value"], useful_life_months=values["useful_life_months"] or "0",
                acquired_on=_parse_date(values["acquired_on"], None), in_service_on=in_service,
                location=values["location"], serial_number=values["serial_number"],
                supplier=by_pk(lists["suppliers"]).get(values["supplier"]), notes=values["notes"],
                opening_accumulated=values["opening_accumulated"] or None,
                opening_through=_parse_date(values["opening_through"], None), by=request.user,
            )  # fmt: skip
        except AssetError as e:
            error = str(e)
        else:
            audit.log("asset.registered", request=request, target=asset, summary=str(asset))
            messages.success(request, _("الأصل %(a)s اتسجل.") % {"a": asset.label})
            return redirect("assets:asset", pk=asset.pk)
    ctx = {**lists, "values": values, "error": error, "today": ledger.today(), "tab": "register"}
    return render(request, "assets/new.html", ctx)


@require_perm("asset.manage")
def from_purchase(request, line_pk):
    """The assets one purchase-invoice line bought (the invoice already put their cost on the books)."""
    org = request.organization
    line = get_object_or_404(
        PurchaseLine.objects.for_org(org).select_related("invoice__supplier", "invoice__fiscal_year", "account"),
        pk=line_pk,
    )
    lists = _lists(org)
    if line.account not in lists["accounts"]:
        raise Http404
    values, error = {k: request.POST.get(k, "").strip() for k in request.POST}, ""
    if request.method == "POST":
        center = {str(c.pk): c for c in lists["centers"]}.get(values.get("cost_center", ""))
        try:
            in_service = _parse_date(values.get("in_service_on"), None)
            if in_service is None:
                raise AssetError(_("اكتب تاريخ بداية التشغيل."))
            made = services.register_from_purchase(
                line, count=values.get("count") or "1", name=values.get("name", ""), cost_center=center,
                useful_life_months=values.get("useful_life_months") or "0", in_service_on=in_service,
                salvage_value=values.get("salvage_value") or "0", location=values.get("location", ""),
                serial_numbers=[s.strip() for s in values.get("serials", "").split(",") if s.strip()],
                notes=values.get("notes", ""), by=request.user,
            )  # fmt: skip
        except AssetError as e:
            error = str(e)
        else:
            for asset in made:
                audit.log("asset.registered", request=request, target=asset, summary=str(asset))
            note = _("اتسجل %(n)s أصل من الفاتورة %(i)s.") % {"n": len(made), "i": line.invoice.label}
            messages.success(request, note)
            return redirect("assets:asset", pk=made[0].pk) if len(made) == 1 else redirect("assets:list")
    else:
        count = int(line.quantity) if line.quantity == int(line.quantity) and line.quantity <= 50 else 1
        values = {"name": line.description, "count": str(count), "in_service_on": line.invoice.date.isoformat()}
    ctx = {**lists, "line": line, "values": values, "error": error, "tab": "register"}
    return render(request, "assets/from_purchase.html", ctx)


def _asset_page(request, asset, error="", status=200):
    org = request.organization
    posted = services.posted_depreciation(asset)
    ctx = {
        "asset": asset,
        "accumulated": services.accumulated(asset, posted),
        "value": services.book_value(asset, posted),
        "monthly": services.monthly(asset),
        "schedule": services.schedule(asset) if asset.status != AssetStatus.CANCELLED else [],
        "runs": DepreciationLine.objects.filter(asset=asset).select_related("run").order_by("-run__month"),
        "treasuries": Treasury.objects.for_org(org).filter(is_active=True),
        "kinds": DisposalKind.choices,
        "can_cancel": asset.status == AssetStatus.ACTIVE
        and not DepreciationLine.objects.filter(asset=asset, run__status=RunStatus.POSTED).exists(),
        "error": error,
        "post": request.POST,
        "today": ledger.today(),
        "tab": "register",
    }
    return render(request, "assets/asset.html", ctx, status=status)


@require_perm("asset.view")
def asset_detail(request, pk):
    return _asset_page(request, _asset(request, pk))


@require_POST
@require_perm("asset.manage")
def asset_edit(request, pk):
    asset = _asset(request, pk)
    try:
        services.update_details(asset, by=request.user, **{k: request.POST.get(k, "") for k in
                                                           ("name", "location", "serial_number", "notes")})  # fmt: skip
    except AssetError as e:
        return _asset_page(request, asset, str(e))
    messages.success(request, _("اتحفظ."))
    return redirect("assets:asset", pk=asset.pk)


@require_POST
@require_perm("asset.manage")
def asset_dispose(request, pk):
    org = request.organization
    asset = _asset(request, pk)
    post = request.POST
    try:
        asset = services.dispose(
            asset, date=_parse_date(post.get("date"), None), kind=post.get("kind", ""), proceeds=post.get("proceeds"),
            treasury=Treasury.objects.for_org(org).filter(pk=post.get("treasury") or 0).first(),
            reason=post.get("reason", ""), by=request.user,
        )  # fmt: skip
    except AssetError as e:
        return _asset_page(request, asset, str(e))
    audit.log("asset.disposed", request=request, target=asset, summary=str(asset), kind=asset.disposal_kind)
    messages.success(request, _("اتسجل: %(k)s %(a)s.") % {"k": asset.get_disposal_kind_display(), "a": asset.label})
    return redirect("assets:asset", pk=asset.pk)


@require_POST
@require_perm("asset.manage")
def asset_undo_disposal(request, pk):
    asset = _asset(request, pk)
    try:
        services.undo_disposal(asset, by=request.user)
    except AssetError as e:
        return _asset_page(request, asset, str(e))
    audit.log("asset.disposal_undone", request=request, target=asset, summary=str(asset))
    messages.success(request, _("الأصل رجع في الخدمة."))
    return redirect("assets:asset", pk=asset.pk)


@require_POST
@require_perm("asset.manage")
def asset_cancel(request, pk):
    asset = _asset(request, pk)
    try:
        services.cancel(asset, by=request.user, reason=request.POST.get("reason", ""))
    except AssetError as e:
        return _asset_page(request, asset, str(e))
    audit.log("asset.cancelled", request=request, target=asset, summary=str(asset))
    messages.success(request, _("الأصل اتلغى."))
    return redirect("assets:asset", pk=asset.pk)


# --- depreciation ----------------------------------------------------------------------------------------------------


@require_perm("asset.view")
def runs(request):
    org = request.organization
    due = services.due_months(org)
    preview = services.preview(org, due[0]) if due else []
    ctx = {
        "due": due,
        "preview": preview,
        "preview_total": sum((amount for _a, amount in preview), 0),
        "history": DepreciationRun.objects.for_org(org).select_related("created_by", "reversed_by")[:120],
        "settings": AssetSettings.for_org(org),
        "last": services.last_run(org),
        "tab": "runs",
    }
    return render(request, "assets/runs.html", ctx)


@require_POST
@require_perm("asset.manage")
def run_post(request):
    org = request.organization
    try:
        if request.POST.get("month") == "all":
            made = services.run_due(org, by=request.user)
        else:
            month = _parse_date(request.POST.get("month"), None)
            if month is None:
                raise AssetError(_("اختار الشهر."))
            made = [services.run_month(org, month, by=request.user)]
    except AssetError as e:
        messages.error(request, str(e))
        return redirect("assets:runs")
    for run in made:
        audit.log("asset.depreciation", request=request, target=run, summary=f"{run.label} {run.total}")
    messages.success(request, _("اترحّل إهلاك %(m)s.") % {"m": "، ".join(r.label for r in made)})
    return redirect("assets:runs")


@require_perm("asset.view")
def run_detail(request, pk):
    run = get_object_or_404(DepreciationRun.objects.for_org(request.organization), pk=pk)
    lines = run.lines.select_related("asset__cost_center", "asset__account").order_by("asset__number")
    ctx = {
        "run": run, "lines": lines, "entry": ledger.entry_for(run), "reversal": ledger.entry_for(run, "cancel"),
        "is_latest": run == services.last_run(request.organization), "tab": "runs",
    }  # fmt: skip
    return render(request, "assets/run.html", ctx)


@require_POST
@require_perm("asset.manage")
def run_reverse(request, pk):
    run = get_object_or_404(DepreciationRun.objects.for_org(request.organization), pk=pk)
    try:
        services.reverse_run(run, by=request.user)
    except AssetError as e:
        messages.error(request, str(e))
        return redirect("assets:run", pk=run.pk)
    audit.log("asset.depreciation_reversed", request=request, target=run, summary=run.label)
    messages.success(request, _("إهلاك %(m)s اتعكس.") % {"m": run.label})
    return redirect("assets:runs")


@require_POST
@require_perm("asset.manage")
def run_settings(request):
    settings = AssetSettings.for_org(request.organization)
    settings.auto_depreciate = request.POST.get("auto_depreciate") == "1"
    settings._history_user = request.user
    settings.save()
    audit.log("asset.settings", request=request, summary=f"auto={settings.auto_depreciate}")
    messages.success(request, _("اتحفظ."))
    return redirect("assets:runs")
