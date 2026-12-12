"""Authenticated order snapshots for direct tablet-to-Evotor draft delivery."""
from uuid import UUID
from django.db import transaction
from rest_framework.exceptions import ValidationError
from .models import EvotorLanTransfer
from .evotor_receipts import record_paid, snapshot
from orders.models import Order


@transaction.atomic
def prepare(order_id, tax, device_id, payment_tracking=False):
    from core.models import SiteSettings

    order = Order.objects.select_for_update().get(pk=order_id)
    if SiteSettings.load().uses_direct_evotor and not EvotorLanTransfer.objects.filter(order=order).exists():
        raise ValidationError("Заказ обслуживается приложением Эвотора.")
    payload = snapshot(order, tax)
    try:
        payload["device_id"] = str(UUID(str(device_id)))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("Подключите планшет к кассе заново.")
    existing = EvotorLanTransfer.objects.filter(order=order).first()
    # Existing transfers retain their original tracking policy. Never retroactively settle a pilot draft.
    if (existing and existing.payload.get("payment_tracking")) or (not existing and payment_tracking):
        payload["payment_tracking"] = True
    if existing:
        if existing.payload != payload:
            raise ValidationError("Заказ изменён после передачи. Проверьте ранее открытый чек на кассе; повторная отправка заблокирована.")
        return existing
    return EvotorLanTransfer.objects.create(order=order, payload=payload)


def data(transfer):
    return dict(id=transfer.payload.get("command_id", str(transfer.id)), payload=transfer.payload, result=transfer.result)


@transaction.atomic
def record_result(order_id, body, user=None, allow_payment=False):
    try:
        identifier = UUID(str(body.get("id")))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("Некорректный ID передачи.")
    order = Order.objects.select_for_update().get(pk=order_id)
    transfer = EvotorLanTransfer.objects.select_for_update().filter(order_id=order_id).first()
    if not transfer or str(identifier) != transfer.payload.get("command_id", str(transfer.pk)):
        raise ValidationError("Передача заказа не найдена.")
    if transfer.payload.get("backend") == "direct":
        raise ValidationError("Подтверждение ожидается от приложения Эвотора.")
    result = body.get("result")
    if isinstance(result, dict) and result.get("status") == "receipt_paid":
        return record_paid(transfer, order, result, user, allow_payment)
    if transfer.result.get("status") == "receipt_paid":
        # A delayed opened response must not undo an already committed payment.
        return transfer
    if not isinstance(result, dict) or result.get("status") not in ("receipt_opened", "receipt_cleared", "error", "needs_review"):
        raise ValidationError("Это не результат открытия чека.")
    clean = {k: str(result.get(k, ""))[:500] for k in ("status", "message", "receipt_uuid")}
    if clean['status'] == 'receipt_cleared':
        if transfer.payload.get('transport') != 'cloud_demo' or result.get('clear_evidence') not in ('deleted_event_and_absent', 'empty_unpaid_draft', 'owner_verified_deleted'):
            raise ValidationError('Нет подтверждения удаления неоплаченного чека.')
        try:
            clean['receipt_uuid'] = str(UUID(clean['receipt_uuid']))
        except (ValueError, TypeError):
            raise ValidationError('Не указан удалённый чек.')
        clean['clear_evidence'] = result['clear_evidence']
    clean["retryable"] = result.get("retryable") is True and clean["status"] == "error"
    transition = transfer.result.get("status") == "receipt_opened" and clean["status"] in ("needs_review", "receipt_cleared") and transfer.result.get("receipt_uuid") == clean["receipt_uuid"]
    if transfer.result and not transfer.result.get("retryable") and not transition and transfer.result != clean:
        raise ValidationError("Результат уже сохранён. Проверьте чек на кассе.")
    transfer.result = clean
    transfer.save(update_fields=["result"])
    return transfer
