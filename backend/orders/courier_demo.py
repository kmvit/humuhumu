import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from core.models import SiteSettings
from loyalty.serializers import normalize_phone
from users.models import User
from users.permissions import IsAdminRole, IsWaiterOrAdmin

from .fulfillment import delivery_address_error, public_terms
from .models import CourierDemoClaim, FulfillmentSettings, Order, OrderFulfillment
from .serializers import OrderItemCreateSerializer
from .services import OrderError, add_order_items


class Status(models.TextChoices):
    NEW = "new", "Заявка создана"
    ESTIMATING = "estimating", "Яндекс оценивает заявку"
    OFFER = "ready_for_approval", "Ожидает подтверждения цены"
    ACCEPTED = "accepted", "Заявка подтверждена"
    LOOKUP = "performer_lookup", "Ищем курьера"
    FOUND = "performer_found", "Курьер едет в кафе"
    AT_CAFE = "pickup_arrived", "Курьер приехал в кафе"
    PICKED_UP = "pickuped", "Заказ у курьера"
    AT_GUEST = "delivery_arrived", "Курьер приехал к гостю"
    DELIVERED = "delivered", "Заказ вручён"
    DONE = "delivered_finish", "Доставка завершена"
    NO_COURIER = "performer_not_found", "Курьер не найден"
    RETURNING = "returning", "Заказ возвращается в кафе"
    RETURNED = "returned", "Заказ возвращён в кафе"
    RETURN_DONE = "returned_finish", "Возврат завершён"
    CANCELLED = "cancelled", "Отменено бесплатно"
    CANCELLED_PAID = "cancelled_with_payment", "Отменено с оплатой"


class Scenario(models.TextChoices):
    DELIVER = "deliver", "Успешная доставка"
    NO_COURIER = "no_courier", "Курьер не найден"
    RETURN = "return", "Возврат в кафе"


NEXT_STATUS = {
    Status.NEW: Status.ESTIMATING,
    Status.ESTIMATING: Status.OFFER,
    Status.ACCEPTED: Status.LOOKUP,
    Status.LOOKUP: Status.FOUND,
    Status.FOUND: Status.AT_CAFE,
    Status.AT_CAFE: Status.PICKED_UP,
    Status.PICKED_UP: Status.AT_GUEST,
    Status.AT_GUEST: Status.DELIVERED,
    Status.DELIVERED: Status.DONE,
    Status.RETURNING: Status.RETURNED,
    Status.RETURNED: Status.RETURN_DONE,
}
CANCELLABLE = {Status.ACCEPTED, Status.LOOKUP, Status.FOUND, Status.AT_CAFE}
CANCELLED = {Status.CANCELLED, Status.CANCELLED_PAID}
FINAL = CANCELLED | {Status.DONE, Status.NO_COURIER, Status.RETURN_DONE}
PAYMENT = CourierDemoClaim.PaymentStatus
AWAITING_PAYMENT = {PAYMENT.PENDING, PAYMENT.DECLINED}
BEFORE_DISPATCH = {Status.NEW, Status.ESTIMATING, Status.OFFER}
OFFER_PRICE = Decimal("250.00")
STEP_INTERVAL = timedelta(seconds=5)
CANCELLATION_PRICE = Decimal("99.00")
FINAL_PRICES = {
    Status.DONE: Decimal("275.00"),
    Status.RETURN_DONE: Decimal("325.00"),
    Status.CANCELLED: Decimal("0.00"),
    Status.CANCELLED_PAID: CANCELLATION_PRICE,
    Status.NO_COURIER: Decimal("0.00"),
}


class CreateClaimSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    scenario = serializers.ChoiceField(choices=Scenario.choices)
    order_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)


class ActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=("advance", "accept", "cancel"))
    expected_status = serializers.ChoiceField(choices=Status.choices)


class ReportPeriodSerializer(serializers.Serializer):
    days = serializers.ChoiceField(choices=(1, 7, 30), default=7)


class ShiftQueueSerializer(serializers.Serializer):
    view = serializers.ChoiceField(choices=("active", "history"), default="active")
    page = serializers.IntegerField(min_value=1, default=1)


class GuestDeliverySerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    address = serializers.CharField(min_length=5, max_length=255)
    phone = serializers.CharField(max_length=32)
    delivery_note = serializers.CharField(max_length=300, required=False, allow_blank=True)
    items = OrderItemCreateSerializer(many=True, allow_empty=False, max_length=100)

    def validate_phone(self, value):
        return normalize_phone(value)

    def validate_items(self, items):
        if sum(item["quantity"] for item in items) > 100:
            raise serializers.ValidationError("В заказе может быть не больше 100 порций.")
        for item in items:
            item.pop("guest", None)
        return items


class GuestTokenSerializer(serializers.Serializer):
    token = serializers.UUIDField()


class GuestPaymentActionSerializer(GuestTokenSerializer):
    action = serializers.ChoiceField(choices=("pay", "decline", "cancel"))


class CheckoutThrottle(AnonRateThrottle):
    rate = "12/minute"
    scope = "demo_delivery_checkout"


class TrackingThrottle(AnonRateThrottle):
    rate = "120/minute"
    scope = "demo_delivery_tracking"


def event(status, moment):
    return {"status": status, "at": moment.isoformat()}


def automatic_next_status(claim):
    if claim.status == Status.LOOKUP and claim.scenario == Scenario.NO_COURIER:
        return Status.NO_COURIER
    if claim.status == Status.AT_GUEST and claim.scenario == Scenario.RETURN:
        return Status.RETURNING
    return NEXT_STATUS.get(claim.status)


def apply_transition(claim, status, moment):
    claim.status = status
    claim.history.append(event(status, moment))
    claim.final_price = FINAL_PRICES.get(status)
    claim.next_transition_at = (
        moment + STEP_INTERVAL if claim.order_id and status in NEXT_STATUS else None
    )


def save_progress(claim):
    claim.save(update_fields=["status", "history", "final_price", "next_transition_at", "payment_status"])


def advance_due_claim(claim, now):
    while claim.next_transition_at and claim.next_transition_at <= now:
        apply_transition(claim, automatic_next_status(claim), claim.next_transition_at)


def cancel_delivery(claim, now):
    status = Status.CANCELLED_PAID if claim.status == Status.AT_CAFE else Status.CANCELLED
    if claim.payment_status == PAYMENT.PAID:
        claim.payment_status = PAYMENT.REFUNDED
    apply_transition(claim, status, now)


@transaction.atomic
def synchronize_due_claims(claims):
    now = timezone.now()
    due = claims.select_for_update().filter(next_transition_at__lte=now).order_by("pk")
    for claim in due:
        advance_due_claim(claim, now)
        save_progress(claim)


def order_reference(order):
    return {"id": order.pk, "number": order.daily_number, "status": order.get_status_display()}


def claim_payload(claim):
    status = Status(claim.status)
    cancel_paid = status == Status.AT_CAFE
    return {
        "id": str(claim.request_id),
        "created_at": claim.created_at.isoformat(),
        "status": status,
        "status_label": (
            "Ожидает оплаты"
            if claim.payment_status in AWAITING_PAYMENT and status not in CANCELLED else status.label
        ),
        "payment_status": claim.payment_status,
        "order": order_reference(claim.order) if claim.order_id else None,
        "next_transition_at": claim.next_transition_at,
        "scenario_label": Scenario(claim.scenario).label,
        "offer_price": f"{OFFER_PRICE:.2f}" if any(entry["status"] == Status.OFFER for entry in claim.history) else None,
        "final_price": f"{claim.final_price:.2f}" if claim.final_price is not None else None,
        "can_accept": status == Status.OFFER,
        "can_advance": status in NEXT_STATUS and claim.order_id is None,
        "cancellation": (
            {"fee": f"{CANCELLATION_PRICE if cancel_paid else Decimal('0'):.2f}", "paid": cancel_paid}
            if status in CANCELLABLE else None
        ),
        "history": [
            {**entry, "label": Status(entry["status"]).label} for entry in claim.history
        ],
    }


def guest_payload(claim):
    fulfillment = claim.order.fulfillment
    status = Status(claim.status)
    labels = {
        Status.NEW: "Заказ принят",
        Status.ESTIMATING: "Заказ принят",
        Status.OFFER: "Ждём подтверждения кафе",
        Status.ACCEPTED: "Кафе подтвердило доставку",
        Status.PICKED_UP: "Заказ в пути",
        Status.CANCELLED: "Заказ отменён",
        Status.CANCELLED_PAID: "Заказ отменён",
    }
    can_pay = claim.payment_status in AWAITING_PAYMENT and status == Status.NEW
    status_label = labels.get(status, status.label)
    if can_pay:
        status_label = (
            "Оплата отклонена. Можно попробовать ещё раз."
            if claim.payment_status == PAYMENT.DECLINED else "Ожидает оплаты"
        )
    return {
        "order_id": claim.order_id,
        "status": status,
        "status_label": status_label,
        "finished": status in FINAL,
        "payment_status": claim.payment_status,
        "can_pay": can_pay,
        "can_cancel": status in BEFORE_DISPATCH,
        "subtotal": f"{claim.order.total:.2f}",
        "fee": f"{fulfillment.delivery_fee:.2f}",
        "total": f"{claim.order.total + fulfillment.delivery_fee:.2f}",
        "promised_at": fulfillment.promised_at,
    }


class DebugCourierView(APIView):
    def initial(self, request, *args, **kwargs):
        if not settings.DEBUG:
            raise Http404
        super().initial(request, *args, **kwargs)


class IsCourierShiftRole(BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.role in (
            User.Role.WAITER, User.Role.COOK, User.Role.BAR, User.Role.ADMIN,
        )


class CourierDemoView(DebugCourierView):
    permission_classes = [IsAdminRole]

    def get(self, request):
        period = ReportPeriodSerializer(data=request.query_params)
        period.is_valid(raise_exception=True)
        days = period.validated_data["days"]
        start = timezone.localdate() - timedelta(days=days - 1)
        claims = CourierDemoClaim.objects.filter(
            created_at__gte=timezone.make_aware(datetime.combine(start, time.min)),
        )
        synchronize_due_claims(claims)
        report = claims.aggregate(
            total=models.Count("pk"),
            active=models.Count("pk", filter=~models.Q(status__in=FINAL)),
            delivered=models.Count("pk", filter=models.Q(status=Status.DONE)),
            returned=models.Count("pk", filter=models.Q(status=Status.RETURN_DONE)),
            cancelled=models.Count("pk", filter=models.Q(status__in=CANCELLED)),
            failed=models.Count("pk", filter=models.Q(status=Status.NO_COURIER)),
            final_cost=models.Sum("final_price", default=Decimal("0")),
        )
        report["final_cost"] = f"{report['final_cost']:.2f}"
        return Response({
            "report": report,
            "claims": [
                claim_payload(claim)
                for claim in claims.select_related("order").order_by("-created_at", "-pk")[:30]
            ],
        })

    @transaction.atomic
    def post(self, request):
        serializer = CreateClaimSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        order_id = data.get("order_id")
        order = get_object_or_404(Order.objects.select_for_update(), pk=order_id) if order_id else None
        existing = CourierDemoClaim.objects.filter(request_id=data["request_id"]).first()
        if existing:
            if existing.scenario != data["scenario"] or existing.order_id != order_id:
                return Response({"detail": "Эта заявка уже создана с другими параметрами."}, status=409)
            return Response(claim_payload(existing))
        if order:
            if order.status in (Order.Status.CANCELLED, Order.Status.REFUNDED):
                raise serializers.ValidationError({"detail": "Выберите заказ без отмены и возврата."})
            if CourierDemoClaim.objects.filter(order=order).exists():
                return Response({"detail": "К этому заказу уже привязана доставка."}, status=409)

        now = timezone.now()
        claim, created = CourierDemoClaim.objects.get_or_create(
            request_id=data["request_id"],
            defaults={
                "status": Status.NEW, "scenario": data["scenario"], "history": [event(Status.NEW, now)],
                "order": order, "next_transition_at": now + STEP_INTERVAL if order else None,
            },
        )
        if claim.scenario != data["scenario"] or claim.order_id != order_id:
            return Response({"detail": "Эта заявка уже создана с другими параметрами."}, status=409)
        return Response(claim_payload(claim), status=201 if created else 200)


class CourierDemoActionView(DebugCourierView):
    permission_classes = [IsAdminRole]

    @transaction.atomic
    def post(self, request, claim_id):
        serializer = ActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        action = serializer.validated_data["action"]
        claim = get_object_or_404(CourierDemoClaim.objects.select_for_update(), request_id=claim_id)
        now = timezone.now()
        if claim.next_transition_at and claim.next_transition_at <= now:
            advance_due_claim(claim, now)
            save_progress(claim)
        if claim.status != serializer.validated_data["expected_status"]:
            return Response({"detail": "Статус изменился. Обновите журнал."}, status=409)

        status = Status(claim.status)
        next_status = None
        if action == "advance" and claim.order_id is None:
            next_status = automatic_next_status(claim)
        elif action == "accept" and status == Status.OFFER:
            next_status = Status.ACCEPTED
        elif action == "cancel" and status in CANCELLABLE:
            cancel_delivery(claim, now)
            save_progress(claim)
            return Response(claim_payload(claim))

        if next_status is None:
            return Response({"detail": "Действие недоступно для этого статуса."}, status=409)
        apply_transition(claim, next_status, now)
        save_progress(claim)
        return Response(claim_payload(claim))


class CourierDemoOrdersView(DebugCourierView):
    permission_classes = [IsAdminRole]

    def get(self, request):
        orders = Order.objects.filter(courier_demo_claim__isnull=True).exclude(
            status__in=(Order.Status.CANCELLED, Order.Status.REFUNDED),
        ).order_by("-created_at", "-pk")[:30]
        return Response([order_reference(order) for order in orders])


class CourierDemoShiftView(DebugCourierView):
    permission_classes = [IsCourierShiftRole]

    def get(self, request):
        query = ShiftQueueSerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        history = query.validated_data["view"] == "history"
        claims = CourierDemoClaim.objects.filter(order__isnull=False).exclude(payment_status__in=AWAITING_PAYMENT)
        synchronize_due_claims(claims)
        counts = claims.aggregate(
            active=models.Count("pk", filter=~models.Q(status__in=FINAL)),
            history=models.Count("pk", filter=models.Q(status__in=FINAL)),
        )
        page_size = 12
        pages = max(1, (counts[query.validated_data["view"]] + page_size - 1) // page_size)
        page = min(query.validated_data["page"], pages)
        offset = (page - 1) * page_size
        queue = claims.filter(status__in=FINAL) if history else claims.exclude(status__in=FINAL)
        ordering = ("-created_at", "-pk") if history else ("created_at", "pk")
        rows = (
            queue.order_by(*ordering).select_related("order__fulfillment")
            .prefetch_related("order__items__variant__product")[offset:offset + page_size]
        )
        can_dispatch = request.user.role in (User.Role.WAITER, User.Role.ADMIN)
        return Response({"counts": counts, "page": page, "pages": pages, "claims": [
            {
                **claim_payload(claim),
                "can_dispatch": bool(can_dispatch and claim.guest_token and claim.status == Status.OFFER),
                "can_cancel": bool(can_dispatch and claim.guest_token and claim.status in BEFORE_DISPATCH | CANCELLABLE),
                "can_refund": bool(can_dispatch and claim.status == Status.DONE and claim.payment_status == PAYMENT.PAID),
                "contact": (
                    {
                        "address": claim.order.fulfillment.delivery_address,
                        "phone": claim.order.fulfillment.contact_phone,
                        "note": claim.order.fulfillment.delivery_note,
                    }
                    if can_dispatch and claim.guest_token else None
                ),
                "items": [
                    {"id": item.pk, "name": item.display_name, "quantity": item.quantity}
                    for item in claim.order.items.all()
                ],
            }
            for claim in rows
        ]}, headers={"Cache-Control": "no-store"})


class CourierDemoShiftActionView(DebugCourierView):
    permission_classes = [IsWaiterOrAdmin]

    @transaction.atomic
    def post(self, request, claim_id, action="accept"):
        claim = get_object_or_404(
            CourierDemoClaim.objects.select_for_update(), request_id=claim_id, guest_token__isnull=False,
        )
        now = timezone.now()
        if claim.next_transition_at and claim.next_transition_at <= now:
            advance_due_claim(claim, now)
            save_progress(claim)
        if claim.payment_status in AWAITING_PAYMENT:
            return Response({"detail": "Гость ещё не оплатил заказ."}, status=409)
        if action == "cancel":
            if claim.status in CANCELLED:
                return Response({"status": claim.status})
            if claim.status not in BEFORE_DISPATCH | CANCELLABLE:
                return Response({"detail": "Отмена недоступна после передачи заказа курьеру."}, status=409)
            cancel_delivery(claim, now)
            save_progress(claim)
        elif action == "refund":
            if claim.status != Status.DONE or claim.payment_status not in (PAYMENT.PAID, PAYMENT.REFUNDED):
                return Response({"detail": "Возврат недоступен для этого заказа."}, status=409)
            if claim.payment_status == PAYMENT.PAID:
                claim.payment_status = PAYMENT.REFUNDED
                save_progress(claim)
        elif claim.status == Status.OFFER:
            apply_transition(claim, Status.ACCEPTED, now)
            save_progress(claim)
        elif Status.ACCEPTED not in {entry["status"] for entry in claim.history}:
            return Response({"detail": "Заявка ещё не готова к подтверждению."}, status=409)
        return Response({"status": claim.status})


class GuestDeliveryCheckoutView(DebugCourierView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CheckoutThrottle]

    @transaction.atomic
    def post(self, request):
        serializer = GuestDeliverySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        # Настройки — одна строка на заведение. Блокировка сериализует
        # повторные отправки одной корзины и удерживает тариф до записи.
        config = FulfillmentSettings.objects.select_for_update().first()
        claim = CourierDemoClaim.objects.select_related("order__fulfillment").filter(
            request_id=data["request_id"],
        ).first()
        if claim:
            if not claim.guest_token:
                return Response({"detail": "Повторите оформление заказа."}, status=409)
            return Response(
                {**guest_payload(claim), "token": claim.guest_token}, headers={"Cache-Control": "no-store"},
            )

        terms = public_terms(config or FulfillmentSettings(), SiteSettings.load())["delivery"]
        if terms["message"]:
            raise serializers.ValidationError({"detail": terms["message"]})

        address_error = delivery_address_error(config, data["address"])
        if address_error:
            code, detail = address_error
            return Response({"detail": detail, "code": code}, status=400)

        order = Order.objects.create(status=Order.Status.DELIVERY_DEMO, pay_method="")
        try:
            add_order_items(order, data["items"])
        except OrderError as error:
            raise serializers.ValidationError({"detail": str(error)}) from error
        order.recalc_total()
        if order.total < config.delivery_minimum:
            remaining = config.delivery_minimum - order.total
            raise serializers.ValidationError({"detail": f"Добавьте ещё {remaining:.2f} ₽ до минимальной суммы."})
        if order.total > Decimal("9999999999.99"):
            raise serializers.ValidationError({"detail": "Сумма заказа превышает допустимую."})
        order.save(update_fields=["total"])
        now = timezone.now()
        OrderFulfillment.objects.create(
            order=order,
            method=OrderFulfillment.Method.DELIVERY,
            contact_phone=data["phone"],
            delivery_address=data["address"],
            delivery_note=data.get("delivery_note", ""),
            delivery_fee=config.delivery_fee,
            promised_at=now + timedelta(minutes=config.delivery_minutes),
        )
        claim = CourierDemoClaim.objects.create(
            request_id=data["request_id"], guest_token=uuid.uuid4(), order=order,
            status=Status.NEW, scenario=Scenario.DELIVER, history=[event(Status.NEW, now)],
            payment_status=PAYMENT.PENDING,
        )
        return Response(
            {**guest_payload(claim), "token": claim.guest_token},
            status=201, headers={"Cache-Control": "no-store"},
        )


class GuestDeliveryTrackingView(DebugCourierView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [TrackingThrottle]

    def post(self, request):
        serializer = GuestTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        claims = CourierDemoClaim.objects.filter(guest_token=serializer.validated_data["token"])
        synchronize_due_claims(claims)
        claim = get_object_or_404(claims.select_related("order__fulfillment"))
        return Response(guest_payload(claim), headers={"Cache-Control": "no-store"})


class GuestDeliveryPaymentView(GuestDeliveryTrackingView):
    @transaction.atomic
    def post(self, request):
        serializer = GuestPaymentActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        claim = get_object_or_404(CourierDemoClaim.objects.select_for_update(), guest_token=data["token"])
        action = data["action"]
        now = timezone.now()
        if claim.next_transition_at and claim.next_transition_at <= now:
            advance_due_claim(claim, now)
            save_progress(claim)
        if action == "cancel":
            if claim.status not in BEFORE_DISPATCH | CANCELLED:
                return Response({"detail": "Кафе уже подтвердило доставку. Обратитесь в кафе для отмены."}, status=409)
            if claim.status not in CANCELLED:
                cancel_delivery(claim, now)
                save_progress(claim)
        elif claim.status in FINAL or claim.payment_status not in AWAITING_PAYMENT | {PAYMENT.PAID}:
            return Response({"detail": "Оплата недоступна для этого заказа."}, status=409)
        elif claim.payment_status in AWAITING_PAYMENT:
            claim.payment_status = PAYMENT.PAID if action == "pay" else PAYMENT.DECLINED
            if action == "pay":
                claim.next_transition_at = now + STEP_INTERVAL
            save_progress(claim)
        return Response(guest_payload(claim), headers={"Cache-Control": "no-store"})
