"""Представление расчётов Django в протоколе существующих планшетов."""
import json
from uuid import uuid4

from django.db.models import Prefetch, Q
from rest_framework.exceptions import ValidationError

from . import evotor_checkout
from .models import EvotorCheckout, EvotorReceiptAttempt, EvotorTableSelection, Payment


State = EvotorCheckout.State


def remember_selection(order, selection):
    EvotorTableSelection.objects.update_or_create(order=order, defaults={"selection": selection})


def _unchanged(order, selection):
    rows = sorted([i.pk, i.quantity, i.guest or 0] for i in order.items.all())
    return (order.status == "open" and not order.paid_at and order.table == selection["table"]
            and str(order.payable) == selection["amount"]
            and rows == sorted(row[1:] for row in selection["lines"]))


def recover_selection(orders, original):
    # При разделе или слиянии меняются order_id. Повторяем только точное
    # исходное выделение, пока гостю не добавили позиции и состав совпадает.
    saved = EvotorTableSelection.objects.filter(order__in=orders, selection=original).first()
    if not saved:
        return None
    guest = original["guest"]
    target = None
    for order in orders:
        if order.pk == saved.order_id:
            target = order
        elif any(guest is None or (i.guest or 0) == guest for i in order.items.all()):
            return None
    if target and _unchanged(target, original):
        return target
    return None


def _bills():
    latest = EvotorReceiptAttempt.objects.exclude(evidence={"status": "not_started"}).order_by("-created_at")[:1]
    return (EvotorCheckout.objects.exclude(state=State.RETURNED)
            .select_related("order__evotor_lan_transfer")
            .prefetch_related(Prefetch("attempts", queryset=latest, to_attr="latest"))
            .order_by("-updated_at"))


def _command(bill):
    transfer = bill.order.evotor_lan_transfer
    attempt = bill.latest[0] if bill.latest else None
    state = "received"
    result = None
    error = None
    command_id = str(bill.pk)
    if attempt and transfer.payload.get("retry_of") != str(attempt.pk):
        command_id = str(attempt.pk)
        if attempt.finished_at:
            state = attempt.evidence["status"]
            result = transfer.result if state == "receipt_paid" else attempt.evidence
        elif bill.state == State.OPENED:
            state = "receipt_opened"
            result = {"status": state, "receipt_uuid": str(attempt.receipt_uuid)}
        elif bill.state == State.RECONCILE:
            state = "needs_review"
            error = "Проверьте чек на Эвоторе."
    elif bill.state == State.QUEUED:
        state = "queued"
    return {
        "id": command_id, "kind": "order_receipt", "state": state,
        "payload": json.dumps({"order_id": bill.order_id}), "result": result,
        "synced": int(state in ("receipt_paid", "receipt_cleared")), "sync_error": error,
    }


def tablet_status():
    # Старые клиенты берут первое совпадение. Не вытесняем ожидающие счета
    # из списка при большом числе оплат за смену.
    recent = EvotorCheckout.objects.filter(state=State.PAID).order_by("-updated_at").values("pk")[:50]
    bills = _bills().filter(~Q(state=State.PAID) | Q(pk__in=recent))
    refunds = Payment.objects.filter(
        provider="evotor_cloud", purpose=Payment.Purpose.REFUND, status=Payment.Status.SUCCEEDED,
        order__evotor_lan_transfer__payload__backend="direct",
    ).order_by("-created_at")[:100]
    return {
        "commands": [_command(bill) for bill in bills],
        "refunds": [{"receipt": row.kassa_receipt_id, "synced": 1, "sync_error": None,
                     "result": json.dumps(row.kassa_meta["event"])} for row in refunds],
    }


def tablet_order(order, user, submission=None):
    """Вызывается под блокировкой заказа в мосте. Отсутствие submission означает чтение."""
    bill = _bills().filter(order=order).first()
    retry = submission.get("retry_of") if submission else None
    if not bill:
        if submission is None:
            return {"id": None, "result": {}, "queue": None}
        if retry:
            raise ValidationError("Попытка оплаты устарела. Обновите заказ.")
        saved = EvotorTableSelection.objects.filter(order=order).first()
        if saved and not _unchanged(order, saved.selection):
            raise ValidationError("Счёт изменился. Обновите стол и заново выберите позиции.")
        created = evotor_checkout.enqueue(
            order.pk, submission.get("device_id"), user, amount=order.payable,
            tax=submission.get("tax"), request_id=uuid4(),
        )
        bill = _bills().get(pk=created.pk)
    transfer = bill.order.evotor_lan_transfer
    command = _command(bill)
    if retry and transfer.payload.get("retry_of") != retry:
        if command["state"] != "receipt_cleared" or command["id"] != retry:
            raise ValidationError("Удаление этого чека не подтверждено. Обновите заказ.")
        # Повтор на планшете ставит счёт обратно в очередь. SDK вызывает только кассир.
        transfer.payload["retry_of"] = retry
        transfer.save(update_fields=["payload"])
        bill.claimed_by = None
        bill.state = State.QUEUED
        bill.save(update_fields=["claimed_by", "state", "updated_at"])
        command = _command(bill)
    result = command["result"]
    queue = {key: command[key] for key in ("state", "synced", "sync_error")}
    queue["result"] = json.dumps(result) if result else None
    return {"id": command["id"], "payload": transfer.payload, "result": result or {}, "queue": queue}
