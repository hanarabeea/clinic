"""The owner's nightly summary (docs/plan/15-enhancements.md §5.5): one short message after the clinic's hour, on
WhatsApp (the number in Settings → الرسايل) and / or e-mail to the owners. Numbers only, never a patient's name.
Sent through the outbox (event SYSTEM), once per clinic per day (dedupe key)."""

import logging
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.timeutils import CAIRO

from . import services

logger = logging.getLogger(__name__)


def _money(value) -> str:
    return f"{Decimal(value or 0):,.0f}"


def build(org, day) -> str:
    """The summary text for `day` (Cairo)."""
    from apps.center.models import EmergencyCase
    from apps.notifications.models import InboundMessage
    from apps.notifications.templating import fmt_date, patient_ctx
    from apps.results.services import to_review
    from apps.theatre.models import Operation, OperationStatus
    from apps.treasury.models import CashCount, VarianceStatus

    r = services.report(org, day, day)
    lo = datetime.combine(day, time.min, tzinfo=CAIRO)
    hi = lo + timedelta(days=1)
    clinic = patient_ctx(org, None).get("clinic_name") or org.name_ar
    lines = [_("ملخص %(d)s - %(c)s") % {"d": fmt_date(day), "c": clinic}]
    lines.append(_("الزيارات: %(v)s (مرضى جداد %(n)s)، غياب %(m)s") % {
        "v": r.visits, "n": r.new_patients, "m": r.no_shows})  # fmt: skip
    if r.revenue_by_method:
        parts = "، ".join(f"{label} {_money(amount)}" for label, amount in r.revenue_by_method)
        lines.append(_("المحصّل: %(t)s ج.م (%(p)s)") % {"t": _money(r.revenue_total), "p": parts})
    else:
        lines.append(_("المحصّل: 0"))
    total, _doctors, _hours = services.waiting_times(org, day, day)
    if total.wait_avg is not None:
        lines.append(_("متوسط الانتظار: %(m)s دقيقة") % {"m": round(total.wait_avg)})
    emergencies = EmergencyCase.objects.filter(organization=org, arrived_at__gte=lo, arrived_at__lt=hi).count()
    operations = Operation.objects.filter(
        organization=org, planned_start__gte=lo, planned_start__lt=hi,
        status__in=(OperationStatus.RECOVERY, OperationStatus.DONE),
    ).count()  # fmt: skip
    if emergencies or operations:
        lines.append(_("طوارئ: %(e)s، عمليات: %(o)s") % {"e": emergencies, "o": operations})

    waiting = []
    pending_counts = CashCount.objects.filter(organization=org, variance_status=VarianceStatus.PENDING).count()
    if pending_counts:
        waiting.append(_("فروق خزينة مستنية اعتماد: %(n)s") % {"n": pending_counts})
    results = to_review(org)
    abnormal = results.exclude(flag="").count()
    if abnormal:
        waiting.append(_("نتايج برة الطبيعي مستنية الدكتور: %(n)s") % {"n": abnormal})
    inbox = InboundMessage.objects.filter(organization=org, handled_at__isnull=True).count()
    if inbox:
        waiting.append(_("رسايل مرضى مستنية رد: %(n)s") % {"n": inbox})
    try:
        from apps.treasury import cheques

        due = cheques.due_soon(org, 7, today=day)
        if due["issued"]:
            amount = sum((c.amount for c in due["issued"]), Decimal(0))
            waiting.append(_("شيكات علينا مستحقة في أسبوع: %(n)s بـ%(a)s ج.م") % {
                "n": len(due["issued"]), "a": _money(amount)})  # fmt: skip
        if due["short"]:
            waiting.append(_("بنك رصيده مش مكفي الشيكات!"))
    except Exception:  # the books may not be set up for this clinic: the rest of the summary still goes
        logger.exception("digest: cheques for org %s", org.pk)
    if waiting:
        lines.append("")
        lines += waiting
    return "\n".join(lines)


def _owner_emails(org) -> list[str]:
    from apps.organizations.models import Membership, Role

    return sorted(
        {
            m.user.email
            for m in Membership.objects.filter(organization=org, role=Role.OWNER, is_active=True).select_related("user")
            if m.user.email
        }
    )


def send_due(now=None) -> int:
    """The scheduler's job: each clinic with the summary on gets it once, after its hour. Returns rows queued."""
    from apps.notifications.models import NotificationSettings

    now = now or timezone.now()
    local = timezone.localtime(now, CAIRO)
    queued = 0
    for ns in NotificationSettings.objects.filter(digest_enabled=True).select_related("organization"):
        if local.hour < ns.digest_hour or not ns.organization.is_active:
            continue
        try:
            queued += send(ns.organization, local.date(), ns)
        except Exception:
            logger.exception("digest failed for org %s", ns.organization_id)
    return queued


def send(org, day, ns) -> int:
    from apps.notifications import dispatcher
    from apps.notifications.models import Event, MessageChannel, ScheduledMessage

    targets = []
    if ns.digest_whatsapp:
        targets.append((MessageChannel.WHATSAPP, ns.digest_whatsapp))
    if ns.digest_email:
        targets += [(MessageChannel.EMAIL, email) for email in _owner_emails(org)]
    if not targets:
        return 0
    key = f"digest:{org.pk}:{day:%Y%m%d}"
    if ScheduledMessage.objects.filter(dedupe_key__startswith=key + ":").exists():
        return 0
    body = build(org, day)
    now = timezone.now()
    rows = []
    with transaction.atomic():
        for channel, recipient in targets:
            row, created = ScheduledMessage.objects.get_or_create(
                dedupe_key=f"{key}:{channel}:{recipient}",
                defaults={
                    "organization": org, "event": Event.SYSTEM, "channel": channel, "recipient": recipient,
                    "send_at": now, "next_attempt_at": now,
                    "context": {"body": body, "subject": _("ملخص اليوم")},
                },
            )  # fmt: skip
            if created:
                rows.append(row)
    for row in rows:
        dispatcher.send_now(row)
    return len(rows)
