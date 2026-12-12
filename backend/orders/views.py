from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from catalog.models import Category
from core.models import Organization, SiteSettings
from core.tablet import verify_active_command
from core.plans import RequiresStations
from core.workplaces import ROLE_SCREEN, enabled as screen_enabled
from core.tenancy import current_organization
from inventory.services import return_order_item, write_off_order_item
from users.models import User
from users.permissions import IsAdminRole, IsBarOrAdmin, IsCookOrAdmin, IsWaiterOrAdmin

from . import payment_requests
from .models import Order, OrderItem, OrderItemCancellation, PaymentRequest, Table, TabletOrderAddition
from .serializers import (
    ClientOrderSerializer,
    OrderCreateSerializer,
    OrderItemCreateSerializer,
    OrderSerializer,
    TableSerializer,
)
from .services import (
    OrderError,
    append_items,
    create_order,
    create_request,
    resolve_performer,
)
from payments.evotor_cloud_orders import EvotorOrderMixin, accepts_loyalty_guest, cloud_bonus_enabled, cloud_transfers
from payments.models import Payment
from payments import tablet_simulator
from payments.services import (
    GUEST_KASSA_FAILED,
    NeedContact,
    PaymentError,
    ProviderRefused,
    apply_payment_result,
    drop_kassa_orders,
    pending_order_payments,
    record_manual_payment,
    record_prepayment,
    refund_order,
    settle_kassa,
    settle_order,
    settle_waiting_kassa,
    start_online_payment,
    start_terminal_payment,
)


class TableViewSet(viewsets.ReadOnlyModelViewSet):
    """Общий список активных столов. Создавать столы может владелец кафе."""

    serializer_class = TableSerializer
    def get_permissions(self):
        return [IsAdminRole()] if self.action == "create" else [IsAuthenticated()]

    @transaction.atomic
    def create(self, request):
        if SiteSettings.load().service_mode != SiteSettings.ServiceMode.HALL:
            raise PermissionDenied("Столы доступны только в кафе с залом.")
        form = self.get_serializer(data={"name": request.data.get("name")})
        form.is_valid(raise_exception=True)
        name = form.validated_data["name"]
        org = Organization.objects.select_for_update().get(pk=current_organization().pk)
        if Table.objects.filter(name__iexact=name).exists():
            return Response({"detail": "Стол с таким названием уже есть."}, status=409)
        last = Table.objects.order_by("-sort_order").first()
        form.save(organization=org, sort_order=last.sort_order + 1 if last else 0)
        return Response(form.data, status=201)

    def get_queryset(self):
        # get_queryset, а не queryset на классе: запрос с фильтром по
        # заведению вычислился бы один раз при импорте и обслуживал бы
        # всех тенантов данными первого. См. core/tenancy.py.
        return Table.objects.filter(is_active=True)

STATION_TIMES = {
    Category.Station.KITCHEN: ("food_started_at", "food_ready_at"),
    Category.Station.BAR: ("drinks_started_at", "drinks_ready_at"),
}
STATION_SERVED = {
    Category.Station.KITCHEN: "food_served_at",
    Category.Station.BAR: "drinks_served_at",
}


class TabletPaymentStartSerializer(serializers.Serializer):
    water_units = serializers.CharField(required=False, max_length=65536)
    key = serializers.UUIDField()
    expected_payable = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    scenario = serializers.ChoiceField(choices=("success", "declined", "lost"))
    method = serializers.ChoiceField(choices=(Payment.Method.CASH, Payment.Method.CARD))


class TabletPaymentReconcileSerializer(serializers.Serializer):
    attempt_id = serializers.IntegerField(min_value=1)


class OrderViewSet(EvotorOrderMixin, viewsets.ModelViewSet):
    """Заказы: официант создаёт/закрывает; кухня и бар ведут готовность позиций."""

    http_method_names = ["get", "post", "patch"]

    def get_permissions(self):
        if self.action in ("place", "track", "cancel_request", "pay_online", "pay_at_kassa"):
            return [AllowAny()]  # клиент без авторизации
        # bonus обслуживает и официанта, и гостя — кто именно, решает сама
        # вьюха: у сценариев разные настройки-выключатели
        if self.action == "bonus":
            return [AllowAny()]
        if self.action == "sales":
            return [IsAdminRole()]
        if self.action in ("work_status", "create", "tablet_create", "tablet_payment", "payment_request", "payment_queue"):
            return [IsWaiterOrAdmin()]
        # Экраны кухни и бара — тариф «Зал»: на «Старте» станции не
        # работают с заказами, официант ведёт всё сам.
        if self.action == "food_status":
            return [IsCookOrAdmin(), RequiresStations()]
        if self.action == "drinks_status":
            return [IsBarOrAdmin(), RequiresStations()]
        if self.action == "item_status":
            return [IsAuthenticated()]
        if self.action == "guest":
            from core.plans import RequiresLoyalty

            return [IsWaiterOrAdmin(), RequiresLoyalty()]
        if self.action in ("evotor_lan_pending", "evotor_lan", "table_bill", "close_table", "close", "cancel", "add_items", "tablet_add_items", "remove_item", "item_guest", "item_qty", "confirm", "prepaid", "performer", "refund", "set_comment", "move", "move_items", "serve", "pay_terminal", "pay_result", "kassa_paid"):
            return [IsWaiterOrAdmin()]
        # item_status — право проверяем внутри по станции позиции
        return [IsAuthenticated()]

    @action(detail=False, methods=["get"], url_path="evotor-lan-pending")
    def evotor_lan_pending(self, request):
        from django.conf import settings
        from uuid import UUID
        from rest_framework.exceptions import ValidationError, PermissionDenied
        from payments.models import EvotorLanTransfer
        if request.get_host().split(":")[0].lower() not in settings.EVOTOR_LAN_PAYMENT_HOSTS:
            raise PermissionDenied("Подтверждение оплаты на этом сайте не включено.")
        try:
            device_id = str(UUID(request.query_params.get("device_id", "")))
        except (ValueError, TypeError):
            raise ValidationError("Некорректный ID кассы.")
        transfers = EvotorLanTransfer.objects.filter(
            payload__payment_tracking=True, payload__device_id=device_id,
        ).filter(
            Q(payload__transport__isnull=True) | ~Q(payload__transport="cloud_demo"),
            Q(result={}) | Q(result__status="receipt_opened"),
        ).order_by("created_at")[:100]
        return Response([{"id":str(t.id), "order_id":t.order_id, "result":t.result} for t in transfers])

    @action(detail=True, methods=["post"], url_path="evotor-lan")
    def evotor_lan(self, request, pk=None):
        from django.conf import settings
        if request.get_host().split(":")[0].lower() not in settings.EVOTOR_LAN_HOSTS:
            raise PermissionDenied("Прямой обмен с Эвотором для этого заведения не включён.")
        from payments.evotor_lan import prepare, record_result, data
        order = self.get_object()
        if "result" in request.data:
            transfer = record_result(order.pk, request.data, user=request.user, allow_payment=request.get_host().split(":")[0].lower() in settings.EVOTOR_LAN_PAYMENT_HOSTS)
        else:
            transfer = prepare(order.pk, request.data.get("tax"), request.data.get("device_id"), payment_tracking=request.get_host().split(":")[0].lower() in settings.EVOTOR_LAN_PAYMENT_HOSTS)
        return Response(data(transfer))

    @action(detail=False, methods=["get"])
    def sales(self, request):
        from datetime import date
        from .sales import sales_report

        try:
            start = date.fromisoformat(request.query_params.get("start", ""))
            end = date.fromisoformat(request.query_params.get("end", ""))
            if start > end or end.year >= 9999:
                raise ValueError
        except ValueError:
            return Response({"detail": "Укажите корректный период: начало не позже окончания."}, status=400)
        return Response(sales_report(start, end))

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if self.action == "work_status" and SiteSettings.load().service_mode != "counter":
            raise PermissionDenied("В кафе используйте готовность позиций.")
        if request.user.is_authenticated and request.user.role in (*ROLE_SCREEN, "admin"):
            site = SiteSettings.load()
            role = request.user.role
            station = request.query_params.get("station")
            if self.action in ("food_status", "drinks_status"):
                station = "kitchen" if self.action == "food_status" else "bar"
            if site.service_mode == "counter" and (
                station in ("kitchen", "bar") or self.action == "item_status"
                or role in ("cook", "bar")
            ):
                raise PermissionDenied("На стойке заказ готовят целиком.")
            if site.service_mode == "hall":
                if role in ROLE_SCREEN and not screen_enabled(site, ROLE_SCREEN[role]):
                    raise PermissionDenied("Рабочее место выключено владельцем.")
                if station in ("kitchen", "bar") and (
                    not screen_enabled(site, station) or role != "admin" and ROLE_SCREEN[role] != station
                ):
                    raise PermissionDenied("Эта станция недоступна.")
                if role == "admin" and "orders" not in site.workplaces and self.action in (
                    "create", "tablet_create", "tablet_add_items", "add_items", "confirm", "close",
                    "table_bill", "close_table", "prepaid", "serve", "tablet_payment", "payment_request", "payment_queue",
                    "pay_terminal", "kassa_paid", "evotor_lan",
                ):
                    raise PermissionDenied("Касса выключена владельцем.")
        if request.method in ("GET", "HEAD", "OPTIONS") or not kwargs.get("pk"):
            return
        order = self.get_object()
        fulfillment = getattr(order, "fulfillment", None)
        if fulfillment and fulfillment.checkout_id and self.action in (
            "evotor_lan", "pay_terminal", "kassa_paid", "prepaid", "move", "move_items",
        ):
            from rest_framework.exceptions import ValidationError

            raise ValidationError("Заказ с сайта оплачивается онлайн и обрабатывается в разделе доставки.")
        if not order.payment_timing:
            return  # Existing orders retain their original lifecycle.
        from rest_framework.exceptions import ValidationError
        if self.action in ("work_status", "food_status", "drinks_status", "item_status"):
            if order.payment_timing == "before" and not order.paid_at:
                raise ValidationError("Приготовление начинается после подтверждения оплаты.")
        if self.action == "serve" and not order.paid_at:
            raise ValidationError("Выдать заказ можно только после оплаты.")

    def get_queryset(self):
        from django.db.models import Exists, OuterRef, Subquery

        from payments.providers import _PROVIDERS

        qs = Order.objects.exclude(status=Order.Status.DELIVERY_DEMO).select_related("client__loyalty", "fulfillment").prefetch_related(
            "items__variant__product__category", "items__modifiers"
        ).annotate(
            payment_pending_ann=Exists(pending_order_payments(OuterRef("pk"))),
            kassa_waiting_ann=Exists(
                Payment.objects.filter(
                    order=OuterRef("pk"),
                    purpose=Payment.Purpose.ORDER,
                    status=Payment.Status.PENDING,
                    provider__in=list(_PROVIDERS),
                )
            ),
            pay_provider_ann=Subquery(
                Payment.objects.filter(
                    order=OuterRef("pk"),
                    purpose=Payment.Purpose.ORDER,
                    status__in=(Payment.Status.SUCCEEDED, Payment.Status.REFUNDED),
                )
                .order_by("-created_at")
                .values("provider")[:1]
            ),
        )
        params = self.request.query_params
        # После переключения формата у старой «Стойки» могут оставаться
        # незакрытые заказы. Не смешиваем их с обслуживанием столов.
        if (self.action == "list" and (params.get("station") or params.get("serve") == "1"
                                      or params.get("status") == Order.Status.OPEN)
                and SiteSettings.load().service_mode == "hall"):
            qs = qs.exclude(table="", payment_timing__in=["before", "after"], fulfillment__isnull=True)
        # активные заказы: открытые + оплаченные сегодня (оплата вперёд — кухня
        # ещё готовит). Историю оплаченных не тянем, чтобы не залить доску.
        active = (
            Q(status=Order.Status.OPEN)
            | Q(status=Order.Status.AWAITING)  # отправлен на терминал — стол ещё занят
            | Q(status=Order.Status.PAID, closed_at__date=timezone.localdate())
        )
        # доски кухни/бара: карточка уходит только когда станция ГОТОВА и заказ
        # ЗАКРЫТ. Пока готовится — висит, даже если официант уже закрыл счёт.
        # Открытый заказ показываем всегда (готовый лежит в «Готов» до закрытия).
        if params.get("station") in ("kitchen", "bar"):
            st = params["station"]
            if self.request.user.role not in ("admin", "cook", "bar", "waiter"):
                raise PermissionDenied("Доступ только сотрудникам.")
            ready = "food_ready_at" if st == "kitchen" else "drinks_ready_at"
            board = (
                Q(status=Order.Status.OPEN)
                | Q(status=Order.Status.AWAITING)
                | Q(
                    status=Order.Status.PAID,
                    closed_at__date=timezone.localdate(),
                    **{f"{ready}__isnull": True},  # закрыт, но ещё не готов → показываем
                )
            )
            return qs.exclude(payment_timing="before", paid_at__isnull=True).filter(
                board, items__variant__product__category__station=st
            ).distinct()
        # лента «К подаче» у официанта: станция готова, но ещё не отнесена (served).
        # Отдельный механизм — кнопка «Подал» не зависит от досок.
        if params.get("serve") == "1":
            return qs.filter(active).filter(
                Q(food_ready_at__isnull=False, food_served_at__isnull=True)
                | Q(drinks_ready_at__isnull=False, drinks_served_at__isnull=True)
            ).distinct()
        if params.get("status"):
            st = params["status"]
            # доска официанта (status=open) включает и отправленные на терминал
            if st == Order.Status.OPEN:
                board = [Order.Status.OPEN, Order.Status.AWAITING]
                # Стойка с предоплатой просит сюда же и неоплаченные: их
                # никто не готовит, но бариста должен их видеть — иначе
                # гостю с наличными некому отдать деньги.
                if params.get("with_unpaid") == "1":
                    board.append(Order.Status.UNPAID)
                qs = qs.filter(status__in=board)
            elif st == Order.Status.PAID and params.get("with_refunded") == "1":
                # Список закрытых за день: возвращённые заказы из него
                # пропадать не должны — по ним сотрудник и видит, что
                # деньги уже вернули, и не возвращает второй раз.
                qs = qs.filter(status__in=[Order.Status.PAID, Order.Status.REFUNDED])
            else:
                qs = qs.filter(status=st)
        if params.get("table"):
            qs = qs.filter(table=params["table"])
        # закрытые счета — по умолчанию только за сегодня (список у официанта)
        if params.get("closed") == "today":
            qs = qs.filter(closed_at__date=timezone.localdate())
        return qs

    def list(self, request, *args, **kwargs):
        # Доска открытых заказов — то, на что смотрит бариста, пока гость
        # платит на кассе. Пока доска открыта, касса опрашивается отсюда,
        # и заказ уходит в работу через секунды после оплаты, а не ждёт
        # фоновой задачи. Частоту держит settle_waiting_kassa.
        # «Выданные» (status=paid) — там бариста ждёт, пока касса вернёт
        # деньги: возврат через кассу доводится тем же опросом.
        if request.query_params.get("status") in (Order.Status.OPEN, Order.Status.PAID):
            settle_waiting_kassa()
        response = super().list(request, *args, **kwargs)
        if request.query_params.get("serve") == "1":
            # В этой выборке клиент показывает только порции для подачи.
            # Карточка стола и чек по-прежнему получают полный состав.
            for row in response.data:
                row["items"] = [item for item in row["items"] if not item["served_at"]]
        if request.query_params.get("with_training") == "1" and request.query_params.get("status") == "open":
            from .training_delivery import training_rows
            response.data.extend(training_rows(request))
        return response

    def get_serializer_class(self):
        if self.action == "create":
            return OrderCreateSerializer
        return OrderSerializer

    @transaction.atomic
    def partial_update(self, request, *args, **kwargs):
        # Financial state is written by the payment and order actions only.
        self._lock_order(self.get_object().pk)
        if set(request.data) & {"status", "total", "bonus_spent", "paid_at", "pay_method",
                                "refunded_at", "closed_at", "closed_by", "fiscal_receipt"}:
            return Response({"detail": "Используйте действие заказа для изменения оплаты или суммы."}, status=400)
        return super().partial_update(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        return self._create_order(request)

    @action(detail=False, methods=["post"], url_path="tablet-create")
    def tablet_create(self, request):
        return self._create_order(request, tablet=True)

    def _create_order(self, request, tablet=False):
        from loyalty.services import LoyaltyError

        serializer = OrderCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        request_id = data.get("tablet_request_id") if tablet else None
        if tablet and request_id is None:
            return Response({"detail": "Укажите идентификатор отправки."}, status=400)
        try:
            # Заказ, гость и списание — одним целым: не нашёлся гость или
            # бонусов не хватило — заказа нет, бариста поправит и отправит
            # заново, а не получит на доске заказ с полной суммой.
            with transaction.atomic():
                if tablet:
                    # Serialize creation and replay within this venue, even before an order exists.
                    Organization.objects.select_for_update().get(pk=current_organization().pk)
                    existing = Order.objects.filter(
                        waiter=request.user, tablet_request_id=request_id,
                    ).first()
                    if existing:
                        return Response(OrderSerializer(existing).data)
                    site = SiteSettings.load()
                    table = data.get("table", "")
                    if site.service_mode == SiteSettings.ServiceMode.COUNTER:
                        if table or any(line.get("guest") is not None for line in data["items"]):
                            raise OrderError("На стойке заказ оформляется без стола и мест гостей.")
                    elif not Table.objects.filter(
                        name=table, is_active=True,
                    ).exists():
                        raise OrderError("Выберите действующий стол.")
                    if data.get("performer") and resolve_performer(data["performer"]) is None:
                        raise OrderError("Исполнитель больше недоступен. Выберите другого.")
                order = create_order(
                    waiter=request.user,
                    items=data["items"],
                    table=data.get("table", ""),
                    comment=data.get("comment", ""),
                    performer=resolve_performer(data.get("performer"), fallback=request.user),
                )
                if tablet:
                    order.tablet_request_id = request_id
                    order.save(update_fields=["tablet_request_id"])
                if data.get("phone"):
                    self._guest_on_create(order, data["phone"], data.get("bonus") or 0)
        except (OrderError, LoyaltyError) as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        if order.status == Order.Status.UNPAID and SiteSettings.load().kassa != SiteSettings.Kassa.EVOTOR:
            # Стойка с кассой: заказ сразу уходит на кассу. Не дошёл (касса
            # недоступна) — заказ всё равно записан и ждёт в «Ждут оплаты»,
            # бариста отправит его кнопкой «На кассу», когда касса оживёт.
            try:
                start_terminal_payment(order)
            except PaymentError:
                pass
            order = self.get_queryset().get(pk=order.pk)
        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)

    @staticmethod
    def _guest_on_create(order, phone, bonus):
        """Закрепить заказ за гостем и списать бонусы — до отправки на кассу.

        На стойке с кассой заказ уходит на кассу сразу после записи, и
        сумма там — та, что была в этот момент. Поэтому бонусы учитываются
        здесь, а не на карточке после: иначе касса просила бы полную цену.
        """
        from core.models import SiteSettings
        from core.plans import features
        from loyalty.models import LoyaltyMember
        from loyalty.services import LoyaltyError, attach_guest, redeem

        site = SiteSettings.load()
        if not site.bonus_enabled or "loyalty" not in features():
            raise LoyaltyError("Бонусная программа выключена")
        member = LoyaltyMember.objects.filter(user__phone=phone).first()
        if member is None:
            raise LoyaltyError("Гость не найден — запишите его в программу")
        attach_guest(order, member)
        if bonus:
            if not site.bonus_redeem_waiter:
                raise LoyaltyError("Списание бонусов персоналом выключено")
            order.refresh_from_db()
            redeem(member.pk, Decimal(bonus), order)

    # --- клиентские заявки без авторизации ---

    @action(detail=False, methods=["post"])
    def place(self, request):
        """Клиент отправляет заявку (имя + позиции). Стол назначит официант."""
        serializer = ClientOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = create_request(
                customer_name=serializer.validated_data.get("customer_name", ""),
                items=serializer.validated_data["items"],
                table=serializer.validated_data.get("table", ""),
                comment=serializer.validated_data.get("comment", ""),
                # заказ вошедшего гостя закрепляем за ним: по нему пойдут
                # бонусы, а без владельца заказ считается ничьим
                client=self._order_client(request, serializer.validated_data),
            )
        except OrderError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)

    @staticmethod
    def _order_client(request, data):
        """Кому принадлежит заказ по QR — от этого зависит начисление бонусов.

        Вошедший гость — это он сам. Остальные могут оставить телефон: по нему
        заказ привязывается к участнику программы, а незнакомый номер сразу
        заводится в неё (так решили: иначе гость оставил бы телефон и всё
        равно ничего не получил). Программа выключена — телефон игнорируем.
        """
        if request.user.is_authenticated:
            return request.user
        phone = (data.get("phone") or "").strip()
        if not phone:
            return None

        from core.models import SiteSettings
        from core.plans import features
        from loyalty.services import LoyaltyError, enroll_by_phone

        if not SiteSettings.load().bonus_enabled or "loyalty" not in features():
            return None
        try:
            member = enroll_by_phone(phone, data.get("customer_name", ""))
        except LoyaltyError:
            # программу выключили между проверкой и записью — заказ не роняем
            return None
        return member.user

    @action(detail=False, methods=["get"])
    def track(self, request):
        """Клиент смотрит статус своей заявки/заказа по токену."""
        token = request.query_params.get("token")
        order = None
        if token:
            order = (
                Order.objects.select_related("fulfillment").prefetch_related("items__variant__product__category", "items__modifiers")
                .filter(public_token=token)
                .first()
            )
        if not order:
            return Response(
                {"detail": "Заказ не найден"}, status=status.HTTP_404_NOT_FOUND
            )
        # Гость вернулся со страницы банка: если уведомление об оплате не
        # дошло, спрашиваем банк сами — иначе он увидит оплаченный заказ
        # с кнопкой «оплатить» и заплатит второй раз.
        settle_order(order)
        from .live_delivery import refresh_tracked_delivery

        refresh_tracked_delivery(order)
        order.refresh_from_db()
        return Response(OrderSerializer(order).data)

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def cancel_request(self, request):
        """Клиент отменяет свою заявку по токену, пока официант её не подтвердил."""
        token = request.data.get("token")
        order = Order.objects.select_for_update().filter(public_token=token).first() if token else None
        if not order:
            return Response(
                {"detail": "Заказ не найден"}, status=status.HTTP_404_NOT_FOUND
            )
        settle_kassa(order)
        order.refresh_from_db()
        if order.status not in (Order.Status.REQUESTED, Order.Status.UNPAID):
            return Response(
                {"detail": "Заказ уже в работе — отмена только через сотрудника"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from loyalty.services import return_for_order

        return_for_order(order)  # гость отменил — списанные бонусы назад
        order.status = Order.Status.CANCELLED
        order.closed_at = timezone.now()
        order.save(update_fields=["status", "closed_at"])
        drop_kassa_orders(order)
        return Response(OrderSerializer(order).data)

    @action(detail=False, methods=["post"], url_path="pay_at_kassa")
    @transaction.atomic
    def pay_at_kassa(self, request):
        """Гость выбирает «Оплатить на кассе»: заказ уходит на кассу заведения.

        По токену, как и онлайн-оплата: id заказа перебирается. На кассе
        заказ ждёт в «отложенных» под номером заказа — его гость и называет
        баристе. Оплату касса подтвердит сама, см. payments.services.
        """
        from payments.providers import kassa_available

        token = request.data.get("token")
        order = Order.objects.filter(public_token=token).first() if token else None
        if not order:
            return Response(
                {"detail": "Заказ не найден"}, status=status.HTTP_404_NOT_FOUND
            )
        # Проверяем здесь, а не только прячем кнопку: без настоящей кассы
        # заказ ушёл бы в эмуляцию и завис бы навсегда.
        if not kassa_available():
            return Response(
                {"detail": "Оплата на кассе сейчас недоступна — подойдите к баристе"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if getattr(getattr(order, "fulfillment", None), "checkout_id", None):
            return Response({"detail": "Заказ с сайта оплачивается онлайн."}, status=400)
        try:
            order = self._lock_order(order.pk)
            start_terminal_payment(order)
        except ProviderRefused:
            # Причину кассы («не приняла API-ключ») гостю не показываем —
            # она в логе и в панели владельца. Гостю — что делать дальше.
            return Response(
                {"detail": GUEST_KASSA_FAILED}, status=status.HTTP_400_BAD_REQUEST
            )
        except PaymentError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        return Response(OrderSerializer(order).data)

    @action(detail=False, methods=["post"], url_path="pay_online")
    def pay_online(self, request):
        """Гость оплачивает свой заказ картой онлайн — по токену, без входа.

        Токен, а не id заказа: id перебирается, и по нему можно было бы
        вытянуть суммы чужих столов. Токен знает только тот, кто этот
        заказ создал.
        """
        token = request.data.get("token")
        order = Order.objects.filter(public_token=token).first() if token else None
        if not order:
            return Response(
                {"detail": "Заказ не найден"}, status=status.HTTP_404_NOT_FOUND
            )
        # Куда банк вернёт гостя после оплаты: на его же страницу заказа.
        fulfillment = getattr(order, "fulfillment", None)
        path = "/order" if fulfillment and fulfillment.checkout_id else "/"
        return_url = request.build_absolute_uri(f"{path}?token={order.public_token}")
        try:
            _, url = start_online_payment(
                order, return_url=return_url, contact=str(request.data.get("contact") or "")
            )
        except NeedContact as e:
            # Банку нужен чек, а контакта у заказа нет: страница заказа по
            # need_contact покажет поле «Куда прислать чек».
            return Response(
                {"detail": str(e), "need_contact": True},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except PaymentError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"payment_url": url})

    @action(detail=True, methods=["patch", "post"])
    def performer(self, request, pk=None):
        """Кто выполнил заказ — выбор из тех, кто сегодня в смене.

        Отдельной ручкой, потому что заказ по QR приходит без исполнителя:
        гость его оформил сам, а делает кто-то из смены. Пустое значение
        снимает отметку — ошиблись кнопкой, и ничего страшного.
        """
        order = self.get_object()
        order.performer = resolve_performer(request.data.get("performer"))
        order.save(update_fields=["performer"])
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def prepaid(self, request, pk=None):
        """Гость заплатил на кассе за заказ, который ждал оплаты.

        Без этой кнопки стойка с предоплатой теряет всех, кто платит
        наличными: заказ у них уже оформлен по QR, а принять деньги и
        пустить его в работу некому.
        """
        order = self._lock_order(self.get_object().pk)
        conflict = self._manual_payment_conflict(request, order)
        if conflict is not None:
            return conflict
        try:
            record_prepayment(order, self._pay_method(request), user=request.user)
        except PaymentError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["patch"])
    def confirm(self, request, pk=None):
        """Официант подтверждает заявку клиента: назначает стол, заказ идёт в работу."""
        order = self.get_object()
        if order.status != Order.Status.REQUESTED:
            return Response(
                {"detail": "Это не заявка"}, status=status.HTTP_400_BAD_REQUEST
            )
        table = str(request.data.get("table", "")).strip()
        if not table:
            return Response(
                {"detail": "Не указан стол"}, status=status.HTTP_400_BAD_REQUEST
            )
        order.table = table
        order.status = Order.Status.OPEN
        order.waiter = request.user
        order.save(update_fields=["table", "status", "waiter"])
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["patch"])
    def move(self, request, pk=None):
        """Официант переносит заказ на другой стол (гость пересел за другой стол)."""
        order = self.get_object()
        if order.status != Order.Status.OPEN:
            return Response(
                {"detail": "Переносить можно только открытый заказ"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        table = str(request.data.get("table", "")).strip()
        if not table:
            return Response(
                {"detail": "Не указан стол"}, status=status.HTTP_400_BAD_REQUEST
            )
        if table == order.table:
            return Response(
                {"detail": "Заказ уже на этом столе"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        order.table = table
        order.save(update_fields=["table"])
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["post"], url_path="guest")
    def guest(self, request, pk=None):
        """Указать гостя бонусной программы по телефону — без списания.

        Гость назвал номер: заказ закрепляется за ним, и при оплате ему
        начисляются бонусы (если уже оплачен — сразу). Нет такого гостя —
        404, и сотрудник тут же записывает его через /loyalty/enroll/.
        """
        from loyalty.models import LoyaltyMember
        from loyalty.serializers import MemberSerializer, normalize_phone
        from loyalty.services import LoyaltyError, attach_guest

        order = self.get_object()
        try:
            phone = normalize_phone(request.data.get("phone", ""))
        except Exception:
            return Response(
                {"detail": "Введите номер, например +7 999 000-00-00"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        member = LoyaltyMember.objects.filter(user__phone=phone).select_related("user").first()
        if member is None:
            return Response(
                {"detail": "Гость не найден — запишите его в программу"},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            earned = attach_guest(order, member)
        except LoyaltyError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        member.refresh_from_db()
        return Response(
            {
                "order": OrderSerializer(order).data,
                "member": MemberSerializer(member).data,
                "earned": earned.amount if earned else 0,
            }
        )

    @action(detail=True, methods=["post"], url_path="bonus")
    @transaction.atomic
    def bonus(self, request, pk=None):
        """Списать бонусы в счёт заказа. 1 бонус = 1 ₽.

        Один эндпоинт на два сценария, каждый включается своей настройкой:
        официант находит гостя по телефону, гость в приложении списывает себе.
        """
        from core.models import SiteSettings
        from core.plans import features
        from loyalty.models import LoyaltyMember
        from loyalty.serializers import MemberSerializer, normalize_phone
        from loyalty.services import LoyaltyError, attach_guest, redeem

        order = self._lock_order(self.get_object().pk)
        site = SiteSettings.load()
        if not site.bonus_enabled or "loyalty" not in features():
            return Response(
                {"detail": "Бонусная программа недоступна"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Бонусы уменьшают сумму к оплате, поэтому списывать их можно
        # только ДО того, как деньги получены: у предоплаченного заказа
        # платёж уже на полную сумму, и списание разошлось бы с кассой.
        if order.paid_at or not accepts_loyalty_guest(order, site):
            return Response(
                {"detail": "Бонусы списываются до оплаты заказа"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if "expected_bonus_spent" in request.data:
            expected = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal(0))
            if expected.run_validation(request.data["expected_bonus_spent"]) != order.bonus_spent:
                return Response({"detail": "Бонусы в заказе изменились. Обновите заказ."}, status=409)
        # Заказ уже на кассе с прежней суммой. Сотрудник может пересчитать:
        # снимаем с кассы, списываем и отправляем заново (ниже). Гостю в
        # приложении — нет: он не видит, что происходит у окна.
        from payments.services import pending_kassa_payments, withdraw_from_kassa

        staff = request.user.is_authenticated and request.user.is_staff_role
        on_kassa = pending_kassa_payments(order).exists()
        if Payment.objects.filter(order=order, purpose=Payment.Purpose.ORDER,
                                  status=Payment.Status.PENDING).exclude(
            pk__in=pending_kassa_payments(order).values("pk")
        ).exists():
            return Response({"detail": "Дождитесь завершения текущей оплаты."}, status=409)
        if on_kassa and not staff:
            return Response(
                {"detail": "Заказ уже на кассе — бонусы списываются до отправки на кассу"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if staff:
            if not site.bonus_redeem_waiter:
                return Response(
                    {"detail": "Списание бонусов персоналом выключено"},
                    status=status.HTTP_403_FORBIDDEN,
                )
            phone = request.data.get("phone")
            if phone:
                try:
                    phone = normalize_phone(phone)
                except Exception:
                    return Response(
                        {"detail": "Введите номер, например +7 999 000-00-00"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                member = LoyaltyMember.objects.filter(user__phone=phone).first()
            else:
                member = getattr(order.client, "loyalty", None) if order.client else None
        else:
            if not site.bonus_redeem_guest:
                return Response(
                    {"detail": "Списание бонусов гостем выключено"},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if not request.user.is_authenticated:
                return Response(
                    {"detail": "Войдите, чтобы списать бонусы"},
                    status=status.HTTP_403_FORBIDDEN,
                )
            # Гость распоряжается только своим заказом. Ничей заказ (оформлен
            # по QR без входа) присвоить нельзя: иначе любой вошедший гость
            # прицепился бы к чужому счёту и получал за него начисления.
            if order.client_id != request.user.id:
                return Response(
                    {"detail": "Это не ваш заказ"}, status=status.HTTP_403_FORBIDDEN
                )
            member = getattr(request.user, "loyalty", None)
        if member is None:
            return Response(
                {"detail": "Гость не найден в бонусной программе"},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            amount = Decimal(str(request.data.get("amount", "0")))
        except (InvalidOperation, TypeError, ValueError):
            return Response({"detail": "Неверная сумма"}, status=status.HTTP_400_BAD_REQUEST)
        if not amount.is_finite():
            return Response({"detail": "Неверная сумма"}, status=status.HTTP_400_BAD_REQUEST)
        # Заказ закрепляем за гостем (по нему пойдёт начисление) — через ту же
        # проверку, что и привязка: гостя, по которому уже были бонусы, на
        # другого не меняем. До снятия с кассы — отказ здесь её не трогает.
        try:
            attach_guest(order, member)
        except LoyaltyError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        if on_kassa:
            # Проверяем до снятия с кассы: отказ после снятия оставил бы
            # заказ без кассы ни за что.
            from loyalty.services import max_redeem

            whole = amount.quantize(Decimal("1"), rounding="ROUND_DOWN")
            room = min(member.balance, max_redeem(order))
            if whole <= 0 or whole > room:
                return Response(
                    {"detail": f"К списанию доступно не больше {int(room)} бонусов"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                withdraw_from_kassa(order)
            except PaymentError as e:
                return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
            order.refresh_from_db()
        error = None
        resent = None
        try:
            redeem(member.pk, amount, order)
        except LoyaltyError as e:
            error = str(e)
        finally:
            if on_kassa:
                # Обратно на кассу — с новой суммой, а если списание не прошло
                # (даже с непредвиденной ошибкой), то с прежней: снятый заказ
                # не должен пропасть с кассы.
                order.refresh_from_db()
                try:
                    start_terminal_payment(order)
                    resent = True
                except PaymentError:
                    resent = False  # остаётся в «Ждут оплаты», кнопка «На кассу»
        if error:
            if not on_kassa and cloud_bonus_enabled(site):
                # The guest attachment and the failed fiscal discount are one cashier action.
                transaction.set_rollback(True)
            return Response({"detail": error}, status=status.HTTP_400_BAD_REQUEST)
        order = self.get_queryset().get(pk=order.pk)
        member.refresh_from_db()
        return Response(
            {
                "order": OrderSerializer(order).data,
                "member": MemberSerializer(member).data,
                "resent_to_kassa": resent,
            }
        )

    @staticmethod
    def _items_committed(order):
        from payments.models import EvotorLanTransfer

        return (order.paid_at is not None
                or Payment.objects.filter(order=order, purpose=Payment.Purpose.ORDER,
                                          status=Payment.Status.PENDING).exists()
                or EvotorLanTransfer.objects.filter(order=order, payload__has_key="positions").exists()
                or cloud_transfers().filter(order=order, payload__lifecycle=True).exists())

    @action(detail=True, methods=["post"], url_path="move_items")
    @transaction.atomic
    def move_items(self, request, pk=None):
        """Официант переносит отдельные позиции на другой стол (пересела часть
        компании). Позиции уходят в самый ранний открытый заказ целевого стола,
        а если его нет — в новый. Выбраны все позиции — заказ просто меняет
        стол, как move: не плодим пустых отменённых заказов.
        """
        order = self.get_object()
        if order.status != Order.Status.OPEN:
            return Response(
                {"detail": "Переносить можно только из открытого заказа"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        table = str(request.data.get("table", "")).strip()
        if not table:
            return Response(
                {"detail": "Не указан стол"}, status=status.HTTP_400_BAD_REQUEST
            )
        if table == order.table:
            return Response(
                {"detail": "Заказ уже на этом столе"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        target_id = (Order.objects.filter(table=table, status=Order.Status.OPEN)
                     .order_by("created_at").values_list("pk", flat=True).first())
        locked = {row.pk: row for row in Order.objects.select_for_update()
                  .filter(pk__in=[order.pk, target_id]).order_by("pk")}
        order = locked[order.pk]
        target = locked.get(target_id)
        if order.status != Order.Status.OPEN or self._items_committed(order):
            return Response({"detail": "Состав исходного заказа зафиксирован."}, status=409)
        ids = request.data.get("item_ids") or []
        if not ids:
            return Response(
                {"detail": "Не выбраны позиции"}, status=status.HTTP_400_BAD_REQUEST
            )
        items = list(order.items.filter(id__in=ids))
        if len(items) < len(set(ids)):
            return Response(
                {"detail": "Позиция не найдена"}, status=status.HTTP_404_NOT_FOUND
            )
        with transaction.atomic():
            if len(items) == len(order.items.all()):
                order.table = table
                order.save(update_fields=["table"])
                return Response(OrderSerializer(order).data)
            if target and (target.status != Order.Status.OPEN or target.table != table or self._items_committed(target)):
                return Response({"detail": "Заказ выбранного стола изменился или передан на оплату."}, status=409)
            if target is None:
                target = Order.objects.create(
                    waiter=order.waiter or request.user,
                    table=table,
                    status=Order.Status.OPEN,
                )
            for it in items:
                it.order = target
            OrderItem.objects.bulk_update(items, ["order"])
            # у обоих заказов изменился состав — заново суммы и таймстемпы станций
            for pk_ in (order.pk, target.pk):
                o = Order.objects.prefetch_related("items__variant__product__category", "items__modifiers").get(pk=pk_)
                o.recalc_total()
                o.save(update_fields=["total"])
                self._sync_times(o, Category.Station.KITCHEN)
                self._sync_times(o, Category.Station.BAR)
        order = Order.objects.prefetch_related("items__variant__product__category", "items__modifiers").get(pk=order.pk)
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["patch"])
    def serve(self, request, pk=None):
        """Официант отметил, что отнёс готовое станции гостю (kitchen/bar)."""
        order = self.get_object()
        station = request.data.get("station")
        field = STATION_SERVED.get(station)
        if not field:
            return Response(
                {"detail": "Неверная станция"}, status=status.HTTP_400_BAD_REQUEST
            )
        if getattr(order, field) is None:
            items = [i for i in order.items.all() if i.station == station and not i.served_at]
            if not items or any(i.status != Order.StationStatus.READY for i in items):
                return Response({"detail": "Станция ещё готовит заказ. Обновите список подачи."}, status=409)
            expected = request.data.get("item_ids")
            if expected is not None and expected != [i.pk for i in items]:
                return Response({"detail": "Состав подачи изменился. Обновите список."}, status=409)
            now = timezone.now()
            for item in items:
                item.served_at = now
            OrderItem.objects.bulk_update(items, ["served_at"])
            setattr(order, field, now)
            order.save(update_fields=[field])
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["patch"], url_path="comment")
    def set_comment(self, request, pk=None):
        """Официант добавляет/меняет комментарий к заказу."""
        order = self.get_object()
        order.comment = str(request.data.get("comment", "")).strip()[:300]
        order.save(update_fields=["comment"])
        return Response(OrderSerializer(order).data)

    # --- готовность станций/позиций ---

    def _sync_times(self, order, station):
        """Проставить/сбросить таймстемпы станции по агрегату статусов её позиций."""
        started, ready = STATION_TIMES[station]
        items = [i for i in order.items.all() if i.station == station]
        agg = Order.aggregate_status(i.status for i in items)
        now = timezone.now()
        changed = []
        if agg in (Order.StationStatus.IN_PROGRESS, Order.StationStatus.READY):
            if getattr(order, started) is None:
                setattr(order, started, now); changed.append(started)
        served = STATION_SERVED[station]
        if agg == Order.StationStatus.READY:
            if getattr(order, ready) is None:
                setattr(order, ready, now); changed.append(ready)
        elif getattr(order, ready) is not None:
            setattr(order, ready, None); changed.append(ready)
        # Отметки строк переезжают вместе с ними при переносе и разделении счёта.
        if items and all(item.served_at for item in items):
            last_served = max(item.served_at for item in items)
        else:
            last_served = None
        if getattr(order, served) != last_served:
            setattr(order, served, last_served)
            changed.append(served)
        if changed:
            order.save(update_fields=changed)

    def _reload_and_respond(self, pk, *stations):
        order = Order.objects.prefetch_related("items__variant__product__category", "items__modifiers").get(pk=pk)
        for st in stations:
            self._sync_times(order, st)
        return Response(OrderSerializer(order).data)

    @staticmethod
    def _valid_status(value):
        return value in {c for c, _ in Order.StationStatus.choices}

    def _bulk_station(self, request, station):
        order = self.get_object()
        value = request.data.get("status")
        if not self._valid_status(value):
            return Response({"detail": "Неверный статус"}, status=status.HTTP_400_BAD_REQUEST)
        items = [i for i in order.items.all() if i.station == station]
        for it in items:
            it.status = value
        if items:
            OrderItem.objects.bulk_update(items, ["status"])
        if value == Order.StationStatus.READY:
            for it in items:
                write_off_order_item(it, user=request.user)
        return self._reload_and_respond(order.pk, station)

    @action(detail=True, methods=["patch"])
    @transaction.atomic
    def work_status(self, request, pk=None):
        """На стойке готовят весь заказ целиком."""
        expected = request.data.get("expected_status")
        value = request.data.get("status")
        order = self._lock_order(self.get_object().pk)
        if expected is not None:
            if (expected, value) not in (("new", "in_progress"), ("in_progress", "ready")):
                return Response({"detail": "Недопустимый переход статуса."}, status=400)
            if order.status not in (Order.Status.OPEN, Order.Status.AWAITING) or (
                order.payment_timing == "before" and not order.paid_at
            ):
                return Response({"detail": "Заказ уже закрыт или ждёт оплаты."}, status=409)
            items = list(order.items.all())
            actual = Order.aggregate_status([item.status for item in items])
            if actual == value and all(item.status == value for item in items):
                return Response(OrderSerializer(order).data)
            if actual != expected:
                return Response({"detail": "Статус изменился. Обновите заказ."}, status=409)
        if not self._valid_status(value):
            return Response({"detail": "Неверный статус"}, status=status.HTTP_400_BAD_REQUEST)
        items = list(order.items.all())
        for it in items:
            it.status = value
        if items:
            OrderItem.objects.bulk_update(items, ["status"])
        if value == Order.StationStatus.READY:
            for it in items:
                write_off_order_item(it, user=request.user)
        return self._reload_and_respond(
            order.pk, Category.Station.KITCHEN, Category.Station.BAR
        )

    @action(detail=True, methods=["patch"])
    def food_status(self, request, pk=None):
        """Повар: перевести всю еду заказа в статус new/in_progress/ready."""
        return self._bulk_station(request, Category.Station.KITCHEN)

    @action(detail=True, methods=["patch"])
    def drinks_status(self, request, pk=None):
        """Бар: перевести все напитки заказа в статус new/in_progress/ready."""
        return self._bulk_station(request, Category.Station.BAR)

    @action(detail=True, methods=["patch"])
    def item_status(self, request, pk=None):
        """Готовность отдельной позиции. Повар — кухня, бар — бар, админ — всё."""
        order = self.get_object()
        value = request.data.get("status")
        if not self._valid_status(value):
            return Response({"detail": "Неверный статус"}, status=status.HTTP_400_BAD_REQUEST)
        item = order.items.filter(id=request.data.get("item_id")).first()
        if not item:
            return Response({"detail": "Позиция не найдена"}, status=status.HTTP_404_NOT_FOUND)
        role, st = request.user.role, item.station
        site = SiteSettings.load()
        if screen_enabled(site, st):
            allowed = role == User.Role.ADMIN or ROLE_SCREEN.get(role) == st
        else:
            allowed = role in (User.Role.ADMIN, User.Role.WAITER) and "orders" in site.workplaces
        if not allowed:
            return Response(
                {"detail": "Нет прав на эту позицию"}, status=status.HTTP_403_FORBIDDEN
            )
        item.status = value
        item.save(update_fields=["status"])
        if value == Order.StationStatus.READY:
            # Блюдо приготовлено — продукты по тех карте фактически израсходованы.
            write_off_order_item(item, user=request.user)
        return self._reload_and_respond(order.pk, st)

    @action(detail=True, methods=["post"])
    def refund(self, request, pk=None):
        """Вернуть гостю деньги за заказ целиком.

        Отдельно от «отменить»: отменяют то, чего не было, а возвращают
        проданное. Возврат карты уходит в банк, наличные кассир отдаёт
        из ящика — мы записываем и то, и другое, иначе касса не сойдётся.

        Продукты на склад возвращаются по галочке: не успели приготовить
        — целы, вылили готовый кофе — возвращать нечего.
        """
        order = self.get_object()
        to_stock = bool(request.data.get("return_to_stock"))
        try:
            refund_order(order, user=request.user, return_to_stock=to_stock)
        except PaymentError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        # Оплату с кассы возвращает касса — заказ вернётся со статусом
        # «возврат идёт» (refund_state), а «Возврат» получит, когда касса
        # пробьёт чек возврата.
        order = self.get_queryset().get(pk=order.pk)
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["patch"])
    @transaction.atomic
    def cancel(self, request, pk=None):
        """Официант: отменить заказ."""
        from loyalty.services import return_for_order

        order = self._lock_order(self.get_object().pk)
        if pending_order_payments(order).filter(provider=tablet_simulator.PROVIDER).exists():
            return Response({"detail": "Сначала сверьте результат тестового расчёта."}, status=409)
        # Заказ мог лежать на кассе и быть оплаченным там минуту назад —
        # спрашиваем кассу до того, как решать, можно ли его отменить.
        settle_kassa(order)
        order.refresh_from_db()
        # Оплаченный заказ отменять нельзя: деньги остались бы у
        # заведения, а заказ пропал бы из выручки — недостача в кассе и
        # обиженный гость. Для таких заказов есть возврат.
        if order.paid_at is not None:
            return Response(
                {"detail": "Заказ оплачен — деньги нужно вернуть, а не отменять заказ"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # списанные бонусы возвращаем: заказа не будет, а бонусы гость потерял бы
        return_for_order(order)
        order.refresh_from_db()
        order.status = Order.Status.CANCELLED
        order.closed_by = request.user
        order.closed_at = timezone.now()
        order.save(update_fields=["status", "closed_by", "closed_at"])
        drop_kassa_orders(order)
        order = self.get_queryset().get(pk=order.pk)
        return Response(OrderSerializer(order).data)

    @staticmethod
    def _lock_order(order_id):
        return Order.objects.select_for_update().get(pk=order_id)

    @staticmethod
    def _prepare_item_edit(request, order, *, counter):
        from django.conf import settings
        from payments.models import EvotorLanTransfer
        from payments.services import pending_kassa_payments, withdraw_from_kassa

        transfer = EvotorLanTransfer.objects.filter(order=order).first()
        cloud = bool(transfer and transfer.payload.get("transport") == "cloud_demo")
        lan_enabled = request.get_host().split(":")[0].lower() in settings.EVOTOR_LAN_HOSTS
        if transfer and ((cloud and "positions" in transfer.payload) or (lan_enabled and not cloud)):
            raise PaymentError("Заказ передан в Эвотор. Сначала разберите открытый чек на кассе.")

        waiting = pending_kassa_payments(order)
        on_kassa = waiting.exists()
        cloud_reserved = cloud and transfer.payload.get("lifecycle") is True
        counter_awaiting = counter and order.status == Order.Status.AWAITING
        if order.paid_at or not (
            order.status == Order.Status.OPEN
            or (counter and order.status == Order.Status.UNPAID)
            or (counter_awaiting and (cloud_reserved or on_kassa))
        ):
            raise PaymentError("Состав можно менять только до оплаты открытого заказа")

        if Payment.objects.filter(
            order=order, purpose=Payment.Purpose.ORDER, status=Payment.Status.PENDING,
        ).exclude(pk__in=waiting.values("pk")).exists():
            raise PaymentError("Дождитесь завершения или отмены текущей оплаты")
        if on_kassa:
            withdraw_from_kassa(order)
            if counter_awaiting and not cloud_reserved:
                order.status = Order.Status.OPEN
                order.save(update_fields=["status"])
        return on_kassa

    @staticmethod
    def _restore_item_edit_kassa(order):
        try:
            start_terminal_payment(order)
        except PaymentError:
            pass  # заказ остаётся на доске с кнопкой «На кассу»

    @action(detail=True, methods=["post"], url_path="add_items")
    def add_items(self, request, pk=None):
        return self._add_items(request)

    @action(detail=True, methods=["post"], url_path="tablet-add-items")
    def tablet_add_items(self, request, pk=None):
        from rest_framework.fields import UUIDField

        request_id = UUIDField().run_validation(request.data.get("tablet_request_id"))
        return self._add_items(request, request_id=request_id)

    @transaction.atomic
    def _add_items(self, request, request_id=None):
        """Официант дописывает позиции в открытый заказ (гость дозаказал)."""
        items_ser = OrderItemCreateSerializer(data=request.data.get("items", []), many=True)
        items_ser.is_valid(raise_exception=True)
        if not items_ser.validated_data:
            return Response({"detail": "Пустой список позиций"}, status=400)
        order = self._lock_order(self.get_object().pk)
        if request_id and TabletOrderAddition.objects.filter(
            order=order, employee=request.user, request_id=request_id,
        ).exists():
            return Response(OrderSerializer(order).data)
        counter = SiteSettings.load().service_mode == SiteSettings.ServiceMode.COUNTER
        if request_id and (counter or not order.table) and any(
            line.get("guest") is not None for line in items_ser.validated_data
        ):
            return Response({"detail": "Места гостей доступны только в заказе за столом."}, status=400)
        try:
            on_kassa = self._prepare_item_edit(request, order, counter=counter)
        except PaymentError as e:
            return Response({"detail": str(e)}, status=400)
        try:
            append_items(order=order, items=items_ser.validated_data)
        except OrderError as e:
            if on_kassa:
                self._restore_item_edit_kassa(order)
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        if request_id:
            TabletOrderAddition.objects.create(order=order, employee=request.user, request_id=request_id)
        # новые позиции идут со статусом «новый» — освежаем агрегаты/таймстемпы станций
        order = Order.objects.prefetch_related("items__variant__product__category", "items__modifiers").get(pk=order.pk)
        self._sync_times(order, Category.Station.KITCHEN)
        self._sync_times(order, Category.Station.BAR)
        if on_kassa:
            self._restore_item_edit_kassa(order)
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def remove_item(self, request, pk=None):
        """Убрать позицию из заказа и сохранить отмену для сводки стойки."""
        order = self._lock_order(self.get_object().pk)
        if order.paid_at or order.status not in (Order.Status.OPEN, Order.Status.UNPAID, Order.Status.AWAITING):
            return Response(
                {"detail": "Отменять позиции можно только до оплаты заказа"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        item = order.items.filter(id=request.data.get("item_id")).first()
        if not item:
            return Response(
                {"detail": "Позиция не найдена"}, status=status.HTTP_404_NOT_FOUND
            )
        counter = SiteSettings.load().service_mode == SiteSettings.ServiceMode.COUNTER
        if not counter and self._waiter_locked(request, item):
            code = str(request.data.get("code", "")).strip()
            if not self._check_remove_code(code):
                return Response(
                    {"detail": "Кухня или бар уже готовят позицию. Нужен код для удаления."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        try:
            on_kassa = self._prepare_item_edit(request, order, counter=counter)
        except PaymentError as e:
            return Response({"detail": str(e)}, status=400)
        # При изменении состава возвращаем списанные бонусы: их можно
        # применить заново к новой сумме, не оставляя переплаты бонусами.
        from loyalty.services import return_for_order

        with transaction.atomic():
            return_for_order(order)
            order.refresh_from_db()
            # Если по позиции уже списали склад — возвращаем продукты обратно.
            return_order_item(item, user=request.user)
            if counter:
                OrderItemCancellation.objects.create(
                    organization_id=order.organization_id,
                    order=order,
                    product_name=item.display_name,
                    options_text=item.options_text,
                    quantity=item.quantity,
                    subtotal=item.subtotal,
                    cancelled_by=request.user.get_username(),
                    cancelled_at=timezone.now(),
                )
            item.delete()
            order = Order.objects.prefetch_related("items__variant__product__category", "items__modifiers").get(pk=order.pk)
            if order.items.exists():
                order.recalc_total()
                order.save(update_fields=["total"])
                # агрегат станций мог измениться — освежаем таймстемпы
                self._sync_times(order, Category.Station.KITCHEN)
                self._sync_times(order, Category.Station.BAR)
            else:
                order.total = 0
                order.status = Order.Status.CANCELLED
                order.closed_by = request.user
                order.closed_at = timezone.now()
                order.save(update_fields=["total", "status", "closed_by", "closed_at"])
        if on_kassa and order.status != Order.Status.CANCELLED:
            self._restore_item_edit_kassa(order)
        order = self.get_queryset().get(pk=order.pk)
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["patch"])
    def item_guest(self, request, pk=None):
        """Официант меняет гостя у позиции (в т.ч. при разбиении счёта на закрытии)."""
        order = self.get_object()
        if order.status != Order.Status.OPEN:
            return Response(
                {"detail": "Менять можно только открытый заказ"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        item = order.items.filter(id=request.data.get("item_id")).first()
        if not item:
            return Response(
                {"detail": "Позиция не найдена"}, status=status.HTTP_404_NOT_FOUND
            )
        if self._items_committed(order):
            return Response({"detail": "Состав чека уже зафиксирован."}, status=409)
        guest = request.data.get("guest")
        item.guest = int(guest) if guest else None
        item.save(update_fields=["guest"])
        order = Order.objects.prefetch_related("items__variant__product__category", "items__modifiers").get(pk=order.pk)
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["patch"], url_path="item_qty")
    @transaction.atomic
    def item_qty(self, request, pk=None):
        """Официант меняет количество позиции в открытом заказе (кнопка «+»)."""
        order = self._lock_order(self.get_object().pk)
        if order.status != Order.Status.OPEN:
            return Response(
                {"detail": "Менять можно только открытый заказ"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if self._items_committed(order):
            return Response({"detail": "Сумма заказа зафиксирована для оплаты."}, status=409)
        item = order.items.filter(id=request.data.get("item_id")).first()
        if not item:
            return Response(
                {"detail": "Позиция не найдена"}, status=status.HTTP_404_NOT_FOUND
            )
        try:
            qty = int(request.data.get("quantity"))
        except (TypeError, ValueError):
            return Response({"detail": "Неверное количество"}, status=status.HTTP_400_BAD_REQUEST)
        if qty < 1:
            return Response(
                {"detail": "Количество должно быть положительным"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if qty != item.quantity and self._waiter_locked(request, item):
            return Response(
                {"detail": "Кухня/бар уже готовят — количество менять нельзя"},
                status=status.HTTP_403_FORBIDDEN,
            )
        if item.stock_written_off_at:
            # позиция уже списана со склада — пересписываем на новое количество
            return_order_item(item, user=request.user)
            item.quantity = qty
            item.save(update_fields=["quantity"])
            write_off_order_item(item, user=request.user)
        else:
            item.quantity = qty
            item.save(update_fields=["quantity"])
        order = Order.objects.prefetch_related("items__variant__product__category", "items__modifiers").get(pk=order.pk)
        order.recalc_total()
        order.save(update_fields=["total"])
        return Response(OrderSerializer(order).data)

    @staticmethod
    def _waiter_locked(request, item):
        """Официанту нельзя убирать/уменьшать позицию, которую станция уже
        взяла в работу или приготовила (не «новую»). Админа не ограничиваем."""
        return (
            request.user.role != User.Role.ADMIN
            and item.status != Order.StationStatus.NEW
        )

    @staticmethod
    def _check_remove_code(code):
        """Код на удаление позиции, которую станция уже готовит. Задаётся в
        админке (SiteSettings); пусто — удаление такой позиции запрещено."""
        from core.models import SiteSettings

        configured = SiteSettings.load().item_remove_code
        return bool(configured) and constant_time_compare(code, configured)

    @staticmethod
    def _pay_method(request):
        """Способ оплаты из запроса; по умолчанию — наличные."""
        method = str(request.data.get("pay_method", "")).strip()
        return method if method in Order.PayMethod.values else Order.PayMethod.CASH

    @staticmethod
    def _table_register_required(request):
        from django.conf import settings
        from payments.providers import kassa_available

        site = SiteSettings.load()
        return site.service_mode == SiteSettings.ServiceMode.HALL and (
            site.kassa == SiteSettings.Kassa.EVOTOR or kassa_available()
            or request.get_host().split(":")[0].lower() in settings.EVOTOR_LAN_PAYMENT_HOSTS
        )

    def _manual_payment_conflict(self, request, order):
        from django.conf import settings

        if order.paid_at:
            return None
        if order.table and self._table_register_required(request):
            return Response({"detail": "Отправьте заказ на подключённую кассу."}, status=409)
        expected = request.data.get("expected_payable")
        if expected is not None:
            try:
                amount = Decimal(str(expected))
            except InvalidOperation:
                amount = None
            if amount is None or not amount.is_finite() or amount != order.payable:
                return Response({"detail": "Сумма изменилась. Обновите заказ перед расчётом."}, status=409)
            if request.get_host().split(":")[0].lower() in settings.EVOTOR_LAN_PAYMENT_HOSTS:
                return Response({"detail": "Завершите расчёт в веб-версии."}, status=409)
            if pending_order_payments(order).exists():
                return Response({"detail": "Расчёт уже начат. Дождитесь подтверждения оплаты."}, status=409)
        return None

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def close(self, request, pk=None):
        """Официант закрывает один заказ (не весь стол), фиксируя способ оплаты."""
        order = self._lock_order(self.get_object().pk)
        fulfillment = getattr(order, "fulfillment", None)
        if fulfillment and fulfillment.checkout_id and fulfillment.method == "delivery":
            return Response({"detail": "Заказ закроется после доставки."}, status=409)
        if order.status != Order.Status.OPEN:
            return Response(
                {"detail": "Закрыть можно только открытый заказ"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        simulated = tablet_simulator.enabled(request)
        if simulated and not order.paid_at:
            return Response({"detail": "Сначала подтвердите тестовую оплату на планшете."}, status=409)
        expected_payable = request.data.get("expected_payable")
        require_ready = simulated or request.data.get("require_ready") is True or expected_payable is not None
        items = list(order.items.all())
        if (require_ready or order.payment_timing) and (
            (require_ready and not items) or any(item.status != Order.StationStatus.READY for item in items)
        ):
            return Response(
                {"detail": "Дождитесь готовности всех позиций перед выдачей."},
                status=status.HTTP_409_CONFLICT,
            )
        conflict = self._manual_payment_conflict(request, order)
        if conflict is not None:
            return conflict
        try:
            record_manual_payment(order, self._pay_method(request), request.user)
        except PaymentError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["post"], url_path="payment-request")
    @transaction.atomic
    def payment_request(self, request, pk=None):
        if not tablet_simulator.enabled(request):
            raise NotFound()
        order = self._lock_order(self.get_object().pk)
        replace = request.data.get("replace")
        if replace is not None:
            replace = serializers.UUIDField().run_validation(replace)
        try:
            row = payment_requests.request_payment(order, replace)
        except PaymentError as exc:
            return Response({"detail": str(exc)}, status=409)
        return Response(payment_requests.describe(row, order))

    @action(detail=False, methods=["post"], url_path="payment-queue")
    @transaction.atomic
    def payment_queue(self, request):
        if not tablet_simulator.enabled(request):
            raise NotFound()
        verify_active_command(request, request.data, "payment-queue")
        rows = PaymentRequest.objects.filter(order__status=Order.Status.OPEN).select_related(
            "order", "payment",
        ).prefetch_related("order__items__modifiers").order_by("requested_at")[:100]
        return Response([payment_requests.describe(row, row.order) for row in rows])

    @action(detail=True, methods=["get", "post"], url_path="tablet-payment")
    @transaction.atomic
    def tablet_payment(self, request, pk=None):
        if not tablet_simulator.enabled(request):
            raise NotFound()
        order = self.get_object()
        if request.method == "GET":
            payment = tablet_simulator.latest_attempt(order)
            row = PaymentRequest.objects.filter(order=order).select_related("payment").first()
        else:
            command = request.data.get("action")
            fields = {}
            if command == "reconcile":
                data = TabletPaymentReconcileSerializer(data=request.data)
            elif command == "start":
                data = TabletPaymentStartSerializer(data=request.data)
            else:
                return Response({"detail": "Неизвестное действие расчёта."}, status=400)
            data.is_valid(raise_exception=True)
            fields.update(data.validated_data)
            public_id = request.data.get("request_id")
            if public_id is not None:
                public_id = serializers.UUIDField().run_validation(public_id)
                suffix = (f'{fields["scenario"]}:{fields["method"]}' if command == "start"
                          else str(fields["attempt_id"]))
                verify_active_command(request, request.data.get("proof"), f"payment-{command}:{public_id}:{suffix}")
            if command == "start" and fields.get("water_units"):
                import hashlib
                digest = hashlib.sha256(fields["water_units"].encode()).hexdigest()
                verify_active_command(request, request.data.get("water_proof"),
                                      f"water:{order.pk}:{fields['key']}:{digest}")
            order = self._lock_order(order.pk)
            row = PaymentRequest.objects.filter(order=order).select_related("payment").first()
            if row is not None and row.request_id != public_id:
                return Response({"detail": "Откройте актуальный запрос с главного планшета."}, status=409)
            if public_id is not None and row is None:
                return Response({"detail": "Запрос расчёта больше недоступен."}, status=409)
            try:
                if command == "reconcile":
                    if row and row.payment_id != fields["attempt_id"]:
                        raise PaymentError("Попытка расчёта изменилась.")
                    payment = tablet_simulator.reconcile(order, user=request.user, **fields)
                else:
                    amount = fields.pop("expected_payable")
                    if row:
                        if row.payment_id is None and payment_requests.describe(row, order)["state"] != "waiting":
                            raise PaymentError("Состав или сумма изменились. Запросите расчёт заново в браузере.")
                        if amount != row.amount:
                            raise PaymentError("Сумма изменилась. Запросите расчёт заново в браузере.")
                        fields["key"] = row.request_id
                    payment = tablet_simulator.start(order, amount=amount, user=request.user, **fields)
                    if row and row.payment_id is None:
                        row.payment = payment
                        row.save(update_fields=["payment"])
            except PaymentError as exc:
                return Response({"detail": str(exc)}, status=409)
            order.refresh_from_db()
            if row:
                row.refresh_from_db()
        return Response({
            "state": tablet_simulator.attempt_state(payment),
            "attempt_id": payment.pk if payment else None,
            "attempt_amount": format(payment.amount, ".2f") if payment else None,
            "can_reconcile": bool(payment and payment.status == Payment.Status.PENDING),
            "payment_request": payment_requests.describe(row, order),
            "order": OrderSerializer(order).data,
        })

    @action(detail=True, methods=["post"], url_path="pay_terminal")
    @transaction.atomic
    def pay_terminal(self, request, pk=None):
        """Официант отправляет счёт на кассу-терминал → заказ «к оплате».

        Результат (оплачено/отказ) применяется отдельно: сейчас — дев-ручкой
        pay_result, в бою — вебхуком провайдера (payments.services.apply_payment_result).
        """
        order = self._lock_order(self.get_object().pk)
        if "expected_table" in request.data:
            from payments.providers import kassa_available

            if not kassa_available():
                return Response({"detail": "Касса отключена. Обновите список заказов."}, status=409)
            if (not order.table or order.table != request.data["expected_table"]
                    or f"{order.payable:.2f}" != request.data.get("expected_payable")):
                return Response({"detail": "Счёт изменился. Проверьте стол и сумму."}, status=409)
        method = str(request.data.get("method", Payment.Method.CARD))
        try:
            start_terminal_payment(order, method=method)
        except PaymentError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        # Перечитываем запросом, а не refresh_from_db: тот не обновляет
        # аннотацию «на кассе», и бариста видел бы прежнюю кнопку.
        order = self.get_queryset().get(pk=order.pk)
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["post"], url_path="kassa_paid")
    def kassa_paid(self, request, pk=None):
        """«Оплачено» за заказ на кассе, если касса сама не подтвердила.

        Без method — только спрашиваем кассу: подтвердила — заказ пошёл в
        работу; нет — 409 need_method, и бариста выбирает, чем заплатили.
        С method — подтверждаем вручную (см. confirm_kassa_paid).
        """
        from payments.services import confirm_kassa_paid

        order = self.get_object()
        method = request.data.get("method") or None
        try:
            outcome = confirm_kassa_paid(order, method, request.user)
        except PaymentError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        order = self.get_queryset().get(pk=order.pk)
        if outcome == "need_method":
            return Response(
                {
                    "detail": "Касса оплату не подтвердила. Чек пробит? "
                              "Укажите, чем заплатили",
                    "need_method": True,
                    "order": OrderSerializer(order).data,
                },
                status=status.HTTP_409_CONFLICT,
            )
        return Response({"confirmed": outcome, "order": OrderSerializer(order).data})

    @action(detail=True, methods=["post"], url_path="pay_result")
    @transaction.atomic
    def pay_result(self, request, pk=None):
        """Применить результат оплаты с терминала (эмуляция / ручное подтверждение).

        В проде это место занимает вебхук провайдера; ручка оставлена для
        дев-эмуляции и как резервный ручной ввод результата кассиром.
        """
        order = self._lock_order(self.get_object().pk)
        payment = (
            pending_order_payments(order).exclude(provider=tablet_simulator.PROVIDER)
            .order_by("-created_at")
            .first()
        )
        if not payment:
            return Response(
                {"detail": "Нет ожидающего оплату платежа"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if order.table and payment.provider != "mock" and self._table_register_required(request):
            return Response({"detail": "Дождитесь подтверждения оплаты от кассы."}, status=409)
        success = str(request.data.get("result", "")) == "success"
        fiscal = str(request.data.get("fiscal_receipt", "")).strip()
        apply_payment_result(payment, success=success, fiscal_receipt=fiscal, user=request.user)
        order.refresh_from_db()
        return Response(OrderSerializer(order).data)

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def table_bill(self, request):
        """Один чек по выбранным позициям стола. Ноль означает общие позиции."""
        from .table_bills import prepare_bill, BillConflict

        site = SiteSettings.load()
        if site.service_mode != "hall" or tablet_simulator.enabled(request):
            return Response({"detail": "Расчёт недоступен в этом режиме."}, status=409)
        from django.conf import settings
        host = request.get_host().split(":")[0].lower()
        if site.kassa == SiteSettings.Kassa.EVOTOR:
            route = "cloud"
        elif host in settings.EVOTOR_LAN_PAYMENT_HOSTS:
            route = "lan"
        elif self._table_register_required(request):
            route = "aqsi"
        else:
            route = "manual"
        method = request.data.get("method")
        if route != request.data.get("route") or (route == "manual" and method not in ("cash", "card")):
            return Response({"detail": "Проверьте кассу и способ оплаты. Обновите страницу."}, status=409)

        try:
            bill = prepare_bill(request.data, self._items_committed, self._sync_times, direct=site.uses_direct_evotor)
            if route == "manual":
                record_manual_payment(bill, method, request.user)
            elif route == "aqsi":
                start_terminal_payment(bill)
            # Эвотор принимает чек через облачный мост или по локальной сети устройства.
        except (BillConflict, PaymentError) as exc:
            transaction.set_rollback(True)
            return Response({"detail": str(exc)}, status=409)
        return Response({"order_id": bill.pk, "route": route, "amount": f"{bill.payable:.2f}"})

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def close_table(self, request):
        """Официант закрывает счёт: все открытые заказы стола → закрыт."""
        table = str(request.data.get("table", "")).strip()
        if not table:
            return Response(
                {"detail": "Не указан стол"}, status=status.HTTP_400_BAD_REQUEST
            )
        method = self._pay_method(request)
        # по заказу: закрываем и создаём Payment на каждый (единый реестр платежей)
        open_orders = list(Order.objects.select_for_update().filter(table=table, status=Order.Status.OPEN).order_by("pk"))
        if any(not order.paid_at for order in open_orders) and self._table_register_required(request):
            return Response({"detail": "Отправьте заказы стола на подключённую кассу."}, status=409)
        if cloud_transfers().filter(order_id__in=[order.pk for order in open_orders]).exists():
            return Response({"detail": "Заказы Эвотора выдаются отдельно после оплаты и готовности."}, status=400)
        if tablet_simulator.enabled(request) and any(not order.paid_at for order in open_orders):
            return Response({"detail": "Сначала подтвердите тестовую оплату на планшете."}, status=409)
        try:
            for order in open_orders:
                record_manual_payment(order, method, request.user)
        except PaymentError as exc:
            transaction.set_rollback(True)
            return Response({"detail": str(exc)}, status=400)
        return Response({"table": table, "closed": len(open_orders)})


@api_view(["GET"])
@permission_classes([IsAdminRole])
def dashboard(request):
    """GET /api/dashboard/?period=today|week|month — «Сводка» владельца."""
    from .dashboard import summary

    return Response(summary(request.query_params.get("period", "today")))
