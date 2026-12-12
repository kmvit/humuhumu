"""Данные экрана кассира в зале. Фискальные строки формируются отдельно."""
import hashlib
import json
from uuid import uuid4

from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Sum
from rest_framework.exceptions import NotFound

from orders.models import Order, OrderItem
from shifts.services import user_name
from . import evotor_checkout
from .evotor_devices import Conflict, locked_connection
from .models import EvotorCheckout, EvotorReceiptAttempt, Payment


def display_lines(items):
    return [dict(id=i.pk, name=i.variant.product.name, variant=i.variant.label,
                 options=[opt.name for opt in i.modifiers.all()], quantity=i.quantity,
                 subtotal=f"{i.subtotal:.2f}", guest=i.guest, station=i.station,
                 marked=any(i.variant.marking)) for i in items]


def _guest(lines):
    guests = {line["guest"] or 0 for line in lines}
    return guests.pop() if len(guests) == 1 else None


def _order_rows():
    pending = Payment.objects.filter(order_id=OuterRef("pk"), purpose="order", status="pending")
    items = OrderItem.objects.select_related("variant__product__category").prefetch_related("modifiers")
    return (Order.objects.filter(status="open", paid_at=None, payment_timing="", fulfillment__isnull=True)
            .exclude(table="").select_related("waiter", "evotor_lan_transfer")
            .prefetch_related(Prefetch("items", queryset=items)).annotate(pending=Exists(pending))
            .order_by("created_at", "pk"))


def _ready_lines(order, lines):
    statuses = {i.pk: i.status for i in order.items.all()}
    return [dict(line, status=statuses.get(line["id"], "")) for line in lines]


def _order_row(order, detail=False):
    lines = display_lines(order.items.all())
    transfer = getattr(order, "evotor_lan_transfer", None)
    row = dict(order_id=order.pk, table=order.table, guest=_guest(lines), count=len(lines),
               waiter=user_name(order.waiter) if order.waiter else "", amount=f"{order.payable:.2f}",
               created_at=order.created_at, state="order", ready=order.is_ready,
               marked=any(i["marked"] for i in lines), pending=order.pending or bool(transfer),
               checkout_id=transfer.payload.get("checkout_id") if transfer else None)
    if detail:
        # Готовность может меняться во время просмотра без изменения состава.
        key = json.dumps([order.table, lines, row["amount"], str(order.bonus_spent)], sort_keys=True)
        row.update(revision=hashlib.sha256(key.encode()).hexdigest(), items=_ready_lines(order, lines),
                   discount=str(order.bonus_spent))
    return row


def orders():
    return [_order_row(order) for order in _order_rows()]


def order_detail(order_id):
    order = _order_rows().filter(pk=order_id).first()
    if not order:
        raise NotFound("Заказ уже закрыт или перенесён. Обновите список.")
    return _order_row(order, detail=True)


@transaction.atomic
def start(order_id, device, user, revision):
    order = _order_rows().select_for_update(of=("self",)).filter(pk=order_id).first()
    if not order:
        raise Conflict("Обновите список заказов.")
    shown = _order_row(order, detail=True)
    if shown["revision"] != revision:
        raise Conflict("Заказ изменился. Проверьте позиции и сумму.")
    link = locked_connection()
    if link.device_id != device.pk:
        raise Conflict("Выбранная касса изменилась.")
    if shown["checkout_id"]:
        existing = EvotorCheckout.objects.filter(pk=shown["checkout_id"], device=device, order=order).first()
        if existing:
            return existing
    if shown["pending"]:
        raise Conflict("По заказу уже начат расчёт.")
    return evotor_checkout.enqueue(order.pk, device.pk, user, amount=order.payable,
                                   tax=link.tax, request_id=uuid4())


def bill_row(bill):
    lines = bill.snapshot["lines"]
    return dict(id=str(bill.pk), order_id=bill.order_id, table=bill.snapshot["table"],
                state=bill.state, amount=f"{bill.amount:.2f}", claimed_by=bill.claimed_by_id,
                created_at=bill.created_at, mode=bill.mode, count=len(lines), guest=_guest(lines),
                waiter=user_name(bill.order.waiter or bill.created_by),
                marked=any(line.get("gtin") or line["water_gtin"] for line in lines))


def _payment_info(attempt, refunded):
    return dict(receipt_number=attempt.evidence["receipt_number"], session_number=attempt.evidence["session_number"],
                method=attempt.payment.method, paid_at=attempt.payment.created_at,
                returned=f"{refunded:.2f}", receipt_uuid=str(attempt.receipt_uuid))


def _refunds(ids):
    rows = (Payment.objects.filter(order_id__in=ids, purpose="refund", provider="evotor_cloud", status="succeeded")
            .values("order_id").annotate(total=Sum("amount")))
    return {row["order_id"]: row["total"] for row in rows}


def history(device):
    sales = EvotorReceiptAttempt.objects.filter(
        device=device, payment__isnull=False, checkout__mode="hall",
    ).order_by("-finished_at", "-pk")
    shift = sales.values_list("evidence__session_number", flat=True).first()
    if shift is None:
        return []
    receipts = list(sales.filter(evidence__session_number=shift).select_related(
        "payment", "checkout__order__waiter", "checkout__created_by"))
    returned = _refunds([sale.checkout.order_id for sale in receipts])
    return [dict(bill_row(sale.checkout), **_payment_info(sale, returned.get(sale.checkout.order_id, 0)))
            for sale in receipts]


def bill_detail(bill):
    attempt = bill.attempts.filter(finished_at=None).values("id", "receipt_uuid").first()
    items = bill.snapshot.get("display")
    if items is None:
        items = display_lines(bill.order.items.select_related("variant__product__category").prefetch_related("modifiers"))
    row = dict(bill_row(bill), snapshot=bill.snapshot, attempt=attempt, items=_ready_lines(bill.order, items),
               discount=str(bill.snapshot["fiscal"].get("bonus_spent", 0)))
    if bill.state == "paid":
        sale = bill.attempts.select_related("payment").get(payment__isnull=False)
        row.update(_payment_info(sale, _refunds([bill.order_id]).get(bill.order_id, 0)))
        row["cashier"] = user_name(bill.claimed_by)
    return row
