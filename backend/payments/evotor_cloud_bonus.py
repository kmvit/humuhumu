"""Use positive fiscal unit prices and retain their order-item mapping for refunds."""
from collections import defaultdict
from decimal import Decimal

from rest_framework.exceptions import ValidationError

from .receipt import KOPECK


def discount_positions(items, positions, total, spent):
    quantities = [p['quantity'] for p in positions]
    cash = total - spent
    if spent <= 0 or spent != spent.to_integral_value() or cash < max(Decimal(1), sum(quantities) * KOPECK):
        raise ValidationError("Снизьте списание бонусов: в чеке должен остаться минимум 1 ₽ и по копейке на единицу.")
    # Reserve one kopeck per unit. Distribute the discount over the remaining
    # cents by largest remainder, so neither the payment nor a unit price rounds to zero.
    capacities = [(int(Decimal(p['price']) / KOPECK) - 1) * p['quantity'] for p in positions]
    available = sum(capacities)
    cents = int(spent / KOPECK)
    parts = [divmod(cents * capacity, available) for capacity in capacities]
    shares = [share for share, _ in parts]
    for i in sorted(range(len(parts)), key=lambda i: -parts[i][1])[:cents - sum(shares)]:
        shares[i] += 1
    result = []
    owners = {}
    for item, row, share in zip(items, positions, shares):
        qty = row['quantity']
        unit = int(Decimal(row['price']) / KOPECK)
        lower, higher_count = divmod(unit * qty - share, qty)
        for price_cents, count in ((lower, qty - higher_count), (lower + 1, higher_count)):
            if not count:
                continue
            price = price_cents * KOPECK
            if price >= 10_000_000 or count > 10_000 or len(row['name'].encode('utf-16-le')) // 2 > 128:
                raise ValidationError("Цена, количество или длина названия превышают лимит позиции Эвотора.")
            if owners.setdefault((row['name'], price), item.pk) != item.pk:
                raise ValidationError("После скидки одинаковые позиции нельзя различить при возврате. Объедините их до списания бонусов.")
            result.append({**row, 'quantity': count, 'price': str(price), 'gross_price': row['price'], 'item_id': item.pk})
    if len(result) > 100:
        raise ValidationError("После распределения бонусов в чеке больше 100 позиций.")
    return result


def discounted_refund_map(items, payload):
    """Match the current gross order to the immutable mapping in the sale receipt."""
    gross = defaultdict(Decimal)
    owners = {}
    for row in payload['positions']:
        gross[(row['item_id'], row['name'], Decimal(row['gross_price']))] += row['quantity']
        owners[(row['name'], Decimal(row['price']))] = row['item_id']
    actual = {(item.pk, item.display_name + (' · ' + item.options_text if item.options_text else ''),
               item.unit_price + item.modifiers_total): item.quantity for item in items}
    if gross != actual:
        raise ValidationError("Заказ изменился после оплаты. Нужна сверка возврата.")
    return owners
