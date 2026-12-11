"""Учебная доставка на публичной демонстрационной площадке."""
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from core.demo_access import DEMO_HOST
from core.models import Organization
from users.permissions import IsWaiterOrAdmin
from .courier_demo import CheckoutThrottle, OFFER_PRICE
from .models import TrainingDelivery
from .serializers import OrderItemCreateSerializer
from .services import OrderError, resolve_order_line


def demo_site(request):
    return (Organization.normalize_host(request.get_host()) == DEMO_HOST
            and getattr(request.organization, "domain", "").lower().rstrip(".") == DEMO_HOST)


def board_row(order):
    ready = order.state in ("ready", "quoted", "finished")
    item_status = "ready" if ready else "in_progress" if order.state == "preparing" else "new"
    return {
        "id": -order.pk, "training_delivery": True, "training_state": order.state,
        "training_price": str(OFFER_PRICE) if order.state in ("quoted", "finished") else None,
        "created_at": order.created_at.isoformat(), "closed_at": None, "paid_at": None,
        "status": "open", "is_ready": ready, "total": str(order.total),
        "comment": "Учебная доставка · Учебная улица, 1",
        "items": [dict(item, status=item_status) for item in order.items],
    }


def training_rows(request):
    if not demo_site(request) or not IsWaiterOrAdmin().has_permission(request, None):
        return []
    recent = TrainingDelivery.objects.filter(created_at__gte=timezone.now() - timedelta(days=1))
    return [board_row(order) for order in recent.exclude(state="finished").order_by("-pk")[:100]]


class BasketSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    items = OrderItemCreateSerializer(many=True, allow_empty=False, max_length=100)


class TrainingCheckout(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [CheckoutThrottle]

    def post(self, request):
        if not demo_site(request):
            raise Http404
        basket = BasketSerializer(data=request.data)
        basket.is_valid(raise_exception=True)
        items = []
        total = Decimal("0")
        try:
            for line in basket.validated_data["items"]:
                variant, quantity, options = resolve_order_line(line)
                unit = variant.price + sum(option.price_delta for option in options)
                total += unit * quantity
                if quantity > 999 or total >= 10**12:
                    raise serializers.ValidationError("Слишком большой учебный заказ.")
                items.append({"product_name": variant.full_name, "quantity": quantity,
                              "unit_price": str(unit), "subtotal": str(unit * quantity),
                              "options_text": ", ".join(option.name for option in options)})
        except OrderError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        order, created = TrainingDelivery.objects.get_or_create(
            request_id=basket.validated_data["request_id"], defaults={"items": items, "total": total})
        if order.items != items:
            return Response({"detail": "Состав заказа изменился."}, status=409)
        return Response({"number": f"У-{order.pk}"}, status=201 if created else 200)


class TrainingDetail(APIView):
    permission_classes = [IsWaiterOrAdmin]
    steps = {"start": ("new", "preparing"), "ready": ("preparing", "ready"),
             "calculate": ("ready", "quoted"), "accept": ("quoted", "finished")}

    def get(self, request, pk):
        if not demo_site(request):
            raise Http404
        return Response(board_row(get_object_or_404(TrainingDelivery.objects, pk=pk)))

    @transaction.atomic
    def post(self, request, pk):
        if not demo_site(request):
            raise Http404
        order = get_object_or_404(TrainingDelivery.objects.select_for_update(), pk=pk)
        step = self.steps.get(str(request.data.get("action")))
        if not step or order.state not in step:
            return Response({"detail": "Действие недоступно на этом этапе."}, status=409)
        if order.state != step[1]:
            order.state = step[1]
            order.save(update_fields=["state"])
        return Response(board_row(order))


class CounterTrainingDetail(TrainingDetail):
    """The terminal transport supports numeric order paths. Zero is reserved for training."""
    http_method_names = ["get", "patch", "options"]

    def training_pk(self, request):
        value = request.query_params.get("training_id", "")
        if not value.isascii() or not value.isdecimal() or len(value) > 18 or int(value) < 1:
            raise Http404
        return int(value)

    def get(self, request):
        return super().get(request, self.training_pk(request))

    def patch(self, request):
        return super().post(request, self.training_pk(request))
