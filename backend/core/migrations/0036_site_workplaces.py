from django.db import migrations, models


def keep_existing_service(apps, schema_editor):
    settings = apps.get_model("core", "SiteSettings")
    db = schema_editor.connection.alias
    organizations = apps.get_model("core", "Organization")
    for pk in organizations.objects.using(db).values_list("pk", flat=True).iterator():
        settings.objects.using(db).update_or_create(
            organization_id=pk, defaults={"workplaces": ["orders", "kitchen", "bar"]},
        )


class Migration(migrations.Migration):
    dependencies = [("core", "0035_workplace")]
    operations = [
        migrations.RemoveField(model_name="organization", name="counter_stations_enabled"),
        migrations.DeleteModel(name="Workplace"),
        migrations.AddField(
            model_name="sitesettings", name="workplaces",
            field=models.JSONField("Рабочие места кафе", default=list, blank=True, editable=False),
        ),
        migrations.RunPython(keep_existing_service, migrations.RunPython.noop),
    ]
