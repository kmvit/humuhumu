"""Финансы: факты выплат персоналу.

Начисления считают смены (shifts/services.py) — здесь только то, чего там
нет: кому и сколько уже отдали. Выплат за месяц может быть несколько
(аванс и окончательный расчёт), поэтому это журнал, а не одна отметка.
"""
from decimal import Decimal

from django.conf import settings
from django.db import models

from core.tenancy import TenantModel


class PayrollPayout(TenantModel):
    """Выплата работнику за месяц. Начисление не хранится — оно считается
    из смен, иначе цифры разъедутся при правке состава смены задним числом."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="payouts",
        verbose_name="Работник",
    )
    period = models.DateField(
        "Месяц", help_text="Первое число месяца, за который платим",
    )
    amount = models.DecimalField(
        "Сумма", max_digits=10, decimal_places=2, default=Decimal("0"),
    )
    paid_on = models.DateField("Дата выплаты")
    account = models.CharField("Счёт выплаты", max_length=100, blank=True, db_default="")
    comment = models.CharField("Комментарий", max_length=200, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="payouts_created",
        verbose_name="Кто отметил",
    )
    created_at = models.DateTimeField("Создана", auto_now_add=True)

    class Meta:
        verbose_name = "Выплата"
        verbose_name_plural = "Выплаты"
        ordering = ("-paid_on", "-id")
        indexes = [models.Index(fields=["period", "user"])]

    def __str__(self):
        return f"{self.user} · {self.period:%m.%Y} · {self.amount} ₽"


class ExpenseCategory(TenantModel):
    """Статья расходов: аренда, коммуналка, реклама и т. п.

    Справочник, а не enum: у каждого заведения свой набор статей.
    """

    name = models.CharField("Название", max_length=80)
    sort_order = models.PositiveIntegerField("Порядок", default=0)
    is_active = models.BooleanField("Активна", default=True)
    parent = models.ForeignKey(
        "self", on_delete=models.RESTRICT, null=True, blank=True,
        related_name="children", verbose_name="Основная статья",
    )
    monthly_limit = models.DecimalField(
        "Лимит на месяц", max_digits=12, decimal_places=2, null=True, blank=True,
    )
    is_tax = models.BooleanField("Налоги и взносы", default=False, db_default=False)

    class Meta:
        verbose_name = "Статья расходов"
        verbose_name_plural = "Статьи расходов"
        ordering = ("sort_order", "name")
        # Уникально внутри заведения, а не на всю базу:
        # у каждого кафе своё, и совпадения — норма.
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"], name="uniq_expense_category_per_org"
            ),
        ]

    def __str__(self):
        return self.name


class ExpenseTerms(TenantModel):
    class Kind(models.TextChoices):
        FIXED = "fixed", "Постоянный"
        VARIABLE = "variable", "Переменный"
        UNKNOWN = "unknown", "Не указан"

    kind = models.CharField("Тип расхода", max_length=10, choices=Kind.choices,
                            default=Kind.UNKNOWN, db_default="unknown")
    counterparty = models.CharField("Контрагент", max_length=150, blank=True, db_default="")
    account = models.CharField("Счёт", max_length=100, blank=True, db_default="")

    class Meta(TenantModel.Meta):
        abstract = True


class ExpenseRule(ExpenseTerms):
    class Frequency(models.TextChoices):
        WEEK = "week", "Каждую неделю"
        MONTH = "month", "Каждый месяц"
        YEAR = "year", "Каждый год"

    category = models.ForeignKey(ExpenseCategory, on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    comment = models.CharField(max_length=200, blank=True)
    frequency = models.CharField(max_length=8, choices=Frequency.choices)
    start = models.DateField()
    next_date = models.DateField(null=True, db_index=True)  # NULL после остановки


class Expense(ExpenseTerms):
    """Прочий расход заведения — всё, что не зарплата и не закуп продуктов.

    Зарплата считается из смен, закуп — из приходов на склад; здесь аренда,
    коммуналка, налоги, реклама и прочее, без чего не сойдётся прибыль.
    """

    date = models.DateField("Дата")
    planned = models.BooleanField("Запланирован", default=False, db_default=False)
    paid_on = models.DateField("Дата оплаты", null=True, blank=True)
    rule = models.ForeignKey(ExpenseRule, on_delete=models.PROTECT, null=True, editable=False)
    scheduled_for = models.DateField(null=True, editable=False)
    category = models.ForeignKey(
        ExpenseCategory,
        on_delete=models.PROTECT,
        related_name="expenses",
        verbose_name="Статья",
    )
    amount = models.DecimalField(
        "Сумма", max_digits=12, decimal_places=2, default=Decimal("0"),
    )
    comment = models.CharField("Комментарий", max_length=200, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="expenses_created",
        verbose_name="Кто внёс",
    )
    created_at = models.DateTimeField("Создан", auto_now_add=True)

    class Meta:
        verbose_name = "Расход"
        verbose_name_plural = "Расходы"
        ordering = ("-date", "-id")
        indexes = [models.Index(fields=["date"])]
        constraints = [
            models.UniqueConstraint(fields=["rule", "scheduled_for"], name="unique_expense_occurrence"),
        ]

    def __str__(self):
        return f"{self.date} · {self.category} · {self.amount} ₽"


class ExpenseDocument(TenantModel):
    # Документы не должны попадать в открытый каталог /media/.
    expense = models.OneToOneField(Expense, on_delete=models.CASCADE, related_name="document")
    name = models.CharField(max_length=255)
    content = models.BinaryField()


class ExpenseChange(TenantModel):
    # Храним снимки независимо от исходной записи, в том числе после удаления.
    expense_id = models.PositiveBigIntegerField(db_index=True)
    changed_at = models.DateTimeField(auto_now_add=True)
    actor = models.CharField(max_length=300)
    action = models.CharField(max_length=20)
    before = models.JSONField(null=True)
    after = models.JSONField(null=True)

    class Meta(TenantModel.Meta):
        ordering = ("-changed_at", "-pk")


class MoneyAccount(TenantModel):
    """Дополнительный счёт. Имя — постоянный ключ, общий с расходами."""
    name = models.CharField(max_length=100)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["organization", "name"], name="finance_account_name"),
        ]


class SupplierBill(TenantModel):
    """Подтверждённая задолженность, независимая от редактирования склада."""
    supplier = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    date = models.DateField()
    due = models.DateField(null=True)
    comment = models.CharField(max_length=200, blank=True)
    receipt = models.OneToOneField("inventory.Receipt", null=True, on_delete=models.SET_NULL)
    actor = models.CharField(max_length=300)
    cancelled = models.BooleanField(default=False)

    class Meta(TenantModel.Meta):
        constraints = [models.CheckConstraint(check=models.Q(amount__gt=0), name="finance_bill_positive")]


class MoneyMovement(TenantModel):
    """Одна строка на обе стороны перевода. Сумма всегда положительная."""
    class Kind(models.TextChoices):
        DEPOSIT = "deposit", "Внесение владельца"
        WITHDRAWAL = "withdrawal", "Изъятие владельца"
        TRANSFER = "transfer", "Перевод"
        COLLECTION = "collection", "Инкассация"
        SETTLEMENT = "settlement", "Зачисление эквайринга"
        ADJUSTMENT = "adjustment", "Сверка остатка"
        SUPPLIER = "supplier", "Оплата поставщику"

    kind = models.CharField(max_length=16, choices=Kind.choices)
    date = models.DateField()
    source = models.CharField(max_length=100, blank=True)
    destination = models.CharField(max_length=100, blank=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    comment = models.CharField(max_length=200, blank=True)
    bill = models.ForeignKey(SupplierBill, on_delete=models.PROTECT, null=True, related_name="payments")
    actor = models.CharField(max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True)
    voided_by = models.CharField(max_length=300, blank=True)
    request_id = models.UUIDField()

    class Meta(TenantModel.Meta):
        indexes = [models.Index(fields=["organization", "date"])]
        constraints = [
            models.UniqueConstraint(fields=["organization", "request_id"], name="finance_unique_movement"),
            models.CheckConstraint(check=models.Q(amount__gt=0), name="finance_movement_positive"),
            models.CheckConstraint(check=~models.Q(source=models.F("destination")), name="finance_distinct_sides"),
        ]


class ExpectedReceipt(TenantModel):
    """Ожидаемое поступление для прогноза. Само по себе не меняет счета."""
    title = models.CharField(max_length=160)
    date = models.DateField(db_index=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta(TenantModel.Meta):
        constraints = [models.CheckConstraint(check=models.Q(amount__gt=0), name="finance_expected_positive")]


class PayrollPlan(TenantModel):
    """Один срок окончательного расчёта за месяц для команды."""
    period = models.DateField()
    due = models.DateField()
    estimate = models.DecimalField(max_digits=14, decimal_places=2, null=True)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["organization", "period"], name="finance_payroll_plan_month")]


class MonthlyTarget(TenantModel):
    """Цели владельца на календарный месяц, все показатели необязательны."""
    month = models.DateField()
    revenue = models.DecimalField(max_digits=14, decimal_places=2, null=True)
    profit = models.DecimalField(max_digits=14, decimal_places=2, null=True)
    expenses = models.DecimalField(max_digits=14, decimal_places=2, null=True)
    food = models.DecimalField(max_digits=5, decimal_places=2, null=True)
    labor = models.DecimalField(max_digits=5, decimal_places=2, null=True)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["organization", "month"], name="finance_monthly_target")]
