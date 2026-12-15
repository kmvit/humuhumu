"""Счета владельца, денежные операции и расчёты с поставщиками."""
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from core.models import Organization
from core.plans import RequiresFinance
from core.tenancy import current_organization
from inventory.models import Receipt
from users.permissions import IsAdminRole, IsWarehouseOrAdmin

from .cashflow import CASH, DEFAULTS, PENDING, SAFE, SPECIAL, Kind, accounts, ledger, settlement_limit
from .models import MoneyAccount, MoneyMovement, SupplierBill
from .services import money, month_bounds, parse_month


def actor(user):
    return user.get_full_name() or user.username


def lock_book():
    # Сверка, зачисление и отмена не должны видеть один и тот же старый остаток.
    Organization.objects.select_for_update(no_key=True).get(pk=current_organization().pk)


class MovementInput(serializers.Serializer):
    request_id = serializers.UUIDField()
    date = serializers.DateField()
    kind = serializers.ChoiceField(choices=Kind.choices)
    source = serializers.CharField(required=False, allow_blank=True, max_length=100, default="")
    destination = serializers.CharField(required=False, allow_blank=True, max_length=100, default="")
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    comment = serializers.CharField(max_length=200, allow_blank=True, default="")
    bill = serializers.IntegerField(required=False, min_value=1)

    def validate(self, attrs):
        kind, day, amount = attrs["kind"], attrs["date"], attrs["amount"]
        src, dst = attrs["source"], attrs["destination"]
        if day > timezone.localdate():
            raise ValidationError("Денежная операция не может быть в будущем.")
        if kind != Kind.ADJUSTMENT and amount <= 0:
            raise ValidationError("Укажите положительную сумму.")
        available = accounts()
        if kind in (Kind.DEPOSIT, Kind.ADJUSTMENT):
            valid = not src and dst in available + list(PENDING)
            if kind == Kind.DEPOSIT and dst in PENDING:
                valid = False
        elif kind in (Kind.WITHDRAWAL, Kind.SUPPLIER):
            valid = src in available and not dst
        elif kind == Kind.SETTLEMENT:
            valid = src in PENDING and dst in available and dst not in (CASH, SAFE)
        elif kind == Kind.COLLECTION:
            valid = src in (CASH, SAFE) and dst in available and dst not in (CASH, SAFE)
        else:
            valid = src in available and dst in available and src != dst
        if not valid:
            raise ValidationError("Проверьте счета для выбранной операции.")
        if (kind == Kind.SUPPLIER) != ("bill" in attrs):
            raise ValidationError("Для оплаты поставщику выберите обязательство.")
        if kind == Kind.ADJUSTMENT and (day != timezone.localdate() or not attrs["comment"]):
            raise ValidationError("Сверка выполняется на сегодня. Укажите причину.")
        return attrs


class BillInput(serializers.Serializer):
    supplier = serializers.CharField(max_length=200)
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))
    date = serializers.DateField()
    due = serializers.DateField(required=False, allow_null=True)
    receipt = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    comment = serializers.CharField(max_length=200, allow_blank=True, default="")

    def validate(self, attrs):
        if attrs["date"] > timezone.localdate() or (attrs.get("due") and attrs["due"] < attrs["date"]):
            raise ValidationError("Проверьте дату документа и срок оплаты.")
        return attrs


def paid_total(bill):
    return money(bill.payments.filter(voided_at=None).aggregate(total=Sum("amount"))["total"])


class MoneyViewSet(ViewSet):
    permission_classes = [IsAdminRole, RequiresFinance]

    @action(detail=False, methods=["get"], permission_classes=[IsWarehouseOrAdmin, RequiresFinance])
    def names(self, request):
        # Для ведомости и форм расходов нужны только названия.
        return Response(accounts())

    def list(self, request):
        params = request.query_params
        today = timezone.localdate()
        first, last = month_bounds(parse_month(params.get("month"), today))
        if first > today:
            raise ValidationError("Выберите текущий или прошедший месяц.")
        try:
            offset = max(0, int(params.get("offset", 0)))
        except ValueError:
            raise ValidationError("Неверный номер страницы.")
        result = ledger(first, min(last, today), account=params.get("account", ""),
                        kind=params.get("kind", ""), offset=offset)
        return Response({**result, "today": today.isoformat()})

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def account(self, request):
        name = serializers.CharField(max_length=100).run_validation(request.data.get("name"))
        lock_book()
        if name.casefold() in {s.casefold() for s in [*accounts(), *SPECIAL]}:
            raise ValidationError("Такой счёт уже есть.")
        MoneyAccount.objects.create(name=name)
        return Response({"name": name}, status=201)

    @transaction.atomic
    def create(self, request):
        serializer = MovementInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        lock_book()
        existing = MoneyMovement.objects.filter(request_id=data["request_id"]).first()
        if existing:
            if existing.kind != data["kind"] or existing.date != data["date"] or (
                existing.kind != Kind.ADJUSTMENT and (
                    existing.amount != data["amount"] or existing.source != data["source"]
                    or existing.destination != data["destination"] or existing.bill_id != data.get("bill")
                )
            ):
                raise ValidationError("Операция с этим идентификатором уже записана. Обновите журнал.")
            return Response({"id": existing.pk})
        kind = data["kind"]
        if kind in (Kind.SETTLEMENT, Kind.ADJUSTMENT):
            day = data["date"]
            totals = {a["name"]: Decimal(a["balance"]) for a in ledger(day, day)["accounts"]}
            if kind == Kind.SETTLEMENT:
                source = data["source"]
                limit = settlement_limit(source, day, timezone.localdate(), totals[source])
                if data["amount"] > limit:
                    raise ValidationError("Недостаточно денег к зачислению с учётом последующих операций.")
            else:
                delta = data["amount"] - totals[data["destination"]]
                if not delta:
                    raise ValidationError("Остаток уже совпадает.")
                if abs(delta) >= Decimal("1000000000000"):
                    raise ValidationError("Слишком большая корректировка.")
                if delta < 0:
                    data["source"], data["destination"] = data["destination"], ""
                data["amount"] = abs(delta)
        if kind == Kind.SUPPLIER:
            bill = get_object_or_404(SupplierBill.objects.filter(cancelled=False), pk=data["bill"])
            if data["date"] < bill.date or data["amount"] > bill.amount - paid_total(bill):
                raise ValidationError("Проверьте дату и остаток долга поставщику.")
            data["bill"] = bill
        # Имя, заведённое в старой форме расходов, должно остаться доступным
        # и после удаления последнего расхода по этому счёту.
        for name in (data["source"], data["destination"]):
            if name and name not in (*DEFAULTS, *SPECIAL):
                MoneyAccount.objects.get_or_create(name=name)
        movement = MoneyMovement.objects.create(**data, actor=actor(request.user))
        return Response({"id": movement.pk}, status=201)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def void(self, request, pk=None):
        lock_book()
        row = get_object_or_404(MoneyMovement.objects, pk=pk)
        if not row.voided_at:
            row.voided_at = timezone.now()
            row.voided_by = actor(request.user)
            row.save(update_fields=["voided_at", "voided_by"])
        return Response(status=204)

    @action(detail=False, methods=["get"])
    def suppliers(self, request):
        bills = SupplierBill.objects.filter(cancelled=False).annotate(
            paid=Sum("payments__amount", filter=Q(payments__voided_at__isnull=True))
        ).order_by("due", "-date", "-pk")
        receipts = Receipt.objects.filter(supplierbill__isnull=True).prefetch_related("items").order_by("-pk")
        if request.query_params.get("receipt"):
            raw = request.query_params["receipt"]
            if not raw.isdecimal() or len(raw) > 18:
                raise ValidationError("Укажите номер прихода.")
            receipts = receipts.filter(pk=int(raw))
        return Response({
            "bills": [
                dict(id=b.pk, supplier=b.supplier, date=b.date, due=b.due, comment=b.comment,
                     receipt=b.receipt_id, amount=str(b.amount), paid=str(money(b.paid)),
                     left=str(money(b.amount - money(b.paid)))) for b in bills
            ],
            "receipts": [
                dict(id=r.pk, supplier=r.supplier, date=timezone.localdate(r.created_at),
                     amount=str(money(r.total_cost)), incomplete=any(i.unit_cost is None for i in r.items.all()))
                for r in receipts[:50]
            ],
        })

    @action(detail=False, methods=["post"])
    @transaction.atomic
    def bill(self, request):
        serializer = BillInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        lock_book()
        if data.get("receipt"):
            receipt = get_object_or_404(Receipt.objects.select_for_update(), pk=data["receipt"])
            if SupplierBill.objects.filter(receipt=receipt).exists():
                raise ValidationError("Приход уже связан с обязательством.")
            data["receipt"] = receipt
        bill = SupplierBill.objects.create(**data, actor=actor(request.user))
        return Response({"id": bill.pk}, status=201)

    @action(detail=False, methods=["post"], url_path=r"bills/(?P<bill_id>[0-9]+)/cancel")
    @transaction.atomic
    def cancel_bill(self, request, bill_id=None):
        lock_book()
        bill = get_object_or_404(SupplierBill.objects, pk=bill_id)
        if paid_total(bill):
            raise ValidationError("Сначала отмените связанные оплаты в журнале.")
        bill.cancelled = True
        bill.receipt = None
        bill.save(update_fields=["cancelled", "receipt"])
        return Response(status=204)
