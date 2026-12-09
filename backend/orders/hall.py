import math

from django.db import transaction
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from core.models import Organization, SiteSettings
from core.tenancy import current_organization
from users.models import User
from users.permissions import IsWaiterOrAdmin
from .models import HallPlan, Table


class Geometry(serializers.Serializer):
    angle = serializers.FloatField(required=False, min_value=-360, max_value=360)
    x = serializers.IntegerField(min_value=0, max_value=10000)
    y = serializers.IntegerField(min_value=0, max_value=10000)


class Interior(Geometry):
    kind = serializers.ChoiceField(choices=["wall", "window", "door", "bar", "sofa", "plant", "column", "label"])
    width = serializers.IntegerField(min_value=1, max_value=14143)
    height = serializers.IntegerField(min_value=1, max_value=14143)
    label = serializers.CharField(max_length=40, allow_blank=True, default="")


class Placement(Geometry):
    width = serializers.IntegerField(min_value=40, max_value=1000, required=False)
    height = serializers.IntegerField(min_value=40, max_value=1000, required=False)
    id = serializers.IntegerField(min_value=1)
    seats = serializers.IntegerField(min_value=1, max_value=12)
    round = serializers.BooleanField()
    turned = serializers.BooleanField()


class Zone(serializers.Serializer):
    width_cm = serializers.IntegerField(min_value=100, max_value=10000, default=1000)
    height_cm = serializers.IntegerField(min_value=100, max_value=10000, default=680)

    def validate(self, zone):
        for obj in zone["tables"] + zone.get("interior", []):
            if ("width" in obj) != ("height" in obj):
                raise serializers.ValidationError("Укажите оба размера.")
            w = obj.get("width", 118 if obj.get("round") else 174 if obj.get("seats", 0) > 4 else 138)
            h = obj.get("height", 118 if obj.get("round") else 98)
            if obj.get("turned"):
                w, h = h, w
            angle = math.radians(obj.get("angle", 0))
            if not math.isfinite(angle):
                raise serializers.ValidationError("Недопустимый угол.")
            c, s = abs(math.cos(angle)), abs(math.sin(angle))
            limits = (("x", zone["width_cm"], w*c + h*s), ("y", zone["height_cm"], w*s + h*c))
            for axis, length, span in limits:
                if span > 2 * min(obj[axis], length - obj[axis]) + 1e-7:
                    raise serializers.ValidationError("Объект выходит за границы зала.")
        return zone


    name = serializers.CharField(max_length=40)
    interior = Interior(many=True, max_length=300, required=False)
    tables = Placement(many=True, max_length=300)


class PlanWrite(serializers.Serializer):
    revision = serializers.IntegerField(min_value=0)
    zones = Zone(many=True, max_length=30)
    publish = serializers.BooleanField()

    def validate_zones(self, zones):
        names = [zone["name"].casefold() for zone in zones]
        ids = [row["id"] for zone in zones for row in zone["tables"]]
        if len(set(names)) != len(names):
            raise serializers.ValidationError("Названия зон должны различаться.")
        if len(set(ids)) != len(ids) or Table.objects.filter(is_active=True, pk__in=ids).count() != len(ids):
            raise serializers.ValidationError("Проверьте доступность и уникальность столов.")
        return zones


@api_view(["GET", "POST"])
@permission_classes([IsWaiterOrAdmin])
@transaction.atomic
def hall_plan(request):
    admin = request.user.role == User.Role.ADMIN
    if request.method == "POST":
        if not admin:
            return Response(status=403)
        Organization.objects.select_for_update().get(pk=current_organization().pk)
    if SiteSettings.load().service_mode != SiteSettings.ServiceMode.HALL:
        return Response(status=404)
    plan = HallPlan.objects.first() or HallPlan()
    if request.method == "POST":
        data = PlanWrite(data=request.data)
        if not data.is_valid():
            return Response({"detail": "Проверьте границы объектов, размеры, названия зон и столы."}, status=400)
        values = data.validated_data
        if plan.revision != values["revision"]:
            return Response({"detail": "Схема изменилась. Обновите страницу."}, status=409)
        plan.draft = values["zones"]
        if values["publish"]:
            plan.published = plan.draft
        plan.revision += 1
        plan.save()
    names = dict(Table.objects.filter(is_active=True).values_list("pk", "name"))

    def active(zones):
        return [dict(zone, tables=[dict(row, name=names[row["id"]]) for row in zone["tables"]
                                   if row["id"] in names]) for zone in zones]

    result = {"zones": active(plan.published)}
    if admin and (request.method == "POST" or request.query_params.get("edit") == "1"):
        result.update(draft=active(plan.draft), revision=plan.revision)
    return Response(result)
