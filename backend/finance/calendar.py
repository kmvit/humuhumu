"""План ликвидности. Чтение прогноза не проводит платежей и не создаёт расходов."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Q, Sum

from .cashflow import ledger
from .expenses import following
from .models import (ExpectedReceipt, Expense, ExpenseRule, PayrollPlan,
                     PayrollPayout, SupplierBill)
from .services import money, statement


def payroll_items(today, end):
    month = today.replace(day=1)
    previous = (month - timedelta(days=1)).replace(day=1)
    plans = {p.period: p for p in PayrollPlan.objects.filter(
        Q(due__lte=end) | Q(period__in=(previous, month))
    )}
    for period in sorted({previous, month, *plans}):
        plan = plans.get(period)
        if plan and plan.due > end:
            continue
        # Аванс одного сотрудника не закрывает долг перед другим.
        rows = statement(period)["rows"]
        accrued_due = sum((max(Decimal(r["left"]), Decimal(0)) for r in rows), Decimal(0))
        estimate = plan.estimate if plan else None
        amount = accrued_due
        if estimate is not None:
            paid = money(PayrollPayout.objects.filter(period=period).aggregate(s=Sum("amount"))["s"])
            amount = max(amount, estimate - paid)
        if amount > 0:
            yield period, plan, amount, accrued_due, estimate


def forecast(today, count):
    end = today + timedelta(days=count - 1)
    book = ledger(today, today)
    available = Decimal(book["totals"]["available"])
    dates = {today + timedelta(days=i): [] for i in range(count)}
    undated, late_income = [], []

    def add(kind, pk, title, due, amount, **extra):
        event = dict(kind=kind, id=pk, title=title, due=due.isoformat() if due else None,
                     amount=str(money(amount)), overdue=bool(due and due < today), **extra)
        if due is None:
            undated.append(event)
        elif due < today and kind == "income":
            late_income.append(event)
        elif due <= end:
            dates[max(today, due)].append(event)

    for item in Expense.objects.filter(planned=True, date__lte=end).select_related("category"):
        add("expense", item.pk, item.category.name, item.date, item.amount, account=item.account,
            note=" · ".join(filter(None, (item.counterparty, item.comment))), recurring=bool(item.rule_id))

    # За пределами окна Celery продолжаем расписание в памяти от следующего
    # ещё не созданного платежа. Оплаченные и удалённые экземпляры не возвращаем.
    for rule in ExpenseRule.objects.filter(next_date__lte=end).select_related("category"):
        due = rule.next_date
        while due <= end:
            add("repeat", rule.pk, rule.category.name, due, rule.amount,
                account=rule.account, note=rule.counterparty or rule.comment)
            due = following(rule.start, due, rule.frequency)

    bills = SupplierBill.objects.filter(cancelled=False).filter(
        Q(due__lte=end) | Q(due__isnull=True)
    ).annotate(paid=Sum("payments__amount", filter=Q(payments__voided_at__isnull=True)))
    for bill in bills:
        left = money(bill.amount - money(bill.paid))
        if left > 0:
            add("supplier", bill.pk, bill.supplier, bill.due, left,
                note=bill.comment, document_date=bill.date.isoformat())

    for period, plan, amount, accrued, estimate in payroll_items(today, end):
        add("payroll", plan.pk if plan else None, "Зарплата за " + period.strftime("%m.%Y"),
            plan.due if plan else None, amount, period=period.isoformat(),
            accrued_due=str(money(accrued)), estimate=str(estimate) if estimate else None)

    for item in ExpectedReceipt.objects.filter(date__lte=end).order_by("date", "id"):
        add("income", item.pk, item.title, item.date, item.amount)

    days = []
    balance = conservative = available
    for date, events in dates.items():
        events.sort(key=lambda e: (e["due"], e["kind"], e["title"]))
        income = sum((Decimal(e["amount"]) for e in events if e["kind"] == "income"), Decimal(0))
        outgoing = sum((Decimal(e["amount"]) for e in events if e["kind"] != "income"), Decimal(0))
        balance += income - outgoing
        conservative -= outgoing
        days.append(dict(date=date.isoformat(), events=events, income=str(money(income)),
                         outgoing=str(money(outgoing)), balance=str(money(balance)),
                         conservative=str(money(conservative))))

    def scenario(key):
        lowest = min(days, key=lambda d: Decimal(d[key]))
        return {
            "first_gap": next((d["date"] for d in days if Decimal(d[key]) < 0), None),
            "minimum": lowest[key], "minimum_date": lowest["date"],
            "shortfall": str(money(max(Decimal(0), -Decimal(lowest[key])))),
            "closing": days[-1][key],
        }

    return {
        "today": today.isoformat(), "end": end.isoformat(), "days": days,
        "opening": str(available), "pending": book["totals"]["pending"],
        "accounts": [a["name"] for a in book["accounts"] if a["type"] == "account"],
        "unassigned": any(a["type"] == "unknown" and Decimal(a["balance"]) != 0 for a in book["accounts"]),
        "undated": undated, "late_income": late_income,
        "undated_total": str(money(sum(Decimal(e["amount"]) for e in undated))),
        "overdue_total": str(money(sum(Decimal(e["amount"]) for e in dates[today] if e["overdue"]))),
        "balance": scenario("balance"), "conservative": scenario("conservative"),
        "income": str(money(sum(Decimal(d["income"]) for d in days))),
        "outgoing": str(money(sum(Decimal(d["outgoing"]) for d in days))),
    }
