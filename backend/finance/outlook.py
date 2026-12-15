"""Месячный прогноз. Факты берутся из P&L и не записываются обратно в учёт."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal as D

from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import Q, Sum

from orders.models import OrderItem
from shifts.services import money
from .models import Expense, ExpenseCategory, PayrollPlan
from .profitability import ratios
from .services import month_bounds, range_report, returned_portions, sales_sources

DAY = timedelta(days=1)
ZERO = D("0.00")


def fmt(number):
    return f"{D(str(number)):,.2f}".rstrip("0").rstrip(".").replace(",", "\u00a0").replace(".", ",")


def weekday_rates(rows):
    # Не приписываем нулевые дни периоду до первой продажи.
    start = next((i for i, row in enumerate(rows) if D(row["sales"]) > 0), len(rows))
    sample = rows[start:]
    if len(sample) < 7 or sum(D(d["sales"]) > 0 for d in sample) < 3:
        return {}, len(sample)
    rates = {}
    for weekday in range(7):
        group = [d for d in sample if date.fromisoformat(d["date"]).weekday() == weekday]
        rates[weekday] = {
            k: money(max(ZERO, sum(D(d[k]) for d in group) / len(group)))
            for k in ("revenue", "payroll")
        }
    return rates, len(sample)


def expense_plan(first, last, through):
    # Будущие расходы с датой признания в этом месяце включаем один раз,
    # в том числе если поставщику заплатили заранее.
    planned = variable = ZERO
    totals = defaultdict(D)
    cats = {c.pk: c for c in ExpenseCategory.objects.all()}
    for item in Expense.objects.filter(date__range=(first, last)):
        totals[item.category_id] += item.amount
        if cats[item.category_id].parent_id:
            totals[cats[item.category_id].parent_id] += item.amount
        if item.planned or item.date > through:
            planned += item.amount
            if item.kind == Expense.Kind.VARIABLE:
                variable += item.amount
    budgets = [
        {"name": c.name, "amount": str(money(totals[c.pk])), "limit": str(c.monthly_limit)}
        for c in cats.values() if c.monthly_limit
    ]
    return planned, variable, budgets


def project(today, last, actual, history, planned, scheduled_variable, wage_plan, variable_base):
    rates, sample = weekday_rates(history["days"])
    daily = []
    observed = D(actual["days"][-1]["revenue"])
    future_sales = future_wages = ZERO
    if rates:
        for i in range((last - today).days + 1):
            day = today + i * DAY
            rate = rates[day.weekday()]
            # Сегодня добавляем только остаток ожидаемого оборота.
            sales = max(ZERO, rate["revenue"] - (max(ZERO, observed) if not i else ZERO))
            wages = max(ZERO, rate["payroll"] - (D(actual["days"][-1]["payroll"]) if not i else ZERO))
            future_wages += wages
            future_sales += sales
            daily.append({"date": day.isoformat(), "revenue": str(sales)})
    result = {"sample": sample, "days": daily, "revenue": None, "profit": None, "expenses": None,
              "payroll": None, "products": None, "planned": str(planned), "reason": None,
              "wage_plan": wage_plan is not None, "estimated": actual["is_estimate"] or history["is_estimate"]}
    if not rates or D(history["revenue"]) <= 0:
        result["reason"] = "history"
        return result
    revenue = D(actual["revenue"]) + future_sales
    scale = future_sales / D(history["revenue"])
    result["revenue"] = str(money(revenue))
    # План и темп переменных расходов не складываем — в них могут быть одни и те же счета.
    expenses = D(actual["expenses"]) + planned + max(ZERO, money(variable_base * scale) - scheduled_variable)
    result["expenses"] = str(expenses)
    wages = D(actual["payroll"])
    if wage_plan is not None:
        wages = max(wages, wage_plan)
    elif D(history["payroll"]) > 0:
        wages += future_wages
    else:
        result["reason"] = "payroll"
        return result
    result["payroll"] = str(money(wages))
    if any(r["cost_missing_lines"] or r["write_offs_unpriced"] or r["menu"]["unallocated"] != "0.00"
           for r in (actual, history)):
        result["reason"] = "cost"
        return result
    products = D(actual["cogs"]) + D(actual["write_offs"]) + money(
        (D(history["cogs"]) + D(history["write_offs"])) * scale
    )
    result["products"] = str(products)
    result["profit"] = str(money(revenue - products - wages - expenses))
    return result


def portions(first, last):
    """Сравнимы только одинаковые варианты и наборы опций с зафиксированной ценой."""
    orders, refunds = sales_sources(first, last)
    full, partial = returned_portions(refunds)
    rows = (OrderItem.objects.filter(order__in=orders, cost_source="fixed", portion_cost__isnull=False)
            .exclude(order_id__in=full, order__status="refunded", stock_written_off_at__isnull=True)
            .annotate(options=ArrayAgg("modifiers__modifier_id", ordering="modifiers__modifier_id",
                                       filter=Q(modifiers__modifier_id__isnull=False)))
            .values("id", "variant_id", "variant__product__name", "variant__label", "options",
                    "quantity", "portion_cost").order_by())
    grouped = defaultdict(lambda: [0, ZERO])
    for row in rows.iterator():
        name = f'{row["variant__product__name"]} {row["variant__label"]}'.strip()
        key = (row["variant_id"], tuple(row["options"] or []), name)
        qty = row["quantity"] - sum(n for _, n in partial.get(row["id"], ()))
        if qty > 0:
            grouped[key][0] += qty
            grouped[key][1] += qty * row["portion_cost"]
    return grouped


def weekday_gap(rows, limit):
    """Дни с повторным превышением цели. Неполный сегодняшний день исключён."""
    names = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
    candidates = []
    for index, name in enumerate(names):
        days = [d for d in rows if date.fromisoformat(d["date"]).weekday() == index and D(d["payroll"]) > 0]
        if sum(D(d["payroll"]) > D(d["revenue"]) * limit / 100 for d in days) < 2:
            continue
        sales = sum(D(d["revenue"]) for d in days)
        payroll = sum(D(d["payroll"]) for d in days)
        if sales > 0 and payroll > sales * limit / 100:
            candidates.append((payroll - sales * limit / 100, name, len(days), payroll * 100 / sales))
    return max(candidates, default=None)


def recommendations(actual, targets, budgets, first, through, projection):
    result = []

    def add(kind, label, amount, evidence, action, section):
        if money(amount) > 0:
            result.append(dict(kind=kind, label=label, amount=str(money(amount)),
                               evidence=evidence, action=action, section=section))

    previous_month = month_bounds(first - DAY)
    previous_fixed = Expense.objects.filter(
        date__range=previous_month, kind=Expense.Kind.FIXED, planned=False
    ).exclude(category_id__in=Expense.objects.filter(
        date__range=month_bounds(first)
    ).values("category_id")).values("category__name").annotate(total=Sum("amount")).order_by()
    if projection:
        for prior in previous_fixed:
            add("fixed", prior["category__name"], prior["total"],
                "В прошлом месяце был постоянный расход. В этом месяце статья пока пуста.",
                "Проверьте, нужно ли запланировать платёж. В прогноз он не включён.", "expenses")

    for row in budgets:
        add("budget", row["name"], D(row["amount"]) - D(row["limit"]),
            f'С учётом плана {fmt(row["amount"])} ₽ при лимите {fmt(row["limit"])} ₽.',
            "Проверьте операции статьи и запланированные платежи.", "expenses")

    for dish in actual["menu"]["dishes"]:
        if dish["contribution"] is not None and dish["qty"] and not dish["estimated"]:
            add("loss", dish["name"], -D(dish["contribution"]),
                f'Выручка после возвратов {fmt(dish["revenue"])} ₽, продукты {fmt(dish["cogs"])} ₽.',
                "Проверьте возвраты, стоимость порции и цену в меню.", "analysis")

    previous = portions(*previous_month)
    if previous:
        for key, (qty, total) in portions(first, through).items():
            if key not in previous:
                continue
            old_qty, old_total = previous[key]
            old, new = old_total / old_qty, total / qty
            add("portion", key[2] + (" с опциями" if key[1] else ""), (new - old) * qty,
                f"Порция стоила {fmt(money(old))} ₽ в прошлом месяце и {fmt(money(new))} ₽ в этом. Продано {fmt(qty)} шт.",
                "Сравните закупочные цены и расход ингредиентов по техкарте.", "analysis")

    revenue = D(actual["revenue"])
    if targets and revenue > 0:
        for key, value, title, action in (
            ("food", D(actual["cogs"]) + D(actual["write_offs"]), "Продукты и списания",
             "Проверьте списания и себестоимость популярных блюд."),
            ("labor", D(actual["payroll"]), "Оплата труда", "Проверьте загрузку смен и начисления."),
        ):
            limit = getattr(targets, key)
            if limit is None or (key == "food" and actual["is_estimate"]):
                continue
            add(key, title, value - revenue * limit / 100,
                f"Фактическая доля {fmt(ratios(actual)[key])}% при цели {fmt(limit)}%.",
                action, "payroll" if key == "labor" else "analysis")
    if targets and targets.labor is not None:
        gap = weekday_gap(actual["days"][:-1] if projection else actual["days"], targets.labor)
        if gap:
            excess, name, count, share = gap
            add("weekday", name, excess,
                f"За {count} дн. с начислениями зарплата составила {fmt(share)}% выручки при цели {fmt(targets.labor)}%.",
                "Сопоставьте загрузку зала с числом сотрудников в эти дни.", "payroll")
    if targets:
        for key, label in (("profit", "Прибыль"), ("revenue", "Выручка"), ("expenses", "Прочие расходы")):
            goal = getattr(targets, key)
            value = projection[key] if projection else actual[key]
            if goal is None or value is None or (key == "profit" and actual["is_estimate"]):
                continue
            delta = D(value) - goal if key == "expenses" else goal - D(value)
            add("plan", label, delta, f'{"Прогноз" if projection else "Факт"} {fmt(value)} ₽ при плане {fmt(goal)} ₽.',
                "Проверьте план расходов." if key == "expenses" else "Сравните вклад блюд и каналов продаж.",
                "expenses" if key == "expenses" else "analysis")
    return sorted(result, key=lambda row: -D(row["amount"]))


def outlook(first, today, target):
    _, last = month_bounds(first)
    through = min(today, last)
    planned, scheduled_variable, budgets = expense_plan(first, last, through)
    result = dict(today=today.isoformat(), month=first.isoformat(), end=last.isoformat(),
                  budgets=budgets, actual=None, projection=None, recommendations=[])
    if first > today:
        return result
    actual = range_report(first, through, detailed=True, analysis=True)
    stats = ratios(actual)
    result["actual"] = {key: actual[key] for key in ("revenue", "profit", "expenses", "is_estimate")}
    result["actual"].update(food=stats["food"], labor=stats["labor"],
                            days=[{"date": d["date"], "revenue": d["revenue"]} for d in actual["days"]])
    if today <= last:
        start = today - 28 * DAY
        history = range_report(start, today - DAY, detailed=True, analysis=True)
        wages = PayrollPlan.objects.filter(period=first).values_list("estimate", flat=True).first()
        variable = Expense.objects.filter(date__range=(start, today - DAY), planned=False,
                                          kind=Expense.Kind.VARIABLE).aggregate(s=Sum("amount"))["s"] or ZERO
        result["projection"] = project(today, last, actual, history, planned, scheduled_variable, wages, variable)
    result["recommendations"] = recommendations(actual, target, budgets, first, through, result["projection"])
    return result
