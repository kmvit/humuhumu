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

def _cost_per_portion(variant_ids) -> tuple[dict[int, Decimal], set[int]]:
    """Себестоимость порции по тех. карте и множество вариантов с полной картой.

    Карты живут на вариантах блюд — у «0,33» и «0,7» расход свой. Вариант
    считается покрытым, только если у него есть тех. карта И у всех её
    товаров известна цена закупа. Иначе себестоимость занижена, и говорить
    о прибыли как о факте нельзя.
    """
    from inventory.models import RecipeItem
    from inventory.services import last_unit_costs

    rows = list(
        RecipeItem.objects.filter(variant_id__in=list(variant_ids))
        .values("variant_id", "item_id", "quantity")
    )
    costs = last_unit_costs({r["item_id"] for r in rows})

    per_variant: dict[int, Decimal] = {}
    complete: dict[int, bool] = {}
    for r in rows:
        unit = costs.get(r["item_id"])
        per_variant[r["variant_id"]] = per_variant.get(
            r["variant_id"], Decimal("0")
        ) + (r["quantity"] * (unit or Decimal("0")))
        complete[r["variant_id"]] = complete.get(r["variant_id"], True) and unit is not None

    covered = {vid for vid, ok in complete.items() if ok}
    return per_variant, covered


def report(period: date_cls) -> dict:
    """Отчёт о прибыли за месяц: выручка → себестоимость и списания → ФОТ → расходы.

    Закуп продуктов НЕ вычитается: расход периода — себестоимость проданного,
    а закуп это движение денег. Иначе получился бы двойной счёт, поэтому он
    идёт отдельной справочной строкой.
    """
    from django.db.models import Count, F, Q, Sum
    from decimal import Decimal as D

    from inventory.models import Receipt, ReceiptItem, WriteOffItem
    from payments.models import Payment
    from orders.models import Order, OrderItem
    from shifts.models import ShiftSettings

    first, last = month_bounds(period)
    cfg = ShiftSettings.load()
    penalty_table = cfg.penalty_table.name if cfg.penalty_table else ""

    # Возвращённые заказы из продаж не выкидываем: они были проданы и
    # приготовлены, себестоимость по ним понесена. Деньги, ушедшие назад,
    # вычитаем отдельной строкой — тем месяцем, когда их вернули.
    orders = Order.objects.filter(
        Q(fulfillment__checkout_id__isnull=True, closed_at__date__range=(first, last),
          status__in=(Order.Status.PAID, Order.Status.REFUNDED))
        | Q(fulfillment__checkout_id__isnull=False, paid_at__date__range=(first, last),
            status__in=(Order.Status.OPEN, Order.Status.PAID, Order.Status.REFUNDED))
    )
    refunds = Payment.objects.filter(
        purpose=Payment.Purpose.REFUND,
        status=Payment.Status.SUCCEEDED,
        created_at__date__range=(first, last),
    )
    if penalty_table:
        orders = orders.exclude(table=penalty_table)
        refunds = refunds.exclude(order__table=penalty_table)
    refunded = money(refunds.aggregate(s=Sum("amount"))["s"])

    # Выручка — деньги, которые заведение получило: чек за вычетом бонусов.
    # Списанные бонусы — не доход, а скидка за счёт заведения, поэтому идут
    # отдельной строкой, иначе нал+карта не сойдутся с выручкой.
    paid_money = F("total") - F("bonus_spent")
    agg = orders.aggregate(
        # не называем алиас total: он перекрыл бы одноимённое поле в Sum ниже
        received=Sum(paid_money),
        turnover=Sum("total"),
        delivery_fees=Sum("fulfillment__delivery_fee", filter=Q(fulfillment__checkout_id__isnull=False)),
        bonuses=Sum("bonus_spent"),
        checks=Count("id"),
    )
    sales = money(agg["received"])
    revenue = sales - refunded
    turnover = money(agg["turnover"]) - money(agg["delivery_fees"])
    bonuses_spent = money(agg["bonuses"])
    checks = agg["checks"] or 0
    # Средний чек — про продажи, а не про деньги после возвратов: иначе один
    # возврат обнулит «средний чек» у честно пробитых заказов.
    avg_check = money(sales / checks) if checks else money(0)

    by_method = {
        row["pay_method"]: money(row["s"])
        for row in orders.values("pay_method").annotate(s=Sum(paid_money))
    }

    # ——— себестоимость проданного ———
    # Если при возврате продукты вернули на склад (позиция больше не числится
    # списанной), расхода не было — такую позицию в себестоимость не берём.
    # А вылитый кофе остаётся: продукты потрачены, деньги отданы — это убыток.
    items = OrderItem.objects.filter(order__in=orders)
    restocked = items.filter(
        order__status=Order.Status.REFUNDED, stock_written_off_at__isnull=True
    )
    turnover -= money(
        restocked.aggregate(s=Sum(F("unit_price") * F("quantity")))["s"]
    )
    sold = list(
        items.exclude(pk__in=restocked.values("pk"))
        .values("variant_id")
        .annotate(qty=Sum("quantity"), sum=Sum(F("unit_price") * F("quantity")))
    )
    per_portion, covered_ids = _cost_per_portion([s["variant_id"] for s in sold])

    cogs = money(0)
    covered_revenue = money(0)
    for s in sold:
        vid = s["variant_id"]
        if vid in covered_ids:
            cogs += per_portion.get(vid, D("0")) * s["qty"]
            covered_revenue += money(s["sum"])
    cogs = money(cogs)

    # доля оборота, у которой известна себестоимость, — мера честности отчёта.
    # Считаем от товарооборота по меню: covered_revenue сложен из цен позиций,
    # и делить его на выручку за вычетом бонусов — сравнивать разные величины.
    coverage = (
        float(covered_revenue / turnover) if turnover else 0.0
    )

    # ——— списания ———
    # Продукты, ушедшие мимо продажи: заготовка не продалась, испортилось,
    # взяли сотрудники, продали без кассы. Это тот же продуктовый расход,
    # что и себестоимость, поэтому вычитается до валовой прибыли — иначе
    # наценка выглядела бы лучше, чем есть. Цена — замороженная на момент
    # списания; строки без цены закупа в сумму не входят, их число видно.
    # Каждую строку округляем до копейки и только потом складываем — так
    # же, как склад показывает строки, списание и итог месяца. Округлив
    # общую сумму, получили бы расхождение в копейки с вкладкой склада.
    wo_lines = WriteOffItem.objects.filter(
        write_off__created_at__date__range=(first, last)
    ).values_list("write_off__reason", "quantity", "unit_cost")
    reasons: dict[str, D] = {}
    write_offs_unpriced = 0
    for reason, qty, unit_cost in wo_lines:
        if unit_cost is None:
            write_offs_unpriced += 1
            continue
        reasons[reason] = reasons.get(reason, D("0")) + money(qty * unit_cost)
    write_offs = money(sum(reasons.values(), D("0")))
    by_reason = [
        {"reason": reason, "amount": str(amount)}
        for reason, amount in sorted(reasons.items(), key=lambda r: (-r[1], r[0]))
    ]

    gross = money(revenue - cogs - write_offs)
    margin = round(float(gross / revenue) * 100, 1) if revenue else 0.0

    fot = money(D(statement(period)["totals"]["accrued"]))
    other = money(
        Expense.objects.filter(date__range=(first, last)).aggregate(s=Sum("amount"))["s"]
    )
    profit = money(gross - fot - other)

    # справочно: сколько закупили продуктов (движение денег, не расход периода)
    purchases = money(
        ReceiptItem.objects.filter(
            receipt__in=Receipt.objects.filter(created_at__date__range=(first, last)),
            unit_cost__isnull=False,
        ).aggregate(s=Sum(F("quantity") * F("unit_cost")))["s"]
    )

    return {
        "period": first.isoformat(),
        "from": first.isoformat(),
        "to": last.isoformat(),
        "revenue": str(revenue),
        "sales": str(sales),
        "refunds": str(refunded),
        "checks": checks,
        "avg_check": str(avg_check),
        "cash": str(by_method.get("cash", money(0))),
        "card": str(by_method.get("card", money(0))),
        "bonuses_spent": str(bonuses_spent),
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
        # честность: пока себестоимость известна не по всей выручке,
        # прибыль — оценка сверху, а не факт
        "cost_coverage": round(coverage * 100, 1),
        "is_estimate": coverage < 0.995,
    }
