"""Ведомость: начислено за месяц, выплачено, остаток.

Начисления НЕ пересчитываются здесь — берутся из shifts.services.payroll,
единственного места, где живёт формула «ставка + доля бонуса − списания».
Дублировать её нельзя: разойдутся цифры в «Сменах» и «Финансах».
"""
from calendar import monthrange
from datetime import date as date_cls
from decimal import Decimal

from django.db.models import Sum

from shifts.models import Shift
from shifts.services import money, payroll

from .models import Expense, PayrollPayout


def month_bounds(period: date_cls) -> tuple[date_cls, date_cls]:
    """Первый и последний день месяца, которому принадлежит дата."""
    first = period.replace(day=1)
    last = first.replace(day=monthrange(first.year, first.month)[1])
    return first, last


def parse_month(raw: str | None, today: date_cls) -> date_cls:
    """«2026-08» или «2026-08-01» → первое число месяца. Мусор → текущий месяц."""
    if raw:
        for fmt in ("%Y-%m-%d", "%Y-%m"):
            try:
                from datetime import datetime

                return datetime.strptime(raw, fmt).date().replace(day=1)
            except ValueError:
                continue
    return today.replace(day=1)


def statement(period: date_cls) -> dict:
    """Ведомость за месяц по всей команде.

    Раздел управленческий, поэтому без фильтра по работнику: сюда попадают
    только менеджер и админ (см. finance/views.py).
    """
    first, last = month_bounds(period)

    shifts = (
        Shift.objects.filter(date__range=(first, last))
        .prefetch_related("members__user")
        .order_by("date")
    )
    rows = payroll(shifts)

    # Выплаты за этот месяц — одним запросом, а не по строке на человека
    paid_qs = PayrollPayout.objects.filter(period=first)
    paid_by_user = {
        r["user"]: r["total"]
        for r in paid_qs.values("user").annotate(total=Sum("amount"))
    }

    accrued_total = Decimal("0")
    paid_total = Decimal("0")
    for row in rows:
        accrued = Decimal(row["total"])
        paid = paid_by_user.get(row["user"], Decimal("0"))
        row["accrued"] = str(money(accrued))
        row["paid"] = str(money(paid))
        row["left"] = str(money(accrued - paid))
        row["settled"] = paid >= accrued and accrued > 0
        accrued_total += accrued
        paid_total += paid

    return {
        "period": first.isoformat(),
        "from": first.isoformat(),
        "to": last.isoformat(),
        "rows": rows,
        "totals": {
            # ФОТ за месяц — то, чего не было видно нигде
            "accrued": str(money(accrued_total)),
            "paid": str(money(paid_total)),
            "left": str(money(accrued_total - paid_total)),
            "people": len(rows),
            "shifts": shifts.count(),
        },
    }


def user_days(period: date_cls, user_id: int) -> list[dict]:
    """Расшифровка по дням: из чего сложилась сумма у конкретного работника."""
    from shifts.services import shift_report

    first, last = month_bounds(period)
    out = []
    for shift in (
        Shift.objects.filter(date__range=(first, last), members__user_id=user_id)
        .prefetch_related("members__user")
        .order_by("date")
        .distinct()
    ):
        report = shift_report(shift)
        # Ставка и бонус теперь у каждого свои (тип смены, роль, старший) —
        # берём строку этого человека, а не цифры смены «на человека».
        me = next(m for m in report["members"] if m["user"] == user_id)
        out.append(
            {
                "date": report["date"],
                "revenue": report["revenue"],
                "members_count": report["members_count"],
                "shift_type_name": me["shift_type_name"],
                "hours": me["hours"],
                "paid_hours": me["paid_hours"],
                "planned_hours": me["planned_hours"],
                "hourly": me["hourly"],
                "daily_rate": me["base"],
                "bonus_share": str(money(Decimal(me["bonus"]) + Decimal(me["senior_bonus"]))),
                # расшифровка надбавок: КПД и старшему отдельно
                "kpi": me["kpi"],
                "kpi_bonus": me["kpi_bonus"] or "0.00",
                "focus_bonus": me["focus_bonus"],
                "upsell_bonus": me["upsell_bonus"],
                "senior_bonus": me["senior_bonus"],
                "penalty_share": report["penalty_share"],
                "manual_penalty_share": report["manual_penalty_share"],
                "payout": me["payout"],
            }
        )
    return out


# ─────────────────────────────────────────────────────────────────────────
# Отчёт о прибыли за месяц
# ─────────────────────────────────────────────────────────────────────────

def report(period: date_cls) -> dict:
    return range_report(*month_bounds(period))


def sale_time(prefix=""):
    """Предоплата признаётся при оплате, даже если заказ вернули до выдачи."""
    from django.db.models import Case, F, When
    from django.db.models.functions import Coalesce
    return Case(
        When(**{prefix + "fulfillment__checkout_id__isnull": False}, then=F(prefix + "paid_at")),
        When(**{prefix + "payment_timing": "before"}, then=F(prefix + "paid_at")),
        default=Coalesce(prefix + "closed_at", prefix + "paid_at"),
    )


def refund_time():
    from django.db.models import Case, F, When
    # Для двухшагового возврата дата создания — лишь начало запроса к кассе.
    return Case(When(kassa_meta__has_key="stage", then=F("updated_at")), default=F("created_at"))


def sales_sources(first, last):
    """Единый отбор продаж и возвратов для P&L и прогноза."""
    from django.db.models import Q
    from orders.models import Order
    from payments.models import Payment
    from shifts.models import ShiftSettings

    cfg = ShiftSettings.load()
    penalty_table = cfg.penalty_table.name if cfg.penalty_table else ""

    # Возвращённые заказы из продаж не выкидываем: они были проданы и
    # приготовлены, себестоимость по ним понесена. Деньги, ушедшие назад,
    # вычитаем отдельной строкой — тем месяцем, когда их вернули.
    orders = Order.objects.alias(sale_time=sale_time()).filter(
        Q(status__in=(Order.Status.PAID, Order.Status.REFUNDED)) |
        Q(status=Order.Status.OPEN, paid_at__isnull=False),
        sale_time__date__range=(first, last),
    )
    refunds = Payment.objects.alias(refund_time=refund_time()).filter(
        purpose=Payment.Purpose.REFUND,
        status=Payment.Status.SUCCEEDED,
        refund_time__date__range=(first, last),
    )
    if penalty_table:
        orders = orders.exclude(table=penalty_table)
        refunds = refunds.exclude(order__table=penalty_table)
    return orders, refunds


def returned_portions(refunds):
    """События возврата продуктов. У Эвотора может вернуться часть строки."""
    from collections import defaultdict
    from django.db.models.functions import TruncDate

    full = {}
    partial = defaultdict(list)
    for order_id, day, quantities in refunds.annotate(day=TruncDate(refund_time())).values_list(
        "order_id", "day", "kassa_meta__item_quantities"
    ):
        if quantities:
            for pk, qty in quantities.items():
                partial[int(pk)].append((day, Decimal(qty)))
        elif order_id:
            full[order_id] = max(day, full.get(order_id, day))
    return full, partial


def range_report(first, last, *, detailed=False, analysis=False):
    """Отчёт о прибыли за период: выручка → себестоимость и списания → ФОТ → расходы.

    Закуп продуктов НЕ вычитается: расход периода — себестоимость проданного,
    а закуп это движение денег. Иначе получился бы двойной счёт, поэтому он
    идёт отдельной справочной строкой.
    """
    from decimal import Decimal as D
    from django.db.models import F, Q, Sum
    from django.db.models.functions import TruncDate

    from inventory.models import Receipt, ReceiptItem, WriteOffItem
    from payments.models import Payment
    from orders.dashboard import payment_channels
    from orders.models import Order, OrderItem
    from shifts.services import payout_reports
    from .overview import Breakdown

    breakdown = Breakdown(first, last) if detailed else None
    orders, refunds = sales_sources(first, last)
    refunded = money(refunds.aggregate(s=Sum("amount"))["s"])

    # Выручка — деньги, которые заведение получило: чек за вычетом бонусов.
    # Списанные бонусы — не доход, а скидка за счёт заведения, поэтому идут
    # отдельной строкой.
    cash, card, online, bonuses_spent, checks = payment_channels(orders)
    sales = money(cash + card + online)
    revenue = sales - refunded
    avg_check = money(sales / checks) if checks else money(0)

    if breakdown:
        channels = {"delivery": "Доставка", "pickup": "Самовывоз"}
        # За один день показываем чеки, на длинных интервалах — итоги по дням.
        dimensions = ["day", "fulfillment__method"]
        if first == last:
            dimensions.append("id")
        for row in orders.annotate(day=TruncDate(sale_time())).values(*dimensions).annotate(
            amount=Sum(F("total") - F("bonus_spent"))
        ).order_by():
            title = f"Заказ №{row['id']}" if first == last else "Продажи за день"
            breakdown.add(row["day"], "sales", channels.get(row["fulfillment__method"], "В заведении"),
                          row["amount"], title)
        for payment in refunds.annotate(day=TruncDate(refund_time())):
            breakdown.add(payment.day, "refunds", f"Заказ №{payment.order_id}", payment.amount, "Возврат")

    # Списание остаётся в дне продажи. В день возврата восстанавливаем
    # стоимость только тех продуктов, которые вернулись на склад.
    full, partial = returned_portions(refunds)
    items = OrderItem.objects.filter(
        Q(order__in=orders) | Q(pk__in=partial) |
        Q(order_id__in=full, order__status=Order.Status.REFUNDED, stock_written_off_at__isnull=True)
    ).only("order_id", "quantity", "unit_price", "portion_cost", "cost_source",
           "stock_written_off_at").order_by().annotate(
        extra=Sum("modifiers__price_delta", default=D(0)),
        day=TruncDate(sale_time("order__")), sale_status=F("order__status"),
    )
    if breakdown:
        items = items.annotate(dish=F("variant__product__name"))
    cogs = covered_revenue = turnover = D(0)
    line_costs = {}
    estimated = missing = 0
    for item in items.iterator():
        sold = item.day is not None and first <= item.day <= last
        events = [(item.day, item.quantity)] if sold else []
        if item.pk in partial:
            events.extend((day, -quantity) for day, quantity in partial[item.pk])
        elif (item.order_id in full and item.sale_status == Order.Status.REFUNDED
              and not item.stock_written_off_at):
            events.append((full[item.order_id], -item.quantity))
        qty = sum(q for _, q in events)
        if not qty and (not breakdown or len({d for d, _ in events}) < 2):
            continue
        amount = (item.unit_price + item.extra) * max(qty, 0)
        turnover += amount
        if analysis:
            line_costs[item.pk] = (None if item.portion_cost is None else item.portion_cost * qty,
                                   item.cost_source == "estimated")
        if item.portion_cost is None:
            missing += int(qty != 0)
            continue
        estimated += int(item.cost_source == "estimated" and qty != 0)
        cogs += item.portion_cost * qty
        if breakdown:
            for day, count in events:
                breakdown.add(day, "cogs", item.dish, item.portion_cost * count,
                              f"Заказ №{item.order_id} · {count} шт." if first == last else None)
        covered_revenue += amount
    cogs = money(cogs)
    coverage = covered_revenue / turnover if turnover else D(0)

    # ——— списания ———
    # Продукты, ушедшие мимо продажи: заготовка не продалась, испортилось,
    # взяли сотрудники, продали без кассы. Это тот же продуктовый расход,
    # что и себестоимость, поэтому вычитается до валовой прибыли — иначе
    # маржинальность выглядела бы лучше, чем есть. Цена — замороженная на момент
    # списания; строки без цены закупа в сумму не входят, их число видно.
    # Каждую строку округляем до копейки и только потом складываем — так
    # же, как склад показывает строки, списание и итог месяца. Округлив
    # общую сумму, получили бы расхождение в копейки с вкладкой склада.
    wo_lines = WriteOffItem.objects.filter(
        write_off__created_at__date__range=(first, last)
    ).annotate(day=TruncDate("write_off__created_at")).values_list(
        "write_off__reason", "quantity", "unit_cost", "day", "write_off__title"
    )
    reasons: dict[str, D] = {}
    write_offs_unpriced = 0
    for reason, qty, unit_cost, day, title in wo_lines:
        if unit_cost is None:
            write_offs_unpriced += 1
            continue
        if breakdown:
            breakdown.add(day, "write_offs", reason, money(qty * unit_cost), title)
        reasons[reason] = reasons.get(reason, D("0")) + money(qty * unit_cost)
    write_offs = money(sum(reasons.values(), D("0")))
    by_reason = [
        {"reason": reason, "amount": str(amount)}
        for reason, amount in sorted(reasons.items(), key=lambda r: (-r[1], r[0]))
    ]

    gross = money(revenue - cogs - write_offs)
    margin = round(float(gross / revenue) * 100, 1) if revenue else 0.0

    hours = D(0)
    incomplete_hours = False
    fot = taxes = other = fixed = variable = money(0)
    shifts = Shift.objects.filter(date__range=(first, last)).prefetch_related("members__user")
    for shift, breakdown_shift in payout_reports(shifts):
        for member in breakdown_shift["members"]:
            payout = D(member["payout"])
            fot += payout
            hours += D(member.get("hours") or 0)
            incomplete_hours |= member.get("hours") is None
            if breakdown:
                breakdown.add(shift.date, "payroll", member["name"], payout, f"Смена №{shift.pk}")

    for expense in Expense.objects.filter(date__range=(first, last), planned=False).select_related("category"):
        other += expense.amount
        if expense.kind == Expense.Kind.FIXED:
            fixed += expense.amount
        elif expense.kind == Expense.Kind.VARIABLE:
            variable += expense.amount
        if expense.category.is_tax:
            taxes += expense.amount
        if breakdown:
            key = "taxes" if expense.category.is_tax else "operating_expenses"
            breakdown.add(expense.date, key, expense.category.name, expense.amount,
                          expense.comment or f"Расход №{expense.pk}")
    profit = money(gross - fot - other)

    # справочно: сколько закупили продуктов (движение денег, не расход периода)
    purchases = money(
        ReceiptItem.objects.filter(
            receipt__in=Receipt.objects.filter(created_at__date__range=(first, last)),
            unit_cost__isnull=False,
        ).aggregate(s=Sum(F("quantity") * F("unit_cost")))["s"]
    )

    result = {
        **(breakdown.summary() if breakdown else {}),
        "period": first.isoformat(),
        "from": first.isoformat(),
        "to": last.isoformat(),
        "taxes": str(money(taxes)),
        "operating_expenses": str(money(other - taxes)),
        "operating_profit": str(money(profit + taxes)),
        "costs": str(money(revenue - profit)),
        "profit_margin": round(float(profit / revenue) * 100, 1) if revenue > 0 else None,
        "revenue": str(revenue),
        "sales": str(sales),
        "refunds": str(refunded),
        "checks": checks,
        "avg_check": str(avg_check),
        "cash": str(money(cash)),
        "card": str(money(card)),
        "online": str(money(online)),
        "bonuses_spent": str(money(bonuses_spent)),
        "cogs": str(cogs),
        "write_offs": str(write_offs),
        # по причинам, от большей суммы к меньшей — «куда ушли продукты»
        "write_offs_by_reason": by_reason,
        # строк списания без цены закупа: в сумму не вошли
        "write_offs_unpriced": write_offs_unpriced,
        "gross": str(gross),
        "margin": margin,
        "payroll": str(fot),
        "expenses": str(other),
        "profit": str(profit),
        "purchases": str(purchases),
        "cost_coverage": round(float(coverage) * 100, 1),
        "cost_estimated_lines": estimated,
        "cost_missing_lines": missing,
        "is_estimate": bool(missing or estimated or write_offs_unpriced),
    }

    if analysis:
        from .profitability import menu
        result["menu"] = menu(orders, refunds, line_costs)
        unclassified = other - variable - fixed
        contribution = gross - variable
        result["economics"] = {
            "hours": None if incomplete_hours else str(money(hours)),
            "revenue_hour": str(money(revenue / hours)) if hours and not incomplete_hours else None,
            "payroll_hour": str(money(fot / hours)) if hours and not incomplete_hours else None,
            "fixed": str(fixed + fot), "variable": str(variable + cogs + write_offs),
            "unclassified": str(unclassified),
            "break_even": str(money((fixed + fot) * revenue / contribution))
            if contribution > 0 and revenue > 0 and not unclassified and not result["is_estimate"] else None,
        }
    return result
