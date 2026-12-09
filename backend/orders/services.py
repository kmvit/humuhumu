"""Бизнес-логика заказов."""
import uuid

from django.db import transaction

from catalog.models import Modifier, ProductVariant

from .models import Order, OrderItem, OrderItemModifier


class OrderError(Exception):
    pass


# Что слышит гость, когда заказы с сайта выключены, а причину не написали.
PAUSE_MESSAGE = "Технический перерыв — заказы сейчас не принимаем"


def _resolve_variant(line: dict) -> ProductVariant:
    """Вариант из строки заказа: по variant, или по product старого клиента.

    Товар без варианта однозначен, пока вариант один; закэшированный бандл
    с многовариантным товаром получит первый по порядку — это осознанная
    цена совместимости на переходный период.
    """
    qs = ProductVariant.objects.filter(
        is_active=True, product__is_available=True, product__is_archived=False
    ).select_related("product")
    if line.get("variant"):
        variant = qs.filter(pk=line["variant"]).first()
    else:
        variant = qs.filter(product_id=line["product"]).order_by(
            "sort_order", "id"
        ).first()
    if variant is None:
        raise OrderError("Товар недоступен или не найден")
    return variant


def _resolve_modifiers(variant: ProductVariant, ids) -> list[Modifier]:
    """Проверить выбранные опции и вернуть их.

    Проверяем на сервере, а не доверяем клиенту: цена позиции считается из
    надбавок, и подставленная опция чужого блюда стоила бы заведению денег.
    Заодно ловим нарушение «выбрать ровно одно» — иначе в чек уехали бы и
    коровье, и овсяное разом.
    """
    if not ids:
        chosen = []
    else:
        chosen = list(
            Modifier.objects.filter(
                id__in=list(ids), group__products=variant.product_id, group__is_active=True
            ).select_related("group")
        )
        if len(chosen) != len(set(ids)):
            raise OrderError("Опция недоступна для этого блюда")
        for modifier in chosen:
            if modifier.is_stopped:
                raise OrderError(f"«{modifier.name}» временно недоступно (на стопе)")

    picked = {}
    for modifier in chosen:
        picked.setdefault(modifier.group_id, []).append(modifier)

    for group in variant.product.modifier_groups.filter(is_active=True):
        n = len(picked.get(group.id, []))
        if n < group.min_choices:
            raise OrderError(f"Выберите: {group.name}")
        if group.max_choices and n > group.max_choices:
            raise OrderError(f"«{group.name}» — можно выбрать не больше {group.max_choices}")
    return chosen


def resolve_order_line(line: dict) -> tuple[ProductVariant, int, list[Modifier]]:
    """Проверить позицию и получить её актуальные цены."""
    variant = _resolve_variant(line)
    if variant.is_stopped:
        raise OrderError(f"«{variant.full_name}» временно недоступно (на стопе)")
    quantity = int(line.get("quantity", 1))
    if quantity < 1:
        raise OrderError("Количество должно быть положительным")
    modifiers = _resolve_modifiers(variant, line.get("modifiers") or [])
    return variant, quantity, modifiers


def add_order_items(order: Order, items: list[dict]) -> None:
    """Добавить позиции к заказу, беря цены с сервера."""
    for line in items:
        variant, quantity, modifiers = resolve_order_line(line)
        guest = line.get("guest")
        item = OrderItem.objects.create(
            order=order,
            variant=variant,
            quantity=quantity,
            unit_price=variant.price,  # фиксируем цену на момент покупки
            guest=guest if guest else None,  # 0/None → общий
        )
        # Название и надбавку снимаем сейчас: через полгода опция может
        # подорожать, а чек обязан остаться тем, что видел гость.
        OrderItemModifier.objects.bulk_create(
            OrderItemModifier(
                order_item=item,
                modifier=modifier,
                name=modifier.name,
                price_delta=modifier.price_delta,
                upsell_bonus=modifier.upsell_bonus,
            )
            for modifier in modifiers
        )


def resolve_performer(user_id, fallback=None):
    """Кто выполняет заказ: выбранный сотрудник своего заведения.

    Проверяем на сервере: id приходит с планшета, под которым работает
    вся смена, и чужой сотрудник в поле «выполнил» испортил бы отчёт,
    по которому считают сдельную оплату. Не выбрали — берём того, кто
    вошёл: в зале у каждого свой вход, и там это верно по умолчанию.
    """
    from users.models import User

    if not user_id:
        return fallback
    return User.tenant.filter(pk=user_id, is_active=True).first() or fallback


@transaction.atomic
def create_order(
    *, waiter, items: list[dict], table: str = "", comment: str = "", performer=None
) -> Order:
    """Заказ, заведённый сотрудником сразу в работу (статус «Открыт»).

    В зале это заказ на стол. На стойке столов нет: гость называет позиции
    у окна, и заказ должен получить номер — иначе его нечем выкрикнуть,
    а гостю нечего ждать.
    """
    from core.models import SiteSettings
    from payments.evotor_cloud_orders import reserve

    from payments.providers import kassa_only

    if not items:
        raise OrderError("Пустой заказ")
    site = SiteSettings.load()
    counter = site.service_mode == SiteSettings.ServiceMode.COUNTER
    uses_kassa = counter and kassa_only()
    # Стойка с кассой: заказ, принятый на словах, оплачивается так же, как
    # с сайта, — на кассе. До оплаты он ждёт и номера выдачи не получает
    # (см. start_order), а на кассу его отправляет вьюха после записи.
    waits_kassa = uses_kassa and site.prepay_required
    order = Order.objects.create(
        waiter=waiter,
        performer=performer,
        table="" if counter else table,
        comment=comment,
        status=Order.Status.UNPAID if waits_kassa else Order.Status.OPEN,
        payment_timing=("before" if waits_kassa else "after") if uses_kassa else "",
        daily_number=next_daily_number() if counter and not waits_kassa else None,
    )
    add_order_items(order, items)
    order.recalc_total()
    order.save(update_fields=["total"])
    reserve(order, site)
    return order


@transaction.atomic
def append_items(*, order: Order, items: list[dict]) -> Order:
    """Дописать позиции в уже открытый заказ (официант досчитывает по ходу)."""
    if not items:
        raise OrderError("Пустой список позиций")
    add_order_items(order, items)
    # order пришёл из get_object() с prefetch — сбрасываем кэш items,
    # иначе recalc_total() просуммирует старый список без новых позиций
    order._prefetched_objects_cache = {}
    order.recalc_total()
    order.save(update_fields=["total"])
    return order


def next_daily_number() -> int:
    """Следующий номер заказа за сегодня. Обнуляется каждый день."""
    from django.db.models import Max
    from django.utils import timezone

    today = timezone.localdate()
    last = (
        Order.objects.filter(created_at__date=today)
        .aggregate(n=Max("daily_number"))["n"]
    )
    return (last or 0) + 1


def prepay_required() -> bool:
    """Ждёт ли заказ гостя оплаты, прежде чем уйти на кухню.

    Только формат «Стойка»: в зале за стол отвечает официант, и заявка
    ему нужна как раз до оплаты — иначе он не примет гостя вовсе.

    И только когда гостю есть чем заплатить: работает онлайн-оплата или
    подключена касса, на которую уходит заказ. Требовать предоплату без
    того и другого — это не принимать заказы совсем: каждый заказ через
    четверть часа отменялся бы сам.
    """
    from core.models import SiteSettings
    from payments.acquiring import online_payment_available
    from payments.providers import kassa_available

    site = SiteSettings.load()
    if site.service_mode != SiteSettings.ServiceMode.COUNTER or not site.prepay_required:
        return False
    return site.kassa == SiteSettings.Kassa.EVOTOR or (site.online_payment_on and online_payment_available()) or kassa_available()


@transaction.atomic
def start_order(order: Order) -> Order:
    """Пустить оплаченный заказ в работу: номер выдачи и путь на станции.

    Номер даём здесь, а не при создании: брошенные неоплаченные заказы
    иначе выедали бы номера, и бариста выкрикивал бы в окно 47-й при
    дюжине проданных за день.
    """
    if order.status != Order.Status.UNPAID:
        return order
    order.status = Order.Status.OPEN
    if order.daily_number is None:
        order.daily_number = next_daily_number()
    order.save(update_fields=["status", "daily_number"])
    return order


@transaction.atomic
def create_request(
    *, customer_name: str, items: list[dict], table: str = "", comment: str = "", client=None
) -> Order:
    """Заказ от гостя без авторизации.

    В транзакции, как и заказ официанта: строка позиции может не пройти
    проверку (стоп, чужая опция, недоступное блюдо), и без отката в базе
    оставался бы пустой заказ — он же занял бы номер выдачи и повис бы у
    официанта в заявках.

    В зале это заявка: официант подтверждает её на стол, который пришёл из
    QR-кода. На стойке подтверждать некому и стола нет — заказ сразу уходит
    в работу, а гость ждёт свой номер. Если на стойке включена предоплата,
    заказ сперва ждёт денег: бар не должен готовить тому, кто передумал по
    дороге.
    """
    from core.models import SiteSettings
    from payments.evotor_cloud_orders import reserve

    if not items:
        raise OrderError("Пустой заказ")

    site = SiteSettings.load()
    # Технический перерыв. Проверяем здесь, а не во вьюхе: это единственная
    # дверь, через которую заказ попадает в базу без сотрудника, — и она же
    # остаётся закрытой для гостя, у которого страница открыта со вчера.
    # Официанта перерыв не касается: он заводит заказ своим create_order.
    if site.ordering_paused:
        raise OrderError(site.ordering_pause_note or PAUSE_MESSAGE)

    counter = site.service_mode == SiteSettings.ServiceMode.COUNTER
    # На стойке с предоплатой заказ ждёт денег: ни номера, ни станций у
    # него пока нет (см. prepay_required и start_order).
    waits_payment = counter and prepay_required()
    if waits_payment:
        status = Order.Status.UNPAID
    elif counter:
        status = Order.Status.OPEN
    else:
        status = Order.Status.REQUESTED
    order = Order.objects.create(
        status=status,
        payment_timing=("before" if waits_payment else "after") if counter else "",
        client=client,
        customer_name=customer_name,
        table="" if counter else table,
        comment=comment,
        public_token=uuid.uuid4(),
        daily_number=None if waits_payment else next_daily_number(),
    )
    add_order_items(order, items)
    order.recalc_total()
    order.save(update_fields=["total"])
    reserve(order, site)
    return order
