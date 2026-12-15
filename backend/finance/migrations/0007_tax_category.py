from django.db import migrations, models


def mark_taxes(apps, schema_editor):
    categories = apps.get_model("finance.ExpenseCategory")._base_manager
    categories.using(schema_editor.connection.alias).filter(
        name__in=["Налоги и взносы", "Налоги"]
    ).update(is_tax=True)


class Migration(migrations.Migration):
    dependencies = [("finance", "0006_alter_expensecategory_name_and_more")]
    operations = [
        migrations.AddField(
            model_name="expensecategory", name="is_tax",
            field=models.BooleanField("Налоги и взносы", default=False, db_default=False),
        ),
        migrations.RunPython(mark_taxes, migrations.RunPython.noop),
    ]
