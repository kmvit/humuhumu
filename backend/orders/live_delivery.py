"""Приём внешнего заказа и вызов курьера только после подтверждения сотрудником."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4

import httpx
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from core.models import SiteSettings
from core.tenancy import current_organization
from loyalty.serializers import normalize_phone
from payments.receipt import parse_contact
from payments.secrets import encrypt
from payments.services import record_manual_payment
from users.permissions import IsAdminRole, IsWaiterOrAdmin

from .fulfillment import delivery_address_error, public_terms
from .models import FulfillmentSettings, Order, OrderFulfillment, YandexDispatch
from .serializers import OrderItemCreateSerializer, OrderSerializer
from .services import OrderError, add_order_items
from .yandex_delivery import DeliveryAddressNotFound, YandexDeliveryClient, geocode_address, saved_credentials

DELIVERY = OrderFulfillment.Method.DELIVERY
RETRY_STATUSES = {"estimating_failed", "performer_not_found", "failed", "cancelled", "cancelled_by_taxi",
                  "cancelled_with_payment", "returned_finish"}
FINAL_STATUSES = RETRY_STATUSES | {"delivered_finish", "cancelled_with_items_on_hands"}
PROVIDER_STATUSES = {
    "new": "Яндекс оценивает заявку", "estimating": "Яндекс оценивает заявку",
    "ready_for_approval": "Цена получена", "estimating_failed": "Яндекс не смог рассчитать доставку",
    "accepted": "Курьер вызван", "performer_lookup": "Ищем курьера", "performer_draft": "Ищем курьера",
    "performer_found": "Курьер едет в кафе", "performer_not_found": "Курьер не найден",
    "pickup_arrived": "Курьер приехал в кафе", "ready_for_pickup_confirmation": "Курьер забирает заказ",
    "pickuped": "Заказ у курьера", "delivery_arrived": "Курьер у получателя",
    "ready_for_delivery_confirmation": "Курьер передаёт заказ",
    "delivered": "Заказ доставлен", "delivered_finish": "Доставка завершена",
    "returning": "Заказ возвращается в кафе", "return_arrived": "Курьер вернулся в кафе",
    "ready_for_return_confirmation": "Курьер возвращает заказ",
    "returned": "Заказ возвращён в кафе", "returned_finish": "Заказ возвращён в кафе",
    "failed": "Заявка не выполнена", "cancelled": "Доставка отменена",
    "cancelled_with_payment": "Доставка отменена с оплатой", "cancelled_by_taxi": "Яндекс отменил доставку",
    "cancelled_with_items_on_hands": "Доставка отменена после забора заказа",
}


class CourierUnavailable(APIException):
    status_code = 502
    default_detail = "Яндекс Доставка сейчас недоступна. Повторите запрос."


class CheckoutThrottle(AnonRateThrottle):
    rate = "15/minute"
    scope = "live_fulfillment_checkout"


class CheckoutSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    method = serializers.ChoiceField(choices=OrderFulfillment.Method.choices)
    name = serializers.CharField(max_length=120)
    phone = serializers.CharField(max_length=32)
    address = serializers.CharField(min_length=5, max_length=255, required=False, default="")
    delivery_note = serializers.CharField(max_length=300, allow_blank=True, required=False, default="")
    items = OrderItemCreateSerializer(many=True, allow_empty=False, max_length=100)

    def validate_phone(self, value):
        return normalize_phone(value)

    def validate(self, attrs):
        if attrs["method"] == DELIVERY and not attrs["address"]:
            raise serializers.ValidationError({"address": "Укажите адрес доставки."})
        return attrs


class LiveCheckoutView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CheckoutThrottle]

    def post(self, request):
        serializer = CheckoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        receipt = self.place(data)
        return Response(OrderSerializer(receipt).data, status=201, headers={"Cache-Control": "no-store"})

    def place(self, data):
        previous = OrderFulfillment.objects.filter(checkout_id=data["request_id"]).select_related("order").first()
        if previous:
            return previous.order

        method = data["method"]
        config = FulfillmentSettings.objects.first() or FulfillmentSettings()
        site = SiteSettings.load()
        self.validate_terms(config, site, method)
        if method == DELIVERY:
            error = delivery_address_error(config, data["address"])
            if error:
                raise serializers.ValidationError({"code": error[0], "detail": error[1]})
            try:
                geocode_address(data["address"], saved_credentials(config)["geocoder_key"])
            except DeliveryAddressNotFound:
                raise serializers.ValidationError({"detail": "Уточните город, улицу и номер дома."}) from None
            except httpx.HTTPError:
                raise CourierUnavailable("Сейчас не можем проверить адрес доставки. Попробуйте ещё раз.") from None

        with transaction.atomic():
            config = FulfillmentSettings.objects.select_for_update().get(pk=config.pk)
            previous = OrderFulfillment.objects.filter(checkout_id=data["request_id"]).select_related("order").first()
            if previous:
                return previous.order
            site = SiteSettings.load()
            terms = self.validate_terms(config, site, method)
            if method == DELIVERY:
                error = delivery_address_error(config, data["address"])
                if error:
                    raise serializers.ValidationError({"code": error[0], "detail": error[1]})
            order = Order.objects.create(
                status=Order.Status.UNPAID, payment_timing="before", public_token=uuid4(),
                customer_name=data["name"], receipt_contact=parse_contact(data["phone"]),
            )
            try:
                add_order_items(order, data["items"])
            except OrderError as error:
                raise serializers.ValidationError({"detail": str(error)}) from error
            subtotal = order.recalc_total()
            fee = config.delivery_fee if method == DELIVERY else Decimal("0")
            if method == DELIVERY and subtotal < config.delivery_minimum:
                remaining = config.delivery_minimum - subtotal
                raise serializers.ValidationError({"detail": f"Добавьте ещё {remaining:.2f} ₽ для доставки."})
            if not 0 < subtotal + fee <= Decimal("9999999999.99"):
                raise serializers.ValidationError({"detail": "Проверьте сумму заказа."})
            OrderFulfillment.objects.create(
                order=order, checkout_id=data["request_id"], method=method, contact_phone=data["phone"],
                delivery_address=data["address"] if method == DELIVERY else "",
                delivery_note=data["delivery_note"] if method == DELIVERY else "",
                delivery_fee=fee, promised_at=timezone.now() + timedelta(minutes=terms["minutes"]),
            )
            order.total = subtotal + fee
            order.save(update_fields=["total"])
            return order

    @staticmethod
    def validate_terms(config, site, method):
        terms = public_terms(config, site)[method]
        if terms["message"] or not terms["live_checkout"]:
            raise serializers.ValidationError({"detail": terms["message"] or "Оформление сейчас недоступно."})
        return terms


class YandexCredentialsSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=2048, required=False, write_only=True)
    geocoder_key = serializers.CharField(max_length=256, required=False, write_only=True)


class YandexCredentialsView(APIView):
    permission_classes = [IsAdminRole]

    @staticmethod
    def payload(config):
        credentials = saved_credentials(config)
        site = SiteSettings.load()
        return {
            "has_token": bool(credentials.get("token")),
            "has_geocoder_key": bool(credentials.get("geocoder_key")),
            "sender_ready": bool(site.address and site.email and parse_contact(site.phone) and "@" not in site.phone),
        }

    def get(self, request):
        config = FulfillmentSettings.objects.first() or FulfillmentSettings()
        return Response(self.payload(config), headers={"Cache-Control": "no-store"})

    @transaction.atomic
    def patch(self, request):
        serializer = YandexCredentialsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        config, _ = FulfillmentSettings.objects.select_for_update().get_or_create(
            organization=current_organization(),
        )
        credentials = saved_credentials(config)
        credentials.update(serializer.validated_data)
        config.yandex_credentials = encrypt(credentials)
        config.save(update_fields=["yandex_credentials"])
        return Response(self.payload(config), headers={"Cache-Control": "no-store"})


def dispatch_payload(dispatch, info=None):
    info = info or {}
    offer = (info.get("pricing") or {}).get("offer") or {}
    valid_until = parse_datetime(offer["valid_until"]) if offer.get("valid_until") else None
    price = offer.get("price_with_vat") or offer.get("price")
    if valid_until and timezone.is_naive(valid_until):
        valid_until = None
    status = dispatch.provider_status if dispatch else ""
    return {
        "status": status,
        "label": PROVIDER_STATUSES.get(status, "Статус уточняется" if status else "Курьер ещё не вызван"),
        "claim_id": dispatch.claim_id if dispatch else "",
        "can_retry": status in RETRY_STATUSES,
        "offer": ({
            "id": offer["offer_id"], "price": price, "valid_until": offer["valid_until"],
            "version": info["version"],
        } if status == "ready_for_approval" and valid_until and valid_until > timezone.now()
            and offer.get("offer_id") and price and info.get("version") is not None else None),
    }


def apply_provider_status(dispatch, fulfillment, order, info):
    dispatch.claim_id = info["id"]
    dispatch.provider_status = info["status"]
    dispatch.checked_at = timezone.now()
    dispatch.save(update_fields=["claim_id", "provider_status", "checked_at"])
    if dispatch.provider_status in RETRY_STATUSES and fulfillment.status == OrderFulfillment.Status.IN_TRANSIT:
        fulfillment.status = OrderFulfillment.Status.PENDING
        fulfillment.save(update_fields=["status"])
    if dispatch.provider_status in {"pickuped", "delivery_arrived", "ready_for_delivery_confirmation"}:
        if fulfillment.status != OrderFulfillment.Status.IN_TRANSIT:
            fulfillment.status = OrderFulfillment.Status.IN_TRANSIT
            fulfillment.save(update_fields=["status"])
    if dispatch.provider_status in {"delivered", "delivered_finish"} and not fulfillment.completed_at:
        fulfillment.status = OrderFulfillment.Status.COMPLETED
        fulfillment.completed_at = timezone.now()
        fulfillment.save(update_fields=["status", "completed_at"])
        if order.status == Order.Status.OPEN and order.paid_at and order.is_ready:
            record_manual_payment(order, order.pay_method)


def request_body(fulfillment, order, config, site):
    key = saved_credentials(config).get("geocoder_key")
    source_phone = parse_contact(site.phone)
    if not key or not source_phone or "@" in source_phone or not site.email or not site.address:
        raise serializers.ValidationError({"detail": "Заполните адрес, телефон и email кафе и ключ Геокодера."})
    try:
        pickup = geocode_address(site.address, key)
        dropoff = geocode_address(fulfillment.delivery_address, key)
    except DeliveryAddressNotFound:
        raise serializers.ValidationError({"detail": "Проверьте адрес кафе и адрес получателя. Нужен точный номер дома."}) from None
    pickup["comment"] = f"Забрать заказ №{order.daily_number or order.pk} из кафе «{site.name}»."
    if fulfillment.delivery_note:
        dropoff["comment"] = fulfillment.delivery_note
    contact = {"name": site.name, "phone": "+" + source_phone, "email": site.email}
    return {
        "auto_accept": False, "referral_source": "padacha",
        "client_requirements": {"taxi_class": "express", "cargo_options": ["thermobag"]},
        "emergency_contact": {"name": site.name, "phone": "+" + source_phone},
        "items": [{
            "extra_id": str(order.pk), "pickup_point": 1, "dropoff_point": 2, "quantity": 1,
            "title": f"Заказ кафе №{order.daily_number or order.pk}", "cost_currency": "RUB",
            "cost_value": f"{order.total - fulfillment.delivery_fee:.2f}",
        }],
        "route_points": [
            {"point_id": 1, "visit_order": 1, "type": "source", "address": pickup, "contact": contact},
            {"point_id": 2, "visit_order": 2, "type": "destination", "address": dropoff,
             "contact": {"name": order.customer_name, "phone": fulfillment.contact_phone}},
        ],
    }


class DispatchActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=("calculate", "refresh", "accept", "retry"))
    offer_id = serializers.CharField(max_length=128, required=False)
    price = serializers.DecimalField(max_digits=18, decimal_places=4, min_value=Decimal("0"), required=False)
    version = serializers.IntegerField(min_value=0, required=False)

    def validate(self, attrs):
        if attrs["action"] == "accept" and not {"offer_id", "price", "version"} <= attrs.keys():
            raise serializers.ValidationError("Обновите стоимость перед вызовом курьера.")
        return attrs


class LiveDeliveryQueueView(APIView):
    permission_classes = [IsWaiterOrAdmin]

    def get(self, request):
        orders = Order.objects.filter(
            fulfillment__checkout_id__isnull=False, paid_at__isnull=False,
        ).filter(status__in=(Order.Status.OPEN, Order.Status.PAID)).select_related(
            "fulfillment", "fulfillment__yandex_dispatch",
        ).prefetch_related("items__variant__product__category", "items__modifiers")[:100]
        result = []
        for order in orders:
            fulfillment = order.fulfillment
            result.append({
                "order": OrderSerializer(order).data, "method": fulfillment.method, "address": fulfillment.delivery_address,
                "dispatch": dispatch_payload(getattr(fulfillment, "yandex_dispatch", None)),
            })
        return Response(result, headers={"Cache-Control": "no-store"})


class YandexDispatchView(APIView):
    permission_classes = [IsWaiterOrAdmin]

    def post(self, request, order_id):
        serializer = DispatchActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        config = FulfillmentSettings.objects.first() or FulfillmentSettings()
        token = saved_credentials(config).get("token")
        if not token:
            raise serializers.ValidationError({"detail": "Подключите Яндекс Доставку в настройках."})
        fulfillment = get_object_or_404(
            OrderFulfillment, order_id=order_id, method=DELIVERY, checkout_id__isnull=False,
        )
        # Фиксируем ключ идемпотентности до первого обращения к Яндексу.
        dispatch = YandexDispatch.objects.filter(fulfillment=fulfillment).first()
        if data["action"] == "calculate" and not dispatch:
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order_id)
                self.check_ready(order)
                dispatch, _ = YandexDispatch.objects.get_or_create(fulfillment=fulfillment)
        if not dispatch:
            return Response(dispatch_payload(None))

        try:
            with YandexDeliveryClient.connect(token) as client:
                payload = self.execute(client, config, fulfillment.pk, order_id, dispatch.pk, data)
        except httpx.HTTPStatusError as failure:
            if failure.response.status_code in (401, 403):
                raise CourierUnavailable("Яндекс отклонил запрос. Проверьте ключи и доступ к API в кабинете Яндекса.") from None
            raise CourierUnavailable from None
        except (httpx.HTTPError, KeyError, ValueError, TypeError, InvalidOperation):
            raise CourierUnavailable from None
        return Response(payload, headers={"Cache-Control": "no-store"})

    @staticmethod
    def check_ready(order):
        if order.status != Order.Status.OPEN or not order.paid_at or not order.is_ready:
            raise serializers.ValidationError({"detail": "Вызвать курьера можно для оплаченного и готового заказа."})

    @transaction.atomic
    def execute(self, client, config, fulfillment_id, order_id, dispatch_id, data):
        order = Order.objects.select_for_update().get(pk=order_id)
        fulfillment = OrderFulfillment.objects.select_for_update().get(pk=fulfillment_id)
        dispatch = YandexDispatch.objects.select_for_update().get(pk=dispatch_id)
        action = data["action"]
        if action == "retry":
            self.check_ready(order)
            if dispatch.provider_status in RETRY_STATUSES:
                dispatch.request_id = uuid4()
                dispatch.claim_id = ""
                dispatch.provider_status = ""
                dispatch.checked_at = None
                dispatch.save(update_fields=["request_id", "claim_id", "provider_status", "checked_at"])
            return dispatch_payload(dispatch)
        if dispatch.claim_id:
            info = client.info(dispatch.claim_id)
        elif action == "calculate":
            self.check_ready(order)
            info = client.create(str(dispatch.request_id), request_body(fulfillment, order, config, SiteSettings.load()))
        else:
            return dispatch_payload(dispatch)
        apply_provider_status(dispatch, fulfillment, order, info)
        payload = dispatch_payload(dispatch, info)
        if dispatch.provider_status == "ready_for_approval" and not payload["offer"]:
            payload["notice"] = "Цена недоступна или срок предложения истёк. Проверьте заявку в кабинете Яндекса."
        if action == "accept":
            self.check_ready(order)
            offer = payload["offer"]
            if not offer or (offer["id"], Decimal(offer["price"]), offer["version"]) != (
                data["offer_id"], data["price"], data["version"],
            ):
                return {**payload, "notice": "Условия заявки обновились. Проверьте стоимость перед подтверждением."}
            try:
                accepted = client.accept(dispatch.claim_id, offer["version"])
            except httpx.TransportError:
                return {**dispatch_payload(dispatch), "notice": "Подтверждение не получено. Обновите статус заявки."}
            apply_provider_status(dispatch, fulfillment, order, accepted)
            payload = dispatch_payload(dispatch)
        return payload


def refresh_tracked_delivery(order):
    """Проверка у провайдера общая для сотрудника и гостевого статуса."""
    cutoff = timezone.now() - timedelta(seconds=20)
    ready = YandexDispatch.objects.filter(
        fulfillment__order=order, claim_id__gt="", checked_at__lt=cutoff,
    ).exclude(provider_status__in=FINAL_STATUSES | {"new", "estimating", "ready_for_approval"})
    if not ready.exists():
        return
    config = FulfillmentSettings.objects.first() or FulfillmentSettings()
    token = saved_credentials(config).get("token")
    if not token:
        return
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        fulfillment = OrderFulfillment.objects.select_for_update().get(order=locked_order)
        dispatch = ready.select_for_update(of=("self",)).first()
        if not dispatch:
            return
        try:
            with YandexDeliveryClient.connect(token) as client:
                info = client.info(dispatch.claim_id)
                apply_provider_status(dispatch, fulfillment, locked_order, info)
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            dispatch.checked_at = timezone.now()
            dispatch.save(update_fields=["checked_at"])
