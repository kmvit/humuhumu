from django.db import migrations, models


def existing_servings(apps, schema_editor):
    items = apps.get_model("orders", "OrderItem")._base_manager.using(schema_editor.connection.alias)
    orders = apps.get_model("orders", "Order")._base_manager.using(schema_editor.connection.alias)
    for station, field in (("bar", "drinks_served_at"), ("kitchen", "food_served_at")):
        served = orders.filter(pk=models.OuterRef("order_id")).values(field)[:1]
        items.filter(variant__product__category__station=station, status="ready",
                     **{f"order__{field}__isnull": False}).update(served_at=models.Subquery(served))


class Migration(migrations.Migration):
    dependencies = [("orders", "0049_trainingdelivery")]
    operations = [
        migrations.AddField(
            model_name="orderitem", name="served_at",
            field=models.DateTimeField("Подано", null=True, blank=True, editable=False),
        ),
        migrations.RunPython(existing_servings, migrations.RunPython.noop),
    ]
