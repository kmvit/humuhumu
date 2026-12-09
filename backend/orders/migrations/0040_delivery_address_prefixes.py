from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0039_courier_demo_payment")]

    operations = [
        migrations.AddField(
            model_name="fulfillmentsettings",
            name="delivery_address_prefixes",
            field=models.TextField(blank=True, default="", max_length=4000, verbose_name="Адреса зоны доставки"),
        ),
    ]
