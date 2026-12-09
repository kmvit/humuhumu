from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from rest_framework import serializers
from rest_framework.reverse import reverse

from .models import (
    PurchaseLine,
    PurchaseList,
    Receipt,
    ReceiptItem,
    ReceiptScan,
    RecipeItem,
    StockCategory,
    StockItem,
    StockItemAlias,
    StockMovement,
    WriteOff,
    WriteOffItem,
    normalize_name,
)
from .services import last_unit_costs


class StockCategorySerializer(serializers.ModelSerializer):
    # Сколько товаров внутри — по нему интерфейс понимает, можно ли удалять
    items_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = StockCategory
        fields = ("id", "name", "sort_order", "is_active", "items_count")


class StockItemSerializer(serializers.ModelSerializer):
    """Товар склада: остаток, порог, цель пополнения и названия закупки."""

    category_name = serializers.CharField(source="category.name", read_only=True)
    unit_display = serializers.CharField(source="get_unit_display", read_only=True)
    is_low = serializers.BooleanField(read_only=True)
    shortage = serializers.DecimalField(
        max_digits=12, decimal_places=3, read_only=True
    )
    aliases = serializers.SerializerMethodField()
    # Последняя цена за базовую единицу. Есть только у выборки вьюсета
    # (аннотация), в ответе на создание товара — null.
    last_unit_cost = serializers.SerializerMethodField()

    class Meta:
        model = StockItem
        fields = (
            "id", "category", "category_name", "name", "unit", "unit_display",
            "quantity", "min_quantity", "target_quantity", "shortage",
            "is_low", "is_active", "aliases", "last_unit_cost",
        )
        read_only_fields = ("quantity",)

    def get_last_unit_cost(self, obj) -> str | None:
        cost = getattr(obj, "last_unit_cost", None)
        return None if cost is None else str(cost)

    def get_aliases(self, obj) -> list[dict]:
        return [{"id": a.id, "name": a.name} for a in obj.aliases.all()]


class StockItemAliasSerializer(serializers.ModelSerializer):
    """Вариант товара — как его называют при закупке и в чеках."""

    class Meta:
        model = StockItemAlias
        fields = ("id", "item", "name")

    def validate_name(self, value):
        norm = normalize_name(value)
        qs = StockItemAlias.objects.filter(norm=norm)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        other = qs.select_related("item").first()
        if other is not None:
            raise serializers.ValidationError(
                f"Такое название уже закреплено за товаром «{other.item.name}»."
            )
        return value


class ReceiptItemSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="item.name", read_only=True)
    unit = serializers.CharField(source="item.unit", read_only=True)
    unit_display = serializers.CharField(source="item.get_unit_display", read_only=True)
    subtotal = serializers.DecimalField(
        max_digits=14, decimal_places=2, read_only=True
    )

    class Meta:
        model = ReceiptItem
        fields = (
            "id", "item", "item_name", "unit", "unit_display",
            "quantity", "unit_cost", "subtotal",
        )


class ReceiptSerializer(serializers.ModelSerializer):
    """Чтение прихода со списком позиций."""

    items = ReceiptItemSerializer(many=True, read_only=True)
    received_by_name = serializers.CharField(
        source="received_by.username", read_only=True, default=""
    )
    total_cost = serializers.DecimalField(
        max_digits=14, decimal_places=2, read_only=True
    )

    class Meta:
        model = Receipt
        fields = (
            "id", "received_by", "received_by_name", "supplier", "comment",
            "total_cost", "items", "created_at",
        )


class RoundedDecimalField(serializers.DecimalField):
    """Decimal, который округляет лишние знаки вместо отказа.

    Обычный DecimalField отвечает «убедитесь, что вы ввели не более N
    цифр после запятой» — на складе это означало бы, что приход нельзя
    провести вовсе: цену за единицу считает деление, а оно почти всегда
    даёт длинный хвост.
    """

    def validate_precision(self, value):
        return super().validate_precision(self.quantize(value))


class ReceiptItemCreateSerializer(serializers.Serializer):
    # Менеджер, а не .all(): DRF вызовет его на каждый запрос, и выбор
    # ограничится складом своего заведения. С .all() фильтр по
    # заведению застыл бы при импорте — одно кафе смогло бы сослаться
    # на позицию склада другого.
    item = serializers.PrimaryKeyRelatedField(queryset=StockItem.objects)
    quantity = serializers.DecimalField(max_digits=12, decimal_places=3, min_value=Decimal("0.001"))
    # Точность как у модели: цена за грамм или миллилитр в копейки не
    # укладывается. Поле своё, потому что фронт присылает ровно частное
    # «сумма ÷ количество», а у него бывает бесконечный хвост: 200 ₽ за
    # бутыль 19 000 мл — это 0,010526315789… Отказывать в приходе из-за
    # длины дроби нельзя, поэтому округляем молча.
    unit_cost = RoundedDecimalField(
        max_digits=14, decimal_places=6, required=False, allow_null=True, min_value=Decimal("0")
    )
    # Как позиция называлась в чеке — запоминаем как алиас варианта, чтобы в
    # следующий раз распознавание сопоставило строку точно.
    raw_name = serializers.CharField(
        max_length=200, required=False, allow_blank=True
    )


def _remember_alias(item, raw_name: str) -> None:
    """Запомнить название из чека за товаром (перепривязать, если уже было).

    Совпадение с собственным названием товара запоминать незачем — fuzzy-сопоставление
    найдёт его и так.
    """
    norm = normalize_name(raw_name)
    if not norm or norm == normalize_name(item.name):
        return
    alias = StockItemAlias.objects.filter(norm=norm).first()
    if alias is None:
        StockItemAlias.objects.create(item=item, name=raw_name.strip())
    elif alias.item_id != item.id:
        # Кладовщик поправил сопоставление — верим последнему решению.
        alias.item = item
        alias.name = raw_name.strip()
        alias.save(update_fields=["item", "name", "norm"])


class ReceiptCreateSerializer(serializers.Serializer):
    """Создание прихода: поставщик/комментарий + позиции. Увеличивает остатки."""

    supplier = serializers.CharField(max_length=200, required=False, allow_blank=True)
    comment = serializers.CharField(max_length=300, required=False, allow_blank=True)
    items = ReceiptItemCreateSerializer(many=True)

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError("Добавьте хотя бы одну позицию.")
        return value

    @transaction.atomic
    def create(self, validated_data):
        user = self.context["request"].user
        lines = validated_data.pop("items")
        receipt = Receipt.objects.create(
            received_by=user,
            supplier=validated_data.get("supplier", ""),
            comment=validated_data.get("comment", ""),
        )
        for line in lines:
            item = line["item"]
            qty = line["quantity"]
            ReceiptItem.objects.create(
                receipt=receipt,
                item=item,
                quantity=qty,
                unit_cost=line.get("unit_cost"),
            )
            item.apply_movement(
                qty, StockMovement.Kind.RECEIPT, user=user, receipt=receipt
            )
            _remember_alias(item, line.get("raw_name", ""))
        return receipt

    def to_representation(self, instance):
        return ReceiptSerializer(instance, context=self.context).data


class AdjustSerializer(serializers.Serializer):
    """Корректировка/инвентаризация: выставить остаток позиции в новое значение."""

    quantity = serializers.DecimalField(
        max_digits=12, decimal_places=3, min_value=Decimal("0")
    )
    comment = serializers.CharField(max_length=300, required=False, allow_blank=True)


class WriteOffItemSerializer(serializers.ModelSerializer):
    # Округляем по-кассовому, половину копейки вверх: по умолчанию Decimal
    # округляет «к чётному», и 29,625 ₽ превращались в 29,62 — а форма,
    # считающая ориентир в браузере, показывала 29,63.
    item_name = serializers.CharField(source="item.name", read_only=True)
    unit_display = serializers.CharField(source="item.get_unit_display", read_only=True)
    subtotal = serializers.DecimalField(
        max_digits=14, decimal_places=2, read_only=True, rounding=ROUND_HALF_UP
    )

    class Meta:
        model = WriteOffItem
        fields = (
            "id", "item", "item_name", "unit_display",
            "quantity", "unit_cost", "subtotal",
        )


class WriteOffSerializer(serializers.ModelSerializer):
    """Чтение списания со строками и суммой."""

    items = WriteOffItemSerializer(many=True, read_only=True)
    created_by_name = serializers.CharField(
        source="created_by.username", read_only=True, default=""
    )
    total_cost = serializers.DecimalField(
        max_digits=14, decimal_places=2, read_only=True, rounding=ROUND_HALF_UP
    )

    class Meta:
        model = WriteOff
        fields = (
            "id", "title", "reason", "created_by_name",
            "total_cost", "items", "created_at",
        )


class WriteOffLineSerializer(serializers.Serializer):
    # Менеджер, а не .all() — см. ReceiptItemCreateSerializer.
    item = serializers.PrimaryKeyRelatedField(queryset=StockItem.objects)
    quantity = serializers.DecimalField(
        max_digits=12, decimal_places=3, min_value=Decimal("0.001")
    )

    def validate_item(self, item):
        # Скрытый товар в форме не выбрать, но строка с ним могла приехать
        # из старого списания или тех карты. Списать его молча — значит
        # списать то, чего человек на экране не видел.
        if not item.is_active:
            raise serializers.ValidationError(
                f"«{item.name}» скрыт со склада — уберите эту строку."
            )
        return item


def _merge_lines(value):
    if not value:
        raise serializers.ValidationError("Добавьте хотя бы один товар.")
    # Один товар двумя строками сложим: «молоко 200» + «молоко 100» —
    # это просто 300 мл молока, а не ошибка ввода.
    merged: dict[int, dict] = {}
    for line in value:
        prev = merged.get(line["item"].id)
        if prev is None:
            merged[line["item"].id] = dict(line)
        else:
            prev["quantity"] += line["quantity"]
    return list(merged.values())


def _write_off(*, title: str, reason: str, lines, user) -> WriteOff:
    """Провести одну позицию списания: запись, строки с ценой и движения.

    Остаток может уйти в минус — как и при продаже: списание фиксирует
    то, что уже случилось, отказывать в нём бессмысленно. Минус виден в
    остатках и чинится инвентаризацией.
    """
    write_off = WriteOff.objects.create(
        title=title.strip(), reason=reason.strip(), created_by=user
    )
    costs = last_unit_costs(line["item"].id for line in lines)
    comment = f"{write_off.title} — {write_off.reason}"[:300]
    for line in lines:
        item = line["item"]
        WriteOffItem.objects.create(
            write_off=write_off,
            item=item,
            quantity=line["quantity"],
            unit_cost=costs.get(item.id),
        )
        item.apply_movement(
            -line["quantity"],
            StockMovement.Kind.WRITE_OFF,
            user=user,
            write_off=write_off,
            comment=comment,
        )
    return write_off


class WriteOffPositionSerializer(serializers.Serializer):
    """Позиция списания: что ушло («Сливочная шапка») и из каких товаров."""

    title = serializers.CharField(max_length=200)
    items = WriteOffLineSerializer(many=True)

    def validate_items(self, value):
        return _merge_lines(value)


class WriteOffCreateSerializer(WriteOffPositionSerializer):
    """Списание одной позиции: что, за что и по каким товарам."""

    reason = serializers.CharField(max_length=300)

    @transaction.atomic
    def create(self, validated_data):
        return _write_off(
            title=validated_data["title"],
            reason=validated_data["reason"],
            lines=validated_data["items"],
            user=self.context["request"].user,
        )

    def to_representation(self, instance):
        return WriteOffSerializer(instance, context=self.context).data


class WriteOffBatchSerializer(serializers.Serializer):
    """Несколько позиций за раз с общей причиной — «списать всё за день».

    Каждая позиция становится своим списанием: в журнале её видно отдельно,
    её можно повторить или удалить, не трогая соседей. Проводится пачка
    целиком или никак — иначе при ошибке в третьей позиции первые две
    списались бы молча, и человек провёл бы их второй раз.
    """

    reason = serializers.CharField(max_length=300)
    positions = WriteOffPositionSerializer(many=True)

    def validate_positions(self, value):
        if not value:
            raise serializers.ValidationError("Добавьте хотя бы одну позицию.")
        return value

    @transaction.atomic
    def create(self, validated_data):
        user = self.context["request"].user
        return [
            _write_off(
                title=pos["title"],
                reason=validated_data["reason"],
                lines=pos["items"],
                user=user,
            )
            for pos in validated_data["positions"]
        ]


class ReceiptScanSerializer(serializers.ModelSerializer):
    """Скан чека: загрузка фото (image) + чтение статуса и черновика (parsed)."""

    status_display = serializers.CharField(source="get_status_display", read_only=True)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["image"] = reverse("receipt-scan-image", args=[instance.pk],
                                request=self.context.get("request")) if instance.image else None
        return data

    class Meta:
        model = ReceiptScan
        fields = (
            "id", "image", "status", "status_display", "parsed", "error",
            "receipt", "created_at", "updated_at",
        )
        read_only_fields = (
            "status", "status_display", "parsed", "error", "receipt",
            "created_at", "updated_at",
        )


class StockMovementSerializer(serializers.ModelSerializer):
    kind_display = serializers.CharField(source="get_kind_display", read_only=True)
    created_by_name = serializers.CharField(
        source="created_by.username", read_only=True, default=""
    )

    class Meta:
        model = StockMovement
        fields = (
            "id", "delta", "kind", "kind_display", "comment",
            "created_by_name", "created_at",
        )


class RecipeItemSerializer(serializers.ModelSerializer):
    """Строка тех карты с подписями товара — для чтения и для сохранения карты."""

    item_name = serializers.CharField(source="item.name", read_only=True)
    unit_display = serializers.CharField(
        source="item.get_unit_display", read_only=True
    )

    class Meta:
        model = RecipeItem
        fields = ("id", "item", "item_name", "unit_display", "quantity", "comment")


class RecipeSerializer(serializers.Serializer):
    """Тех карта варианта блюда: состав + ориентировочная себестоимость."""

    variant = serializers.IntegerField(read_only=True)
    product = serializers.IntegerField(read_only=True)
    product_name = serializers.CharField(read_only=True)
    category_name = serializers.CharField(read_only=True)
    price = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    lines = RecipeItemSerializer(many=True, read_only=True)
    # Считается по последним ценам закупки; строки без известной цены пропускаются.
    cost = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    cost_partial = serializers.BooleanField(read_only=True)


class RecipeLineWriteSerializer(serializers.Serializer):
    # Менеджер, а не .all(): DRF вызовет его на каждый запрос, и выбор
    # ограничится складом своего заведения. С .all() фильтр по
    # заведению застыл бы при импорте — одно кафе смогло бы сослаться
    # на позицию склада другого.
    item = serializers.PrimaryKeyRelatedField(queryset=StockItem.objects)
    quantity = serializers.DecimalField(
        max_digits=12, decimal_places=3, min_value=Decimal("0.001")
    )
    comment = serializers.CharField(max_length=200, required=False, allow_blank=True)


class RecipeWriteSerializer(serializers.Serializer):
    """Замена состава тех карты целиком — так проще, чем возиться со строками."""

    lines = RecipeLineWriteSerializer(many=True)

    def validate_lines(self, value):
        seen = set()
        for line in value:
            if line["item"].id in seen:
                raise serializers.ValidationError(
                    f"Товар «{line['item'].name}» указан дважды."
                )
            seen.add(line["item"].id)
        return value


class PurchaseLineSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="item.name", read_only=True)
    unit_display = serializers.CharField(
        source="item.get_unit_display", read_only=True
    )
    category_name = serializers.CharField(
        source="item.category.name", read_only=True
    )
    in_stock = serializers.DecimalField(
        source="item.quantity", max_digits=12, decimal_places=3, read_only=True
    )

    class Meta:
        model = PurchaseLine
        fields = (
            "id", "purchase", "item", "item_name", "unit_display", "category_name",
            "in_stock", "quantity", "is_auto", "is_done", "comment",
        )
        read_only_fields = ("is_auto",)


class PurchaseListSerializer(serializers.ModelSerializer):
    lines = PurchaseLineSerializer(many=True, read_only=True)

    class Meta:
        model = PurchaseList
        fields = ("id", "date", "lines", "created_at")
