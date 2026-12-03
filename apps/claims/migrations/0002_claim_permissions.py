from django.db import migrations

RECEPTION = ["preauth.manage"]
ACCOUNTANT = ["claim.manage", "claim.view", "preauth.manage"]


def roles_get_claims(apps, schema_editor):
    """Prior approvals go to the clinic roles that started as reception, claims to those that started as the
    accountant, like the built-in sets. Roles the clinic made itself are left for the owner to decide."""
    ClinicRole = apps.get_model("organizations", "ClinicRole")
    for key, new in (("reception", RECEPTION), ("accountant", ACCOUNTANT)):
        for role in ClinicRole.objects.filter(key=key):
            perms = set(role.permissions or [])
            if not set(new) <= perms:
                role.permissions = sorted(perms | set(new))
                role.save(update_fields=["permissions"])


class Migration(migrations.Migration):
    dependencies = [
        ("claims", "0001_initial"),
        ("organizations", "0007_center_roles"),
    ]

    operations = [
        migrations.RunPython(roles_get_claims, migrations.RunPython.noop),
    ]
