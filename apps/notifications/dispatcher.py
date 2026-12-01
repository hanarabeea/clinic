"""Sends due outbox rows (06 §6.2). Called by `manage.py run_scheduler` every tick; the only code that sends.

Before each send the row is re-validated (freshness guard), so catching up after the machine was off never
produces a "your appointment is in an hour" message for an appointment that already passed.
"""

import logging
import random
import time
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.phones import mask
from apps.messaging import services as messaging
from apps.messaging import whatsapp
from apps.messaging.models import ChannelKind, Delivery, DeliveryStatus, WhatsAppNumber
from apps.messaging.providers import ProviderResult
from apps.scheduling.models import AppointmentStatus

from . import templating
from .models import Event, MessageChannel, MessageStatus, NotificationSettings, ScheduledMessage
from .services import apply_quiet, recipient_for

logger = logging.getLogger(__name__)

BATCH_SIZE = 20
WA_NUMBER_CACHE_DAYS = 30
# Appointment statuses in which each event still makes sense; anything else → cancelled at send time.
VALID_STATUSES = {
    Event.BOOKING_CONFIRMED: {AppointmentStatus.BOOKED, AppointmentStatus.CONFIRMED},
    Event.REMINDER: {AppointmentStatus.BOOKED, AppointmentStatus.CONFIRMED},
    Event.RESCHEDULED: {AppointmentStatus.BOOKED, AppointmentStatus.CONFIRMED},
    Event.NEAR_TURN: {AppointmentStatus.BOOKED, AppointmentStatus.CONFIRMED},
    Event.CANCELLED: {AppointmentStatus.CANCELLED},
    Event.REPLY_CONFIRMED: {AppointmentStatus.CONFIRMED},
}
# messages a patient can answer with 1 / 2 (replies.py): the clinic's reply line is added under them on WhatsApp
REPLY_HINT_EVENTS = (Event.BOOKING_CONFIRMED, Event.REMINDER)


class Dispatcher:
    def __init__(self, *, sleep=time.sleep, monotonic=time.monotonic, jitter=lambda: random.uniform(0, 10)):  # noqa: S311 - anti-ban jitter, not crypto
        self.sleep = sleep
        self.monotonic = monotonic
        self.jitter = jitter
        self._last_wa = {}  # org_id → monotonic time of the last WhatsApp send from this process

    # --- main loop entry ---------------------------------------------------------------------

    def run_once(self, now=None) -> int:
        """Claim up to BATCH_SIZE due rows and process them. Returns how many were processed."""
        now = now or timezone.now()
        with transaction.atomic():
            rows = list(
                ScheduledMessage.objects.select_for_update(skip_locked=True)
                .filter(status=MessageStatus.PENDING, send_at__lte=now, next_attempt_at__lte=now)
                .order_by("send_at", "id")[:BATCH_SIZE]
            )
            ScheduledMessage.objects.filter(pk__in=[r.pk for r in rows]).update(status=MessageStatus.SENDING)
        for row in rows:
            row.status = MessageStatus.SENDING
            try:
                self.process(row, now=timezone.now())
            except Exception:  # never let one bad row stop the loop
                logger.exception("dispatch failed for scheduled message %s", row.pk)
                self._finish(row, MessageStatus.FAILED, _("خطأ داخلي، اتسجل في الـlogs"))
        return len(rows)

    # --- one row -----------------------------------------------------------------------------

    def process(self, row, *, now):
        ns = NotificationSettings.for_org(row.organization)
        # a test, or an automatic answer to something the person just asked for (a booking code, the booking
        # assistant's reply): no consent / quiet-hours rules, it goes now
        if row.event not in (Event.TEST, Event.SYSTEM):
            verdict = self.freshness(row, ns, now)
            if verdict:
                status, reason = verdict
                if status == MessageStatus.PENDING:  # deferred out of quiet hours
                    return
                return self._finish(row, status, reason)

        self.render(row)
        result = self.send(row, ns)
        secret = bool((row.context or {}).get("secret_keys"))
        if secret:
            # a one-time code or a personal link: what is kept (the row, the delivery log) never shows it, and it is
            # never retried (the value is gone; a new code / link is a click away)
            scrub(row)
        self._record_delivery(row, result)
        if result.ok:
            row.sent_at = timezone.now()
            return self._finish(row, MessageStatus.SENT, "")
        row.attempts += 1
        delays = settings.MESSAGING_RETRY_DELAYS
        if result.temporary and row.attempts <= len(delays) and row.event != Event.TEST and not secret:
            row.next_attempt_at = now + timedelta(seconds=delays[row.attempts - 1])
            return self._finish(row, MessageStatus.PENDING, result.error)
        self._finish(row, MessageStatus.FAILED, result.error)
        if ns.email_fallback and row.channel == MessageChannel.WHATSAPP:
            self._email_fallback(row, now)

    def freshness(self, row, ns, now):
        """None if the row should be sent now, else (new_status, reason). PENDING means "deferred, try later"."""
        appt = row.appointment
        if not ns.is_enabled:
            return MessageStatus.SKIPPED, _("الرسايل التلقائية مقفولة")
        if row.patient and not row.patient.messaging_consent:
            return MessageStatus.SKIPPED, _("مفيش موافقة")
        if row.event == Event.WAITLIST_OFFER and not _offer_still_open(row, now):
            return MessageStatus.CANCELLED, _("العرض خلص")
        if appt is not None:
            if row.appointment_version is not None and row.appointment_version != appt.version:
                return MessageStatus.CANCELLED, _("اتعدل الميعاد")
            valid = VALID_STATUSES.get(row.event)
            if valid is not None and appt.status not in valid:
                if appt.status == AppointmentStatus.ARRIVED and row.event == Event.NEAR_TURN:
                    return MessageStatus.SKIPPED, _("المريض وصل")
                return MessageStatus.CANCELLED, _("الحجز بقى: %(s)s") % {"s": appt.get_status_display()}
            if row.event in (Event.REMINDER, Event.BOOKING_CONFIRMED):  # queue estimates may run late: not near_turn
                lead = row.template.min_lead_minutes if row.template else 0
                if appt.start_at - now < timedelta(minutes=lead) or appt.start_at < now:
                    return MessageStatus.SKIPPED, _("فات وقتها")
        # Catching up inside quiet hours (e.g. the scheduler restarted at night): re-apply the policy.
        new_at, reason = apply_quiet(now, ns, event=row.event, appt=appt)
        if reason:
            return MessageStatus.SKIPPED, reason
        if new_at > now:
            row.send_at = row.next_attempt_at = new_at
            row.status = MessageStatus.PENDING
            row.save(update_fields=["send_at", "next_attempt_at", "status", "updated_at"])
            return MessageStatus.PENDING, ""
        if row.patient and not row.recipient:
            row.recipient = recipient_for(row.patient, row.channel)
        return None

    def render(self, row):
        if row.event in (Event.TEST, Event.SYSTEM):
            row.rendered_text = row.context.get("body", "")
            default = _("رسالة تجربة من DigiClinic") if row.event == Event.TEST else row.get_event_display()
            row.rendered_subject = row.context.get("subject", "") or default
            return
        if row.prescription_id:
            ctx = templating.prescription_ctx(row.prescription)
        else:
            if row.appointment:
                ctx = templating.appointment_ctx(row.appointment)
            else:
                ctx = templating.patient_ctx(row.organization, row.patient) if row.patient else {}
        ctx.update(row.context or {})
        body = (row.context or {}).get("template_body") or (row.template.body if row.template else "")
        row.rendered_text = templating.render(body, ctx)
        if self._wants_reply_hint(row):
            row.rendered_text += "\n\n" + self._ns(row).reply_hint
        subject = (row.template.email_subject if row.template else "") or row.get_event_display()
        clinic = ctx.get("clinic_name", "")
        row.rendered_subject = templating.render(subject, ctx) + (f" — {clinic}" if clinic else "")

    def _ns(self, row):
        return NotificationSettings.for_org(row.organization)

    def _wants_reply_hint(self, row) -> bool:
        appt = row.appointment
        if row.channel != MessageChannel.WHATSAPP or row.event not in REPLY_HINT_EVENTS or appt is None:
            return False
        if appt.status not in (AppointmentStatus.BOOKED, AppointmentStatus.CONFIRMED):
            return False
        ns = self._ns(row)
        return ns.replies_enabled and bool(ns.reply_hint.strip())

    # --- providers ---------------------------------------------------------------------------

    def _attachment(self, row):
        """(bytes, filename) of the prescription's full-design PDF, or None when this message has no attachment."""
        if not row.prescription_id or not (row.template is None or row.template.attach_pdf):
            return None
        from apps.prescriptions.services import ensure_pdf

        rx = row.prescription
        stored = ensure_pdf(rx)
        if not stored:
            raise RuntimeError("prescription PDF could not be rendered")
        with stored.open("rb") as fh:
            data = fh.read()
        name = rx.patient_snapshot.get("name", "").replace(" ", "-")
        return data, f"روشتة-{name}-{rx.issued_at:%Y-%m-%d}.pdf"

    def send(self, row, ns) -> ProviderResult:
        if not row.recipient:
            return ProviderResult(ok=False, error=_("مفيش رقم/إيميل"))
        try:
            row._attachment = self._attachment(row)
        except Exception:
            logger.exception("attachment failed for scheduled message %s", row.pk)
            return ProviderResult(ok=False, error=_("الـPDF ماتعملش، هتتعاد المحاولة"), temporary=True)
        if row.channel == MessageChannel.EMAIL:
            return self._send_email(row)
        return self._send_whatsapp(row, ns)

    def _send_email(self, row) -> ProviderResult:
        provider, _cfg = messaging.email_provider(row.organization)
        if provider is None:
            return ProviderResult(ok=False, error=_("الإيميل مش متظبط في الإعدادات."))
        try:
            with provider._connection() as conn:
                att = getattr(row, "_attachment", None)
                provider.build_message(
                    to=row.recipient,
                    subject=row.rendered_subject,
                    body=row.rendered_text,
                    attachment=(att[1], att[0], "application/pdf") if att else None,
                    connection=conn,
                ).send()
            return ProviderResult(ok=True)
        except Exception as e:
            import smtplib

            permanent = isinstance(e, smtplib.SMTPAuthenticationError | smtplib.SMTPRecipientsRefused)
            return ProviderResult(ok=False, error=str(e) or e.__class__.__name__, temporary=not permanent)

    def _send_whatsapp(self, row, ns) -> ProviderResult:
        registered = self._is_registered(row.organization, row.recipient)
        if registered is False:
            return ProviderResult(ok=False, error=whatsapp.ERRORS["not_on_whatsapp"])
        self._wait_gap(row.organization_id, ns)
        provider = whatsapp.WhatsAppProvider(row.organization)
        att = getattr(row, "_attachment", None)
        if att:
            result = provider.send_document(row.recipient, row.rendered_text, att[0], att[1])
        else:
            result = provider.send_text(row.recipient, row.rendered_text)
        self._last_wa[row.organization_id] = self.monotonic()
        logger.info("whatsapp %s to %s: %s", row.event, mask(row.recipient), "ok" if result.ok else "failed")
        return result

    def _wait_gap(self, org_id, ns):
        if not settings.NOTIFY_SLEEP_BETWEEN_WA or org_id not in self._last_wa:
            return
        wait = self._last_wa[org_id] + ns.wa_min_gap_seconds + self.jitter() - self.monotonic()
        if wait > 0:
            self.sleep(wait)

    def _is_registered(self, org, number) -> bool | None:
        now = timezone.now()
        cached = WhatsAppNumber.objects.filter(organization=org, number=number).first()
        if cached and now - cached.checked_at < timedelta(days=WA_NUMBER_CACHE_DAYS):
            return cached.is_registered
        result = whatsapp.is_registered(org, number)
        if result is not None:
            WhatsAppNumber.objects.update_or_create(
                organization=org, number=number, defaults={"is_registered": result, "checked_at": now}
            )
        return result

    # --- bookkeeping -------------------------------------------------------------------------

    def _record_delivery(self, row, result):
        Delivery.objects.create(
            organization=row.organization,
            scheduled_message=row,
            channel=ChannelKind.WHATSAPP if row.channel == MessageChannel.WHATSAPP else ChannelKind.EMAIL,
            recipient=row.recipient,
            recipient_name=row.patient.full_name if row.patient else "",
            subject=row.rendered_subject if row.channel == MessageChannel.EMAIL else "",
            message_text=row.rendered_text,
            status=DeliveryStatus.SENT if result.ok else DeliveryStatus.FAILED,
            provider_message_id=result.provider_message_id,
            error_message=result.error,
            attempts=row.attempts + 1,
            sent_by=row.created_by,
            sent_at=timezone.now() if result.ok else None,
        )

    def _finish(self, row, status, reason):
        row.status = status
        row.status_reason = reason[:200]
        row.save(
            update_fields=[
                "status",
                "status_reason",
                "recipient",
                "rendered_text",
                "rendered_subject",
                "attempts",
                "next_attempt_at",
                "sent_at",
                "updated_at",
            ]
        )

    def _email_fallback(self, row, now):
        if not row.patient or not row.patient.email:
            return
        ScheduledMessage.objects.get_or_create(
            dedupe_key=f"{row.dedupe_key}:fallback",
            defaults={
                "organization": row.organization,
                "patient": row.patient,
                "appointment": row.appointment,
                "template": row.template,
                "event": row.event,
                "channel": MessageChannel.EMAIL,
                "recipient": row.patient.email,
                "send_at": now,
                "next_attempt_at": now,
                "appointment_version": row.appointment_version,
                "context": row.context,
                "status_reason": _("بديل للواتساب"),
            },
        )


dispatcher = Dispatcher()


def recover_interrupted():
    """Rows left in `sending` by a crash may or may not have gone out — never auto-resend them (no duplicates);
    mark them failed so staff can check the chat and retry by hand."""
    return ScheduledMessage.objects.filter(status=MessageStatus.SENDING).update(
        status=MessageStatus.FAILED,
        status_reason=_("اتقطع أثناء الإرسال، اتأكد من المحادثة قبل إعادة المحاولة"),
        updated_at=timezone.now(),
    )


MASK = "••••••"


def scrub(row):
    """Take the values named in `context["secret_keys"]` out of the stored text and context."""
    ctx = dict(row.context or {})
    secrets = [str(ctx.get(k)) for k in ctx.pop("secret_keys", []) if ctx.get(k)]
    for key in list(ctx):
        value = ctx[key]
        if isinstance(value, str):
            for s in secrets:
                value = value.replace(s, MASK)
            ctx[key] = value
    for s in secrets:
        row.rendered_text = (row.rendered_text or "").replace(s, MASK)
    row.context = {k: v for k, v in ctx.items() if v not in secrets}
    row.save(update_fields=["rendered_text", "context", "updated_at"])


def send_now(row):
    """Process one row synchronously ("ابعت تجربة", a booking code, the booking assistant's answer). The row is
    claimed first, so the scheduler's own loop can never send it a second time."""
    claimed = ScheduledMessage.objects.filter(pk=row.pk, status=MessageStatus.PENDING).update(
        status=MessageStatus.SENDING
    )
    if not claimed:
        row.refresh_from_db()
        return row
    row.status = MessageStatus.SENDING
    try:
        Dispatcher().process(row, now=timezone.now())
    except Exception:
        logger.exception("send_now failed for scheduled message %s", row.pk)
        Dispatcher()._finish(row, MessageStatus.FAILED, _("خطأ داخلي، اتسجل في الـlogs"))
    row.refresh_from_db()
    return row


def cleanup(now=None):
    """Daily: pending rows whose time passed long ago (scheduler was off for days) are expired, not sent."""
    now = now or timezone.now()
    return ScheduledMessage.objects.filter(status=MessageStatus.PENDING, send_at__lt=now - timedelta(days=2)).update(
        status=MessageStatus.SKIPPED, status_reason=_("انتهت صلاحيتها"), updated_at=now
    )


def _offer_still_open(row, now) -> bool:
    """A waiting-list offer goes out only while that very offer is still waiting for an answer."""
    from apps.scheduling.models import WaitlistEntry, WaitlistStatus

    entry = WaitlistEntry.objects.filter(pk=(row.context or {}).get("entry")).first()
    return bool(
        entry
        and entry.status == WaitlistStatus.OFFERED
        and entry.offers_made == (row.context or {}).get("offer")
        and (entry.offer_expires_at is None or entry.offer_expires_at > now)
    )
