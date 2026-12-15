"""Вклад меню в прибыль до общих расходов, списаний и оплаты труда."""
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal as D
from itertools import groupby

from django.db.models import Q, Sum

from orders.models import Order, OrderItem
from shifts.services import money


def percent(value, base):
    return float(round(value * 100 / base, 1)) if base > 0 else None


def ratios(report):
    revenue = D(report["revenue"])
    food = D(report["cogs"]) + D(report["write_offs"])
    labor = D(report["payroll"])
    incomplete = report["cost_missing_lines"] or report["write_offs_unpriced"]
    return {
        "food": None if incomplete else percent(food, revenue),
        "labor": percent(labor, revenue),
        "prime": None if incomplete else percent(food + labor, revenue),
        "food_amount": str(food), "prime_amount": str(food + labor),
    }


def split(total, weights):
    """Доли до копейки с точным итогом даже для нескольких одинаковых строк."""
    base = sum(weights, D(0))
    if not base:
        return [D(0)] * len(weights)
    result = []
    passed = allocated = D(0)
    for weight in weights:
        passed += weight
        cumulative = money(total * passed / base)
        result.append(cumulative - allocated)
        allocated = cumulative
    return result


@dataclass
class Group:
    name: str
    category: str = ""
    qty: int = 0
    sales: D = D(0)
    bonuses: D = D(0)
    refunds: D = D(0)
    cost: D = D(0)
    missing: int = 0
    estimated: bool = False
    variants: dict = field(default_factory=dict)

    def add(self, qty, sale, bonus, refund, cost, estimated):
        self.qty += qty
        self.sales += sale
        self.bonuses += bonus
        self.refunds += refund
        self.cost += cost or D(0)
        self.missing += int(cost is None)
        self.estimated |= estimated

    def result(self, cost, offset):
        revenue = money(self.sales - self.refunds)
        contribution = revenue - cost
        return {
            "name": self.name, "category": self.category, "qty": self.qty,
            "sales": str(money(self.sales)), "bonuses": str(money(self.bonuses)),
            "refunds": str(money(self.refunds)), "revenue": str(revenue),
            "cogs": None if self.missing else str(cost),
            "contribution": None if self.missing else str(contribution),
            "margin": None if self.missing else percent(contribution, revenue),
            "missing": self.missing, "estimated": self.estimated,
            "variants": serialize(self.variants, offset) if self.variants else [],
        }


def serialize(groups, cumulative=D(0)):
    rows = []
    for key, group in sorted(groups.items()):
        previous = money(cumulative)
        cumulative += group.cost
        rows.append({"id": key, **group.result(money(cumulative) - previous, cumulative - group.cost)})
    return sorted(rows, key=lambda r: (-D(r["revenue"]), r["name"]))


def classify(rows, metric):
    """ABC по положительным значениям. Равные значения получают один класс."""
    eligible = [r for r in rows if r[metric] is not None and D(r[metric]) > 0]
    total = sum(D(r[metric]) for r in eligible)
    passed = D(0)
    for value, matching in groupby(sorted(eligible, key=lambda r: -D(r[metric])), lambda r: D(r[metric])):
        grade = "A" if passed < total * D(".80") else "B" if passed < total * D(".95") else "C"
        for row in matching:
            row.setdefault("abc", {})[metric] = {"grade": grade, "share": percent(value, total)}
            passed += value


def menu(orders, refunds, costs):
    """Себестоимость по строкам передаёт сам P&L. Возврат относится к дате выплаты."""
    dishes, categories, channels = {}, {}, {}
    titles = {"delivery": "Доставка", "pickup": "Самовывоз", "venue": "В заведении"}
    payments = defaultdict(list)
    for pk, amount, quantities in refunds.values_list("order_id", "amount", "kassa_meta__item_quantities"):
        payments[pk].append((amount, quantities))

    sold = set(orders.values_list("pk", flat=True))
    relevant = Order.objects.filter(Q(pk__in=orders) | Q(pk__in=refunds.values("order_id")))
    lines = OrderItem.objects.filter(order__in=relevant).values(
        "id", "order_id", "unit_price", "quantity", "variant_id", "variant__label",
        "variant__product_id", "variant__product__name", "variant__product__category_id",
        "variant__product__category__name",
    ).annotate(extra=Sum("modifiers__price_delta", default=D(0))).order_by("order_id", "pk")
    grouped = groupby(lines.iterator(), lambda row: row["order_id"])
    current, items = next(grouped, (None, ()))
    fees = other = D(0)

    for order in relevant.values("pk", "total", "bonus_spent", "fulfillment__method",
                                 "fulfillment__delivery_fee").order_by("pk").iterator():
        pk = order["pk"]
        rows = []
        if current == pk:
            rows = list(items)
            current, items = next(grouped, (None, ()))
        channel = order["fulfillment__method"] or "venue"
        group = channels.setdefault(channel, Group(titles[channel]))
        weights = [(r["unit_price"] + r["extra"]) * r["quantity"] for r in rows]
        fee = order["fulfillment__delivery_fee"] or D(0)
        sale = pk in sold
        bonus = order["bonus_spent"] if sale else D(0)
        net = order["total"] - bonus if sale else D(0)
        line_bonus = split(bonus, weights)
        back = [D(0)] * len(rows)
        refunded = fee_refund = D(0)
        for amount, quantities in payments.pop(pk, []):
            refunded += amount
            if quantities:
                returned = [(r["unit_price"] + r["extra"]) * D(quantities.get(str(r["id"]), 0))
                            for r in rows]
                shares = split(amount, returned)
            else:
                # При полном возврате учитывается и услуга доставки.
                discounted = split(order["bonus_spent"], weights)
                parts = split(amount, [v - d for v, d in zip(weights, discounted)] + [fee])
                shares = parts[:-1]
                fee_refund += parts[-1]
            back = [v + d for v, d in zip(back, shares)]
        group.add(0, net, bonus, refunded, D(0), False)
        service = (fee if sale else D(0)) - fee_refund
        fees += service
        residual = net - refunded - service
        for row, weight, discount, refund in zip(rows, weights, line_bonus, back):
            if not sale and not refund:
                continue
            receipt = weight - discount if sale else D(0)
            residual -= receipt - refund
            qty = row["quantity"] if sale else 0
            cost, estimated = costs.get(row["id"], (D(0), False))
            name = row["variant__product__name"]
            category = row["variant__product__category__name"]
            dish = dishes.setdefault(row["variant__product_id"], Group(name, category))
            variant = dish.variants.setdefault(row["variant_id"], Group(row["variant__label"] or "Основной"))
            cat = categories.setdefault(row["variant__product__category_id"], Group(category))
            for target in (dish, variant, cat):
                target.add(qty, receipt, discount, refund, cost, estimated)
            group.add(qty, D(0), D(0), D(0), cost, estimated)
        if residual and sale:
            group.missing += 1
        other += residual
    if payments:
        unmatched = sum(v for values in payments.values() for v, _ in values)
        other -= unmatched
        channels["other"] = Group("Без заказа", refunds=unmatched)
    products = serialize(dishes)
    for metric in ("revenue", "contribution", "qty"):
        classify(products, metric)
    return {"dishes": products, "categories": serialize(categories), "channels": serialize(channels),
            "delivery_fees": str(money(fees)), "unallocated": str(money(other))}
