"""Расчёты direct. Порядок блокировок: заказ, устройство, расчёт, попытка."""
from uuid import UUID

from django.contrib.auth.hashers import check_password
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from core.models import SiteSettings
from orders.models import Order
from users.models import User

from .evotor_cloud_orders import cloud_bonus_enabled
from .evotor_receipts import record_paid, snapshot, verify_positions
from .models import EvotorCheckout, EvotorDevice, EvotorLanTransfer, EvotorReceiptAttempt, EvotorTableSelection, Payment


State = EvotorCheckout.State


def authenticate_device(device_id, token):
    device = EvotorDevice.objects.filter(pk=device_id, revoked_at=None).first()
    if not device or not token or not check_password(token, device.token_hash):
        raise PermissionDenied("Проверьте привязку кассы.")
    return device


def _cashier(user):
    if not user or not User.tenant.filter(pk=user.pk, is_active=True, role__in=["admin", "waiter"]).exists():
        raise PermissionDenied("Нужны права кассира этого заведения.")


def _device(device_id):
    device = EvotorDevice.objects.select_for_update().filter(pk=device_id, revoked_at=None).first()
    if not device:
        raise PermissionDenied("Касса не подключена к этому заведению.")
    return device


def _locked(checkout_id, device_id):
    # При подтверждении после перезапуска достаточно авторизованного устройства.
    order_id = EvotorCheckout.objects.values_list("order_id", flat=True).get(pk=checkout_id)
    order = Order.objects.select_for_update().get(pk=order_id)
    device = _device(device_id)
    checkout = EvotorCheckout.objects.select_for_update().get(pk=checkout_id)
    if checkout.device_id != device.pk:
        raise PermissionDenied("Счёт назначен другой кассе.")
    return order, checkout


def _staff_checkout(checkout_id, device_id, user):
    _cashier(user)
    order, checkout = _locked(checkout_id, device_id)
    if checkout.claimed_by_id and checkout.claimed_by_id != user.pk:
        raise PermissionDenied("Счёт уже принят другим кассиром.")
    return order, checkout


def _composition(order, tax, allow_bonus):
    fiscal = snapshot(order, tax, allow_awaiting=bool(order.payment_timing), allow_cloud_bonus=allow_bonus)
    items = order.items.select_related("variant").prefetch_related("modifiers")
    lines = [{
        "id": item.pk, "variant": item.variant_id, "quantity": item.quantity,
        "guest": item.guest, "unit_price": str(item.unit_price), "water_gtin": item.variant.water_gtin,
        "options": [[opt.modifier_id, opt.name, str(opt.price_delta)] for opt in item.modifiers.all()],
    } for item in items]
    for line, item in zip(lines, items):
        group, gtin = item.variant.marking
        if group or gtin:
            if group not in item.variant.Marking.values or len(gtin) != 14 or not gtin.isdigit():
                raise ValidationError("Проверьте настройки маркировки товара.")
            line.update(marking_type=group, gtin=gtin, name=item.display_name)
    return {"fiscal": fiscal, "lines": lines, "table": order.table, "client": order.client_id}


def _verify(order, checkout):
    fiscal = checkout.snapshot["fiscal"]
    current = _composition(order, fiscal["positions"][0]["tax"], "bonus_spent" in fiscal)
    if any(checkout.snapshot.get(key) != value for key, value in current.items()) or order.payable != checkout.amount:
        raise ValidationError("Состав или сумма счёта изменились. Нужна сверка.")


@transaction.atomic
def enqueue(order_id, device_id, user, *, amount, tax, request_id):
    """request_id сохраняется вызывающей стороной при повторе запроса."""
    _cashier(user)
    order = Order.objects.select_for_update().get(pk=order_id)
    device = _device(device_id)
    previous = EvotorCheckout.objects.filter(pk=request_id).first()
    if previous:
        if (previous.order_id != order.pk or previous.device_id != device.pk or previous.amount != amount
                or previous.created_by_id != user.pk or previous.snapshot["fiscal"]["positions"][0]["tax"] != tax):
            raise ValidationError("Идентификатор уже использован для другого расчёта.")
        return previous

    site = SiteSettings.load()
    transfer = EvotorLanTransfer.objects.select_for_update().filter(order=order).first()
    if not site.uses_direct_evotor or (transfer and transfer.payload.get("backend") != "direct"):
        raise ValidationError("Для этого заказа выбран другой способ расчёта.")
    if transfer and "positions" in transfer.payload:
        raise ValidationError("По заказу уже идёт расчёт.")
    if site.service_mode == "counter":
        if not transfer or not transfer.payload.get("lifecycle") or not order.payment_timing:
            raise ValidationError("Отсутствует резерв заказа стойки.")
        if order.payment_timing == "after" and not order.is_ready:
            raise ValidationError("Сначала приготовьте заказ.")
    elif order.payment_timing or not order.table or "orders" not in site.workplaces:
        raise ValidationError("Нужен заказ зала и включённая касса.")
    if getattr(getattr(order, "fulfillment", None), "checkout_id", None):
        raise ValidationError("Заказ оплачивается на сайте.")
    if amount != order.payable or amount <= 0 or Payment.objects.filter(
        order=order, purpose=Payment.Purpose.ORDER, status=Payment.Status.SUCCEEDED,
    ).exists():
        raise ValidationError("Проверьте сумму и оплату заказа.")
    data = _composition(order, tax, cloud_bonus_enabled(site))
    if site.service_mode == "hall":
        from .evotor_hall import display_lines
        data["display"] = display_lines(order.items.select_related("variant__product__category").prefetch_related("modifiers"))
    checkout = EvotorCheckout.objects.create(
        id=request_id, order=order, device=device, created_by=user, amount=amount,
        mode=site.service_mode, payment_timing=order.payment_timing, snapshot=data,
    )
    # Совместимость с защитой редактирования, возвратами и скидками старых заказов.
    # Это запись в Django, команда в SQLite не создаётся.
    if not transfer:
        transfer = EvotorLanTransfer(order=order, payload={"transport": "cloud_demo", "backend": "direct"})
    transfer.payload.update(data["fiscal"], device_id=str(device.pk), payment_tracking=True,
                            checkout_id=str(checkout.pk))
    transfer.save()
    return checkout


def _state(checkout, state):
    checkout.state = state
    checkout.save(update_fields=["state", "updated_at"])
    return checkout


@transaction.atomic
def claim(checkout_id, device_id, user):
    order, checkout = _staff_checkout(checkout_id, device_id, user)
    if checkout.state == State.CLAIMED:
        return checkout
    if checkout.state != State.QUEUED:
        raise ValidationError("Счёт не ожидает кассира.")
    _verify(order, checkout)
    checkout.claimed_by = user
    checkout.state = State.CLAIMED
    checkout.save(update_fields=["claimed_by", "state", "updated_at"])
    return checkout


@transaction.atomic
def return_bill(checkout_id, device_id, user):
    order, checkout = _staff_checkout(checkout_id, device_id, user)
    if checkout.state == State.RETURNED:
        return checkout
    if checkout.state not in (State.QUEUED, State.CLAIMED, State.MARKING):
        raise ValidationError("Сначала проверьте чек на кассе.")
    transfer = EvotorLanTransfer.objects.get(order=order, payload__checkout_id=str(checkout.pk))
    if checkout.mode == "counter":
        transfer.payload = dict(transport="cloud_demo", backend="direct", lifecycle=True,
                                payment_timing=checkout.payment_timing)
        transfer.result = {}
        transfer.save(update_fields=["payload", "result"])
    else:
        EvotorTableSelection.objects.filter(order=order).delete()
        transfer.delete()
    return _state(checkout, State.RETURNED)


@transaction.atomic
def begin_opening(checkout_id, device_id, user, *, attempt_id, verify_rows=False):
    """Возвращает расчёт. Вызов SDK допустим только после фиксации новой попытки."""
    order, checkout = _staff_checkout(checkout_id, device_id, user)
    existing = EvotorReceiptAttempt.objects.filter(pk=attempt_id).first()
    if existing:
        if existing.checkout_id != checkout.pk:
            raise ValidationError("Попытка принадлежит другому расчёту.")
        return checkout, False
    if checkout.state == State.MARKING:
        return checkout, False
    if checkout.state != State.CLAIMED:
        raise ValidationError("Примите счёт или завершите текущую проверку.")
    _verify(order, checkout)
    if any(line.get("gtin") or line["water_gtin"] for line in checkout.snapshot["lines"]):
        # До испытаний М9 запрещаем формирование обычного чека на маркированную воду.
        return _state(checkout, State.MARKING), False
    if EvotorReceiptAttempt.objects.filter(device_id=device_id, finished_at=None).exists():
        raise ValidationError("На кассе уже открывается другой чек.")
    EvotorReceiptAttempt.objects.create(id=attempt_id, checkout=checkout, device_id=device_id,
                                        evidence={"verify_rows": verify_rows})
    return _state(checkout, State.OPENING), True


@transaction.atomic
def cancel_before_sdk(checkout_id, device_id, attempt_id):
    """Закрыть только попытку, для которой касса сохранила факт отсутствия вызова SDK."""
    _, bill = _locked(checkout_id, device_id)
    evidence = {"status": "not_started"}
    # Ответ мог опередить исходный запрос на открытие. Сохраняем UUID, чтобы
    # задержавшийся запрос с этим ключом уже не мог получить разрешение.
    attempt, created = EvotorReceiptAttempt.objects.get_or_create(
        pk=attempt_id, defaults=dict(checkout=bill, device_id=device_id, evidence=evidence, finished_at=timezone.now()),
    )
    if attempt.checkout_id != bill.pk or attempt.device_id != bill.device_id:
        raise ValidationError("Попытка принадлежит другому счёту.")
    if created or attempt.evidence == evidence:
        return bill
    if attempt.finished_at or attempt.receipt_uuid or bill.state != State.OPENING:
        raise ValidationError("Проверьте чек на кассе. Отмена до вызова SDK недоступна.")
    attempt.evidence = evidence
    attempt.finished_at = timezone.now()
    attempt.save(update_fields=["evidence", "finished_at"])
    return _state(bill, State.CLAIMED)


@transaction.atomic
def record_attempt(checkout_id, device_id, attempt_id, result):
    """Только для подтверждений от привязанной кассы. Неизвестный исход удерживает кассу."""
    order, checkout = _locked(checkout_id, device_id)
    attempt = checkout.attempts.select_for_update().get(pk=attempt_id, device_id=device_id)
    status = result.get("status")
    if attempt.finished_at:
        if attempt.evidence != result:
            raise ValidationError("Попытка уже завершена с другим результатом.")
        return checkout
    if status in ("error", "needs_review"):
        return _state(checkout, State.RECONCILE)
    try:
        receipt = UUID(str(result.get("receipt_uuid")))
    except ValueError:
        raise ValidationError("Не указан UUID чека.")
    if attempt.receipt_uuid and attempt.receipt_uuid != receipt:
        raise ValidationError("Нужна сверка UUID чека.")
    if EvotorReceiptAttempt.objects.exclude(pk=attempt.pk).filter(receipt_uuid=receipt).exists():
        raise ValidationError("Чек уже связан с другой попыткой.")
    if status == "receipt_opened":
        attempt.receipt_uuid = receipt
        attempt.save(update_fields=["receipt_uuid"])
        if checkout.state == State.RECONCILE:
            return checkout
        return _state(checkout, State.OPENED)
    if status == "receipt_cleared":
        if not attempt.receipt_uuid or result.get("clear_evidence") not in ("deleted_event_and_absent", "empty_unpaid_draft"):
            raise ValidationError("Удаление неоплаченного чека не подтверждено.")
        state = State.CLAIMED
    elif status == "receipt_paid":
        _verify(order, checkout)
        if attempt.evidence.get("verify_rows") or "positions" in result:
            verify_positions(checkout.snapshot["fiscal"], result)
        transfer = EvotorLanTransfer.objects.select_for_update().get(order=order, payload__checkout_id=str(checkout.pk))
        record_paid(transfer, order, result, checkout.claimed_by, allow_payment=True)
        attempt.payment = Payment.objects.get(order=order, external_id=f"evotor:{checkout.device_id}:{receipt}")
        state = State.PAID
    else:
        raise ValidationError("Неизвестный результат расчёта.")
    attempt.receipt_uuid = receipt
    attempt.finished_at = timezone.now()
    attempt.evidence = result
    attempt.save(update_fields=["receipt_uuid", "payment", "finished_at", "evidence"])
    return _state(checkout, state)
