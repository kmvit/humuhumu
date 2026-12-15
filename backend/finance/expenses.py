"""Журнал расходов и календарь повторений. План никогда не оплачивается автоматически."""
from calendar import monthrange
from datetime import date, timedelta

from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from .models import Expense, ExpenseChange, ExpenseDocument, ExpenseRule

TERMS = ("kind", "counterparty", "account", "amount", "comment", "category_id")


def expenses():
    return Expense.objects.select_related("category").annotate(
        document_name=Subquery(ExpenseDocument.objects.filter(expense_id=OuterRef("pk")).values("name")[:1])
    )


def snapshot(item):
    return {
        "date": item.date.isoformat(), "category": item.category.name,
        "amount": str(item.amount), "comment": item.comment, "account": item.account,
        "counterparty": item.counterparty, "kind": item.get_kind_display(),
        "status": "В плане" if item.planned else "Оплачено",
        "paid_on": item.paid_on.isoformat() if item.paid_on else "",
        "document": getattr(item, "document_name", None) or "",
        "rule": item.rule_id,
    }


def record(item, user, action, before=None):
    ExpenseChange.objects.create(
        expense_id=item.pk, actor=(user.get_full_name() or user.username) if user else "Автоматически",
        action=action, before=before, after=None if action == "delete" else snapshot(item),
    )


def following(start, current, frequency):
    if frequency == ExpenseRule.Frequency.WEEK:
        return current + timedelta(days=7)
    step = 12 if frequency == ExpenseRule.Frequency.YEAR else 1
    year, month = divmod(current.year * 12 + current.month - 1 + step, 12)
    # После короткого февраля возвращаемся на исходное число.
    return date(year, month + 1, min(start.day, monthrange(year, month + 1)[1]))


def horizon(today):
    first = today.replace(day=1)
    next_month = following(first, first, "month")
    return following(first, next_month, "month") - timedelta(days=1)


@transaction.atomic
def generate(rule_id, through):
    rule = ExpenseRule.objects.select_for_update().get(pk=rule_id)
    count = 0
    while rule.next_date and rule.next_date <= through:
        due = rule.next_date
        item = Expense.objects.create(
            rule=rule, scheduled_for=due, date=due, planned=True,
            **{key: getattr(rule, key) for key in TERMS},
        )
        record(item, None, "schedule")
        rule.next_date = following(rule.start, due, rule.frequency)
        count += 1
    if count:
        rule.save(update_fields=["next_date"])
    return count


def start_rule(item, frequency):
    rule = ExpenseRule.objects.create(
        start=item.date, frequency=frequency, next_date=following(item.date, item.date, frequency),
        **{key: getattr(item, key) for key in TERMS},
    )
    item.rule = rule
    item.scheduled_for = item.date
    item.save(update_fields=["rule", "scheduled_for"])
    generate(rule.pk, horizon(timezone.localdate()))
