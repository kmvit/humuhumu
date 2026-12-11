"""Read-only fiscal confirmations for demo; no financial commands are issued here."""
from collections import defaultdict
from datetime import timedelta, datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from uuid import UUID
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from .models import Payment, EvotorLanTransfer
from orders.models import Order


def number(value, places=2):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n <= 0 or n.as_tuple().exponent < -places:
            raise ValueError
        return n
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError('Некорректная сумма или количество возврата. Нужна сверка.')


def item_key(item):
    return (item.display_name + (' · ' + item.options_text if item.options_text else ''), item.unit_price + item.modifiers_total)


def refunds_for(order):
    return Payment.objects.filter(order=order, provider='evotor_cloud', purpose=Payment.Purpose.REFUND, status=Payment.Status.SUCCEEDED)


def reconcile_stock(order, original):
    """Restore actual historical debits, never today's recipe; cumulative rounding avoids drift.

    Also called after demo readiness writes, so a refund made before preparation
    cannot leave the refunded portions deducted when the remainder is cooked.
    """
    from inventory.models import StockMovement
    quantities = defaultdict(Decimal)
    for refund in refunds_for(order):
        for item_id, qty in refund.kassa_meta['item_quantities'].items():
            quantities[int(item_id)] += Decimal(qty)
    meta = dict(original.kassa_meta)
    returned = dict(meta.get('evotor_stock_returned', {}))
    items = list(order.items.all())
    for item in items:
        qty = quantities[item.pk]
        if not qty or not item.stock_written_off_at:
            continue  # Nothing was deducted yet.
        if qty > item.quantity:
            raise ValidationError('Возврат превышает количество позиции на складе.')
        comment = f'Заказ №{order.pk} · {item.display_name}' + (f' ({item.options_text})' if item.options_text else '')
        # Legacy stock journal has no order-item FK. Never guess between identical rows.
        if len(comment) > 300 or sum((i.display_name, i.options_text) == (item.display_name, item.options_text) for i in items) != 1:
            raise ValidationError('Склад: неоднозначная позиция. Нужна сверка списания.')
        movements = list(StockMovement.objects.filter(kind=StockMovement.Kind.SALE, comment=comment).select_related('item').order_by('item_id'))
        if any(not item.stock_written_off_at - timedelta(seconds=5) <= m.created_at <= item.stock_written_off_at for m in movements):
            raise ValidationError('Склад: история списаний неоднозначна. Нужна сверка.')
        if len({m.item_id for m in movements}) != len(movements):
            raise ValidationError('Склад: несколько списаний одной позиции. Нужна сверка.')
        for movement in movements:
            if movement.delta >= 0:
                raise ValidationError('Склад: некорректное исходное списание.')
            target = (-movement.delta * qty / item.quantity).quantize(Decimal('.001'))
            previous = Decimal(returned.get(str(movement.pk), '0'))
            if target < previous:
                raise ValidationError('Склад: изменился ранее учтённый возврат.')
            if target > previous:
                movement.item.apply_movement(target - previous, StockMovement.Kind.RETURN,
                    comment=f'Эвотор: возврат заказа №{order.pk}, позиция {item.pk}, списание {movement.pk}')
                returned[str(movement.pk)] = str(target)
    meta['evotor_stock_returned'] = returned
    original.kassa_meta = meta
    original.save(update_fields=['kassa_meta', 'updated_at'])


def reconcile_bonuses(order, original, cumulative):
    from loyalty.models import BonusTransaction, LoyaltyMember
    from loyalty.services import _apply
    earned = BonusTransaction.objects.filter(order=order, type=BonusTransaction.Type.EARN).aggregate(s=Sum('amount'))['s'] or Decimal(0)
    target = (earned * cumulative / original.amount).quantize(Decimal('1'), rounding=ROUND_DOWN)
    previous = Decimal(original.kassa_meta.get('evotor_bonus_reversed', '0'))
    if target > previous and order.client_id:
        member = LoyaltyMember.objects.select_for_update().filter(user_id=order.client_id).first()
        if member:
            amount = min(target - previous, member.balance)
            if amount > 0:
                _apply(member, type_=BonusTransaction.Type.ADJUST, amount=-amount, order=order,
                    comment=f'Эвотор: возврат по заказу №{order.pk}')
    original.kassa_meta['evotor_bonus_reversed'] = str(target)
    original.save(update_fields=['kassa_meta', 'updated_at'])


@transaction.atomic
def record_refund(event):
    if not isinstance(event, dict) or event.get('status') != 'receipt_refunded':
        raise ValidationError('Нет подтверждения завершённого возврата.')
    try:
        receipt = str(UUID(str(event.get('receipt_uuid'))))
        base = str(UUID(str(event.get('base_receipt_uuid'))))
        device = str(UUID(str(event.get('device_id'))))
        if receipt == base or type(event.get('session_number')) is not int or event['session_number'] <= 0:
            raise ValueError
        if not str(event.get('receipt_number', '')).isdigit() or int(event['receipt_number']) <= 0:
            raise ValueError
        if type(event.get('completed_at')) is not int or event['completed_at'] <= 0:
            raise ValueError
        completed_at = datetime.fromtimestamp(event['completed_at'] / 1000, tz=dt_timezone.utc)
        if completed_at > timezone.now() + timedelta(minutes=5):
            raise ValueError
    except (ValueError, TypeError, OverflowError, OSError):
        raise ValidationError('Нет точной связи с исходным чеком или реквизитов возврата. Нужна сверка.')
    original = Payment.objects.filter(external_id=f'evotor:{device}:{base}', provider='evotor_cloud', purpose=Payment.Purpose.ORDER).first()
    if not original or not original.order_id:
        raise ValidationError('Исходная оплата ещё не найдена. Возврат сохранён для сверки.')
    order = Order.objects.select_for_update().get(pk=original.order_id)
    original = Payment.objects.select_for_update().get(pk=original.pk)
    transfer = EvotorLanTransfer.objects.get(order=order)
    if transfer.payload.get('transport') != 'cloud_demo' or transfer.payload.get('device_id') != device:
        raise ValidationError('Возврат относится к другой кассе.')
    external_id = f'evotor-refund:{device}:{receipt}'
    old = Payment.objects.filter(external_id=external_id).first()
    if old:
        if old.order_id != order.pk or old.kassa_meta.get('event') != event:
            raise ValidationError('Реквизиты сохранённого возврата отличаются.')
        return {'order_id': order.pk, 'refund_id': old.pk}
    spent = Decimal(transfer.payload.get('bonus_spent', 0))
    if original.status != Payment.Status.SUCCEEDED or (order.bonus_spent or 0) != spent:
        raise ValidationError('Исходная оплата требует сверки.')
    if event.get('method') not in ('cash', 'card') or event.get('method') != original.method or str(event.get('discount')) not in ('0', '0.0', '0.00'):
        raise ValidationError('Способ оплаты или скидка возврата требуют сверки.')
    amount = number(event.get('amount'))
    rows = event.get('positions')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValidationError('Нет позиций возврата.')
    items = list(order.items.all())
    expected = defaultdict(Decimal)
    for row in transfer.payload['positions']:
        expected[(row['name'], Decimal(row['price']))] += Decimal(row['quantity'])
    if Decimal(transfer.payload['total']) != original.amount:
        raise ValidationError('Заказ изменился после оплаты. Нужна сверка возврата.')
    if spent:
        from .evotor_cloud_bonus import discounted_refund_map
        owners = discounted_refund_map(items, transfer.payload)
    else:
        actual = defaultdict(Decimal)
        owners = {}
        for item in items:
            key = item_key(item)
            actual[key] += item.quantity
            owners[key] = None if key in owners else item.pk
        if expected != actual:
            raise ValidationError('Заказ изменился после оплаты. Нужна сверка возврата.')
    quantities = defaultdict(Decimal)
    fiscal_quantities = defaultdict(Decimal)
    total = Decimal(0)
    for row in rows:
        if not isinstance(row, dict):
            raise ValidationError('Некорректная позиция возврата.')
        price, qty = number(row.get('price')), number(row.get('quantity'), 3)
        if not isinstance(row.get('name'), str):
            raise ValidationError('Некорректное название позиции возврата.')
        key = row['name'], price
        item_id = owners.get(key)
        if item_id is None:
            raise ValidationError('Позиция возврата не сопоставлена однозначно с заказом. Нужна сверка.')
        quantities[item_id] += qty
        fiscal_quantities[key] += qty
        total += price * qty
    if total != amount:
        raise ValidationError('Сумма возврата не совпадает с возвращёнными позициями.')
    prior = list(refunds_for(order))
    if spent:
        # A discounted order item may span two unit prices. Each fiscal row,
        # including its previously returned quantity, has its own ceiling.
        for refund in prior:
            for row in refund.kassa_meta['event']['positions']:
                fiscal_quantities[row['name'], Decimal(str(row['price']))] += Decimal(str(row['quantity']))
        if any(qty > expected[key] for key, qty in fiscal_quantities.items()):
            raise ValidationError('Количество возвратов по этой цене превышает количество в чеке.')
    if Payment.objects.filter(order=order, purpose=Payment.Purpose.REFUND).exclude(pk__in=[p.pk for p in prior]).exists():
        raise ValidationError('По заказу есть другой возврат. Нужна сверка.')
    cumulative = amount + sum((p.amount for p in prior), Decimal(0))
    if cumulative > original.amount:
        raise ValidationError('Сумма возвратов превышает исходную оплату.')
    for item in items:
        old_qty = sum((Decimal(p.kassa_meta['item_quantities'].get(str(item.pk), '0')) for p in prior), Decimal(0))
        if quantities[item.pk] + old_qty > item.quantity:
            raise ValidationError('Количество возвратов превышает проданное.')
    refund = Payment.objects.create(order=order, purpose=Payment.Purpose.REFUND, status=Payment.Status.SUCCEEDED,
        provider='evotor_cloud', external_id=external_id, amount=amount, method=event['method'], kassa_receipt_id=receipt,
        kassa_meta={'event': event, 'original_payment_id': original.pk,
                    'item_quantities': {str(k): str(v) for k, v in quantities.items() if v}})
    Payment.objects.filter(pk=refund.pk).update(created_at=completed_at)
    reconcile_stock(order, original)
    reconcile_bonuses(order, original, cumulative)
    if cumulative == original.amount:
        if spent:
            from loyalty.services import return_for_order
            if return_for_order(order, refund=True) is None:
                raise ValidationError('Не найдена бонусная карта для полного возврата баллов.')
        original.status = Payment.Status.REFUNDED
        original.save(update_fields=['status', 'updated_at'])
        order.status = Order.Status.REFUNDED
        order.refunded_at = max([completed_at] + [p.created_at for p in prior])
        order.save(update_fields=['status', 'refunded_at'])
    return {'order_id': order.pk, 'refund_id': refund.pk, 'amount': str(amount), 'refunded_total': str(cumulative)}
