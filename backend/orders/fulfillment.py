import re
from decimal import Decimal

from django.conf import settings as django_settings
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from core.models import SiteSettings
from core.tenancy import current_organization
from users.permissions import IsAdminRole

from .models import FulfillmentSettings, OrderFulfillment
from .serializers import OrderItemCreateSerializer
from .services import PAUSE_MESSAGE, OrderError, resolve_order_line

def online_checkout_available(site):
    from payments.acquiring import online_payment_available

    return site.online_payment_on and online_payment_available()


class FulfillmentQuoteSerializer(serializers.Serializer):
    method = serializers.ChoiceField(choices=OrderFulfillment.Method.choices)
    address = serializers.CharField(required=False, min_length=5, max_length=255)
    items = OrderItemCreateSerializer(many=True, max_length=100)

    def validate(self, attrs):
        if not attrs["items"] and not (
            attrs["method"] == OrderFulfillment.Method.DELIVERY and attrs.get("address")
        ):
            raise serializers.ValidationError({"items": "Добавьте блюда в корзину."})
        return attrs


class FulfillmentQuoteThrottle(AnonRateThrottle):
    rate = "30/minute"
    scope = "fulfillment_quote"


def public_terms(settings, site):
    from .yandex_delivery import can_use_yandex

    online = (settings.pickup_enabled or settings.delivery_enabled) and online_checkout_available(site)
    opens_at = settings.ordering_opens_at
    closes_at = settings.ordering_closes_at
    now = timezone.localtime().time()
    accepting = (
        opens_at <= now < closes_at or (opens_at > closes_at and (now >= opens_at or now < closes_at))
        if opens_at is not None and closes_at is not None
        else False
    )
    pause = (site.ordering_pause_note or PAUSE_MESSAGE) if site.ordering_paused else ""
    closed = pause or ("" if accepting else "Сейчас заказы не принимаются.")
    return {
        "ordering_opens_at": opens_at.isoformat(timespec="minutes") if opens_at else None,
        "ordering_closes_at": closes_at.isoformat(timespec="minutes") if closes_at else None,
        "pickup": {
            "enabled": settings.pickup_enabled,
            "live_checkout": bool(online and settings.pickup_enabled),
            "message": "Самовывоз недоступен." if not settings.pickup_enabled else closed,
            "minutes": settings.pickup_minutes,
            "address": site.address,
        },
        "delivery": {
            "enabled": settings.delivery_enabled,
            "demo_checkout": django_settings.DEBUG,
            "live_checkout": bool(online and settings.delivery_enabled and can_use_yandex(settings, site)
                                  and settings.delivery_address_prefixes.strip()),
            "message": (
                "Доставка недоступна." if not settings.delivery_enabled
                else "Доставка временно на паузе." if settings.delivery_paused
                else closed
            ),
            "minutes": settings.delivery_minutes,
            "fee": f"{settings.delivery_fee:.2f}",
            "minimum": f"{settings.delivery_minimum:.2f}",
        },
    }


def normalize_delivery_address(value):
    return " ".join(re.findall(r"[^\W_]+", value.casefold().replace("ё", "е")))


def delivery_address_error(settings, address):
    prefixes = [normalize_delivery_address(line) for line in settings.delivery_address_prefixes.splitlines()]
    prefixes = [prefix for prefix in prefixes if prefix]
    if not prefixes:
        return None if django_settings.DEBUG else (
            "delivery_area_unconfigured", "Сейчас не можем проверить адрес доставки."
        )
    normalized = normalize_delivery_address(address)
    if not any((normalized + " ").startswith(prefix + " ") for prefix in prefixes):
        return "outside_delivery_area", "По этому адресу пока не доставляем."
    return None


class FulfillmentQuoteView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [FulfillmentQuoteThrottle]

    def get(self, request):
        settings = FulfillmentSettings.objects.first() or FulfillmentSettings()
        return Response(public_terms(settings, SiteSettings.load()))

    def post(self, request):
        serializer = FulfillmentQuoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        method = serializer.validated_data["method"]
        settings = FulfillmentSettings.objects.first() or FulfillmentSettings()
        terms = public_terms(settings, SiteSettings.load())[method]
        if terms["message"]:
            raise serializers.ValidationError({"detail": terms["message"]})

        delivery = method == OrderFulfillment.Method.DELIVERY
        address = serializer.validated_data.get("address")
        if delivery and address:
            address_error = delivery_address_error(settings, address)
            if address_error:
                code, detail = address_error
                return Response({"detail": detail, "code": code}, status=400)

        subtotal = Decimal("0")
        line_errors = {}
        for index, line in enumerate(serializer.validated_data["items"]):
            try:
                variant, quantity, modifiers = resolve_order_line(line)
                subtotal += (variant.price + sum(modifier.price_delta for modifier in modifiers)) * quantity
            except OrderError as error:
                line_errors[index] = str(error)
        if line_errors:
            return Response({
                "detail": next(iter(line_errors.values())),
                "line_errors": line_errors,
            }, status=400)
        fee = settings.delivery_fee if delivery else Decimal("0")
        remaining = max(settings.delivery_minimum - subtotal, Decimal("0")) if delivery else Decimal("0")
        return Response({
            "subtotal": f"{subtotal:.2f}",
            "fee": f"{fee:.2f}",
            "total": f"{subtotal + fee:.2f}",
            "remaining": f"{remaining:.2f}",
        })


class FulfillmentSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = FulfillmentSettings
        fields = (
            "pickup_enabled",
            "delivery_enabled",
            "delivery_paused",
            "delivery_address_prefixes",
            "delivery_fee",
            "delivery_minimum",
            "pickup_minutes",
            "delivery_minutes",
            "ordering_opens_at",
            "ordering_closes_at",
        )

    def validate(self, attrs):
        opens_at = attrs.get("ordering_opens_at", self.instance.ordering_opens_at)
        closes_at = attrs.get("ordering_closes_at", self.instance.ordering_closes_at)
        enabled = (
            attrs.get("pickup_enabled", self.instance.pickup_enabled)
            or attrs.get("delivery_enabled", self.instance.delivery_enabled)
        )
        if enabled or opens_at is not None or closes_at is not None:
            if opens_at is None or closes_at is None:
                raise serializers.ValidationError(
                    "Укажите начало и конец приёма заказов."
                )
            if opens_at == closes_at:
                raise serializers.ValidationError(
                    "Начало и конец приёма заказов должны различаться."
                )
        return attrs


class FulfillmentSettingsView(APIView):
    permission_classes = [IsAdminRole]

    def get(self, request):
        settings = FulfillmentSettings.objects.first() or FulfillmentSettings()
        return Response(FulfillmentSettingsSerializer(settings).data)

    @transaction.atomic
    def patch(self, request):
        settings, _ = FulfillmentSettings.objects.select_for_update().get_or_create(
            organization=current_organization(),
        )
        serializer = FulfillmentSettingsSerializer(settings, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)
