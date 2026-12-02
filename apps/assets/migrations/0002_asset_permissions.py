from django.db import migrations

NEW = ["asset.manage", "asset.view"]


def roles_get_assets(apps, schema_editor):
    """The fixed-assets register goes to the clinic roles that started as the accountant, like the built-in set.
    Roles the clinic made itself are left for the owner to decide."""
    ClinicRole = apps.get_model("organizations", "ClinicRole")
    for role in ClinicRole.objects.filter(key="accountant"):
        perms = set(role.permissions or [])
        if not set(NEW) <= perms:
            role.permissions = sorted(perms | set(NEW))
            role.save(update_fields=["permissions"])


class Migration(migrations.Migration):
    dependencies = [
        ("assets", "0001_initial"),
        ("organizations", "0007_center_roles"),
    ]

    operations = [
        migrations.RunPython(roles_get_assets, migrations.RunPython.noop),
    ]
