from pathlib import Path

from django.utils import timezone
from PIL import Image
from rest_framework import serializers

from .models import Expense, ExpenseCategory, ExpenseRule


class ExpenseCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = ExpenseCategory
        fields = ("id", "name", "sort_order", "is_active", "is_tax", "parent", "monthly_limit")

    def validate(self, attrs):
        obj = self.instance
        parent = attrs.get("parent", obj.parent if obj else None)
        if parent and (parent.parent_id or parent == obj or (obj and obj.children.exists())):
            raise serializers.ValidationError("Допустимы только статья и один уровень подстатей.")
        if parent and not parent.is_active and attrs.get("is_active", obj.is_active if obj else True):
            raise serializers.ValidationError("Сначала включите основную статью.")
        if attrs.get("is_active") is False and obj:
            if obj.children.filter(is_active=True).exists():
                raise serializers.ValidationError("Сначала отключите подстатьи.")
            if ExpenseRule.objects.filter(category=obj, next_date__isnull=False).exists():
                raise serializers.ValidationError("Сначала остановите повторения по этой статье.")
        limit = attrs.get("monthly_limit")
        if limit is not None and limit <= 0:
            raise serializers.ValidationError("Лимит должен быть больше нуля.")
        name = attrs.get("name")
        if name and ExpenseCategory.objects.filter(name__iexact=name).exclude(pk=obj.pk if obj else None).exists():
            raise serializers.ValidationError("Такая статья уже есть.")
        return attrs


class ExpenseSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)
    document_name = serializers.CharField(read_only=True, allow_null=True)
    document = serializers.FileField(write_only=True, required=False, max_length=255)
    has_upload = serializers.BooleanField(write_only=True, required=False)
    remove_document = serializers.BooleanField(write_only=True, required=False)
    repeat = serializers.ChoiceField(choices=ExpenseRule.Frequency.choices, write_only=True, required=False)

    class Meta:
        model = Expense
        fields = ("id", "date", "category", "category_name", "amount", "comment", "kind",
                  "account", "counterparty", "planned", "paid_on", "rule", "document_name",
                  "document", "has_upload", "remove_document", "repeat")
        read_only_fields = ("rule",)
        extra_kwargs = {"amount": {"required": True}}

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Сумма должна быть больше нуля")
        return value

    def validate_account(self, name):
        from .cashflow import SPECIAL
        if name in SPECIAL:
            raise serializers.ValidationError("Для расхода нужен денежный счёт.")
        return name

    def validate_category(self, category):
        if not category.is_active and (not self.instance or self.instance.category_id != category.pk):
            raise serializers.ValidationError("Статья в архиве.")
        return category

    def validate_document(self, file):
        if file.size > 5 * 1024 * 1024:
            raise serializers.ValidationError("Размер документа не должен превышать 5 МБ.")
        suffix = Path(file.name).suffix.lower()
        try:
            if suffix == ".pdf" and file.read(5) == b"%PDF-":
                return file
            allowed = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}
            if suffix in allowed:
                image = Image.open(file)
                if image.format == allowed[suffix]:
                    image.verify()
                    return file
        except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
            pass
        finally:
            file.seek(0)
        raise serializers.ValidationError("Поддерживаются PDF, JPEG, PNG и WebP.")

    def validate(self, attrs):
        obj = self.instance
        today = timezone.localdate()
        day = attrs.get("date", obj.date if obj else None)
        if attrs.get("repeat") and (obj or day < today.replace(day=1) or day.year >= 9999):
            raise serializers.ValidationError("Повторения можно создать с начала текущего месяца или позже.")
        if attrs.pop("has_upload", False) and not attrs.get("document"):
            raise serializers.ValidationError("Не удалось загрузить документ. Прикрепите его заново.")
        if attrs.get("document") and attrs.get("remove_document"):
            raise serializers.ValidationError("Выберите замену или удаление файла.")
        if attrs.get("planned", obj.planned if obj else False):
            attrs["paid_on"] = None
        else:
            paid = attrs.get("paid_on") or (obj.paid_on if obj else None)
            if not paid:
                paid = today if obj and obj.planned else day
            if paid > today:
                raise serializers.ValidationError("Будущий платёж можно только запланировать.")
            attrs["paid_on"] = paid
        return attrs


class RuleSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name")

    class Meta:
        model = ExpenseRule
        fields = ("id", "category_name", "amount", "counterparty", "comment", "frequency",
                  "start", "next_date", "account", "kind")
