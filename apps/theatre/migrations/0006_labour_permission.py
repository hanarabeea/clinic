from django.db import migrations

NEW = ["labour.record"]


def roles_get_labour_record(apps, schema_editor):
    """The labour record goes to the clinic roles that started as doctor or theatre nurse, like the built-in sets.
    Roles the clinic made itself are left for the owner to decide."""
    ClinicRole = apps.get_model("organizations", "ClinicRole")
    for role in ClinicRole.objects.filter(key__in=["doctor", "theatre_nurse"]):
        perms = set(role.permissions or [])
        if not set(NEW) <= perms:
            role.permissions = sorted(perms | set(NEW))
            role.save(update_fields=["permissions"])


class Migration(migrations.Migration):
    dependencies = [
        ("theatre", "0005_labour_record"),
        ("organizations", "0007_center_roles"),
    ]

    operations = [
        migrations.RunPython(roles_get_labour_record, migrations.RunPython.noop),
    ]
