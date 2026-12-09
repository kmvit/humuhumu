from rest_framework import generics, serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from users.permissions import IsAdminRole, IsStaffRole, IsWarehouseOrAdmin

from .license import status_payload, sync_license

from .models import SiteSettings
from .serializers import PROFILE_FIELDS, SiteSettingsSerializer


class SiteSettingsView(generics.RetrieveUpdateAPIView):
    """GET /api/site/ — публичные настройки сайта (видны и до авторизации).

    PATCH /api/site/ — настройки из панели; доступно менеджеру (складу) и
    админу. Название, контакты и реквизиты — только админу.
    """

    serializer_class = SiteSettingsSerializer
    http_method_names = ["get", "patch", "head", "options"]

    def get_permissions(self):
        if self.request.method == "PATCH":
            return [IsWarehouseOrAdmin()]
        return [AllowAny()]

    def get_object(self):
        return SiteSettings.load()

    def perform_update(self, serializer):
        if "workplaces" in self.request.data and self.request.user.role != "admin":
            raise PermissionDenied("Рабочие места меняет владелец.")
        if PROFILE_FIELDS & set(self.request.data) and self.request.user.role != "admin":
            raise PermissionDenied("Название, контакты и реквизиты меняет администратор")
        serializer.save()


class ItemRemovalCodeSerializer(serializers.Serializer):
    code = serializers.RegexField(
        r"\A[0-9]{4,20}\Z", allow_blank=True, write_only=True,
        error_messages={"invalid": "Введите от 4 до 20 цифр."},
    )


@api_view(["GET", "PATCH"])
@permission_classes([IsAdminRole])
def item_removal_code(request):
    site = SiteSettings.load()
    if request.method == "PATCH":
        serializer = ItemRemovalCodeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        site.item_remove_code = serializer.validated_data["code"]
        site.save(update_fields=["item_remove_code"])
    return Response({"configured": bool(site.item_remove_code)})


@api_view(["GET"])
@permission_classes([IsStaffRole])
def license_status(request):
    """GET /api/license/status/ — статус подписки для баннеров персонала.

    Не в /api/site/: тот публичный, а «оплачено до» гостям знать незачем.
    """
    return Response(status_payload())


@api_view(["POST"])
@permission_classes([IsStaffRole])
def license_refresh(request):
    """POST /api/license/refresh/ — кнопка «Проверить оплату».

    Доступна любому сотруднику: у экрана блокировки может стоять официант,
    а не владелец. Синхронно идём на пульт и возвращаем свежий статус.
    """
    sync_license()
    return Response(status_payload())
