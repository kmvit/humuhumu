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
from core.models import Organization
from shifts.work import start_on_login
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


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@transaction.atomic
def login(request):
    proof = LoginProof(data=request.data)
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
    PinAttempt.objects.create(challenge_hash=challenge_hash, device_hash=device_hash, failed=failed)
    if failed:
        return Response(status=429 if device_failures.count() >= 5 or failures.count() >= 20 else 401)
    start_on_login(entry.user)
    refresh = RefreshToken.for_user(entry.user)
    refresh["staff_pin_id"] = entry.pk
    return Response({"access": str(refresh.access_token), "refresh": str(refresh)})
