from datetime import date

from django.shortcuts import redirect, render

from apps.accounts.permissions import has_perm, require_membership, require_perm
from apps.core import navigation
from apps.messaging import whatsapp
from apps.messaging.models import ChannelKind, SendingChannelConfig
from apps.notifications import services as notifications
from apps.notifications.models import MessageStatus, ScheduledMessage

from . import services


def _wa_state(org):
    cfg = SendingChannelConfig.objects.filter(organization=org, kind=ChannelKind.WHATSAPP, is_active=True).first()
    if cfg is None:
        return {"state": "off", "label": "لسه متربطش"}
    st = whatsapp.status(org, cached=True).get("state")
    return {"state": st, "label": whatsapp.STATE_LABELS.get(st, st), "number": cfg.sender_identity}


@require_membership
def home(request):
    """03 §3.9: each block only for whoever has its permission (today's numbers: appointment.view; follow-ups:
    reception.operate; failed messages: messages.view; the month: report.finance)."""
    org = request.organization
    m = request.membership
    screen = navigation.work_screen(m)
    if screen is not None:  # a role that works in one screen has no dashboard: that screen is its home
        return redirect(screen.url_name)
    today = services.today()
    ctx = {
        "wa_state": _wa_state(org),
        "scheduler_alive": notifications.scheduler_alive(),
        "today": today,
    }
    if has_perm(m, "appointment.view"):
        ctx["counts"] = services.day_counts(org, today)
    if has_perm(m, "messages.view"):
        ctx["failed_messages"] = ScheduledMessage.objects.for_org(org).filter(status=MessageStatus.FAILED).count()
    if has_perm(m, "reception.operate"):
        from apps.clinical.services import followups_due

        ctx["followups"] = len(followups_due(org))
    if has_perm(m, "report.finance"):
        ctx["month"] = services.report(org, *services.month_bounds(today))
    return render(request, "dashboard/home.html", ctx)


def _parse(raw, default):
    try:
        return date.fromisoformat(raw) if raw else default
    except ValueError:
        return default


@require_perm("report.finance")
def reports(request):
    first, last = services.month_bounds(services.today())
    start = _parse(request.GET.get("from"), first)
    end = _parse(request.GET.get("to"), last)
    if end < start:
        start, end = end, start
    if (end - start).days > 366:
        start = end.replace(year=end.year - 1)
    return render(request, "dashboard/reports.html", {"r": services.report(request.organization, start, end)})


@require_perm("report.finance")
def report_waiting(request):
    """How long patients wait, per doctor and per hour they arrived (plan 15 §5.6)."""
    first, last = services.month_bounds(services.today())
    start = _parse(request.GET.get("from"), first)
    end = _parse(request.GET.get("to"), last)
    if end < start:
        start, end = end, start
    if (end - start).days > 366:
        start = end.replace(year=end.year - 1)
    total, by_doctor, by_hour = services.waiting_times(request.organization, start, end)
    ctx = {"start": start, "end": end, "total": total, "by_doctor": by_doctor, "by_hour": by_hour}
    return render(request, "dashboard/report_waiting.html", ctx)
