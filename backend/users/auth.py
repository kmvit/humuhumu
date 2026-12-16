"""Вход в границах заведения.

Логин уникален внутри заведения, а не глобально: «owner» есть у каждого
кафе, и это правильно — иначе первому клиенту достались бы удобные имена,
а остальным пришлось бы выдумывать.

Отсюда следствие: стандартный ModelBackend больше не годится — он ищет по
username во всей таблице и на двух «owner» сломается. Здесь поиск сужен
текущим заведением (его определил TenantMiddleware по домену).

Пароль сверяется всегда, даже когда пользователь не найден: иначе по
времени ответа можно было бы перебирать существующие логины.
"""
from django.contrib.auth.backends import ModelBackend
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed

from core.tenancy import current_organization_or_none
from evotor_queue.cashier_auth import cashier_authorization

from .models import User


class OrganizationBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get(User.USERNAME_FIELD)
        if username is None or password is None:
            return None

        org = current_organization_or_none()
        qs = User.objects.filter(username=username)
        from core.admin_site import is_hub_request
        if request is not None and request.path.startswith("/admin/") and is_hub_request(request):
            qs = qs.filter(is_platform_admin=True, is_superuser=True, is_staff=True)
            if qs.count() != 1:
                User().set_password(password)
                return None
        elif org is not None:
            qs = qs.filter(organization=org)
        user = qs.first()

        if user is None:
            # Холостая проверка пароля: ответ занимает столько же времени,
            # сколько для существующего логина.
            User().set_password(password)
            return None
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None

    def get_user(self, user_id):
        """Пользователь из сессии/токена обязан принадлежать заведению.

        Токен, выписанный на одном домене, не должен работать на другом —
        иначе сотрудник одного кафе ходил бы по API соседнего.
        """
        user = super().get_user(user_id)
        if user is None:
            return None
        org = current_organization_or_none()
        if org is not None and user.organization_id != org.pk:
            return None
        return user


class OrganizationJWTAuthentication(JWTAuthentication):
    """JWT, действующий только в своём заведении.

    SimpleJWT достаёт пользователя по id из токена, а id в общей базе
    сквозной — без этой проверки токен, выписанный в одном кафе, открыл бы
    API соседнего. Токены не «протухают» при этом: просто не действуют не
    на своём домене.
    """

    def get_header(self, request):
        if "X-Padacha-Cashier-Token" in request.headers:
            direct = "X-Padacha-Device" in request.headers
            cashier = cashier_authorization(request.get_host(), request.path_info, request.headers, direct=direct)
            if cashier:
                if direct and not request.path_info.startswith("/api/evotor/"):
                    from payments.evotor_api import _authenticate
                    from payments.models import EvotorConnection
                    from core.models import SiteSettings
                    device = _authenticate(request)
                    if not SiteSettings.load().uses_direct_evotor or not EvotorConnection.objects.filter(device=device).exists():
                        raise AuthenticationFailed("Касса отключена.")
                return cashier.encode("ascii")
        return super().get_header(request)

    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        org = current_organization_or_none()
        if org is not None and user.organization_id != org.pk:
            raise AuthenticationFailed(
                "Токен выдан другому заведению", code="wrong_tenant"
            )
        # Only PIN sessions depend on a live PIN.
        if "staff_pin_id" in validated_token:
            from .models import StaffPin

            if (not user.is_staff_role or user.is_superuser or user.is_platform_admin
                    or not StaffPin.objects.filter(user=user, pk=validated_token["staff_pin_id"]).exists()):
                raise AuthenticationFailed("Войдите снова.", code="pin_revoked")
        if "shared_member" in validated_token:
            from shifts.models import ShiftMember

            if user.role != validated_token.get("shared_role") or not ShiftMember.objects.filter(
                pk=validated_token["shared_member"], user=user, work_started_at__isnull=False,
                work_ended_at__isnull=True, shift__closed_at__isnull=True,
            ).exists():
                raise AuthenticationFailed("Смена завершена или роль изменилась.", code="shift_closed")
        return user
