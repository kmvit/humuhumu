"""HTTPS API кассы. Результаты доставляет устройство даже после выхода сотрудника."""
import hashlib
import json
from uuid import UUID

from django.db import transaction
from django.urls import path
from django.utils import timezone
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from core.models import SiteSettings
from orders.models import Order
from . import evotor_checkout as checkout
from . import evotor_devices as devices
from . import evotor_hall as hall
from .evotor_devices import venue_guard
from .evotor_cloud_refunds import record_refund
from .evotor_tablet import tablet_order, tablet_status
from .models import EvotorCheckout, EvotorConnection, EvotorDevice, EvotorReceiptAttempt


def _uuid(value):
    try:
        return UUID(str(value))
    except ValueError:
        raise ValidationError("Некорректный идентификатор.")


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@transaction.atomic
def tablet_admin(request, action):
    """Прежний URL планшета обслуживается прямо в Django."""
    if not devices.host_enabled(venue_guard(request).domain):
        raise NotFound()
    if request.user.role not in ("admin", "waiter"):
        raise PermissionDenied("Требуются права кассира.")
    if not isinstance(request.data, dict):
        raise ValidationError("Ожидается объект JSON.")
    site = SiteSettings.load()
    if action in ("pair", "settings", "settings-save", "revoke"):
        return Response(devices.manage(action, request.data, request.user))
    if action == "status":
        data = tablet_status()
        data["devices"] = devices.devices() if request.user.role == "admin" else []
        data["connected"] = site.uses_direct_evotor and EvotorConnection.objects.filter(
            device__isnull=False, device__revoked_at=None).exists()
        return Response(data)
    if action not in ("order", "order-status"):
        raise NotFound()
    order_id = request.data.get("order_id")
    if type(order_id) is not int or order_id <= 0:
        raise ValidationError("Некорректный заказ.")
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order:
        raise NotFound()
    if action == "order-status":
        return Response(tablet_order(order, request.user))
    if not site.uses_direct_evotor or (site.service_mode == "hall" and "orders" not in site.workplaces):
        raise devices.Conflict("Проверьте выбранную кассу.")
    link = devices.locked_connection()
    if not link.device_id:
        raise devices.Conflict("Выберите подключённую кассу.")
    return Response(tablet_order(order, request.user, dict(
        device_id=link.device_id, tax=link.tax, retry_of=request.data.get("retry_of"))))


@transaction.atomic
def counter_payment(request, terminal, order_id):
    order = Order.objects.select_for_update().filter(pk=order_id, payment_timing__in=["before", "after"]).first()
    if not order:
        raise NotFound()
    lines = hall.display_lines(order.items.select_related("variant__product__category").prefetch_related("modifiers"))
    fingerprint = json.dumps([lines, str(order.payable), str(order.bonus_spent)], sort_keys=True)
    revision = hashlib.sha256(fingerprint.encode()).hexdigest()
    if request.method == "GET":
        data = tablet_order(order, request.user)
        data["revision"] = revision
        data["payable"] = str(order.payable)
        data["marked"] = any(line["marked"] for line in lines)
        bill = EvotorCheckout.objects.filter(order=order, device=terminal).exclude(state="returned").first()
        if bill:
            data["checkout"] = hall.bill_detail(bill)
        return Response(data)
    if not isinstance(request.data, dict) or request.data.get("revision") != revision:
        raise devices.Conflict("Состав заказа изменился. Проверьте позиции.")
    link = devices.locked_connection()
    if link.device_id != terminal.pk or order.paid_at:
        raise devices.Conflict("Проверьте кассу и состояние оплаты.")
    tablet_order(order, request.user, dict(device_id=terminal.pk, tax=link.tax,
                                            retry_of=request.data.get("retry_of")))
    bill = EvotorCheckout.objects.filter(order=order, device=terminal).exclude(state="returned").first()
    if not bill:
        raise devices.Conflict("Счёт закреплён за другой кассой.")
    if bill.state == "queued":
        bill = checkout.claim(bill.pk, terminal.pk, request.user)
    if bill.claimed_by_id != request.user.pk or bill.state not in ("claimed", "marking"):
        raise devices.Conflict("Проверьте текущую попытку на кассе.")
    return Response(hall.bill_detail(bill))


def _version(code):
    if type(code) is not int or code < devices.MIN_VERSION:
        raise devices.Conflict("Обновите приложение «Падача» на кассе.")


def _authenticate(request, *, delivery=False):
    if not devices.host_enabled(venue_guard(request).domain):
        raise NotFound()
    if not delivery:
        raw = request.headers.get("X-Padacha-Version", "")
        _version(int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 9 else None)
    return checkout.authenticate_device(_uuid(request.headers.get("X-Padacha-Device")),
                                        request.headers.get("X-Padacha-Device-Token"))


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def device(request, action):
    venue_guard(request)
    if not isinstance(request.data, dict):
        raise ValidationError("Ожидается объект JSON.")
    site = SiteSettings.load()
    if action == "pair":
        _version(request.data.get("version_code"))
        binding = devices.pair(site, request.data)
        if not binding:
            raise PermissionDenied("Код неверный, истёк или использован.")
        return Response(binding)
    if action == "unpair":
        with transaction.atomic():
            site = SiteSettings.objects.select_for_update().get(pk=site.pk)
            link = devices.locked_connection()
            device_id = _uuid(request.headers.get("X-Padacha-Device"))
            from django.contrib.auth.hashers import check_password
            row = EvotorDevice.objects.filter(pk=device_id).first()
            if not row or not check_password(request.headers.get("X-Padacha-Device-Token", ""), row.token_hash):
                raise PermissionDenied("Проверьте ключ кассы.")
            devices.revoke(site, link, device_id)
            return Response({"unpaired": True})
    terminal = _authenticate(request, delivery=action in ("result", "refund"))
    if action == "heartbeat":
        EvotorDevice.objects.filter(pk=terminal.pk, revoked_at=None).update(
            last_seen=timezone.now(), app_version=request.headers["X-Padacha-Version"],
        )
        selected = site.uses_direct_evotor and EvotorConnection.objects.filter(device=terminal).exists()
        return Response(dict(orders_enabled=selected, venue_id=str(site.organization_id),
                             device_id=str(terminal.pk), service_mode=site.service_mode))
    result = request.data.get("result")
    if not isinstance(result, dict):
        raise ValidationError("Нет результата операции.")
    if result.get("device_id", str(terminal.pk)) != str(terminal.pk):
        raise PermissionDenied("Результат другой кассы.")
    if action == "refund":
        refund = record_refund(dict(result, device_id=str(terminal.pk)))
        return Response(dict(refund, ack=result["receipt_uuid"]))
    attempt_id = _uuid(request.data.get("attempt_id"))
    if result.get("status") == "not_started":
        bill_id = _uuid(request.data.get("checkout_id"))
        if not EvotorCheckout.objects.filter(pk=bill_id, device=terminal).exists():
            raise NotFound()
        bill = checkout.cancel_before_sdk(bill_id, terminal.pk, attempt_id)
        return Response({"ack": str(attempt_id), "state": bill.state})
    attempt = EvotorReceiptAttempt.objects.filter(pk=attempt_id, device=terminal).first()
    if not attempt:
        raise NotFound("Попытка не найдена на этой кассе.")
    bill = checkout.record_attempt(attempt.checkout_id, terminal.pk, attempt.pk, result)
    return Response({"ack": str(attempt.pk), "state": bill.state})


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def bills(request, bill_id=None, action=None, order_id=None):
    terminal = _authenticate(request)
    if request.user.role not in ("admin", "waiter"):
        raise PermissionDenied("Нужны права кассира.")
    site = SiteSettings.load()
    if not site.uses_direct_evotor or not EvotorConnection.objects.filter(device=terminal).exists():
        raise PermissionDenied("Касса не выбрана для расчётов.")
    if site.service_mode == "hall" and "orders" not in site.workplaces:
        raise PermissionDenied("Рабочее место кассира отключено.")
    if action == "counter":
        if site.service_mode != "counter":
            raise NotFound()
        return counter_payment(request, terminal, order_id)
    rows = EvotorCheckout.objects.filter(device=terminal).select_related("order__waiter", "created_by").order_by("created_at", "pk")
    pending = rows.exclude(state__in=["paid", "returned"])

    def detail(data):
        data["queue_ids"] = list(pending.values_list("pk", flat=True))
        return Response(data)

    if order_id is not None:
        if site.service_mode != "hall":
            raise NotFound()
        if request.method == "GET":
            return detail(hall.order_detail(order_id))
        if not isinstance(request.data, dict):
            raise ValidationError("Ожидается объект JSON.")
        return detail(hall.bill_detail(hall.start(order_id, terminal, request.user, request.data.get("revision"))))
    if request.method == "GET" and not action:
        if not bill_id:
            response = dict(service_mode=site.service_mode, bills=[hall.bill_row(b) for b in pending])
            if site.service_mode == "hall":
                view = request.query_params.get("view")
                if view == "orders":
                    response["orders"] = hall.orders()
                elif view == "history":
                    response["history"] = hall.history(terminal)
            return Response(response)
        bill = rows.filter(pk=bill_id).first()
        if not bill:
            raise NotFound()
        return detail(hall.bill_detail(bill))
    if request.method == "GET" and action == "reconciliation":
        attempts = EvotorReceiptAttempt.objects.filter(device=terminal, finished_at=None)
        return Response({"attempts": list(attempts.values("id", "checkout_id", "receipt_uuid"))})
    if request.method != "POST" or not bill_id or not action or not rows.filter(pk=bill_id).exists():
        raise NotFound()
    args = bill_id, terminal.pk, request.user
    if action == "claim":
        return Response(hall.bill_row(checkout.claim(*args)))
    if action == "return":
        return Response(hall.bill_row(checkout.return_bill(*args)))
    if not isinstance(request.data, dict):
        raise ValidationError("Ожидается объект JSON.")
    attempt_id = _uuid(request.data.get("attempt_id"))
    bill, allowed = checkout.begin_opening(*args, attempt_id=attempt_id, verify_rows=True)
    return Response(dict(hall.bill_row(bill), open_allowed=allowed, attempt_id=str(attempt_id),
                         receipt=bill.snapshot["fiscal"] if allowed else None))


urlpatterns = [
    path(f"{action}/", device, {"action": action})
    for action in ("pair", "heartbeat", "unpair", "result", "refund")
] + [
    path("checkouts/", bills),
    path("orders/<int:order_id>/", bills),
    path("counter/<int:order_id>/", bills, {"action": "counter"}),
    path("checkouts/<uuid:bill_id>/", bills),
    path("reconciliation/", bills, {"action": "reconciliation"}),
] + [
    path(f"checkouts/<uuid:bill_id>/{action}/", bills, {"action": action})
    for action in ("claim", "return", "open")
]
