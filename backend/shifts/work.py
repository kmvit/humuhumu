from hashlib import sha256

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import Organization
from orders.models import Order
from users.models import User

from .models import ShiftMember


def current_work_member(user, today):
    members = ShiftMember.objects.filter(user=user).select_related("shift")
    active = members.filter(work_started_at__isnull=False, work_ended_at__isnull=True).first()
    return active or members.filter(shift__date=today).first()


def work_state(user, member, today):
    orders = []
    phase = "unassigned"
    if member is not None:
        if member.work_ended_at:
            phase = "closed"
        elif member.work_started_at:
            phase = "open"
            unfinished = Order.objects.filter(
                status__in=(Order.Status.OPEN, Order.Status.UNPAID, Order.Status.AWAITING),
            )
            has_colleague = ShiftMember.objects.filter(
                work_started_at__isnull=False, work_ended_at__isnull=True,
            ).exclude(user=user).exists()
            if has_colleague:
                unfinished = unfinished.filter(Q(waiter=user) | Q(performer=user))
            orders = list(unfinished.order_by("pk").values("id", "table", "daily_number"))
        else:
            phase = "scheduled"
    return {
        "state": phase,
        "member_id": member.pk if member else None,
        "date": (member.shift.date if member else today).isoformat(),
        "started_at": timezone.localtime(member.work_started_at).isoformat() if phase in ("open", "closed") else None,
        "ended_at": timezone.localtime(member.work_ended_at).isoformat() if phase == "closed" else None,
        "open_orders": [
            {"id": row["id"], "table": row["table"], "number": row["daily_number"] or row["id"]}
            for row in orders[:8]
        ],
        "open_order_count": len(orders),
        "order_snapshot": sha256(",".join(str(row["id"]) for row in orders).encode()).hexdigest() if orders else "",
    }


@transaction.atomic
def change_work_shift(user, data):
    # Сотрудники по очереди проверяют, кто остаётся на смене в заведении.
    Organization.objects.select_for_update().get(pk=user.organization_id)
    # Снятие из состава использует ту же блокировку сотрудника.
    User.tenant.select_for_update().get(pk=user.pk)
    now = timezone.now()
    today = timezone.localdate(now)
    member = current_work_member(user, today)
    state = work_state(user, member, today)
    if member is None or member.pk != data["member_id"]:
        return state, "Назначение смены изменилось. Проверьте текущую смену."

    phase = state["state"]
    if data["action"] == "open":
        if phase == "closed":
            return state, "Эта смена уже закрыта."
        if phase == "scheduled":
            member.work_started_at = now
            member.save(update_fields=["work_started_at"])
    elif phase == "scheduled":
        return state, "Сначала откройте рабочую смену."
    elif phase == "open":
        if state["open_order_count"] and data.get("order_snapshot") != state["order_snapshot"]:
            return state, "Проверьте открытые заказы перед закрытием смены."
        member.work_ended_at = now
        member.save(update_fields=["work_ended_at"])
    return work_state(user, member, today), None
