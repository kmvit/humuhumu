"""Сбор одного чека из позиций стола под блокировкой исходных заказов."""
from decimal import Decimal

from rest_framework import serializers

from .models import Order, OrderItem


class BillConflict(Exception):
    pass


class BillSelection(serializers.Serializer):
    table = serializers.CharField(max_length=32)
    guest = serializers.IntegerField(min_value=0, allow_null=True)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0"))
    # Заказ, позиция, количество и номер гостя, показанные кассиру.
    lines = serializers.ListField(allow_empty=False, child=serializers.ListField(
        min_length=4, max_length=4, child=serializers.IntegerField(min_value=0),
    ))


def prepare_bill(data, committed, sync_times, *, direct=False):
    selection = BillSelection(data=data)
    selection.is_valid(raise_exception=True)
    table, guest, amount, lines = (selection.validated_data[key] for key in ("table", "guest", "amount", "lines"))
    orders = (Order.objects.select_for_update()
              .filter(table=table, status__in=[Order.Status.OPEN, Order.Status.AWAITING], paid_at=None)
              .order_by("pk").prefetch_related("items__variant__product__category", "items__modifiers"))
    if direct:
        from payments.evotor_tablet import recover_selection, remember_selection

        original = dict(table=table, guest=guest, amount=str(amount), lines=sorted(lines))
        recovered = recover_selection(list(orders), original)
        if recovered:
            return recovered
    sources, whole, selected = [], [], []
    for order in orders:
        items = list(order.items.all())
        rows = [item for item in items if guest is None or (item.guest or 0) == guest]
        if not rows:
            continue
        if order.status != Order.Status.OPEN or committed(order):
            raise BillConflict("По этим позициям уже начат расчёт. Проверьте чек на кассе.")
        if order.payment_timing or hasattr(order, "fulfillment"):
            raise BillConflict("Этот заказ нужно рассчитать отдельно.")
        if len(items) == len(rows):
            whole.append(order)
        elif order.bonus_spent:
            raise BillConflict("Сначала отмените списание бонусов или рассчитайте весь заказ.")
        sources.append(order)
        selected.extend(rows)

    actual = [[i.order_id, i.pk, i.quantity, i.guest or 0] for i in selected]
    total = sum(i.subtotal for i in selected) - sum(o.bonus_spent for o in whole)
    if sorted(actual) != sorted(lines) or total != amount:
        raise BillConflict("Счёт изменился. Обновите стол и проверьте позиции и сумму.")
    if len(sources) == 1 and whole:
        if direct:
            remember_selection(whole[0], original)
        return whole[0]
    if len(sources) > 1 and (any(o.bonus_spent for o in sources)
                             or len({o.client_id for o in sources}) > 1
                             or any(o.public_token for o in sources)):
        raise BillConflict("Заказы с разными клиентами, гостевыми ссылками или бонусами рассчитайте отдельно.")

    # Переносим сами строки со всеми добавками и отметками складского списания.
    # Пустые заказы сохраняем в истории со ссылкой на итоговый чек.
    base = sources[0]
    target = whole[0] if whole else Order.objects.create(
        table=table, waiter=base.waiter, performer=base.performer, client=base.client, comment=base.comment,
    )
    for station, prefix in (("kitchen", "food"), ("bar", "drinks")):
        participants = [o for o in sources if any(i.order_id == o.pk and i.station == station for i in selected)]
        served = [getattr(o, prefix + "_served_at") for o in participants]
        if any(served) and not all(served):
            raise BillConflict("Часть блюд ещё не подана. Завершите подачу или рассчитайте заказы отдельно.")
        # У счетов предыдущей версии отметка могла сохраниться только на станции.
        # Переносим её и на строки, остающиеся у других гостей.
        for source, at in zip(participants, served):
            if at:
                ids = [i.pk for i in source.items.all() if i.station == station and not i.served_at]
                if ids:
                    OrderItem.objects.filter(pk__in=ids).update(served_at=at)
        setattr(target, prefix + "_served_at", max(served) if served and all(served) else None)
    OrderItem.objects.filter(pk__in=[i.pk for i in selected]).update(order=target)
    target.save(update_fields=["food_served_at", "drinks_served_at"])
    for source in whole:
        if source.pk != target.pk:
            source.status = Order.Status.MERGED
            source.merged_into = target
            source.total = 0
            source.save(update_fields=["status", "merged_into", "total"])
    active = [o.pk for o in sources if o not in whole] + [target.pk]
    for order in Order.objects.filter(pk__in=active).prefetch_related("items__variant__product__category", "items__modifiers"):
        order.recalc_total()
        order.save(update_fields=["total"])
        for station in ("kitchen", "bar"):
            sync_times(order, station)
        if order.pk == target.pk:
            target = order
    if target.payable != amount:
        raise BillConflict("Сумма чека изменилась. Проверьте стол.")
    if direct:
        remember_selection(target, original)
    return target
