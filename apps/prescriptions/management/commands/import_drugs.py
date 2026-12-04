"""python manage.py import_drugs docs/plan/seed/drugs.csv [--org demo-clinic] [--update]

Upsert by name. Existing drugs are left alone (edits made in the UI win) unless --update. Also seeds the default
dose phrases ("كل 8 ساعات"، "بعد الأكل"...) the first time.

Optional `categories` column: category names separated by "|" (e.g. "Antibiotics|Penicillins"), matching the
names in apps/prescriptions/specialties.py (new names are created). Existing drugs get them only if they have none
yet, or with --update (which replaces them).
"""

import csv
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.organizations.models import Organization
from apps.prescriptions import phrases as phrase_list
from apps.prescriptions.categories import category as get_category
from apps.prescriptions.models import Drug

DEFAULT_CSV = Path(settings.BASE_DIR) / "docs" / "plan" / "seed" / "drugs.csv"


class Command(BaseCommand):
    help = "Import the drug catalog from a CSV (name, generic_name, form, strength, aliases_ar, ...)."

    def add_arguments(self, parser):
        parser.add_argument("csv", nargs="?", default=str(DEFAULT_CSV))
        parser.add_argument("--org", help="Organization slug (default: all)")
        parser.add_argument("--update", action="store_true", help="Overwrite drugs that already exist.")

    @transaction.atomic
    def handle(self, *args, **o):
        path = Path(o["csv"])
        if not path.exists():
            raise CommandError(f"{path} not found")
        rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
        orgs = Organization.objects.all()
        if o["org"]:
            orgs = orgs.filter(slug=o["org"])
        for org in orgs:
            created = updated = 0
            for row in rows:
                name = (row.get("name") or "").strip()
                if not name:
                    continue
                values = {
                    "generic_name": (row.get("generic_name") or "").strip(),
                    "form": (row.get("form") or "").strip(),
                    "strength": (row.get("strength") or "").strip(),
                    "aliases_ar": [a.strip() for a in (row.get("aliases_ar") or "").split("|") if a.strip()],
                    "default_instructions": (row.get("default_instructions") or "").strip(),
                    "default_duration": (row.get("default_duration") or "").strip(),
                }
                cats = [get_category(org, c) for c in (row.get("categories") or "").split("|") if c.strip()]
                drug = Drug.objects.filter(organization=org, name=name).first()
                if drug is None:
                    drug = Drug.objects.create(organization=org, name=name, **values)
                    drug.categories.set(cats)
                    created += 1
                elif o["update"]:
                    for k, v in values.items():
                        setattr(drug, k, v)
                    drug.save()
                    if cats:
                        drug.categories.set(cats)
                    updated += 1
                elif cats and not drug.categories.exists():
                    drug.categories.set(cats)
                    updated += 1
            phrases = phrase_list.ensure(org)
            self.stdout.write(f"{org.slug}: {created} drug(s) added, {updated} updated, {phrases} phrase(s) added")
