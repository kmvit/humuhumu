"""Authenticated queue callbacks for the shared Django application."""
import hmac
import os
from uuid import UUID, uuid4
from django.db import transaction
from .evotor_devices import venue_guard
from django.urls import path
from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError, NotFound
from rest_framework_simplejwt.authentication import JWTAuthentication
from orders.models import Order
from core.models import SiteSettings
from . import evotor_devices
from .models import EvotorCheckout, EvotorLanTransfer, EvotorConnection
from .evotor_tablet import tablet_order, tablet_status
from .evotor_lan import record_result, data
from .evotor_receipts import snapshot


def guard(request, staff=False, identify=False):
    org = venue_guard(request)
    secret = os.environ.get('EVOTOR_CLOUD_BRIDGE_SECRET', '')
    if not secret or not hmac.compare_digest(request.headers.get('X-Cloud-Bridge', ''), secret):
        raise PermissionDenied('Требуется авторизованный канал обмена.')
    if not identify and request.headers.get('X-Cloud-Venue') != str(org.pk):
        raise PermissionDenied('Результат относится к другому заведению.')
    if staff:
        auth = JWTAuthentication().authenticate(request)
        if not auth or auth[0].role not in ('admin', 'waiter') or auth[0].organization_id != org.pk:
            raise PermissionDenied('Войдите официантом или владельцем своего заведения.')
        return auth[0]


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@transaction.atomic
def bridge(request, action):
    user = guard(request, staff=action in ('prepare', 'status', 'identity', 'configure', 'tablet-status', 'tablet-order', 'device-admin'),
                 identify=action in ('identity', 'venue'))
    if action == 'device-admin':
        return Response(evotor_devices.manage(request.data.get("action"), request.data, user))
    if action == 'tablet-status':
        response = tablet_status()
        site = SiteSettings.load()
        if evotor_devices.direct_setup(site):
            response['devices'] = evotor_devices.devices() if user.role == "admin" else []
            response['connected'] = site.uses_direct_evotor and EvotorConnection.objects.filter(device__revoked_at=None, device__isnull=False).exists()
        return Response(response)
    if action in ('identity', 'venue'):
        org = request.organization
        site = SiteSettings.load()
        return Response({'venue_id': str(org.pk), 'venue_host': org.domain, 'venue_name': org.name,
                         'role': user.role if user else None, 'other_kassa': site.kassa,
                         'direct_bills': site.uses_direct_evotor or EvotorCheckout.objects.exists(),
                         'direct_setup': evotor_devices.direct_setup(site),
                         'payment_timing': 'before' if site.prepay_required else 'after'})
    if action == 'configure':
        if user.role != 'admin':
            raise PermissionDenied('Требуются права владельца заведения.')
        site = SiteSettings.objects.select_for_update().get(pk=SiteSettings.load().pk)
        if site.kassa not in (SiteSettings.Kassa.NONE, SiteSettings.Kassa.EVOTOR):
            raise ValidationError('Сначала отключите прежнюю кассу в настройках оплаты.')
        if request.data.get('payment_timing') != ('before' if site.prepay_required else 'after'):
            raise ValidationError('Порядок оплаты изменён. Обновите настройки заведения.')
        site.kassa = SiteSettings.Kassa.EVOTOR if request.data.get('device_id') else SiteSettings.Kassa.NONE
        site.save(update_fields=['kassa'])
        return Response({'configured': True})
    if action == 'refund':
        from .evotor_cloud_refunds import record_refund
        return Response(record_refund(request.data.get('result')))
    if action not in ('prepare', 'tablet-order', 'status', 'result'):
        raise NotFound()
    try:
        order_id = int(request.data.get('order_id'))
    except (ValueError, TypeError):
        raise ValidationError('Некорректный заказ.')
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order:
        raise NotFound('Заказ не найден.')
    transfer = EvotorLanTransfer.objects.filter(order=order).first()
    if transfer and transfer.payload.get('transport') != 'cloud_demo':
        raise ValidationError('Заказ уже передавался по Wi-Fi. Проверьте чек; облачная передача заблокирована.')
    if action == 'status' and transfer and transfer.payload.get("backend") == "direct":
        return Response(tablet_order(order, user))
    if action in ('prepare', 'tablet-order'):
        site = SiteSettings.load()
        if not transfer and site.kassa != SiteSettings.Kassa.EVOTOR:
            raise ValidationError('Эвотор не выбран для этого заведения. Обновите настройки кассы.')
        if (transfer and transfer.payload.get("backend") == "direct") or (not transfer and site.uses_direct_evotor):
            if action == 'tablet-order':
                link = evotor_devices.locked_connection()
                if not link.device_id or not site.uses_direct_evotor:
                    raise evotor_devices.Conflict("Сначала выберите кассу Эвотора.")
                return Response(tablet_order(order, user, dict(device_id=link.device_id, tax=link.tax,
                                                              retry_of=request.data.get('retry_of'))))
            raise ValidationError("Расчёт назначен приложению Эвотора. Повторная передача запрещена.")
        current_id = transfer.payload.get('command_id', str(transfer.pk)) if transfer else None
        retry_of = request.data.get('retry_of')
        previous = transfer.payload.get('previous_attempts', []) if transfer else []
        if retry_of:
            if retry_of != current_id:
                # A double click / lost HTTP response returns the already-created next attempt.
                if previous and previous[-1]['id'] == retry_of and transfer.result.get('status') != 'receipt_cleared':
                    return Response(data(transfer))
                raise ValidationError('Попытка оплаты уже изменилась. Обновите заказ.')
            if transfer.result.get('status') != 'receipt_cleared':
                raise ValidationError('Повтор возможен только после подтверждённого удаления неоплаченного чека.')
        elif transfer and transfer.result.get('status') == 'receipt_cleared':
            return Response(data(transfer))
        lifecycle = bool(transfer and transfer.payload.get('lifecycle'))
        if lifecycle and transfer.payload.get('payment_timing') == 'after' and not order.is_ready:
            raise ValidationError('Сначала приготовьте заказ и отметьте «Готов».')
        allow_bonus = False
        if order.bonus_spent:
            from .evotor_cloud_orders import cloud_bonus_enabled
            allow_bonus = bool(transfer and transfer.payload.get('bonus_spent')) or cloud_bonus_enabled()
        payload = snapshot(order, request.data.get('tax'), allow_awaiting=lifecycle, allow_cloud_bonus=allow_bonus)
        try:
            device_id = str(UUID(str(request.data.get('device_id'))))
        except ValueError:
            raise ValidationError('Выберите подключённую кассу.')
        payload.update(device_id=device_id, transport='cloud_demo', payment_tracking=True)
        if lifecycle:
            payload.update(lifecycle=True, payment_timing=transfer.payload['payment_timing'])
        if transfer:
            for key in ('command_id', 'previous_attempts'):
                if key in transfer.payload:
                    payload[key] = transfer.payload[key]
        if transfer and 'positions' in transfer.payload and transfer.payload != payload:
            raise ValidationError('Заказ или касса изменены после передачи. Нужна сверка, второй чек не отправлен.')
        if retry_of:
            if len(previous) >= 20:
                raise ValidationError('Слишком много попыток. Нужна сверка заказа.')
            payload['previous_attempts'] = previous + [{'id': current_id, 'result': transfer.result}]
            payload['command_id'] = str(uuid4())
            transfer.payload = payload
            transfer.result = {}
            transfer.save(update_fields=['payload', 'result'])
        elif not transfer:
            transfer = EvotorLanTransfer.objects.create(order=order, payload=payload)
        elif 'positions' not in transfer.payload:
            transfer.payload = payload
            transfer.save(update_fields=['payload'])
    elif action == 'result':
        if not transfer:
            raise ValidationError('Передача не найдена.')
        if transfer.payload.get('command_id', str(transfer.pk)) != request.data.get('id'):
            archived = next((a for a in transfer.payload.get('previous_attempts', []) if a['id'] == request.data.get('id')), None)
            incoming = request.data.get('result', {})
            if archived and isinstance(incoming, dict) and incoming.get('status') == 'receipt_cleared' and all(incoming.get(k, '') == archived['result'].get(k, '') for k in ('status', 'receipt_uuid', 'message', 'clear_evidence')):
                return Response(data(transfer))
            raise ValidationError('Результат относится к другой попытке. Нужна сверка чека.')
        transfer = record_result(order.pk, request.data, allow_payment=True)
    return Response(data(transfer) if transfer else {'id': None, 'result': {}})


urlpatterns = [path('<str:action>/', bridge)]
