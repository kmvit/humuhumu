from django.db import migrations
from django.db.models import Q

from inventory.costing import reconstruct_v1


def restore_costs(apps, schema_editor):
    alias = schema_editor.connection.alias
    lines = apps.get_model("orders.OrderItem")._base_manager.using(alias)
    pending = lines.filter(cost_source__isnull=True).filter(
        Q(stock_written_off_at__isnull=False) | Q(order__paid_at__isnull=False)
        | Q(order__status__in=["paid", "refunded"], order__closed_at__isnull=False)
    )
    for org_id in list(pending.order_by().values_list("organization_id", flat=True).distinct()):
        last = 0
        while batch := list(pending.filter(organization_id=org_id, pk__gt=last)
                            .select_related("order").order_by("pk")[:2000]):
            reconstruct_v1(apps, alias, org_id, batch)
            lines.filter(cost_source__isnull=True).bulk_update(batch, ["portion_cost", "cost_source"])
            last = batch[-1].pk


class Migration(migrations.Migration):
    atomic = False
    dependencies = [
        ("orders", "0051_portion_cost"),
        ("inventory", "0014_write_off"),
        ("catalog", "0021_evotor_marking_groups"),
    ]
    operations = [migrations.RunPython(restore_costs, migrations.RunPython.noop)]
