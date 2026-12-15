"""Периоды сравнения и детализация единого отчёта о прибыли."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from shifts.services import money

DAY = timedelta(days=1)


def periods(today, preset, start=None, end=None):
    from .services import month_bounds

    if preset == "today":
        start = end = today
    elif preset == "week":
        start, end = today - 6 * DAY, today
    elif preset == "month":
        start, end = today.replace(day=1), today
    elif preset == "last":
        start, end = month_bounds(today.replace(day=1) - DAY)
    elif preset != "custom" or not start or not end or start > end or end > today:
        raise ValueError("Выберите прошедшие даты или сегодняшний день.")
    if start.year < 2 or (end - start).days > 3659:
        raise ValueError("Выберите более позднюю дату начала.")
    prev_end = start - DAY
    prev_start = prev_end - (end - start)
    if start.day == 1 and (preset == "month" or month_bounds(start)[1] == end):
        prev_start = prev_end.replace(day=1)
        if end != month_bounds(start)[1]:
            prev_end = min(prev_end, prev_start + (end - start))
    return (start, end), (prev_start, prev_end)


class Breakdown:
    def __init__(self, first, last):
        self.days = {
            first + i * DAY: defaultdict(Decimal) for i in range((last - first).days + 1)
        }
        self.groups = defaultdict(lambda: defaultdict(Decimal))
        self.entries = defaultdict(lambda: defaultdict(list))

    def add(self, date, key, label, amount, entry=None):
        self.days[date][key] += amount
        self.groups[key][label] += amount
        if entry:
            self.entries[key][label].append((date, entry, amount))

    def summary(self):
        # Распределяем округление по накопленному итогу, чтобы график
        # за любой период сходился с отчётом до копейки.
        result = []
        cumulative = Decimal(0)
        for date, row in self.days.items():
            prior = money(cumulative)
            cumulative += row["cogs"]
            revenue = row["sales"] - row["refunds"]
            costs = (money(cumulative) - prior + row["write_offs"] + row["payroll"]
                     + row["operating_expenses"] + row["taxes"])
            result.append(dict(date=date.isoformat(), revenue=str(money(revenue)),
                               sales=str(money(row["sales"])), payroll=str(money(row["payroll"])),
                               costs=str(money(costs)), profit=str(money(revenue - costs))))
        groups = {}
        for key, amounts in self.groups.items():
            cumulative = Decimal(0)
            groups[key] = []
            for label, amount in sorted(amounts.items(), key=lambda pair: -pair[1]):
                prior = money(cumulative)
                cumulative += amount
                group = dict(label=label, amount=str(money(cumulative) - prior))
                entries = self.entries[key][label]
                if entries:
                    group["entries"] = []
                    subtotal = cumulative - amount
                    for day, title, value in sorted(entries, reverse=True):
                        before = money(subtotal)
                        subtotal += value
                        group["entries"].append(dict(date=day.isoformat(), title=title,
                                                     amount=str(money(subtotal) - before)))
                groups[key].append(group)
        return {"days": result, "groups": groups}
