from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("catalog", "0018_upsell_bonus")]

    operations = [
        migrations.AddField(
            model_name="product",
            name="is_archived",
            field=models.BooleanField("В архиве", default=False, editable=False),
        ),
    ]
