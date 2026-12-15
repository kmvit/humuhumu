"""Себестоимость порции. Версия расчёта v1 используется также миграцией orders.0052."""
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal

from django.db.models import F


def composition(recipe, effects):
    """Количество каждого ингредиента после замен, исключений и добавок."""
    amounts = dict(recipe)
    for effect in effects:
        if effect.kind == "remove":
            amounts.pop(effect.item_id, None)
        elif effect.kind == "swap":
            qty = amounts.pop(effect.item_id, None)
            if qty is not None:
                target = effect.replacement_id
                amounts[target] = amounts.get(target, Decimal(0)) + qty
    for effect in effects:
        if effect.kind == "add":
            amounts[effect.item_id] = amounts.get(effect.item_id, Decimal(0)) + effect.quantity
    return amounts


def portion_cost(recipe, amounts, prices):
    # Добавка сама по себе не заменяет отсутствующую техкарту.
    if not recipe or not amounts.keys() <= prices.keys():
        return None
    return sum((qty * prices[key] for key, qty in amounts.items()), Decimal(0))


def batch_composition(items, recipe_rows, effect_rows):
    """Получить состав всех позиций заказа или пакета миграции за два запроса."""
    recipes = defaultdict(dict)
    for line in recipe_rows.filter(variant_id__in={i.variant_id for i in items}).order_by():
        recipes[line.variant_id][line.item_id] = line.quantity

    effects = defaultdict(list)
    for effect in effect_rows.filter(
        modifier__orderitemmodifier__order_item_id__in=[i.pk for i in items]
    ).annotate(line_id=F("modifier__orderitemmodifier__order_item_id")).order_by("pk"):
        effects[effect.line_id].append(effect)

    amounts = {i.pk: composition(recipes[i.variant_id], effects[i.pk]) for i in items}
    return recipes, amounts


def reconstruct_v1(apps, alias, org_id, items):
    """Восстановить старые продажи одной организации пакетно, без будущих цен."""
    def rows(label):
        return apps.get_model(label)._base_manager.using(alias).filter(organization_id=org_id)

    recipes, amounts = batch_composition(
        items, rows("inventory.RecipeItem"), rows("catalog.ModifierEffect")
    )
    dates = {i.pk: min(t for t in (i.stock_written_off_at, i.order.paid_at, i.order.closed_at)
                       if t is not None) for i in items}
    times, costs = defaultdict(list), defaultdict(list)
    history = rows("inventory.ReceiptItem").filter(
        item_id__in={key for portion in amounts.values() for key in portion},
        unit_cost__isnull=False, receipt__created_at__lte=max(dates.values()),
    ).order_by("receipt__created_at", "pk").values_list("item_id", "receipt__created_at", "unit_cost")
    for key, at, price in history.iterator():
        times[key].append(at)
        costs[key].append(price)
    for item in items:
        prices = {}
        for key in amounts[item.pk]:
            idx = bisect_right(times[key], dates[item.pk])
            if idx:
                prices[key] = costs[key][idx - 1]
        item.portion_cost = portion_cost(recipes[item.variant_id], amounts[item.pk], prices)
        item.cost_source = "estimated" if item.portion_cost is not None else "missing"
