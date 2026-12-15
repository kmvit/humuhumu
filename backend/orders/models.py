import uuid
from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models

from core.tenancy import TenantModel

from catalog.models import Category


class Table(TenantModel):
    """Стол зала. Реестр столов; в заказе стол хранится строкой (name)."""

    name = models.CharField("Название / номер", max_length=32)
    sort_order = models.PositiveIntegerField("Порядок", default=0)
    is_active = models.BooleanField("Активен", default=True)

    class Meta:
        verbose_name = "Стол"
        verbose_name_plural = "Столы"
        ordering = ["sort_order", "name"]
        # Уникально внутри заведения, а не на всю базу:
        # у каждого кафе своё, и совпадения — норма.
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"], name="uniq_table_per_org"
            ),
        ]

    def __str__(self):
        return self.name


class Order(TenantModel):
    """Заказ. Создаёт официант, готовит повар, оплату фиксирует кассир-бармен."""

    class Status(models.TextChoices):
        REQUESTED = "requested", "Ждёт официанта"
        # Стойка с предоплатой: заказ принят, но на кухню не ушёл. До
        # оплаты у него нет даже номера выдачи — брошенные заказы иначе
        # выедали бы номера, и в окно выкрикивали бы 47-й при дюжине
        # проданных.
        UNPAID = "unpaid", "Ждёт оплаты"
        OPEN = "open", "Открыт"
        AWAITING = "awaiting", "К оплате"  # отправлен на терминал, ждём результат
        PAID = "paid", "Закрыт"
        # Деньги вернули гостю. Отдельно от «отменён»: отмена — это заказ,
        # которого не было, а возврат — был и продан, просто потом
        # отменён. Выручка дня продажи остаётся, а возврат вычитается
        # тем днём, когда его сделали (shifts/services.day_revenue).
        REFUNDED = "refunded", "Возврат"
        CANCELLED = "cancelled", "Отменён"
        MERGED = "merged", "Включён в другой счёт"
        DELIVERY_DEMO = "delivery_demo", "Доставка (симуляция)"

    class PayMethod(models.TextChoices):
        CASH = "cash", "Наличные"
        CARD = "card", "Карта"

    class StationStatus(models.TextChoices):
        NEW = "new", "Новый"
        IN_PROGRESS = "in_progress", "В процессе"
        READY = "ready", "Готов"

    client = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="orders",
        verbose_name="Клиент",
    )
    waiter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="waiter_orders",
        verbose_name="Официант",
    )
    # Кто именно выполнил заказ. Отдельно от waiter: на точке один
    # планшет и один общий вход, под которым работает вся смена, — по
    # учётной записи не понять, кто из двух барист сделал этот кофе.
    # Поле необязательное: не выбрали — заказ просто не попадёт в личный
    # счёт, ничего не ломается.
    performer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="performed_orders",
        verbose_name="Выполнил",
    )
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="closed_orders",
        verbose_name="Закрыл счёт",
    )
    table = models.CharField("Стол", max_length=32, blank=True)
    # Номер для выдачи: сквозной id уже четырёхзначный, его не выкрикнешь
    # в окно. Считается при создании и обнуляется каждый день.
    daily_number = models.PositiveIntegerField("Номер за день", null=True, blank=True)
    comment = models.CharField(
        "Комментарий официанта", max_length=300, blank=True,
        help_text="Пожелания к заказу: «без лука», «аллергия», «стол у окна» и т.п.",
    )
    status = models.CharField(
        "Статус", max_length=16, choices=Status.choices, default=Status.OPEN
    )
    # клиентская заявка без авторизации: имя и токен для отслеживания статуса
    customer_name = models.CharField("Имя клиента", max_length=120, blank=True)
    public_token = models.UUIDField(
        "Токен отслеживания", null=True, blank=True, unique=True, editable=False
    )
    # Когда деньги получены. Отдельно от статуса: при предоплате заказ
    # оплачен задолго до того, как его выдали и закрыли, и одним полем
    # status эти два события не различить — а закрытие пишет выручку.
    # Empty for legacy orders: their existing payment lifecycle is preserved.
    payment_timing = models.CharField(
        "Порядок оплаты", max_length=6, blank=True, default="", db_default="",
        choices=[("before", "До приготовления"), ("after", "После приготовления")],
    )
    paid_at = models.DateTimeField("Оплачен", null=True, blank=True)
    refunded_at = models.DateTimeField("Деньги возвращены", null=True, blank=True)
    pay_method = models.CharField(
        "Способ оплаты", max_length=16, choices=PayMethod.choices,
        blank=True, default=PayMethod.CASH,
    )
    total = models.DecimalField("Сумма", max_digits=12, decimal_places=2, default=0)
    # Скидка бонусами учитывается отдельно. total содержит полную сумму до скидки.
    bonus_spent = models.DecimalField(
        "Списано бонусами", max_digits=12, decimal_places=2, default=0
    )
    # Куда банк пришлёт гостю чек онлайн-оплаты (54-ФЗ): телефон «79…» или
    # почта. Без контакта банк с подключённой онлайн-кассой платёж не
    # примет. Запоминаем, чтобы при повторной попытке не спрашивать снова.
    receipt_contact = models.CharField(
        "Контакт для чека", max_length=120, blank=True, default=""
    )
    # номер/признак фискального чека (заполняется при оплате через кассу-терминал)
    fiscal_receipt = models.CharField("Фискальный чек", max_length=64, blank=True, default="")
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    # учёт времени по этапам техпроцесса (проставляются при смене статуса станции)
    food_started_at = models.DateTimeField("Кухня взяла", null=True, blank=True)
    food_ready_at = models.DateTimeField("Кухня готова", null=True, blank=True)
    drinks_started_at = models.DateTimeField("Бар взял", null=True, blank=True)
    drinks_ready_at = models.DateTimeField("Бар готов", null=True, blank=True)
    # официант отнёс готовое гостю (отдельно по кухне и бару)
    food_served_at = models.DateTimeField("Еда подана", null=True, blank=True)
    drinks_served_at = models.DateTimeField("Напитки поданы", null=True, blank=True)
    closed_at = models.DateTimeField("Закрыт", null=True, blank=True)

    merged_into = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True,
        related_name="merged_orders", editable=False, verbose_name="Включён в счёт",
    )
    tablet_request_id = models.UUIDField(null=True, editable=False)

    class Meta:
        verbose_name = "Заказ"
        verbose_name_plural = "Заказы"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "waiter", "tablet_request_id"],
                condition=models.Q(tablet_request_id__isnull=False),
                name="unique_tablet_order_request",
            )
        ]

    def __str__(self):
        return f"Заказ №{self.pk}"

    @property
    def delivery_charge(self):
        fulfillment = getattr(self, "fulfillment", None)
        if fulfillment and self.status != self.Status.DELIVERY_DEMO:
            return fulfillment.delivery_fee
        return Decimal("0")

    def recalc_total(self):
        """Пересчитать сумму по позициям."""
        self.total = sum((item.subtotal for item in self.items.all()), start=self.delivery_charge)
        return self.total

    @property
    def payable(self):
        """Сколько гость платит деньгами: чек за вычетом списанных бонусов."""
        return max(self.total - self.bonus_spent, 0)

    @staticmethod
    def aggregate_status(statuses):
        """Агрегат статуса станции из статусов её позиций."""
        statuses = list(statuses)
        if not statuses:
            return None
        if all(s == Order.StationStatus.READY for s in statuses):
            return Order.StationStatus.READY
        if any(s != Order.StationStatus.NEW for s in statuses):
            return Order.StationStatus.IN_PROGRESS
        return Order.StationStatus.NEW

    def _station_items(self, station):
        return [i for i in self.items.all() if i.station == station]

    @property
    def has_food(self) -> bool:
        return bool(self._station_items(Category.Station.KITCHEN))

    @property
    def has_drinks(self) -> bool:
        return bool(self._station_items(Category.Station.BAR))

    @property
    def food_status(self):
        agg = self.aggregate_status(i.status for i in self._station_items(Category.Station.KITCHEN))
        return agg or self.StationStatus.NEW

    @property
    def drinks_status(self):
        agg = self.aggregate_status(i.status for i in self._station_items(Category.Station.BAR))
        return agg or self.StationStatus.NEW

    @property
    def is_ready(self) -> bool:
        """Заказ готов, когда все его позиции готовы."""
        items = list(self.items.all())
        return bool(items) and all(i.status == self.StationStatus.READY for i in items)


class FulfillmentSettings(TenantModel):
    """Настройки заказов с собой для одного заведения."""

    pickup_enabled = models.BooleanField("Самовывоз включён", default=False)
    delivery_enabled = models.BooleanField("Доставка включена", default=False)
    delivery_paused = models.BooleanField("Доставка на паузе", default=False)
    yandex_credentials = models.TextField(blank=True, default="", editable=False)
    delivery_address_prefixes = models.TextField("Адреса зоны доставки", blank=True, default="", max_length=4000)
    delivery_fee = models.DecimalField(
        "Стоимость доставки", max_digits=12, decimal_places=2, default=0,
        validators=[MinValueValidator(Decimal("0"))],
    )
    delivery_minimum = models.DecimalField(
        "Минимальная сумма для доставки", max_digits=12, decimal_places=2,
        default=0, validators=[MinValueValidator(Decimal("0"))],
    )
    pickup_minutes = models.PositiveSmallIntegerField(
        "До готовности самовывоза, мин", default=20, validators=[MinValueValidator(1)],
    )
    delivery_minutes = models.PositiveSmallIntegerField(
        "До получения доставки, мин", default=60, validators=[MinValueValidator(1)],
    )
    ordering_opens_at = models.TimeField("Начало приёма заказов", null=True, blank=True)
    ordering_closes_at = models.TimeField("Конец приёма заказов", null=True, blank=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["organization"], name="unique_fulfillment_settings_per_org",
            ),
        ]


class OrderFulfillment(TenantModel):
    """Условия получения внешнего заказа, зафиксированные при оформлении."""

    class Method(models.TextChoices):
        PICKUP = "pickup", "Самовывоз"
        DELIVERY = "delivery", "Доставка"

    class Status(models.TextChoices):
        PENDING = "pending", "Ожидает выполнения"
        READY = "ready", "Готов к выдаче"
        IN_TRANSIT = "in_transit", "В пути"
        COMPLETED = "completed", "Получен"

    order = models.OneToOneField(
        Order, on_delete=models.CASCADE, related_name="fulfillment", verbose_name="Заказ",
    )
    method = models.CharField("Способ получения", max_length=8, choices=Method.choices)
    status = models.CharField(
        "Статус получения", max_length=12, choices=Status.choices, default=Status.PENDING,
    )
    checkout_id = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    contact_phone = models.CharField("Телефон для связи", max_length=20)
    delivery_address = models.CharField("Адрес доставки", max_length=255, blank=True)
    delivery_note = models.CharField("Детали для курьера", max_length=300, blank=True)
    delivery_fee = models.DecimalField(
        "Стоимость доставки", max_digits=12, decimal_places=2, default=0,
        validators=[MinValueValidator(Decimal("0"))],
    )
    promised_at = models.DateTimeField("Обещанное время получения")
    completed_at = models.DateTimeField("Время получения", null=True, blank=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.CheckConstraint(
                check=(
                    models.Q(method="delivery", delivery_fee__gte=0)
                    & ~models.Q(delivery_address="")
                ) | (
                    models.Q(method="pickup", delivery_address="", delivery_note="", delivery_fee=0)
                    & ~models.Q(status="in_transit")
                ),
                name="order_fulfillment_matches_method",
            ),
            models.CheckConstraint(
                check=(
                    models.Q(status="completed", completed_at__isnull=False)
                    | (~models.Q(status="completed") & models.Q(completed_at__isnull=True))
                ),
                name="order_fulfillment_completion_matches_status",
            ),
        ]


class YandexDispatch(TenantModel):
    """Текущая заявка курьеру по оплаченному заказу."""

    fulfillment = models.OneToOneField(OrderFulfillment, on_delete=models.CASCADE, related_name="yandex_dispatch")
    request_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    claim_id = models.CharField(max_length=64, blank=True, default="")
    provider_status = models.CharField(max_length=64, blank=True, default="")
    checked_at = models.DateTimeField(null=True, blank=True)



class CourierDemoClaim(TenantModel):
    """Локальная заявка для проверки курьерского сценария."""

    class PaymentStatus(models.TextChoices):
        PENDING = "pending", "Ожидает оплаты"
        DECLINED = "declined", "Оплата отклонена"
        PAID = "paid", "Оплачен"
        REFUNDED = "refunded", "Возврат выполнен"

    request_id = models.UUIDField(default=uuid.uuid4, editable=False)
    guest_token = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    order = models.OneToOneField(
        Order, on_delete=models.CASCADE, related_name="courier_demo_claim", null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=40)
    scenario = models.CharField(max_length=18)
    history = models.JSONField(default=list)
    final_price = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    next_transition_at = models.DateTimeField(null=True, blank=True)
    payment_status = models.CharField(max_length=8, choices=PaymentStatus.choices, blank=True, default="")

    class Meta(TenantModel.Meta):
        indexes = [models.Index(fields=["organization", "-created_at"])]
        constraints = [
            models.UniqueConstraint(fields=["organization", "request_id"], name="unique_courier_demo_request"),
        ]


class TabletOrderAddition(TenantModel):
    order = models.ForeignKey(Order, on_delete=models.CASCADE)
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    request_id = models.UUIDField()

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["order", "employee", "request_id"],
                                    name="unique_tablet_order_addition")
        ]


class PaymentRequest(TenantModel):
    order = models.OneToOneField(Order, on_delete=models.CASCADE, related_name="payment_request")
    request_id = models.UUIDField(default=uuid.uuid4, unique=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    snapshot = models.CharField(max_length=64)
    payment = models.ForeignKey("payments.Payment", on_delete=models.PROTECT, null=True, blank=True)
    requested_at = models.DateTimeField(auto_now=True)


class OrderItem(TenantModel):
    """Позиция заказа. Цена фиксируется на момент покупки."""

    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="items", verbose_name="Заказ"
    )
    # Продаётся вариант товара — у объёмов своя цена и своя тех карта.
    # PROTECT: на проданный вариант ссылается история, удалять его нельзя.
    variant = models.ForeignKey(
        "catalog.ProductVariant", on_delete=models.PROTECT, verbose_name="Вариант"
    )
    quantity = models.PositiveIntegerField("Количество", default=1)
    unit_price = models.DecimalField("Цена за единицу", max_digits=10, decimal_places=2)
    status = models.CharField(
        "Статус", max_length=12,
        choices=Order.StationStatus.choices, default=Order.StationStatus.NEW,
    )
    # номер гостя для раздельного счёта; пусто = общий заказ
    guest = models.PositiveSmallIntegerField("Гость", null=True, blank=True)
    served_at = models.DateTimeField("Подано", null=True, blank=True, editable=False)
    # До округления: 3 знака количества × 6 знаков закупочной цены.
    portion_cost = models.DecimalField(
        "Себестоимость порции", max_digits=28, decimal_places=9, null=True, editable=False,
    )
    cost_source = models.CharField(
        "Источник себестоимости", max_length=10, null=True, editable=False,
        choices=[("fixed", "Зафиксирована"), ("estimated", "Восстановлена"), ("missing", "Нет данных")],
    )
    # Количества на порцию после применения опций. Старые продажи
    # не имеют снимка, для них остаётся прежний расчёт по техкарте.
    stock_recipe = models.JSONField("Состав порции", null=True, editable=False)
    # Когда по тех карте блюда списали ингредиенты со склада. Проставляется
    # один раз — при первом переводе позиции в «готово» (см. inventory.services).
    stock_written_off_at = models.DateTimeField(
        "Склад списан", null=True, blank=True, editable=False
    )

    class Meta:
        verbose_name = "Позиция заказа"
        verbose_name_plural = "Позиции заказа"
        # стабильный порядок по добавлению — иначе после правки количества
        # строка «переезжает» в выборке БД и позиции прыгают в интерфейсе
        ordering = ["id"]

    @property
    def subtotal(self):
        # None-safe: у незаполненной позиции (пустая форма-шаблон в админке)
        # unit_price ещё не задан — считаем сумму нулём, а не падаем.
        return ((self.unit_price or 0) + self.modifiers_total) * (self.quantity or 0)

    @property
    def modifiers_total(self):
        """Надбавка выбранных опций за одну порцию (может быть и минусом)."""
        return sum((m.price_delta for m in self.modifiers.all()), start=Decimal("0"))

    @property
    def station(self):
        """Куда идёт позиция — определяется станцией её категории."""
        return self.variant.product.category.station

    @property
    def display_name(self) -> str:
        """Название для чека и досок: «Кис-кис 0,33 л»."""
        return self.variant.full_name

    @property
    def options_text(self) -> str:
        """Выбранные опции строкой: «овсяное, без сиропа» — для кухни и чека."""
        return ", ".join(m.name for m in self.modifiers.all())

    def __str__(self):
        return f"{self.variant} × {self.quantity}"

class OrderItemCancellation(TenantModel):
    """Снимок отменённой позиции для истории, включая выбранные опции и цену."""

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="item_cancellations")
    product_name = models.TextField()
    options_text = models.TextField(blank=True)
    quantity = models.PositiveIntegerField()
    subtotal = models.DecimalField(max_digits=12, decimal_places=2)
    cancelled_by = models.CharField(max_length=255)
    cancelled_at = models.DateTimeField(db_index=True)


class OrderItemModifier(TenantModel):
    """Выбранная опция в позиции заказа — снимком.

    Название и надбавку копируем, как unit_price у самой позиции: через
    полгода опция может подорожать или называться иначе, а чек обязан
    остаться тем, что гость видел на кассе.
    """

    order_item = models.ForeignKey(
        OrderItem,
        on_delete=models.CASCADE,
        related_name="modifiers",
        verbose_name="Позиция",
    )
    # PROTECT: по опции считается списание склада, ссылку рвать нельзя
    modifier = models.ForeignKey(
        "catalog.Modifier", on_delete=models.PROTECT, verbose_name="Опция"
    )
    name = models.CharField("Название", max_length=100)
    price_delta = models.DecimalField("Надбавка, ₽", max_digits=10, decimal_places=2)
    # Надбавка за допродажу — тоже снимком: владелец меняет её хоть каждый
    # день, а продажа оплачивается по сумме, действовавшей, когда гость
    # выбрал опцию.
    upsell_bonus = models.DecimalField(
        "За допродажу, ₽", max_digits=10, decimal_places=2, default=0
    )

    class Meta:
        verbose_name = "Опция позиции"
        verbose_name_plural = "Опции позиций"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["order_item", "modifier"], name="uniq_modifier_per_order_item"
            )
        ]

    def __str__(self):
        return self.name



class HallPlan(TenantModel):
    revision = models.PositiveIntegerField(default=0)
    draft = models.JSONField(default=list)
    published = models.JSONField(default=list)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["organization"], name="one_hall_plan_per_venue"),
        ]


class TrainingDelivery(TenantModel):
    """Учебная очередь: отдельна от заказов, платежей и заявок перевозчика."""

    request_id = models.UUIDField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    state = models.CharField(max_length=16, default="new")
    items = models.JSONField()
    total = models.DecimalField(max_digits=14, decimal_places=2)
