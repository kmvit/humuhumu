from datetime import date

from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from core.plans import RequiresFinance
from users.permissions import IsAdminRole
from .models import MonthlyTarget
from .outlook import outlook


class TargetInput(serializers.ModelSerializer):
    class Meta:
        model = MonthlyTarget
        fields = ("revenue", "profit", "expenses", "food", "labor")

    def validate(self, attrs):
        for key in ("revenue", "expenses", "food", "labor"):
            value = attrs.get(key)
            if value is not None and (value < 0 or (key in ("food", "labor") and value > 100)):
                raise ValidationError("Проверьте плановые суммы и проценты от 0 до 100.")
        return attrs


class OutlookViewSet(ViewSet):
    permission_classes = [IsAdminRole, RequiresFinance]

    def _month(self, request):
        raw = request.query_params.get("month", timezone.localdate().strftime("%Y-%m"))
        try:
            month = date.fromisoformat(raw + "-01")
            if month.year < 2:
                raise ValueError
            return month
        except ValueError:
            raise ValidationError("Укажите месяц в формате ГГГГ-ММ.")

    def list(self, request):
        month = self._month(request)
        target = MonthlyTarget.objects.filter(month=month).first()
        return Response({**outlook(month, timezone.localdate(), target),
                         "target": TargetInput(target).data if target else {}})

    def create(self, request):
        serializer = TargetInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        obj, _ = MonthlyTarget.objects.update_or_create(month=self._month(request),
                                                        defaults=serializer.validated_data)
        return Response(TargetInput(obj).data)
