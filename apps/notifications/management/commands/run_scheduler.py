"""The single background process (no Celery/Redis): sends due messages and runs periodic jobs (06 §6.2).

manage.py run_scheduler           # loop forever (run.bat starts it in its own window)
manage.py run_scheduler --once    # one tick, then exit
"""

import os
import socket
import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.utils import timezone

from apps.notifications import dispatcher as dispatch
from apps.notifications.models import SchedulerHeartbeat
from apps.notifications.services import HEARTBEAT_NAME
from apps.scheduling import services as booking

ADVISORY_LOCK_ID = 0x44_43_4C_4E  # "DCLN" — one scheduler per database, ever


def beat(now=None):
    SchedulerHeartbeat.objects.update_or_create(
        name=HEARTBEAT_NAME,
        defaults={"beat_at": now or timezone.now(), "pid": os.getpid(), "host": socket.gethostname()[:100]},
    )


def _daily_backup(now):
    """07 §7.5: one backup per day (the first hourly check of the day that finds none), keep 14."""
    from apps.core import backup

    if not settings.AUTO_BACKUP or backup.backed_up_today(now):
        return
    backup.create_backup(now=now)
    backup.prune(keep=14)


# (name, interval, callable(now)).
JOBS = [
    ("mark_no_shows", timedelta(minutes=2), lambda now: booking.mark_no_shows(now)),
    ("dispatch", timedelta(seconds=0), lambda now: dispatch.dispatcher.run_once(now)),
    ("cleanup", timedelta(days=1), lambda now: dispatch.cleanup(now)),
    ("backup", timedelta(hours=1), lambda now: _daily_backup(now)),
    # drugs added / spoken forms learned since: the offline voice listens for them (file only rewritten on change)
    ("speech_boost", timedelta(hours=6), lambda now: _speech_boost()),
    # a visit whose invoice could not be made at the moment (see invoicing.sync_quietly) is put right here
    ("invoice_sync", timedelta(hours=1), lambda now: _invoice_sync()),
    # a finished month's depreciation of the fixed assets, for clinics that leave it to the program
    ("asset_depreciation", timedelta(hours=6), lambda now: _asset_depreciation()),
    # the nightly proof that the books are sound (owners are told when they are not)
    ("verify_books", timedelta(days=1), lambda now: _verify_books()),
    # OB/GYN clinics: a pregnancy that entered a milestone's window gets its message (once per milestone)
    ("pregnancy_milestones", timedelta(hours=6), lambda now: _pregnancy_milestones(now)),
    # OB/GYN clinics: contraception to change soon, cervical screening due (once per due date)
    ("gyn_reminders", timedelta(hours=6), lambda now: _gyn_reminders(now)),
    ("child_vaccines", timedelta(hours=6), lambda now: _child_vaccines(now)),
    # the owner's nightly summary, once a day after the clinic's hour
    ("owner_digest", timedelta(minutes=15), lambda now: _owner_digest(now)),
    # booking codes and WhatsApp booking chats are not kept beyond a month
    ("online_purge", timedelta(days=1), lambda now: _online_purge(now)),
    # a waiting-list offer nobody answered passes to the next patient; past waiting-list requests close
    ("waitlist", timedelta(minutes=1), lambda now: _waitlist(now)),
]


def _waitlist(now):
    from apps.scheduling import waitlist

    waitlist.run(now)


def _online_purge(now):
    from apps.online import services as online

    online.purge(now)


def _owner_digest(now):
    from apps.dashboard import digest

    digest.send_due(now)


def _gyn_reminders(now):
    from apps.obstetrics import gyn

    gyn.notify_due(now)


def _asset_depreciation():
    from apps.assets import services as assets

    assets.run_all()


def _child_vaccines(now):
    from apps.children import services as children

    children.notify_due(now)


def _pregnancy_milestones(now):
    from apps.obstetrics import services as obstetrics

    obstetrics.notify_milestones(now)


def _verify_books():
    from apps.ledger import verify

    verify.run_all()


def _invoice_sync():
    from apps.invoicing import services as invoicing

    invoicing.sync_recent()


def _speech_boost():
    from apps.prescriptions import speech

    speech.write_boost()


def tick(last_run: dict, now=None):
    now = now or timezone.now()
    beat(now)
    for name, interval, job in JOBS:
        if name not in last_run or now - last_run[name] >= interval:
            job(now)
            last_run[name] = now


class Command(BaseCommand):
    help = "Send scheduled WhatsApp/email messages and run periodic jobs."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def _lock(self):
        # Session-level lock: it lives as long as this DB connection, so it's re-taken after any reconnect.
        with connection.cursor() as c:
            c.execute("SELECT pg_try_advisory_lock(%s)", [ADVISORY_LOCK_ID])
            if not c.fetchone()[0]:
                raise CommandError("Another run_scheduler is already running on this database — not starting twice.")

    def handle(self, *args, **opts):
        self._lock()
        recovered = dispatch.recover_interrupted()
        if recovered:
            self.stdout.write(self.style.WARNING(f"{recovered} message(s) were interrupted mid-send → marked failed."))
        last_run = {}
        self.stdout.write(self.style.SUCCESS("DigiClinic scheduler running. Keep this window open."))
        try:
            while True:
                try:
                    tick(last_run)
                except Exception as e:  # a DB hiccup shouldn't kill the process
                    self.stderr.write(f"tick failed: {e.__class__.__name__}: {e}")
                    if opts["once"]:
                        raise
                    connection.close()
                    time.sleep(settings.SCHEDULER_TICK_SECONDS)
                    self._lock()
                    continue
                if opts["once"]:
                    break
                time.sleep(settings.SCHEDULER_TICK_SECONDS)
        except KeyboardInterrupt:
            pass
        finally:
            with connection.cursor() as c:
                c.execute("SELECT pg_advisory_unlock(%s)", [ADVISORY_LOCK_ID])
