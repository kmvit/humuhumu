from django.db import models

from .tenancy import TenantMixin, TenantModel, tenant_upload_to


class Organization(models.Model):
    """Заведение как сущность данных — будущий тенант.

    Пока в каждой базе ровно одна запись: продукт разворачивается по
    инстансу на точку. Смысл модели в том, чтобы связи и фильтрация были
    готовы заранее — см. core/tenancy.py.
    """

    name = models.CharField("Название", max_length=160)
    slug = models.SlugField("Код", max_length=60, unique=True)
    # По домену заведение и опознаётся в общей установке (см. middleware).
    # Пусто — для отдельной установки, где заведение одно и опознавать
    # нечего: там подойдёт любой домен из DJANGO_ALLOWED_HOSTS.
    domain = models.CharField(
        "Домен", max_length=200, blank=True, default="", db_index=True,
        help_text="Напр. moyokafe.padacha.ru — по нему гость попадает именно сюда",
    )
    client = models.ForeignKey(
        "billing.Client", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="organizations", verbose_name="Клиент",
        help_text="Заказчик. У сети точек он один на все",
    )
    license_key = models.CharField(
        "Ключ лицензии", max_length=64, blank=True, default="",
        help_text=(
            "Нужен только внешней установке — она спрашивает подписку по "
            "нему через /api/license/. Заведению этой установки не нужен"
        ),
    )
    is_active = models.BooleanField(
        "Активно", default=True,
        help_text="Выключенное заведение не отвечает по своему домену",
    )
    counter_stations_enabled = models.BooleanField(
        "Экраны кухни и бара на стойке", default=False,
        help_text="Разделяет приготовление по станциям при выдаче заказа по номеру.",
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    # Заполняет внешняя установка, когда приходит за лицензией: по ним
    # видно, жива ли точка и не отстала ли по версии.
    last_seen_at = models.DateTimeField("Выходила на связь", null=True, blank=True)
    last_version = models.CharField("Версия", max_length=40, blank=True, default="")

    class Meta:
        verbose_name = "Заведение"
        verbose_name_plural = "Заведения"
        constraints = [
            # Пустой домен допускаем у многих (отдельные установки),
            # непустой обязан быть уникальным — иначе непонятно, кому
            # принадлежит запрос.
            models.UniqueConstraint(
                fields=["domain"],
                condition=~models.Q(domain=""),
                name="unique_organization_domain",
            ),
        ]

    def __str__(self):
        return self.name

    @staticmethod
    def normalize_host(host: str) -> str:
        """Хост запроса → вид, в котором домен хранится у заведения."""
        host = (host or "").split(":")[0].strip().lower().rstrip(".")
        return host[4:] if host.startswith("www.") else host


class SiteSettings(TenantMixin):
    """Настройки сайта — одна запись (singleton). Редактируется в админке."""

    class Theme(models.TextChoices):
        NEUTRAL = "neutral", "Нейтраль"
        WARM = "warm", "Тёплая"
        STRICT = "strict", "Строгая"
        ISLAND = "island", "Островная"
        PADACHA = "padacha", "Падача"

    name = models.CharField("Название", max_length=120, default="Кафе")
    tagline = models.CharField("Слоган", max_length=200, blank=True)
    app_short_name = models.CharField(
        "Короткое имя приложения", max_length=12, blank=True,
        help_text="Подпись под иконкой на телефоне. Пусто — обрежется из названия",
    )
    logo = models.ImageField(
        "Логотип", upload_to=tenant_upload_to("site"), null=True, blank=True,
        max_length=200
    )

    phone = models.CharField("Телефон", max_length=30, blank=True)
    email = models.EmailField("Email", blank=True)
    address = models.CharField("Адрес", max_length=255, blank=True)
    working_hours = models.CharField("Часы работы", max_length=120, blank=True)

    instagram = models.CharField("Instagram", max_length=200, blank=True)
    telegram = models.CharField("Telegram", max_length=200, blank=True)
    about = models.TextField("О нас", blank=True)

    theme = models.CharField(
        "Тема оформления",
        max_length=20,
        choices=Theme.choices,
        default=Theme.NEUTRAL,
    )

    class Plan(models.TextChoices):
        COUNTER = "counter", "Стойка"
        HALL = "hall", "Зал"

    # Тариф — то, что продаёт лэндинг «Падачи». Ступеней две, и делит их не
    # набор функций, а формат заведения: «Стойка» дешевле, потому что точка
    # без зала меньше, а не потому, что ей чего-то не дают. Единственная
    # разница в возможностях — экраны кухни и бара: у стойки один человек
    # собирает заказ целиком, делить его между станциями не по чему.
    # Что входит в тариф — один словарь в core/plans.py.
    plan = models.CharField(
        "Тариф",
        max_length=8,
        choices=Plan.choices,
        default=Plan.COUNTER,
        help_text=(
            "«Стойка» — точка без зала; «Зал» — с посадкой и официантами. "
            "Функционал полный на обоих, кроме экранов кухни и бара."
        ),
    )

    class ServiceMode(models.TextChoices):
        HALL = "hall", "Зал с официантами"
        COUNTER = "counter", "Стойка / окно выдачи"

    # Формат едет за тарифом: цена зависит от него, поэтому выбирать его
    # заведение не может — ни в панели, ни запросом в API. Ставит подписка
    # (billing.Subscription.save) или сверка лицензии, оба через
    # core.plans.mode_for_plan.
    service_mode = models.CharField(
        "Формат обслуживания",
        max_length=16,
        choices=ServiceMode.choices,
        default=ServiceMode.HALL,
        help_text=(
            "«Стойка» — для точек без зала: гость заказывает по QR, забирает "
            "по номеру. Столов и официанта нет, заказ сразу уходит в работу. "
            "Меняется вместе с тарифом."
        ),
    )
    dark_by_default = models.BooleanField(
        "Тёмная тема по умолчанию", default=False,
        help_text="Какой режим видит гость, пока сам не переключил",
    )
    accent_color = models.CharField(
        "Акцентный цвет",
        max_length=7,
        blank=True,
        default="",
        help_text="HEX вида #1f58a6; пусто — фирменный цвет темы",
    )

    # ── Реквизиты продавца ────────────────────────────────────────────────
    # Подставляются в оферту, политику, страницу оплаты и контакты.
    # Раньше лежали в коде фронта (legal.ts) — из-за этого продукт нельзя
    # было поставить другому заведению без правки исходников.
    merchant_type = models.CharField(
        "Форма", max_length=120, blank=True,
        help_text="Напр. «Индивидуальный предприниматель» или «ООО»",
    )
    merchant_name = models.CharField("Полное наименование", max_length=255, blank=True)
    merchant_short = models.CharField("Краткое наименование", max_length=120, blank=True)
    merchant_address = models.CharField("Юридический адрес", max_length=255, blank=True)
    merchant_inn = models.CharField("ИНН", max_length=20, blank=True)
    merchant_ogrn = models.CharField("ОГРН / ОГРНИП", max_length=20, blank=True)
    merchant_account = models.CharField("Расчётный счёт", max_length=34, blank=True)
    merchant_bank = models.CharField("Банк", max_length=160, blank=True)
    merchant_bank_inn = models.CharField("ИНН банка", max_length=20, blank=True)
    merchant_bik = models.CharField("БИК", max_length=12, blank=True)
    merchant_corr_account = models.CharField("Корр. счёт", max_length=34, blank=True)
    merchant_bank_address = models.CharField("Адрес банка", max_length=255, blank=True)
    acquirer = models.CharField(
        "Эквайер", max_length=160, blank=True,
        help_text="Кто принимает онлайн-оплату, напр. «АО «ТБанк» (Т-Касса)»",
    )

    class Acquiring(models.TextChoices):
        NONE = "none", "Нет онлайн-оплаты"
        TBANK = "tbank", "Т-Банк (Т-Касса)"
        SBER = "sber", "Сбербанк (в т.ч. через Эвотор)"
        YOOKASSA = "yookassa", "ЮKassa"

    # Выбор эквайринга — настройка заведения, а не сборки: у разных кафе
    # разные договоры. Ключи и пароли живут ТОЛЬКО в переменных окружения
    # (см. payments/acquiring.py): GET /api/site/ отдаётся без авторизации,
    # и секрету в этой модели не место.
    acquiring = models.CharField(
        "Интернет-эквайринг",
        max_length=16,
        choices=Acquiring.choices,
        default=Acquiring.NONE,
        help_text=(
            "Кто принимает оплату картой онлайн. Доступы задаются "
            "переменными окружения на сервере заведения, не здесь."
        ),
    )
    # Выключатель приёма оплаты картой. Отдельно от выбора банка: банк с
    # ключами настраивают один раз, а закрыть онлайн-оплату может
    # понадобиться в любой момент — банк лёг, день только за наличные.
    # Включить оплату, когда доступов нет, он не позволяет: см.
    # SiteSettingsSerializer.get_online_payment.
    online_payment_on = models.BooleanField(
        "Принимать оплату картой онлайн", default=True,
        help_text=(
            "Быстрый выключатель для гостевой кнопки «Оплатить картой». "
            "Работает, только если банк подключён и заданы его доступы."
        ),
    )
    class Kassa(models.TextChoices):
        NONE = "none", "Нет — оплату отмечает сотрудник"
        AQSI = "aqsi", "aQsi (смарт-касса Т-Банка)"
        EVOTOR = "evotor_cloud", "Эвотор"

    # Касса заведения, на которую уходит заказ «Оплатить на кассе». Отдельно
    # от эквайринга: онлайн-оплата и касса у окна — разные договоры и
    # разные устройства, заведение может иметь одно без другого. Ключ
    # кассы, как и ключи банков, лежит в payments.AcquiringCredentials.
    kassa = models.CharField(
        "Касса", max_length=16, choices=Kassa.choices, default=Kassa.NONE,
        help_text="Куда уходит заказ, когда гость выбирает «Оплатить на кассе».",
    )
    # Предоплата на стойке. У окна выдачи никто не отвечает за гостя,
    # который назаказывал и не пришёл: бар успел всё приготовить, и это
    # чистый убыток. В зале иначе — там за стол отвечает официант,
    # поэтому настройка действует только в формате «Стойка».
    prepay_required = models.BooleanField(
        "Готовить только после оплаты", default=True,
        help_text=(
            "Формат «Стойка»: заказ гостя ждёт оплаты и не уходит на кухню, "
            "пока не оплачен. Работает, только если включена оплата картой — "
            "иначе гостю нечем платить, и заказ принимается как раньше."
        ),
    )
    legal_updated = models.CharField(
        "Дата редакции документов", max_length=60, blank=True,
        help_text="Как показывать на юр. страницах, напр. «3 августа 2026 г.»",
    )

    # ── Код на удаление позиций в работе ────────────────────────────────
    # Новую (ещё не взятую кухней/баром) позицию официант убирает свободно.
    # Позицию, которую станция уже готовит, — только менеджер/владелец,
    # назвав этот код. Пусто — удаление таких позиций запрещено всем.
    item_remove_code = models.CharField(
        "Код на удаление позиций в работе", max_length=20, blank=True,
        help_text=(
            "Официант должен назвать этот код, чтобы убрать позицию, которую "
            "кухня/бар уже готовят. Новые позиции убираются без кода. Пусто — "
            "убрать позицию в работе не может никто (кроме админа)."
        ),
    )

    # ── Технический перерыв ─────────────────────────────────────────────
    # Выключатель гостевого заказа: кофемашина встала, кухня не успевает,
    # закрылись раньше. Меню при этом видно — гость должен понимать, куда
    # попал, и прочитать причину, а не упереться в пустую страницу.
    # Персонала не касается: официант оформляет заказ как обычно, а уже
    # принятый заказ гость дооплачивает и отслеживает.
    ordering_paused = models.BooleanField(
        "Технический перерыв", default=False,
        help_text="Гость видит меню, но отправить заказ не может",
    )
    ordering_pause_note = models.CharField(
        "Что показать гостю", max_length=200, blank=True,
        help_text=(
            "Напр. «Кофемашина на профилактике, ждём к 14:00». "
            "Пусто — гость увидит просто «Технический перерыв»"
        ),
    )

    # ── Бонусная программа ──────────────────────────────────────────────
    # 1 бонус = 1 ₽. Списывать бонусы может официант на закрытии счёта и/или
    # сам гость в приложении — сценарии включаются независимо: в зале удобен
    # первый, на стойке с QR-заказом — второй.
    bonus_enabled = models.BooleanField(
        "Бонусная программа включена", default=False,
        help_text="Начисление и списание бонусов. 1 бонус = 1 ₽",
    )
    bonus_welcome = models.PositiveIntegerField(
        "Приветственные бонусы", default=200,
        help_text="Начисляются один раз при регистрации в программе",
    )
    bonus_earn_percent = models.DecimalField(
        "Начисление с покупки, %", max_digits=5, decimal_places=2, default=5,
        help_text="Процент от оплаченной деньгами суммы чека",
    )
    bonus_redeem_waiter = models.BooleanField(
        "Персонал списывает бонусы", default=True,
        help_text="Официант или бариста находит гостя по телефону и списывает",
    )
    bonus_redeem_guest = models.BooleanField(
        "Гость списывает сам", default=False,
        help_text="Гость применяет бонусы к своему заказу в приложении",
    )

    class Meta:
        verbose_name = "Настройки сайта"
        verbose_name_plural = "Настройки сайта"
        constraints = [
            # одна запись настроек на заведение
            models.UniqueConstraint(
                fields=["organization"], name="unique_sitesettings_per_org"
            ),
        ]

    def __str__(self):
        return self.name

    @classmethod
    def load(cls):
        """Настройки текущего заведения; заводятся при первом обращении.

        Раньше здесь была одна запись на базу (pk=1). В общей установке
        заведений много, и у каждого свои настройки — поэтому запись
        ищется по заведению, а не по единице.
        """
        from core.tenancy import current_organization

        obj, _ = cls.objects.get_or_create(organization=current_organization())
        return obj


class LicenseState(TenantMixin):
    """Кэш последнего ответа пульта «Падачи» — одна запись (singleton).

    Пульт присылает факты (тариф, «оплачено до», грейс), а лестницу
    статусов инстанс считает сам от текущей даты (core/license.py):
    закэшированный статус протух бы между суточными сверками. Кэш нужен,
    чтобы недоступность пульта не останавливала кафе — см. фейл-опен
    в effective_status().
    """

    plan = models.CharField("Тариф из лицензии", max_length=8, blank=True)
    paid_until = models.DateField("Оплачено до", null=True, blank=True)
    # Своя точка «Падачи»: подписка не тарифицируется, блокировать нельзя.
    # Отдельный признак, а не фиктивная дата: иначе панель владельца
    # показывает «оплачено до» год вперёд, а в пульте стоит другое.
    internal = models.BooleanField("Своя точка", default=False)
    grace_days = models.PositiveSmallIntegerField("Грейс, дней", default=7)
    issued_at = models.DateTimeField("Ответ выдан", null=True, blank=True)
    checked_at = models.DateTimeField("Последняя сверка", null=True, blank=True)
    last_error = models.TextField("Последняя ошибка", blank=True)

    class Meta:
        verbose_name = "Лицензия"
        verbose_name_plural = "Лицензия"
        constraints = [
            # одна запись настроек на заведение
            models.UniqueConstraint(
                fields=["organization"], name="unique_licensestate_per_org"
            ),
        ]

    def __str__(self):
        return f"Лицензия: {self.plan or '—'} до {self.paid_until or '—'}"

    @classmethod
    def load(cls):
        """Настройки текущего заведения; заводятся при первом обращении.

        Раньше здесь была одна запись на базу (pk=1). В общей установке
        заведений много, и у каждого свои настройки — поэтому запись
        ищется по заведению, а не по единице.
        """
        from core.tenancy import current_organization

        obj, _ = cls.objects.get_or_create(organization=current_organization())
        return obj


class TabletBinding(TenantModel):
    """Последняя запись точки определяет привязку. Пустой ключ означает отзыв."""

    generation = models.PositiveBigIntegerField()
    public_key = models.CharField(max_length=160, blank=True)
    actor_id = models.PositiveBigIntegerField()
    action = models.CharField(max_length=12)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["organization", "generation"], name="tablet_org_generation")
        ]


class Workplace(TenantModel):
    class Purpose(models.TextChoices):
        ORDERS = "orders", "Заказы и расчёт"
        KITCHEN = "kitchen", "Кухня"
        BAR = "bar", "Бар"

    name = models.CharField(max_length=60)
    purpose = models.CharField(max_length=8, choices=Purpose.choices)
    invite_digest = models.CharField(max_length=64, null=True, unique=True)
    invite_expires_at = models.DateTimeField(null=True)
    public_key = models.CharField(max_length=160, null=True)
    paired_at = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["organization", "public_key"],
                                    condition=models.Q(public_key__isnull=False, revoked_at__isnull=True),
                                    name="one_active_workplace_per_tablet"),
        ]
