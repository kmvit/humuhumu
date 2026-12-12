"""Coordinate the fiscal receipt lifecycle with the shared order API."""

from django.db import transaction
from django.db.models import Sum
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.generics import get_object_or_404

from core.models import SiteSettings
from core.demo_access import DEMO_HOST
from orders.models import Order

from .models import EvotorLanTransfer, Payment


def venue_policy(site=None):
    site = site or SiteSettings.load()
    if site.kassa != SiteSettings.Kassa.EVOTOR:
        return None
    return "before" if site.prepay_required else "after"


def reserve(order, site):
    """Keep Evotor counter orders out of the online-payment expiry flow."""
    timing = venue_policy(site)
    if not timing or site.service_mode != SiteSettings.ServiceMode.COUNTER:
        return
    payload = {
        "transport": "cloud_demo", "lifecycle": True, "payment_timing": timing,
    }
    if site.uses_direct_evotor:
        payload["backend"] = "direct"
    EvotorLanTransfer.objects.create(order=order, payload=payload)
    order.payment_timing = timing
    if timing == "before":
        order.status = Order.Status.AWAITING
        order.daily_number = None
    order.save(update_fields=["status", "daily_number", "payment_timing"])


def cloud_transfers():
    return EvotorLanTransfer.objects.filter(payload__transport="cloud_demo")


def cloud_bonus_enabled(site=None):
    site = site or SiteSettings.load()
    return (site.kassa == SiteSettings.Kassa.EVOTOR and site.service_mode == SiteSettings.ServiceMode.COUNTER
            and (site.uses_direct_evotor or site.organization.domain.lower() == DEMO_HOST))


def accepts_loyalty_guest(order, site=None):
    if order.status in (Order.Status.OPEN, Order.Status.UNPAID):
        return True
    if order.status != Order.Status.AWAITING or order.paid_at or not cloud_bonus_enabled(site):
        return False
    return cloud_transfers().filter(order=order, payload__lifecycle=True, payload__payment_timing="before").exclude(
        payload__has_key="positions"
    ).exists()


def validate_cloud_redemption(order, site):
    """Validate the projected receipt under the same order lock as receipt preparation."""
    if not cloud_bonus_enabled(site):
        return
    transfer = cloud_transfers().filter(order=order).first()
    if not transfer or not transfer.payload.get("lifecycle"):
        raise ValidationError("Эта касса не поддерживает чек со списанием бонусов.")
    if "positions" in transfer.payload:
        raise ValidationError("Чек уже передан на Эвотор. Обновите заказ.")
    from .evotor_receipts import snapshot
    # Tax is selected by the queue when preparing the receipt; it does not affect price allocation.
    snapshot(order, "NO_VAT", allow_awaiting=True, allow_cloud_bonus=True)


class EvotorOrderMixin:
    def dispatch(self, request, *args, **kwargs):
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return super().dispatch(request, *args, **kwargs)
        # Keep the order locked from the receipt check through the action.
        with transaction.atomic():
            response = super().dispatch(request, *args, **kwargs)
            if getattr(response, "exception", False):
                transaction.set_rollback(True)
            return response

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return
        action = self.action
        orders = Order.objects.select_for_update()
        if kwargs.get("pk"):
            # Moving positions locks both orders in primary-key order in the action.
            # That action uses the same receipt check after acquiring both locks.
            if action == "move_items":
                return
            order = get_object_or_404(orders, pk=kwargs["pk"])
        elif action in ("bonus", "pay_online", "pay_at_kassa", "cancel_request") and request.data.get("token"):
            token = serializers.UUIDField().run_validation(request.data["token"])
            order = orders.filter(public_token=token).first()
        else:
            return
        if not order:
            return
        transfer = cloud_transfers().filter(order=order).first()
        if not transfer:
            return
        lifecycle = transfer.payload.get("lifecycle") is True
        if order.status == Order.Status.REFUNDED:
            raise ValidationError("По заказу подтверждён полный возврат. История сохранена.")
        if action in (
            "prepaid", "pay_terminal", "pay_result", "kassa_paid", "evotor_lan",
            "pay_online", "pay_at_kassa", "refund", "partial_update", "update", "move",
            "tablet_payment", "payment_request",
        ):
            raise ValidationError("Этот заказ обслуживается через Эвотор. Используйте действия в карточке заказа.")
        if action == "close":
            if not order.paid_at:
                raise ValidationError("Сначала дождитесь подтверждения оплаты от Эвотора.")
            if lifecycle and not order.is_ready:
                raise ValidationError("Сначала отметьте заказ готовым.")
        if lifecycle and action in ("work_status", "food_status", "drinks_status", "item_status", "serve"):
            if transfer.payload["payment_timing"] == "before" and not order.paid_at:
                raise ValidationError("Приготовление начинается после подтверждения оплаты от Эвотора.")
            if action == "serve" and not order.paid_at:
                raise ValidationError("Выдать заказ можно только после оплаты.")
        if action in (
            "add_items", "tablet_add_items", "remove_item", "item_qty", "item_guest",
            "guest", "bonus", "cancel", "cancel_request",
        ) and (order.paid_at or "positions" in transfer.payload):
            raise ValidationError("Чек уже передан на кассу или оплачен. Сначала нужна сверка чека; состав и сумма заказа защищены от изменения.")

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.query_params.get('station') in ('kitchen', 'bar'):
            qs = qs.exclude(paid_at__isnull=True, evotor_lan_transfer__payload__lifecycle=True,
                            evotor_lan_transfer__payload__payment_timing='before')
        return qs

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if response.status_code >= 400 or not hasattr(response, 'data'):
            return response
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            pk = self.kwargs.get('pk')
            if pk:
                from .evotor_cloud_refunds import reconcile_stock, refunds_for
                order = Order.objects.select_for_update().filter(pk=pk).first()
                if order and refunds_for(order).exists():
                    original = Payment.objects.select_for_update().get(order=order, provider='evotor_cloud', purpose=Payment.Purpose.ORDER)
                    try:
                        reconcile_stock(order, original)
                    except ValidationError as exc:
                        transaction.set_rollback(True)
                        response.status_code = 409
                        response.data = {'detail': str(exc.detail)}
                        return response
        rows = response.data if isinstance(response.data, list) else response.data.get('results', [response.data]) if isinstance(response.data, dict) else []
        ids = [r['id'] for r in rows if isinstance(r, dict) and 'id' in r and 'items' in r]
        transfers = {t.order_id: t for t in cloud_transfers().filter(order_id__in=ids)} if ids else {}
        refunds = Payment.objects.filter(
            order_id__in=transfers, provider="evotor_cloud", purpose=Payment.Purpose.REFUND,
            status=Payment.Status.SUCCEEDED,
        ).values("order_id").annotate(amount=Sum("amount"))
        refund_totals = {refund["order_id"]: str(refund["amount"]) for refund in refunds}
        for row in rows:
            if not isinstance(row, dict):
                continue
            transfer = transfers.get(row.get('id'))
            if transfer:
                row['evotor_refunded_amount'] = refund_totals.get(row.get('id'), '0')
                if transfer.payload.get("backend") == "direct":
                    row['evotor_cloud'] = True
                    row['evotor_receipt_sent'] = 'positions' in transfer.payload
            if transfer and transfer.payload.get('lifecycle') is True:
                row['evotor_cloud'] = True
                row['payment_timing'] = transfer.payload['payment_timing']
                row['evotor_receipt_sent'] = 'positions' in transfer.payload
                row['pay_channel'] = 'kassa' if row.get('paid_at') else row.get('pay_channel', '')
                if row['status'] == Order.Status.AWAITING and not row.get('paid_at'):
                    row['status'] = Order.Status.UNPAID
                    row['status_display'] = 'Ждёт оплаты'
        return response
