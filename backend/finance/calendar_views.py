"""Календарь доступен владельцу на тех же условиях, что остатки счетов."""
from decimal import Decimal

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from core.plans import RequiresFinance
from users.permissions import IsAdminRole

from .calendar import forecast
from .expenses import expenses, record, snapshot
from .models import ExpectedReceipt, PayrollPlan, SupplierBill
from .money_views import lock_book, paid_total


class IncomeInput(serializers.ModelSerializer):
    class Meta:
        model = ExpectedReceipt
        fields = ("id", "title", "date", "amount")

    def validate_amount(self, amount):
        if amount <= 0:
            raise ValidationError("Укажите сумму больше нуля.")
        return amount

    def validate_date(self, day):
        if day < timezone.localdate():
            raise ValidationError("Укажите сегодняшнюю или будущую дату.")
        return day


class DeadlineInput(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["expense", "supplier", "payroll"])
    id = serializers.IntegerField(required=False, min_value=1)
    period = serializers.DateField(required=False)
    date = serializers.DateField(allow_null=True)
    estimate = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"),
                                        required=False, allow_null=True)

    def validate(self, attrs):
        if attrs["kind"] == "payroll":
            period = attrs.get("period")
            if not period or period.day != 1 or (attrs["date"] and attrs["date"] < period):
                raise ValidationError("Проверьте месяц начисления и срок выплаты.")
        elif not attrs.get("id") or (attrs["kind"] == "expense" and not attrs["date"]):
            raise ValidationError("Выберите платёж и дату.")
        return attrs


class CalendarViewSet(ViewSet):
    permission_classes = [IsAdminRole, RequiresFinance]

    def list(self, request):
        days = request.query_params.get("days", "30")
        if days not in ("7", "30", "90"):
            raise ValidationError("Выберите 7, 30 или 90 дней.")
        return Response(forecast(timezone.localdate(), int(days)))

    def create(self, request):
        serializer = IncomeInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=201)

    def update(self, request, pk=None):
        serializer = IncomeInput(get_object_or_404(ExpectedReceipt.objects, pk=pk), data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def destroy(self, request, pk=None):
        get_object_or_404(ExpectedReceipt.objects, pk=pk).delete()
        return Response(status=204)

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def deadline(self, request):
        serializer = DeadlineInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        day = data["date"]
        if data["kind"] == "expense":
            obj = get_object_or_404(expenses().select_for_update(of=("self",)), pk=data["id"], planned=True)
            before = snapshot(obj)
            obj.date = day
            obj.save(update_fields=["date"])
            record(obj, request.user, "update", before)
        elif data["kind"] == "supplier":
            lock_book()
            bill = get_object_or_404(SupplierBill.objects, pk=data["id"], cancelled=False)
            if (day and day < bill.date) or paid_total(bill) >= bill.amount:
                raise ValidationError("Проверьте дату документа и остаток долга.")
            bill.due = day
            bill.save(update_fields=["due"])
        elif day:
            PayrollPlan.objects.update_or_create(
                period=data["period"], defaults={"due": day, "estimate": data.get("estimate")},
            )
        else:
            PayrollPlan.objects.filter(period=data["period"]).delete()
        return Response(status=204)
