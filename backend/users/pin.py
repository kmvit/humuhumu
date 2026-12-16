"""PIN сотрудника действует на всех Android-планшетах заведения."""
import hashlib
import re
import secrets
from datetime import timedelta

from django.core import signing
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework import serializers
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken

from core import tablet
from core.models import Organization, SiteSettings
from core.workplaces import ROLE_SCREEN, enabled
from shifts.models import ShiftMember
from shifts.work import change_work_shift, current_work_member, start_on_login
from .models import PinAttempt, StaffPin


def digest(org_id, pin):
    return salted_hmac("padacha.staff.pin.v1", f"{org_id}:{pin}", algorithm="sha256").hexdigest()


class PinField(serializers.Field):
    def to_internal_value(self, value):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{6}", value):
            raise serializers.ValidationError("Введите 6 цифр.")
        return value


def set_pin(user, pin):
    if pin is None:
        StaffPin.objects.filter(user=user).delete()
        return
    try:
        with transaction.atomic():
            # A new row revokes existing PIN sessions. On conflict the old row survives.
            StaffPin.objects.filter(user=user).delete()
            StaffPin.objects.create(user=user, organization_id=user.organization_id,
                                    digest=digest(user.organization_id, pin))
    except IntegrityError as exc:
        if getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None) != "unique_staff_pin_per_org":
            raise
        raise serializers.ValidationError({"pin": "Этот PIN уже занят. Выберите другой."}) from exc


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def challenge(request):
    token = signing.dumps([tablet.context(request), secrets.token_hex(24)], salt=tablet.SALT)
    return Response({"challenge": token})


class LoginProof(tablet.CommandProof):
    action = serializers.ChoiceField(choices=["staff-login"])
    pin = PinField()


class SharedProof(LoginProof):
    # The signed generation identifies the exact shift when closing.
    action = serializers.ChoiceField(choices=[
        "shared-join", "shared-close", *("shared-join-" + role for role in ROLE_SCREEN),
    ])
    order_snapshot = serializers.RegexField(r"^[0-9a-f]{64}$", required=False)


def shared_session(user, data):
    if data["action"] == "shared-close":
        state, conflict = change_work_shift(user, {
            "action": "close", "member_id": data["generation"],
            "order_snapshot": data.get("order_snapshot"),
        })
        if conflict:
            return Response({"detail": conflict, "work_shift": state}, status=409)
        return Response(state)

    if user.role not in ROLE_SCREEN or not enabled(SiteSettings.load(), ROLE_SCREEN[user.role]):
        return Response({"detail": "Для этой роли нет общего рабочего места."}, status=403)
    start_on_login(user)
    member = current_work_member(user, timezone.localdate())
    if not member or not member.work_started_at or member.work_ended_at:
        return Response({"detail": "Смена за этот день уже закрыта."}, status=409)
    return member


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@transaction.atomic
def login(request, shared=False):
    proof = (SharedProof if shared else LoginProof)(data=request.data)
    proof.is_valid(raise_exception=True)
    data = proof.validated_data
    # The signing key identifies an installation for throttling, not a payment terminal.
    tablet.verify(request, data)
    org = Organization.objects.select_for_update().get(pk=request.organization.pk)
    if not org.is_active or org.domain != request.organization.domain:
        raise PermissionDenied()
    challenge_hash = hashlib.sha256(data["challenge"].encode()).hexdigest()
    device_hash = hashlib.sha256(data["public_key"].encode()).hexdigest()
    recent = PinAttempt.objects.filter(organization=org)
    recent.filter(created_at__lt=timezone.now() - timedelta(minutes=5)).delete()
    if recent.filter(challenge_hash=challenge_hash).exists():
        raise PermissionDenied()
    # Limit across installations too. A new key must not reset the venue-wide budget.
    failures = recent.filter(failed=True)
    device_failures = failures.filter(device_hash=device_hash)
    if device_failures.count() >= 5 or failures.count() >= 20:
        return Response(status=429)
    entry = StaffPin.objects.select_related("user").filter(
        digest=digest(org.pk, data["pin"]), user__organization=org, user__is_active=True,
        user__is_superuser=False, user__is_platform_admin=False,
    ).first()
    failed = not entry or not entry.user.is_staff_role
    if shared and not failed:
        if data["action"] == "shared-close":
            failed = not ShiftMember.objects.filter(pk=data["generation"], user=entry.user).exists()
        elif data["action"] != "shared-join":
            failed = data["action"] != "shared-join-" + entry.user.role
    PinAttempt.objects.create(challenge_hash=challenge_hash, device_hash=device_hash, failed=failed)
    if failed:
        return Response(status=429 if device_failures.count() >= 5 or failures.count() >= 20 else 401)
    if shared:
        member = shared_session(entry.user, data)
        if isinstance(member, Response):
            return member
    else:
        start_on_login(entry.user)
    refresh = RefreshToken.for_user(entry.user)
    refresh["staff_pin_id"] = entry.pk
    result = {}
    if shared:
        refresh["shared_member"] = member.pk
        refresh["shared_role"] = entry.user.role
        result.update(member_id=member.pk, started_at=timezone.localtime(member.work_started_at).isoformat(),
                      id=entry.user_id, username=entry.user.username, role=entry.user.role,
                      name=entry.user.first_name or entry.user.username)
    return Response({**result, "access": str(refresh.access_token), "refresh": str(refresh)})
