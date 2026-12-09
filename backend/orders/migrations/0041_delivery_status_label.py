from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0040_delivery_address_prefixes")]

    operations = [
        migrations.AlterField(
            model_name="order",
            name="status",
            field=models.CharField(
                choices=[
                    ("requested", "Ждёт официанта"),
                    ("unpaid", "Ждёт оплаты"),
                    ("open", "Открыт"),
                    ("awaiting", "К оплате"),
                    ("paid", "Закрыт"),
                    ("refunded", "Возврат"),
                    ("cancelled", "Отменён"),
                    ("delivery_demo", "Доставка (симуляция)"),
                ],
                default="open",
                max_length=16,
                verbose_name="Статус",
            ),
        ),
    ]
