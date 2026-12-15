"""Складская логика, которой пользуются другие приложения: списание и закуп."""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from catalog.models import ModifierEffect

from .costing import batch_composition, composition, portion_cost
from .models import (
    PurchaseLine,
    PurchaseList,
    ReceiptItem,
    RecipeItem,
    ScanQuota,
    StockItem,
    StockMovement,
)

CENT = Decimal("0.001")


def scan_quota() -> tuple[int, int]:
    """(израсходовано, лимит) распознаваний чеков в текущем месяце."""
    month = timezone.localdate().replace(day=1)
    row = ScanQuota.objects.filter(month=month).first()
    if row is None:
        return 0, ScanQuota.MONTHLY_LIMIT
    return row.used, row.limit


def consume_scan_quota() -> None:
    """Списать одно распознавание.

    Списываем за попытку, до ответа модели: обращение к ней уже оплачено
    нами, чем бы оно ни кончилось. Если распознавание сорвалось не по вине
    чека, лимит возвращается руками — в админке есть «Докуплено».
    """
    month = timezone.localdate().replace(day=1)
    row, created = ScanQuota.objects.get_or_create(month=month, defaults={"used": 1})
    if not created:
        # F(), а не чтение-запись: две параллельные загрузки не затрут счёт.
        ScanQuota.objects.filter(pk=row.pk).update(used=F("used") + 1)


def last_unit_costs(item_ids) -> dict[int, Decimal]:
    """{id товара: последняя известная цена за базовую единицу} по приходам."""
    rows = (
        ReceiptItem.objects.filter(item_id__in=list(item_ids), unit_cost__isnull=False)
        .order_by("item_id", "-receipt__created_at", "-id").distinct("item_id")
        .values("item_id", "unit_cost")
    )
    return {row["item_id"]: row["unit_cost"] for row in rows}


def _ingredients(order_item):
    recipe = {line.item_id: line for line in RecipeItem.objects.filter(
        variant_id=order_item.variant_id
    ).select_related("item")}
    effects = list(ModifierEffect.objects.filter(
        modifier__orderitemmodifier__order_item=order_item
    ).select_related("item", "replacement"))
    goods = {key: line.item for key, line in recipe.items()}
    for effect in effects:
        goods[effect.item_id] = effect.item
        if effect.replacement_id:
            goods[effect.replacement_id] = effect.replacement
    amounts = composition({key: line.quantity for key, line in recipe.items()}, effects)
    return recipe, {key: (goods[key], qty) for key, qty in amounts.items()}


def portion_consumption(order_item) -> dict[int, tuple[StockItem, Decimal]]:
    """Расход на одну порцию с учётом выбранных опций."""
    return _ingredients(order_item)[1]


def _freeze_costs(pending, items, recipes, amounts):
    prices = last_unit_costs({key for portion in amounts.values() for key in portion})
    for item in items:
        item.portion_cost = portion_cost(recipes[item.variant_id], amounts[item.pk], prices)
        item.cost_source = "fixed" if item.portion_cost is not None else "missing"
        item.stock_recipe = {str(k): str(v) for k, v in amounts[item.pk].items()} if recipes[item.variant_id] else None
    # При одновременной оплате и готовности побеждает первая запись.
    pending.bulk_update(items, ["portion_cost", "cost_source", "stock_recipe"])


def freeze_order_costs(order):
    """Предоплата и продажи без перевода кухни в «готово»."""
    pending = order.items.filter(cost_source__isnull=True)
    items = list(pending)
    if items:
        recipes, amounts = batch_composition(items, RecipeItem.objects, ModifierEffect.objects)
        _freeze_costs(pending, items, recipes, amounts)


def _saved_ingredients(item):
    amounts = {int(key): Decimal(value) for key, value in item.stock_recipe.items()}
    return {pk: (stock, amounts[pk]) for pk, stock in StockItem.objects.in_bulk(amounts).items()}


def _lock_stock_state(item):
    stored = type(item).objects.select_for_update().only(
        "stock_written_off_at", "stock_recipe", "cost_source", "portion_cost"
    ).get(pk=item.pk)
    for field in ("stock_written_off_at", "stock_recipe", "cost_source", "portion_cost"):
        setattr(item, field, getattr(stored, field))


@transaction.atomic
def write_off_order_item(order_item, user=None) -> list[StockItem]:
    """Списать ингредиенты позиции заказа: тех карта варианта плюс опции.

    Идемпотентно: повторный перевод позиции в «готово» ничего не спишет.
    Остаток может уйти в минус — это видно в остатках и чинится инвентаризацией;
    блокировать кухню из-за расхождений в учёте нельзя. Возвращает товары,
    которых не хватило.
    """
    _lock_stock_state(order_item)
    if order_item.stock_written_off_at:
        return []
    # По возвращённому заказу больше ничего не списываем: если продукты
    # вернули на склад, «готово» с планшета, не успевшего обновиться,
    # списало бы их второй раз.
    if order_item.order.status == order_item.order.Status.REFUNDED:
        return []

    comment = f"Заказ №{order_item.order_id} · {order_item.display_name}"
    options = order_item.options_text
    if options:
        comment += f" ({options})"
    short: list[StockItem] = []

    if order_item.stock_recipe is not None:
        ingredients = _saved_ingredients(order_item)
        recipe = order_item.stock_recipe
    else:
        recipe, ingredients = _ingredients(order_item)
    # Если при предоплате не хватало данных, используем состав и цены
    # первого фактического списания. Готовую оценку не переписываем.
    pending = Q(cost_source__isnull=True)
    if order_item.order.status == order_item.order.Status.OPEN:
        pending |= Q(cost_source="missing", stock_written_off_at__isnull=True)
    if order_item.cost_source in (None, "missing"):
        amounts = {key: qty for key, (_, qty) in ingredients.items()}
        _freeze_costs(
            type(order_item).objects.filter(pending), [order_item],
            {order_item.variant_id: recipe}, {order_item.pk: amounts},
        )
    for item, per_portion in ingredients.values():
        need = per_portion * order_item.quantity
        if not need:
            continue
        if item.quantity < need:
            short.append(item)
        item.apply_movement(
            -need, StockMovement.Kind.SALE, user=user, comment=comment
        )

    order_item.stock_recipe = {str(pk): str(qty) for pk, (_, qty) in ingredients.items()}
    order_item.stock_written_off_at = timezone.now()
    order_item.save(update_fields=["stock_written_off_at", "stock_recipe"])
    return short


@transaction.atomic
def return_order_item(order_item, user=None) -> None:
    """Вернуть на склад то, что списали за позицию (позицию убрали из заказа)."""
    _lock_stock_state(order_item)
    if not order_item.stock_written_off_at:
        return

    comment = f"Возврат: заказ №{order_item.order_id} · {order_item.display_name}"
    options = order_item.options_text
    if options:
        comment += f" ({options})"

    ingredients = (_saved_ingredients(order_item) if order_item.stock_recipe is not None
                   else portion_consumption(order_item))
    for item, per_portion in ingredients.values():
        if not per_portion:
            continue
        item.apply_movement(
            per_portion * order_item.quantity,
            StockMovement.Kind.RETURN,
            user=user,
            comment=comment,
        )

    order_item.stock_written_off_at = None
    order_item.save(update_fields=["stock_written_off_at"])


def _undo_movements(movements) -> None:
    """Снять вклад движений с остатков и удалить сами движения.

    Остаток уменьшается ровно на их сумму, а НЕ пересчитывается заново
    суммой всего журнала. Остаток — кэш журнала, но кэш с историей: его
    правили в Django-админке, товары сливали миграцией, демо заводилось
    с готовыми остатками — и всё это мимо движений. Пересчёт «с нуля»
    затирал такой остаток: удаление списания на 15,5 мл сиропа превратило
    1 980 мл в −20.
    """
    by_item: dict[int, Decimal] = {}
    for item_id, delta in movements.values_list("item_id", "delta"):
        by_item[item_id] = by_item.get(item_id, Decimal("0")) + delta
    for item in StockItem.objects.select_for_update().filter(id__in=by_item):
        item.quantity = (item.quantity or Decimal("0")) - by_item[item.id]
        item.save(update_fields=["quantity"])
    movements.delete()


@transaction.atomic
def delete_receipt(receipt) -> None:
    """Удалить приход и откатить его влияние на остатки.

    Остаток может уйти в минус, если товар уже частично списали по тех
    картам, — это корректно показывает, что приход был ошибочным.
    """
    _undo_movements(StockMovement.objects.filter(receipt=receipt))
    receipt.delete()


@transaction.atomic
def delete_write_off(write_off) -> None:
    """Удалить ошибочное списание и вернуть товары в остатки."""
    _undo_movements(StockMovement.objects.filter(write_off=write_off))
    write_off.delete()


def get_or_build_purchase(date) -> PurchaseList:
    """Список закупа на дату: создать, если нет, и дописать новые нехватки.

    Уже существующие строки не трогаем — кладовщик мог поправить количество или
    отметить покупку. Дописываем только товары, которых сейчас мало и которых в
    списке ещё нет.
    """
    purchase, _ = PurchaseList.objects.get_or_create(date=date)
    listed = set(purchase.lines.values_list("item_id", flat=True))

    fresh = [
        PurchaseLine(
            purchase=purchase,
            item=item,
            quantity=item.shortage.quantize(CENT),
            is_auto=True,
        )
        for item in StockItem.objects.filter(
            is_active=True, min_quantity__isnull=False
        ).select_related("category")
        if item.id not in listed and item.is_low and item.shortage > 0
    ]
    if fresh:
        PurchaseLine.objects.bulk_create(fresh)
    return purchase
