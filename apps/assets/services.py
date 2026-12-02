"""Fixed assets: the only way in. Views stay thin; every amount reaches the books through `ledger.services.post`.

Depreciation is straight-line by month, a full month from the month the asset went into service. The amount of a month
is never stored as a plan: it is what the asset *should* have accumulated by the end of that month less what it has
accumulated, so a month posted late, reversed, or an asset registered after its first months simply catches up, and
the last month always lands exactly on cost less salvage.

    opening (asset the clinic had)  Dr asset cost account      Cr accumulated depreciation (what was before)
                                                               Cr opening balances (the rest)
    bought on a purchase invoice    nothing: the invoice already debited the asset account
    month's depreciation            Dr depreciation [department]  Cr accumulated depreciation
    disposal                        Dr accumulated (all of it)  Dr treasury (proceeds)
                                    Cr asset cost account       Cr / Dr gain (loss) on disposal [department]
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.ledger import chart
from apps.ledger import services as ledger
from apps.ledger.models import Account
from apps.ledger.money import ZERO, allocate, money
from apps.ledger.services import credit, debit

from .models import (
    AssetSettings,
    AssetStatus,
    DepreciationLine,
    DepreciationRun,
    DisposalKind,
    FixedAsset,
    RunStatus,
)


class AssetError(Exception):
    """Refused. The message is written for the person at the screen."""


# --- months --------------------------------------------------------------------------------------------------------


def month_start(day: date) -> date:
    return day.replace(day=1)


def month_end(day: date) -> date:
    nxt = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
    return nxt - timedelta(days=1)


def add_months(day: date, n: int) -> date:
    index = day.year * 12 + day.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)


def months_through(first: date, month: date) -> int:
    """How many months from `first`'s month to `month`'s month, both counted (same month = 1, before = 0 or less)."""
    return (month.year - first.year) * 12 + month.month - first.month + 1


# --- reading an asset ----------------------------------------------------------------------------------------------


def _opening_months(asset) -> int:
    if not asset.opening_through:
        return 0
    return max(months_through(asset.in_service_on, asset.opening_through), 0)


def target(asset, n: int) -> Decimal:
    """What the asset should have accumulated after `n` months of service (n counts the first month as 1)."""
    total, life = asset.depreciable, asset.useful_life_months
    done, before = _opening_months(asset), asset.opening_accumulated
    if n <= 0:
        return ZERO
    if n <= done:  # before the program: the opening figure spread evenly over its months (for reading only)
        return before if n == done else money(before * n / done)
    if life <= done:
        return total
    n = min(n, life)
    return before + money((total - before) * (n - done) / (life - done))


def posted_depreciation(asset) -> Decimal:
    rows = DepreciationLine.objects.filter(asset=asset, run__status=RunStatus.POSTED)
    return rows.aggregate(s=Sum("amount"))["s"] or ZERO


def accumulated(asset, posted=None) -> Decimal:
    """What the books hold against this asset now (zero once it left: its disposal took it all out)."""
    if asset.status != AssetStatus.ACTIVE:
        return ZERO
    return asset.opening_accumulated + (posted_depreciation(asset) if posted is None else posted)


def book_value(asset, posted=None) -> Decimal:
    if asset.status != AssetStatus.ACTIVE:
        return ZERO
    return asset.cost - accumulated(asset, posted)


def due_for(asset, month: date, posted=None) -> Decimal:
    """The depreciation `month` should post for this asset (zero when it is not in service yet or fully done)."""
    if asset.status != AssetStatus.ACTIVE:
        return ZERO
    have = accumulated(asset, posted)
    return max(target(asset, months_through(asset.in_service_on, month)) - have, ZERO)


def monthly(asset) -> Decimal:
    """The usual month's amount (for the list): what is left spread over the months left."""
    done = _opening_months(asset)
    if asset.useful_life_months <= done:
        return ZERO
    return money((asset.depreciable - asset.opening_accumulated) / (asset.useful_life_months - done))


@dataclass
class Month:
    month: date
    amount: Decimal
    accumulated: Decimal
    book_value: Decimal
    posted: bool


def schedule(asset) -> list[Month]:
    """Month by month from the first month of service to the last, as planned; `posted` = reached by a posted month
    (or before the program, in the opening figure)."""
    first = month_start(asset.in_service_on)
    # posting is cumulative: a month posted late caught up the months before it, so they count as posted too
    reached_month = (
        DepreciationLine.objects.filter(asset=asset, run__status=RunStatus.POSTED).order_by("-run__month")
        .values_list("run__month", flat=True).first()
    )  # fmt: skip
    opening = _opening_months(asset)
    rows, previous = [], ZERO
    for n in range(1, asset.useful_life_months + 1):
        month = add_months(first, n - 1)
        reached = target(asset, n)
        posted = n <= opening or (reached_month is not None and month <= reached_month)
        rows.append(Month(month, reached - previous, reached, asset.cost - reached, posted))
        previous = reached
    return rows


def asset_accounts(org) -> list:
    """The leaf accounts an asset can be: every active account under the group of "fixed assets at cost" (the clinic
    may have added its own there, e.g. vehicles)."""
    group = chart.account(org, "fixed_medical_equipment").parent
    return list(
        Account.objects.filter(organization=org, is_group=False, is_active=True, code__startswith=group.code)
        .exclude(code=group.code)
        .order_by("code")
    )


# --- registering ---------------------------------------------------------------------------------------------------


def _lock(org) -> AssetSettings:
    AssetSettings.for_org(org)
    return AssetSettings.objects.select_for_update().get(organization=org)


def _dec(value, what) -> Decimal:
    try:
        value = Decimal(str(value if value not in (None, "") else "0").replace(",", ""))
    except (ArithmeticError, ValueError) as e:
        raise AssetError(_("%(w)s لازم يتكتب بالأرقام.") % {"w": what}) from e
    if not value.is_finite():
        raise AssetError(_("%(w)s لازم يتكتب بالأرقام.") % {"w": what})
    return value


def _check(org, *, name, account, cost_center, cost, salvage, life, acquired_on, in_service_on):
    if not name:
        raise AssetError(_("اكتب اسم الأصل."))
    if account is None or account.organization_id != org.pk or account not in asset_accounts(org):
        raise AssetError(_("اختار نوع الأصل (حساب من الأصول الثابتة)."))
    if cost_center is None or cost_center.organization_id != org.pk or not cost_center.is_active:
        raise AssetError(_("اختار القسم اللي الأصل شغال فيه (إهلاكه بيتحمّل عليه)."))
    if cost <= 0:
        raise AssetError(_("التكلفة لازم تكون أكبر من صفر."))
    if salvage < 0 or salvage >= cost:
        raise AssetError(_("قيمة الخردة لازم تكون أقل من التكلفة."))
    if life < 1 or life > 600:
        raise AssetError(_("العمر لازم يكون من شهر لـ 600 شهر (50 سنة)."))
    if acquired_on is None or in_service_on is None:
        raise AssetError(_("اكتب تاريخ الشراء وتاريخ بداية التشغيل."))
    if in_service_on < acquired_on:
        raise AssetError(_("تاريخ التشغيل قبل تاريخ الشراء."))


def _next_number(settings) -> int:
    settings.last_number += 1
    settings.save(update_fields=["last_number", "updated_at"])
    return settings.last_number


@transaction.atomic
def register(
    org, *, name, account, cost_center, cost, useful_life_months, in_service_on, by, acquired_on=None,
    salvage_value=0, location="", serial_number="", supplier=None, notes="", opening_accumulated=None,
    opening_through=None,
) -> FixedAsset:  # fmt: skip
    """An asset the clinic already had (or bought outside the purchases screens): its cost goes on the books against
    opening balances, with what was depreciated before. When it went into service before this month and no opening
    figure is given, the opening is what the straight line says up to the end of last month."""
    settings = _lock(org)
    name = " ".join((name or "").split())[:150]
    cost = money(_dec(cost, _("التكلفة")))
    salvage = money(_dec(salvage_value, _("قيمة الخردة")))
    life = int(_dec(useful_life_months, _("العمر")))
    acquired_on = acquired_on or in_service_on
    _check(org, name=name, account=account, cost_center=cost_center, cost=cost, salvage=salvage, life=life,
           acquired_on=acquired_on, in_service_on=in_service_on)  # fmt: skip
    asset = FixedAsset(
        organization=org, name=name, account=account, cost_center=cost_center, cost=cost, salvage_value=salvage,
        useful_life_months=life, acquired_on=acquired_on, in_service_on=in_service_on, location=location[:100],
        serial_number=serial_number[:80], supplier=supplier, notes=notes[:300], created_by=by,
    )  # fmt: skip
    this_month = month_start(ledger.today())
    if opening_through is None and month_start(in_service_on) < this_month:
        opening_through = this_month - timedelta(days=1)
    if opening_through is not None:
        if month_start(opening_through) < month_start(in_service_on):
            raise AssetError(_("الإهلاك المتراكم لازم يكون لحد شهر بعد بداية التشغيل."))
        if month_start(opening_through) >= this_month:
            raise AssetError(_("الإهلاك المتراكم يتكتب لحد آخر شهر خلص، مش الشهر ده."))
        asset.opening_through, asset.opening_accumulated = None, ZERO  # the plain straight line, from the start
        planned = target(asset, months_through(in_service_on, opening_through))
        asset.opening_through = month_end(opening_through)
        given = planned if opening_accumulated in (None, "") else money(_dec(opening_accumulated, _("الإهلاك")))
        if given < 0 or given > asset.depreciable:
            raise AssetError(_("الإهلاك المتراكم لازم يكون بين صفر والتكلفة ناقص الخردة."))
        if _opening_months(asset) >= life and given != asset.depreciable:
            raise AssetError(_("الأصل خلص عمره: الإهلاك المتراكم لازم يساوي التكلفة ناقص الخردة."))
        asset.opening_accumulated = given
    asset.number = _next_number(settings)
    asset._history_user = by
    asset.save()
    lines = [debit(account, cost)]
    if asset.opening_accumulated:
        lines.append(credit("accumulated_depreciation", asset.opening_accumulated))
    if cost - asset.opening_accumulated:
        lines.append(credit("opening_balances", cost - asset.opening_accumulated))
    try:
        ledger.post(org, date=ledger.today(), memo=_("أصل ثابت %(a)s: رصيد افتتاحي") % {"a": asset},
                    lines=lines, source=asset, event="opening", by=by)  # fmt: skip
    except ledger.LedgerError as e:
        raise AssetError(str(e)) from e
    return asset


def unregistered_lines(org):
    """Purchase-invoice lines on an asset account that are not (yet) in the register."""
    from apps.purchasing.models import DocStatus, PurchaseLine

    return (
        PurchaseLine.objects.filter(organization=org, invoice__status=DocStatus.POSTED, account__in=asset_accounts(org))
        .exclude(assets__status__in=[AssetStatus.ACTIVE, AssetStatus.DISPOSED])
        .select_related("invoice__supplier", "invoice__fiscal_year", "account")
        .order_by("invoice__date", "id")
    )


@transaction.atomic
def register_from_purchase(
    line, *, count=1, name="", cost_center, useful_life_months, in_service_on, by, salvage_value=0, location="",
    serial_numbers=(), notes="",
) -> list[FixedAsset]:  # fmt: skip
    """The assets a purchase-invoice line bought (3 beds on one line = 3 assets, the line's cost shared to the
    piaster). Nothing is posted: the invoice already put the cost on the asset account."""
    org = line.organization
    settings = _lock(org)
    from apps.purchasing.models import DocStatus, PurchaseLine

    line = PurchaseLine.objects.select_related("invoice", "account").get(pk=line.pk)
    if line.invoice.status != DocStatus.POSTED:
        raise AssetError(_("فاتورة المشتريات دي ملغية."))
    if line.assets.filter(status__in=[AssetStatus.ACTIVE, AssetStatus.DISPOSED]).exists():
        raise AssetError(_("السطر ده متسجل كأصل قبل كده."))
    if line.returned.exists():
        raise AssetError(_("السطر ده عليه مرتجع: سجّل الأصل بنفسك بالتكلفة الصح."))
    count = int(_dec(count, _("العدد")))
    if count < 1 or count > 50:
        raise AssetError(_("العدد لازم يكون من 1 لـ 50."))
    total = line.cost
    costs = allocate(total, [1] * count)
    salvage = money(_dec(salvage_value, _("قيمة الخردة")))
    life = int(_dec(useful_life_months, _("العمر")))
    name = " ".join((name or line.description).split())[:140]
    serials = list(serial_numbers or [])
    made = []
    for i, cost in enumerate(costs, start=1):
        _check(org, name=name, account=line.account, cost_center=cost_center, cost=cost, salvage=salvage, life=life,
               acquired_on=line.invoice.date, in_service_on=in_service_on)  # fmt: skip
        asset = FixedAsset(
            organization=org, number=_next_number(settings), name=f"{name} {i}" if count > 1 else name,
            account=line.account, cost_center=cost_center, cost=cost, salvage_value=salvage,
            useful_life_months=life, acquired_on=line.invoice.date, in_service_on=in_service_on,
            location=location[:100], serial_number=(serials[i - 1] if i <= len(serials) else "")[:80],
            supplier=line.invoice.supplier, purchase_line=line, notes=notes[:300], created_by=by,
        )  # fmt: skip
        asset._history_user = by
        asset.save()
        made.append(asset)
    return made


@transaction.atomic
def update_details(asset, *, by, **fields) -> FixedAsset:
    """Name, place, serial number, notes: anything that does not change an amount on the books."""
    asset = FixedAsset.objects.select_for_update().get(pk=asset.pk)
    allowed = {"name", "location", "serial_number", "notes"}
    for key, value in fields.items():
        if key not in allowed:
            raise AssetError(_("الحقل ده مينفعش يتعدّل."))
        setattr(asset, key, " ".join((value or "").split()))
    if not asset.name:
        raise AssetError(_("اكتب اسم الأصل."))
    asset._history_user = by
    asset.save()
    return asset


@transaction.atomic
def cancel(asset, *, by, reason) -> FixedAsset:
    """Registered by mistake, before any month was depreciated: its opening entry (if any) is reversed and a
    purchase line it came from can be registered again."""
    _lock(asset.organization)
    asset = FixedAsset.objects.select_for_update().get(pk=asset.pk)
    if asset.status != AssetStatus.ACTIVE:
        raise AssetError(_("الأصل ده %(s)s.") % {"s": asset.get_status_display()})
    if not (reason or "").strip():
        raise AssetError(_("اكتب سبب الإلغاء."))
    if DepreciationLine.objects.filter(asset=asset, run__status=RunStatus.POSTED).exists():
        raise AssetError(_("اترحّل عليه إهلاك. اعكس شهور الإهلاك الأول، أو سجّله كأصل اتكهّن."))
    entry = ledger.entry_for(asset, "opening")
    if entry is not None:
        try:
            ledger.reverse(entry, by=by, memo=_("إلغاء أصل %(a)s") % {"a": asset}, source=asset, event="cancel")
        except ledger.LedgerError as e:
            raise AssetError(str(e)) from e
    asset.status, asset.cancel_reason = AssetStatus.CANCELLED, reason.strip()[:200]
    asset._history_user = by
    asset.save(update_fields=["status", "cancel_reason", "updated_at"])
    return asset


# --- the monthly run -----------------------------------------------------------------------------------------------


def _active(org):
    return FixedAsset.objects.filter(organization=org, status=AssetStatus.ACTIVE).select_related("cost_center")


def _posted_by_asset(org) -> dict:
    rows = (
        DepreciationLine.objects.filter(organization=org, run__status=RunStatus.POSTED)
        .values("asset")
        .annotate(s=Sum("amount"))
    )
    return {r["asset"]: r["s"] for r in rows}


def last_run(org) -> DepreciationRun | None:
    return DepreciationRun.objects.filter(organization=org, status=RunStatus.POSTED).order_by("-month").first()


def preview(org, month: date) -> list[tuple[FixedAsset, Decimal]]:
    """What posting `month` would post, asset by asset (only those with something to post)."""
    posted = _posted_by_asset(org)
    out = []
    for asset in _active(org):
        amount = due_for(asset, month, posted.get(asset.pk, ZERO))
        if amount > 0:
            out.append((asset, amount))
    return out


def due_months(org, today=None) -> list[date]:
    """The finished months still to post, oldest first: from the month after the last one posted (or the first
    month any asset in service needs) to last month. A month with nothing to post is not listed."""
    today = today or ledger.today()
    last_done = month_start(today) if today == month_end(today) else add_months(month_start(today), -1)
    run = last_run(org)
    if run is not None:
        start = add_months(run.month, 1)
    else:
        firsts = []
        for asset in _active(org):
            first = month_start(asset.in_service_on)
            if asset.opening_through:
                first = add_months(month_start(asset.opening_through), 1)
            firsts.append(first)
        if not firsts:
            return []
        start = min(firsts)
    months, month = [], start
    while month <= last_done and len(months) < 240:
        if preview(org, month):
            months.append(month)
        month = add_months(month, 1)
    return months


@transaction.atomic
def run_month(org, month: date, *, by=None, automatic=False) -> DepreciationRun:
    """Post one finished month: Dr depreciation per department / Cr accumulated depreciation, dated its last day."""
    _lock(org)
    month = month_start(month)
    if month_end(month) > ledger.today():
        raise AssetError(_("الشهر ده لسه ما خلصش."))
    run = last_run(org)
    if run is not None and run.month >= month:
        raise AssetError(_("اترحّل إهلاك %(m)s قبل كده. الإهلاك بيترحّل شهر ورا شهر.") % {"m": run.label})
    rows = preview(org, month)
    if not rows:
        raise AssetError(_("مفيش إهلاك على الشهر ده."))
    total = sum((amount for _a, amount in rows), ZERO)
    run = DepreciationRun.objects.create(organization=org, month=month, total=total, created_by=by, automatic=automatic)
    DepreciationLine.objects.bulk_create(
        DepreciationLine(organization=org, run=run, asset=asset, amount=amount) for asset, amount in rows
    )
    by_center: dict = {}
    for asset, amount in rows:
        by_center[asset.cost_center] = by_center.get(asset.cost_center, ZERO) + amount
    lines = [debit("depreciation", amount, cost_center=center) for center, amount in by_center.items()]
    lines.append(credit("accumulated_depreciation", total))
    try:
        ledger.post(org, date=month_end(month), memo=_("إهلاك الأصول الثابتة عن %(m)s") % {"m": f"{month:%m/%Y}"},
                    lines=lines, source=run, by=by)  # fmt: skip
    except ledger.LedgerError as e:
        raise AssetError(str(e)) from e
    return run


def run_due(org, *, by=None, today=None, automatic=False) -> list[DepreciationRun]:
    """Every finished month still to post, in order; stops at the first one the books refuse (a closed month)."""
    made = []
    for month in due_months(org, today):
        made.append(run_month(org, month, by=by, automatic=automatic))
    return made


@transaction.atomic
def reverse_run(run, *, by) -> DepreciationRun:
    """The latest posted month only (later months were worked out on top of it). Its entry is reversed on the same
    date; posting the month again recomputes it."""
    _lock(run.organization)
    run = DepreciationRun.objects.select_for_update().get(pk=run.pk)
    if run.status != RunStatus.POSTED:
        raise AssetError(_("الشهر ده اتعكس قبل كده."))
    latest = last_run(run.organization)
    if latest.pk != run.pk:
        raise AssetError(_("اعكس الشهور اللي بعده الأول (آخر شهر هو %(m)s).") % {"m": latest.label})
    if DepreciationLine.objects.filter(run=run).exclude(asset__status=AssetStatus.ACTIVE).exists():
        raise AssetError(_("فيه أصل في الشهر ده اتباع أو اتكهّن بعده. رجّع البيع الأول."))
    entry = ledger.entry_for(run)
    try:
        ledger.reverse(entry, by=by, date=month_end(run.month), source=run, event="cancel",
                       memo=_("عكس %(r)s") % {"r": run.label})  # fmt: skip
    except ledger.LedgerError as e:
        raise AssetError(str(e)) from e
    run.status, run.reversed_by, run.reversed_at = RunStatus.REVERSED, by, timezone.now()
    run.save(update_fields=["status", "reversed_by", "reversed_at", "updated_at"])
    return run


def run_all(today=None) -> int:
    """Scheduler job: every clinic that leaves it to the program gets its finished months posted. A month the books
    refuse (closed) is left for the accountant: the screen shows it as waiting."""
    import logging

    from apps.organizations.models import Organization

    log = logging.getLogger(__name__)
    posted = 0
    on = AssetSettings.objects.filter(auto_depreciate=True).values_list("organization_id", flat=True)
    for org in Organization.objects.filter(pk__in=on):
        try:
            posted += len(run_due(org, today=today, automatic=True))
        except AssetError as e:
            log.warning("depreciation for org %s stopped: %s", org.pk, e)
    return posted


# --- disposal ------------------------------------------------------------------------------------------------------


@transaction.atomic
def dispose(asset, *, date, kind, by, proceeds=0, treasury=None, reason="") -> FixedAsset:
    """Sold or scrapped. The months up to and including the disposal month that are not posted yet are posted with
    it, then the asset leaves the books: its cost and all its accumulated depreciation; what it fetched goes into the
    treasury and the difference from its book value is a gain or a loss."""
    org = asset.organization
    _lock(org)
    asset = FixedAsset.objects.select_for_update().select_related("cost_center", "account").get(pk=asset.pk)
    if asset.status != AssetStatus.ACTIVE:
        raise AssetError(_("الأصل ده %(s)s.") % {"s": asset.get_status_display()})
    if kind not in DisposalKind.values:
        raise AssetError(_("اختار: اتباع ولا اتكهّن."))
    if date is None or date > ledger.today():
        raise AssetError(_("اكتب تاريخ البيع (مش في المستقبل)."))
    if date < asset.acquired_on:
        raise AssetError(_("التاريخ قبل شراء الأصل."))
    last = DepreciationLine.objects.filter(asset=asset, run__status=RunStatus.POSTED).order_by("-run__month").first()
    if last is not None and month_start(date) < last.run.month:
        message = _("اترحّل عليه إهلاك لحد %(m)s. التاريخ لازم يكون في الشهر ده أو بعده.")
        raise AssetError(message % {"m": last.run.label})
    proceeds = money(_dec(proceeds, _("المبلغ")))
    if proceeds < 0:
        raise AssetError(_("المبلغ مش بالسالب."))
    if kind == DisposalKind.SCRAPPED:
        proceeds = proceeds or ZERO
    if proceeds > 0 and (treasury is None or treasury.organization_id != org.pk or not treasury.is_active):
        raise AssetError(_("اختار الخزينة أو البنك اللي الفلوس دخلته."))
    if not (reason or "").strip():
        raise AssetError(_("اكتب السبب أو لمين اتباع."))
    posted = posted_depreciation(asset)
    catch_up = due_for(asset, month_start(date), posted)
    total_accumulated = asset.opening_accumulated + posted + catch_up
    gain = proceeds - (asset.cost - total_accumulated)
    center = asset.cost_center
    lines = []
    if catch_up:
        lines += [debit("depreciation", catch_up, cost_center=center), credit("accumulated_depreciation", catch_up)]
    if total_accumulated:
        lines.append(debit("accumulated_depreciation", total_accumulated))
    if proceeds:
        lines.append(debit(treasury.account, proceeds))
    lines.append(credit(asset.account, asset.cost))
    if gain > 0:
        lines.append(credit("asset_disposal", gain, cost_center=center))
    elif gain < 0:
        lines.append(debit("asset_disposal", -gain, cost_center=center))
    asset.disposal_no += 1
    asset.status, asset.disposed_on, asset.disposal_kind = AssetStatus.DISPOSED, date, kind
    asset.proceeds, asset.disposal_treasury = proceeds, treasury if proceeds else None
    asset.disposal_depreciation, asset.disposal_reason = catch_up, reason.strip()[:200]
    asset._history_user = by
    asset.save()
    memo = _("%(k)s الأصل %(a)s") % {"k": asset.get_disposal_kind_display(), "a": asset}
    try:
        ledger.post(org, date=date, memo=memo, lines=lines, source=asset, event=f"dispose:{asset.disposal_no}", by=by)
    except ledger.LedgerError as e:
        raise AssetError(str(e)) from e
    return asset


@transaction.atomic
def undo_disposal(asset, *, by) -> FixedAsset:
    """Entered by mistake: the disposal entry is reversed (same date) and the asset is in service again."""
    _lock(asset.organization)
    asset = FixedAsset.objects.select_for_update().get(pk=asset.pk)
    if asset.status != AssetStatus.DISPOSED:
        raise AssetError(_("الأصل ده مش متباع ولا متكهّن."))
    later = DepreciationRun.objects.filter(
        organization=asset.organization, status=RunStatus.POSTED, month__gt=month_start(asset.disposed_on)
    )
    if later.exists():
        raise AssetError(_("اترحّل إهلاك شهور بعد البيع. اعكسها الأول."))
    entry = ledger.entry_for(asset, f"dispose:{asset.disposal_no}")
    try:
        ledger.reverse(entry, by=by, date=asset.disposed_on, source=asset, event=f"undo:{asset.disposal_no}",
                       memo=_("رجوع عن بيع / تكهين %(a)s") % {"a": asset})  # fmt: skip
    except ledger.LedgerError as e:
        raise AssetError(str(e)) from e
    asset.status, asset.disposed_on, asset.disposal_kind = AssetStatus.ACTIVE, None, ""
    asset.proceeds, asset.disposal_treasury, asset.disposal_depreciation = ZERO, None, ZERO
    asset._history_user = by
    asset.save()
    return asset


# --- totals --------------------------------------------------------------------------------------------------------


def register_totals(org) -> dict:
    """Cost, accumulated and book value of what is in service, and the books' own figures beside them."""
    posted = _posted_by_asset(org)
    cost = acc = ZERO
    for asset in _active(org):
        cost += asset.cost
        acc += accumulated(asset, posted.get(asset.pk, ZERO))
    books_cost = sum((ledger.balance_of(a) for a in asset_accounts(org)), ZERO)
    books_acc = -ledger.balance_of(chart.account(org, "accumulated_depreciation"))
    return {
        "cost": cost, "accumulated": acc, "book_value": cost - acc, "books_cost": books_cost,
        "books_accumulated": books_acc, "unregistered": books_cost - cost,
    }  # fmt: skip


def expected_accumulated(org) -> Decimal:
    """What the accumulated depreciation account must hold: the assets in service (verification)."""
    posted = _posted_by_asset(org)
    return sum((accumulated(a, posted.get(a.pk, ZERO)) for a in _active(org)), ZERO)
