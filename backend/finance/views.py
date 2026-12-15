"""API раздела «Финансы»."""
from datetime import date as date_cls, timedelta

from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError, RestrictedError
from django.http import HttpResponse
from django.utils.http import content_disposition_header
from rest_framework.exceptions import NotFound, ValidationError

from django.utils import timezone
from django.db.models import Sum
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from users.models import User
from core.plans import RequiresFinance
from users.permissions import IsAdminRole, IsWarehouseOrAdmin

from .cashflow import accounts
from .expenses import expenses, record, snapshot, start_rule
from .models import Expense, ExpenseCategory, ExpenseChange, ExpenseDocument, ExpenseRule, PayrollPayout
from .serializers import ExpenseCategorySerializer, ExpenseSerializer, RuleSerializer
from .overview import periods
from .services import money, month_bounds, parse_month, range_report, report, statement, user_days


class PayrollViewSet(ViewSet):
    """Ведомость за месяц: начислено, выплачено, остаток.

    Весь раздел «Финансы» — управленческий: доступ только менеджеру
    («Склад») и админу. Свою выплату работник смотрит в «Сменах».
    """

    permission_classes = [IsWarehouseOrAdmin, RequiresFinance]

    def _period(self, request) -> date_cls:
        return parse_month(request.query_params.get("month"), timezone.localdate())

    def list(self, request):
        return Response(statement(self._period(request)))

    @action(detail=False, methods=["get"])
    def days(self, request):
        """Расшифровка по дням: ?user=<id>&month=YYYY-MM."""
        try:
            user_id = int(request.query_params.get("user", ""))
        except ValueError:
            return Response({"detail": "Нужен ?user="}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {"user": user_id, "days": user_days(self._period(request), user_id)}
        )

    @action(detail=False, methods=["get"])
    def report(self, request):
        """Отчёт о прибыли за месяц: выручка → себестоимость → ФОТ → расходы."""
        return Response(report(self._period(request)))

    @action(detail=False, methods=["get"])
    def overview(self, request):
        params = request.query_params
        today = timezone.localdate()
        preset = params.get("period", "month")
        try:
            dates = [date_cls.fromisoformat(params.get(k, "")) for k in ("from", "to")] if preset == "custom" else []
            current, previous = periods(today, preset, *dates)
        except (ValueError, OverflowError):
            return Response({"detail": "Укажите период до 3 660 дней включительно, без будущих дат."},
                            status=status.HTTP_400_BAD_REQUEST)
        analysis = params.get("analysis") == "1"
        if analysis and not IsAdminRole().has_permission(request, self):
            self.permission_denied(request)
        result = range_report(*current, detailed=not analysis, analysis=analysis)
        comparison = range_report(*previous)
        if analysis:
            from .profitability import ratios
            result["ratios"] = ratios(result)
            comparison["ratios"] = ratios(comparison)
        return Response({"today": today.isoformat(), "current": result, "previous": comparison})

    @action(detail=False, methods=["post"])
    def pay(self, request):
        """Отметить выплату. Сумма любая — аванс и расчёт идут отдельными строками."""
        try:
            user_id = int(request.data.get("user", ""))
            amount = money(request.data.get("amount", "0"))
        except (ValueError, TypeError):
            return Response({"detail": "Нужны user и amount"},
                            status=status.HTTP_400_BAD_REQUEST)
        if amount <= 0:
            return Response({"detail": "Сумма должна быть больше нуля"},
                            status=status.HTTP_400_BAD_REQUEST)
        if not User.tenant.filter(pk=user_id).exists():
            return Response({"detail": "Работник не найден"},
                            status=status.HTTP_400_BAD_REQUEST)

        period = self._period(request)
        account = request.data.get("account", "")
        if account and account not in accounts():
            raise ValidationError("Выберите существующий счёт.")
        PayrollPayout.objects.create(
            account=account or "",
            user_id=user_id,
            period=period,
            amount=amount,
            paid_on=timezone.localdate(),
            comment=str(request.data.get("comment", ""))[:200],
            created_by=request.user,
        )
        return Response(statement(period))

    @action(detail=False, methods=["post"])
    def unpay(self, request):
        """Откатить последнюю выплату работнику за месяц — если ошиблись."""
        try:
            user_id = int(request.data.get("user", ""))
        except (ValueError, TypeError):
            return Response({"detail": "Нужен user"}, status=status.HTTP_400_BAD_REQUEST)
        period = self._period(request)
        last = PayrollPayout.objects.filter(user_id=user_id, period=period).first()
        if last:
            last.delete()
        return Response(statement(period))


class ExpenseCategoryViewSet(viewsets.ModelViewSet):
    """Справочник статей расходов заведения."""

    def get_queryset(self):
        # get_queryset, а не queryset на классе: запрос с фильтром по
        # заведению вычислился бы один раз при импорте и обслуживал бы
        # всех тенантов данными первого. См. core/tenancy.py.
        return ExpenseCategory.objects.all()
    serializer_class = ExpenseCategorySerializer
    permission_classes = [IsWarehouseOrAdmin, RequiresFinance]
    pagination_class = None


    def _save(self, serializer):
        try:
            with transaction.atomic():
                serializer.save()
        except IntegrityError:
            raise ValidationError("Такая статья уже есть.")

    perform_create = perform_update = _save

    def perform_destroy(self, instance):
        try:
            instance.delete()
        except (ProtectedError, RestrictedError):
            raise ValidationError("Статья используется. Перенесите её в архив.")


class ExpenseViewSet(viewsets.ModelViewSet):
    serializer_class = ExpenseSerializer
    permission_classes = [IsWarehouseOrAdmin, RequiresFinance]
    pagination_class = None

    def get_queryset(self):
        qs = expenses()
        if self.action in ("update", "partial_update", "destroy"):
            return qs.select_for_update(of=("self",))
        return qs

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)

    @transaction.atomic
    def _save(self, serializer):
        data = serializer.validated_data
        upload = data.pop("document", None)
        remove = data.pop("remove_document", False)
        frequency = data.pop("repeat", None)
        before = snapshot(serializer.instance) if serializer.instance else None
        item = serializer.save(**({} if before else {"created_by": self.request.user}))
        if upload:
            ExpenseDocument.objects.update_or_create(
                expense=item, defaults={"name": upload.name, "content": upload.read()},
            )
            item.document_name = upload.name
        elif remove:
            ExpenseDocument.objects.filter(expense=item).delete()
            item.document_name = None
        if frequency:
            start_rule(item, frequency)
        action_name = "create" if not before else "update"
        if before and (upload or remove):
            action_name = "document"
        record(item, self.request.user, action_name, before)

    perform_create = perform_update = _save

    def perform_destroy(self, instance):
        record(instance, self.request.user, "delete", snapshot(instance))
        instance.delete()

    @action(detail=True, methods=["get"])
    def document(self, request, pk=None):
        try:
            doc = ExpenseDocument.objects.get(expense=self.get_object())
        except ExpenseDocument.DoesNotExist:
            raise NotFound("Документ не найден.")
        response = HttpResponse(bytes(doc.content), content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition_header(True, doc.name)
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response

    @action(detail=False, methods=["get"])
    def history(self, request):
        changes = ExpenseChange.objects.all()
        try:
            offset = max(0, int(request.query_params.get("offset", 0)))
            if "expense" in request.query_params:
                changes = changes.filter(expense_id=int(request.query_params["expense"]))
        except ValueError:
            raise ValidationError("Проверьте номер расхода и страницу.")
        rows = list(changes.values("id", "expense_id", "actor", "changed_at", "action",
                                   "before", "after")[offset:offset + 51])
        return Response({"rows": rows[:50], "more": len(rows) > 50})

    @action(detail=False, methods=["post"], url_path=r"rules/(?P<rule_id>[0-9]+)/stop")
    @transaction.atomic
    def stop(self, request, rule_id=None):
        rule = ExpenseRule.objects.select_for_update().filter(pk=rule_id).first()
        if not rule:
            raise NotFound()
        rule.next_date = None
        rule.save(update_fields=["next_date"])
        return Response(status=204)

    def list(self, request, *args, **kwargs):
        today = timezone.localdate()
        first, last = month_bounds(parse_month(request.query_params.get("month"), today))
        rows = self.get_queryset().filter(date__range=(first, last)).order_by("-date", "-id")
        paid = rows.filter(planned=False)
        by_category = [
            {"category": row["category"], "name": row["category__name"], "total": str(money(row["total"]))}
            for row in paid.values("category", "category__name").annotate(total=Sum("amount")).order_by("-total")
        ]
        upcoming = self.get_queryset().filter(planned=True, date__lte=today + timedelta(days=7)).order_by("date", "pk")
        rules = ExpenseRule.objects.filter(next_date__isnull=False).select_related("category").order_by("next_date")
        return Response({
            "period": first.isoformat(), "from": first.isoformat(), "to": last.isoformat(),
            "today": today.isoformat(), "rows": self.get_serializer(rows, many=True).data,
            "by_category": by_category,
            "total": str(money(sum(e.amount for e in rows if not e.planned))),
            "planned_total": str(money(sum(e.amount for e in rows if e.planned))),
            "upcoming": self.get_serializer(upcoming, many=True).data,
            "rules": RuleSerializer(rules, many=True).data,
            "accounts": accounts(),
            "counterparties": Expense.objects.exclude(counterparty="").order_by("counterparty").values_list("counterparty", flat=True).distinct(),
        })
