from django.db import migrations

NEW = ["purchase.order"]


def roles_get_orders(apps, schema_editor):
    """Raising purchase orders goes to the clinic roles that started as the storekeeper or the accountant, like the
    built-in sets. Roles the clinic made itself are left for the owner to decide."""
    ClinicRole = apps.get_model("organizations", "ClinicRole")
    for role in ClinicRole.objects.filter(key__in=["storekeeper", "accountant"]):
        perms = set(role.permissions or [])
        if not set(NEW) <= perms:
            role.permissions = sorted(perms | set(NEW))
            role.save(update_fields=["permissions"])


class Migration(migrations.Migration):
    dependencies = [
        ("purchasing", "0004_orders_and_packs"),
        ("organizations", "0007_center_roles"),
    ]

    operations = [
        migrations.RunPython(roles_get_orders, migrations.RunPython.noop),
    ]
