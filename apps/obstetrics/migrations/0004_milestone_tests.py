from django.db import migrations

# frozen copy of the default schedule's tests (obstetrics.services.DEFAULT_MILESTONES as of phase 24)
TESTS_BY_NAME = {
    "تحاليل أول الحمل (صورة دم، فصيلة وRh، سكر، بول، فيروسات)": ["hb", "blood_group", "fbs", "urine_protein", "hbsag", "hcv"],
    "منحنى السكر (GTT)": ["ogtt_0", "ogtt_1h", "ogtt_2h"],
    "صورة دم إعادة": ["hb"],
    "مسحة GBS": ["gbs"],
}  # fmt: skip


def give_default_milestones_their_tests(apps, schema_editor):
    """Clinics already following pregnancies keep their schedule; the default rows (by their unchanged name) learn which
    results complete them. A row the clinic renamed or added is left as it is."""
    Milestone = apps.get_model("obstetrics", "Milestone")
    for name, tests in TESTS_BY_NAME.items():
        Milestone.objects.filter(name=name, tests=[]).update(tests=tests)


class Migration(migrations.Migration):
    dependencies = [("obstetrics", "0003_results")]

    operations = [migrations.RunPython(give_default_milestones_their_tests, migrations.RunPython.noop)]
