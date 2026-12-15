"""ДДС. Для автоматических операций единственный источник — исходные документы."""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Case, CharField, DateField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce, TruncDate

from payments.acquiring import acquirers
from payments.journal import MONEY_IN
from payments.models import Payment
from shifts.services import money

from .models import Expense, MoneyAccount, MoneyMovement, PayrollPayout
from .services import refund_time

CASH = "Касса"
SAFE = "Сейф"
BANK = "Расчётный счёт"
CARD = "Карты к зачислению"
ONLINE = "Онлайн к зачислению"
UNKNOWN = "Без счёта"
REVIEW = "На сверке"
PENDING = (CARD, ONLINE)
SPECIAL = (*PENDING, UNKNOWN, REVIEW)
DEFAULTS = (CASH, SAFE, BANK)
Kind = MoneyMovement.Kind


def accounts():
    """Старые имена из расходов сохраняем, чтобы операции не потерялись."""
    names = set(MoneyAccount.objects.values_list("name", flat=True))
    for model in (Expense, PayrollPayout):
        names.update(model.objects.exclude(account="").order_by().values_list("account", flat=True).distinct())
    return [*DEFAULTS, *sorted(names.difference(DEFAULTS, SPECIAL))]


def payments():
    # До подтверждения зачисления владельцем безнал находится в пути.
    return Payment.objects.filter(
        Q(purpose=Payment.Purpose.ORDER, status__in=MONEY_IN)
        | Q(purpose=Payment.Purpose.REFUND, status=Payment.Status.SUCCEEDED)
    ).exclude(order__status="delivery_demo").annotate(
        day=TruncDate(Case(
            When(~Q(review_reason=""), then=F("updated_at")),
            When(purpose=Payment.Purpose.ORDER, then=Coalesce("order__paid_at", "created_at")),
            default=refund_time(),
        )),
        account=Case(
            When(~Q(review_reason=""), then=Value(REVIEW)),
            When(provider__in=[a.name for a in acquirers()], then=Value(ONLINE)),
            When(method=Payment.Method.CASH, then=Value(CASH)),
            default=Value(CARD), output_field=CharField(),
        ),
    ).order_by()


def source_rows(first, last):
    """До начала периода нужны только суммы по счетам, внутри него — строки журнала."""
    sales = payments()
    paid = Expense.objects.filter(planned=False).annotate(
        day=Coalesce("paid_on", "date", output_field=DateField())
    ).order_by()
    payouts = PayrollPayout.objects.annotate(day=F("paid_on")).order_by()
    manual = MoneyMovement.objects.annotate(day=F("date")).order_by()
    opening = defaultdict(Decimal)
    for row in sales.filter(day__lt=first).values("purpose", "account").annotate(total=Sum("amount")):
        opening[row["account"]] += row["total"] if row["purpose"] == "order" else -row["total"]
    for qs in (paid, payouts):
        for row in qs.filter(day__lt=first).values("account").annotate(total=Sum("amount")):
            opening[row["account"] or UNKNOWN] -= row["total"]
    past = manual.filter(day__lt=first, voided_at=None)
    for field, sign in (("source", -1), ("destination", 1)):
        for row in past.values(field).annotate(total=Sum("amount")):
            if row[field]:
                opening[row[field]] += sign * row["total"]

    rows = []

    def add(obj, kind, label, source="", destination="", comment="", actor="", voided_by=""):
        rows.append(dict(id=obj.pk, date=obj.day.isoformat(), kind=kind, label=label,
                         amount=str(money(obj.amount)), source=source, destination=destination,
                         comment=comment, actor=actor, voided_by=voided_by))

    for p in sales.filter(day__range=(first, last)).only("purpose", "amount", "order_id", "review_reason"):
        refund = p.purpose == "refund"
        ref = f"Заказ №{p.order_id}" if p.order_id else f"Платёж №{p.pk}"
        add(p, "refund" if refund else "sale", "Возврат · " + ref if refund else ref,
            p.account if refund else "", "" if refund else p.account, p.review_reason)
    for e in paid.filter(day__range=(first, last)).select_related("category"):
        add(e, "expense", e.category.name, e.account or UNKNOWN,
            comment=" · ".join(filter(None, (e.counterparty, e.comment))))
    for p in payouts.filter(day__range=(first, last)).select_related("user"):
        add(p, "payroll", "Зарплата · " + (p.user.get_full_name() or p.user.username),
            p.account or UNKNOWN, comment=p.comment)
    for m in manual.filter(day__range=(first, last)).select_related("bill"):
        label = m.get_kind_display()
        if m.bill:
            label += f" · {m.bill.supplier} №{m.bill_id}"
        add(m, m.kind, label, m.source, m.destination, m.comment, m.actor, m.voided_by)
    return opening, rows


def ledger(first, last, *, account="", kind="", offset=0):
    opening, rows = source_rows(first, last)
    names = [*accounts(), *SPECIAL]
    balances = defaultdict(Decimal, opening)
    totals = defaultdict(Decimal)
    history = []
    for row in rows:
        src, dst = row["source"], row["destination"]
        value = Decimal(row["amount"])
        if not row["voided_by"]:
            if src:
                balances[src] -= value
            if dst:
                balances[dst] += value
            if src and dst:
                totals["internal"] += value
            elif row["kind"] == Kind.ADJUSTMENT:
                totals["adjustment"] += value if dst else -value
            else:
                totals["incoming" if dst else "outgoing"] += value
        if (not account or account in (src, dst)) and (not kind or kind == row["kind"]):
            history.append(row)
    history.sort(key=lambda row: (row["date"], row["id"], row["kind"]), reverse=True)
    for name in sorted(set(balances) - set(names)):
        names.append(name)
    totals["opening"] = sum(opening.values(), Decimal(0))
    totals["closing"] = sum(balances.values(), Decimal(0))
    totals["pending"] = balances[CARD] + balances[ONLINE]
    totals["available"] = sum((balances[name] for name in names if name not in SPECIAL), Decimal(0))
    return {
        "from": first.isoformat(), "to": last.isoformat(),
        "totals": {key: str(money(totals[key])) for key in (
            "opening", "incoming", "outgoing", "internal", "adjustment", "closing", "available", "pending",
        )},
        "accounts": [
            {"name": name, "opening": str(money(opening[name])), "balance": str(money(balances[name])),
             "type": "pending" if name in PENDING else "unknown" if name in SPECIAL else "account"}
            for name in names
        ],
        "rows": history[offset:offset + 50], "count": len(history),
    }


def settlement_limit(name, day, today, balance):
    """Задняя дата не должна повторно расходовать деньги следующих зачислений."""
    if day == today:
        return balance
    changes = defaultdict(Decimal)
    later = payments().filter(account=name, day__gt=day, day__lte=today)
    for row in later.values("day", "purpose").annotate(value=Sum("amount")):
        changes[row["day"]] += row["value"] if row["purpose"] == Payment.Purpose.ORDER else -row["value"]
    moves = MoneyMovement.objects.filter(date__gt=day, date__lte=today, voided_at=None)
    for row in moves.filter(Q(source=name) | Q(destination=name)):
        changes[row.date] += row.amount if row.destination == name else -row.amount
    limit = balance
    for date in sorted(changes):
        balance += changes[date]
        limit = min(limit, balance)
    return limit
