"""Общие проверки фискального чека для всех способов связи с Эвотором."""
from collections import Counter
from decimal import Decimal, InvalidOperation
from uuid import UUID

from rest_framework.exceptions import ValidationError

from orders.models import Order
from .models import Payment


def snapshot(order, tax, allow_awaiting=False, *, allow_cloud_bonus=False):
    if tax not in ("NO_VAT", "VAT_0", "VAT_10"):
        raise ValidationError("Выберите ставку НДС для пробного чека: без НДС, 0% или 10%.")
    if order.status not in ((Order.Status.OPEN, Order.Status.UNPAID, Order.Status.AWAITING) if allow_awaiting else (Order.Status.OPEN, Order.Status.UNPAID)) or order.paid_at:
        raise ValidationError("Можно передать только неоплаченный открытый заказ.")
    if Payment.objects.filter(order=order, status=Payment.Status.PENDING).exists():
        raise ValidationError("По заказу уже ожидается другая оплата. Завершите её перед передачей.")
    if order.bonus_spent and not allow_cloud_bonus:
        raise ValidationError("Передача заказа со списанием бонусов пока не поддерживается.")
    positions = []
    total = Decimal("0")
    items = list(order.items.select_related("variant__product").prefetch_related("modifiers"))
    for item in items:
        price = item.unit_price + item.modifiers_total
        if price <= 0 or item.quantity < 1:
            raise ValidationError("В пробном чеке нужны позиции с положительной ценой и количеством.")
        name = item.display_name + (" · " + item.options_text if item.options_text else "")
        if len(name) > 128:
            raise ValidationError("Название позиции с опциями длиннее 128 символов.")
        positions.append(dict(name=name, price=str(price), quantity=item.quantity, tax=tax))
        total += price * item.quantity
    if not positions or len(positions) > 100 or total != order.total:
        raise ValidationError("Проверьте позиции и итог заказа перед передачей.")
    payload = dict(order_id=order.pk, positions=positions, total=str(total), draft_only=True)
    if order.bonus_spent:
        from .evotor_cloud_bonus import discount_positions
        payload.update(positions=discount_positions(items, positions, total, order.bonus_spent),
                       total=str(total - order.bonus_spent), bonus_spent=str(int(order.bonus_spent)))
    return payload


def verify_positions(fiscal, result):
    """Одинаковый итог не гарантирует, что на кассе пробили выбранные позиции."""
    def rows(positions):
        return Counter(
            (row["name"], Decimal(str(row["price"])), Decimal(str(row["quantity"])), row["tax"])
            for row in positions
        )

    try:
        actual = result["positions"]
        if (not isinstance(actual, list) or len(actual) != len(fiscal["positions"])
                or Decimal(str(result["discount"])) != 0 or rows(actual) != rows(fiscal["positions"])):
            raise ValueError
    except (KeyError, TypeError, InvalidOperation, ValueError):
        raise ValidationError("Строки, НДС или скидка чека не совпадают со счётом. Нужна сверка.")


def record_paid(transfer, order, result, user, allow_payment):
    """Вызывается в транзакции после блокировки заказа и передачи."""
    from payments.services import apply_payment_result
    if not allow_payment or not transfer.payload.get("payment_tracking"):
        raise ValidationError("Подтверждение оплаты для этой передачи не включено.")
    try:
        receipt_uuid = str(UUID(str(result.get("receipt_uuid"))))
        device_id = str(UUID(str(result.get("device_id"))))
        amount = Decimal(str(result.get("amount")))
        session_number = int(result.get("session_number"))
        receipt_number = str(result.get("receipt_number", ""))
        reported_order = int(result.get("order_id"))
        if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2 or session_number <= 0 or not receipt_number.isdigit() or int(receipt_number) <= 0 or len(receipt_number) > 32:
            raise ValueError
    except (ValueError, TypeError, InvalidOperation):
        raise ValidationError("Некорректные реквизиты завершённого чека.")
    if device_id != transfer.payload.get("device_id") or reported_order != order.pk or amount != Decimal(transfer.payload["total"]):
        raise ValidationError("Чек не соответствует кассе, заказу или сумме передачи.")
    previous_uuid = transfer.result.get("receipt_uuid")
    if previous_uuid and previous_uuid != receipt_uuid:
        raise ValidationError("Касса вернула другой чек.")
    method = result.get("method")
    if method not in (Payment.Method.CASH, Payment.Method.CARD):
        raise ValidationError("Способ оплаты пока не поддерживается.")
    clean = dict(status="receipt_paid", message="Оплачено на кассе", receipt_uuid=receipt_uuid,
                 device_id=device_id, order_id=order.pk, amount=str(amount), method=method,
                 session_number=session_number, receipt_number=receipt_number, retryable=False)
    if transfer.result.get("status") == "receipt_paid":
        if transfer.result != clean:
            raise ValidationError("Подтверждение оплаты отличается от сохранённого.")
        return transfer
    if transfer.result.get("status") not in (None, "receipt_opened"):
        raise ValidationError("Эта передача требует ручной проверки.")
    # Recheck the live order, not the tablet's cached card. Never overwrite another payment.
    discounted = transfer.payload.get("transport") == "cloud_demo" and "bonus_spent" in transfer.payload
    current = snapshot(order, transfer.payload["positions"][0]["tax"], allow_awaiting=transfer.payload.get("lifecycle") is True,
                       allow_cloud_bonus=discounted)
    if current.get("bonus_spent") != transfer.payload.get("bonus_spent") or any(current[k] != transfer.payload.get(k) for k in current):
        raise ValidationError("Заказ изменён после передачи: оплату нужно сверить вручную.")
    external_id = f"evotor:{device_id}:{receipt_uuid}"
    if Payment.objects.filter(external_id=external_id).exists():
        raise ValidationError("Этот чек уже связан с другим платежом.")
    payment = Payment.objects.create(order=order, purpose=Payment.Purpose.ORDER,
        status=Payment.Status.PENDING, provider="evotor_cloud" if transfer.payload.get("transport") == "cloud_demo" else "evotor_lan", external_id=external_id,
        amount=amount, method=method, kassa_receipt_id=receipt_uuid)
    apply_payment_result(payment, success=True, user=user, keep_open=transfer.payload.get("transport") == "cloud_demo" and transfer.payload.get("lifecycle") is True)
    transfer.result = clean
    transfer.save(update_fields=["result"])
    return transfer
