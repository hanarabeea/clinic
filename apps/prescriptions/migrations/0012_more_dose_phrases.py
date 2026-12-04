"""Existing clinics get the new ready phrases (times of day, after which meal, more frequencies).

Frozen list (do not import phrases.DEFAULTS: a migration must not change when the code does). Added at the end of
each kind, only to clinics that already have phrases (a new clinic gets the whole list from phrases.ensure), and a
phrase the clinic already has, in any spelling of أ/ا ة/ه ى/ي, is skipped.
"""

from django.db import migrations

NEW = {
    "dose": ["قرصين"],
    "frequency": ["مرتين يوميًا", "3 مرات يوميًا"],
    "timing": ["الصبح", "الضهر", "بالليل", "بعد الفطار", "بعد الغدا", "بعد العشا"],
}


def _key(text):
    t = " ".join((text or "").split())
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ة", "ه"), ("ى", "ي")):
        t = t.replace(a, b)
    return t


def forwards(apps, schema_editor):
    DosePhrase = apps.get_model("prescriptions", "DosePhrase")
    org_ids = DosePhrase.objects.values_list("organization_id", flat=True).distinct()
    for org_id in org_ids:
        for kind, texts in NEW.items():
            rows = list(DosePhrase.objects.filter(organization_id=org_id, kind=kind))
            have = {_key(p.text) for p in rows}
            order = max((p.order for p in rows), default=-1) + 1
            for text in texts:
                if _key(text) in have:
                    continue
                DosePhrase.objects.create(organization_id=org_id, kind=kind, text=text, order=order)
                have.add(_key(text))
                order += 1


class Migration(migrations.Migration):
    dependencies = [
        ("prescriptions", "0011_verification_schedule"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
