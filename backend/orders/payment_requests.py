import hashlib
import json
import uuid

from payments.services import PaymentError, pending_order_payments
from payments.tablet_simulator import attempt_state

from .models import Order, PaymentRequest


def snapshot(order):
    items = sorted(order.items.all(), key=lambda item: item.pk)
    payload = [
        order.table, str(order.payable),
        [
            [item.pk, item.variant_id, item.guest, item.quantity, str(item.unit_price),
             sorted([m.pk, m.modifier_id, m.name, str(m.price_delta)] for m in item.modifiers.all())]
            for item in items
        ],
    ]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def describe(row, order):
    if row is None:
        return None
    if row.payment_id:
        state = attempt_state(row.payment)
    elif order.paid_at:
        state = "paid"
    elif order.status != Order.Status.OPEN or snapshot(order) != row.snapshot:
        state = "stale"
    else:
        state = "waiting"
    return {
        "id": str(row.request_id), "order_id": order.pk, "state": state,
        "title": f"Стол {order.table} · №{order.pk}" if order.table else f"Заказ №{order.daily_number or order.pk}",
        "ready": order.is_ready, "amount": format(row.amount, ".2f"),
    }


def request_payment(order, replace):
    if order.status != Order.Status.OPEN or order.paid_at or order.payable <= 0:
        raise PaymentError("Расчёт доступен для открытого неоплаченного заказа.")
    if getattr(getattr(order, "fulfillment", None), "method", None) == "delivery":
        raise PaymentError("Расчёт доставки доступен в отдельном разделе.")
    row = PaymentRequest.objects.filter(order=order).first()
    if row and (row.request_id != replace or describe(row, order)["state"] not in ("stale", "declined")):
        return row
    if pending_order_payments(order).exists():
        raise PaymentError("По заказу уже идёт расчёт.")
    fields = {"request_id": uuid.uuid4(), "amount": order.payable, "snapshot": snapshot(order), "payment": None}
    if row is None:
        return PaymentRequest.objects.create(order=order, **fields)
    for key, value in fields.items():
        setattr(row, key, value)
    row.save(update_fields=[*fields, "requested_at"])
    return row
