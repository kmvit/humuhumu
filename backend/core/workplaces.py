"""Pair a tablet with a workplace independently of the cash hardware binding."""

import base64
import re
import secrets
from datetime import timedelta
from io import BytesIO

import qrcode
from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from users.permissions import IsAdminRole, IsStaffRole

from . import tablet
from .demo_access import DEMO_HOST
from .models import Organization, SiteSettings, Workplace
from .plans import features

ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CODE = re.compile(f"[{ALPHABET}]{{12}}")
WORKPLACE_ROLES = {
    Workplace.Purpose.ORDERS: {"admin", "waiter"},
    Workplace.Purpose.KITCHEN: {"admin", "cook"},
    Workplace.Purpose.BAR: {"admin", "bar"},
}


class WorkplaceInput(serializers.Serializer):
    name = serializers.CharField(max_length=60)
    purpose = serializers.ChoiceField(choices=Workplace.Purpose.choices)


def cafe():
    return SiteSettings.load().service_mode == SiteSettings.ServiceMode.HALL


def check_registration(request):
    if settings.DEMO_STAND or request.organization.domain == DEMO_HOST:
        raise PermissionDenied("Подключение планшетов отключено в демо.")
    if not cafe():
        raise PermissionDenied("Рабочие места доступны в режиме кафе с залом.")


def digest(org_id, code):
    return salted_hmac("padacha.workplace.invite", f"{org_id}:{code}", algorithm="sha256").hexdigest()


def venue_host(request):
    return request.organization.domain or Organization.normalize_host(request.get_host())


def describe(row):
    if row.revoked_at:
        state = "disconnected"
    elif row.paired_at:
        state = "connected"
    elif row.invite_expires_at and row.invite_expires_at > timezone.now():
        state = "waiting"
    else:
        state = "expired"
    return {"id": row.pk, "name": row.name, "purpose": row.purpose, "state": state}


def issue(row, host):
    code = "".join(secrets.choice(ALPHABET) for _ in range(12))
    row.invite_digest = digest(row.organization_id, code)
    row.invite_expires_at = timezone.now() + timedelta(minutes=10)
    row.save()
    qr = qrcode.make(f"padacha-workplace:{host}:{code}")
    png = BytesIO()
    qr.save(png, format="PNG")
    return {"workplace": describe(row), "code": code, "expires_at": row.invite_expires_at,
            "qr": base64.b64encode(png.getvalue()).decode("ascii")}


@api_view(["GET", "POST"])
@permission_classes([IsAdminRole])
def manage(request):
    check_registration(request)
    if request.method == "GET":
        rows = Workplace.objects.order_by("name", "id")
        return Response([describe(row) for row in rows])
    form = WorkplaceInput(data=request.data)
    form.is_valid(raise_exception=True)
    if form.validated_data["purpose"] != Workplace.Purpose.ORDERS and "stations" not in features():
        raise ValidationError({"detail": "Экраны кухни и бара недоступны на текущем тарифе."})
    row = Workplace(organization=request.organization, **form.validated_data)
    return Response(issue(row, venue_host(request)), status=201)


@api_view(["POST"])
@permission_classes([IsAdminRole])
@transaction.atomic
def reissue(request, pk):
    check_registration(request)
    row = get_object_or_404(Workplace.objects.select_for_update(), pk=pk)
    if row.paired_at or row.revoked_at:
        raise ValidationError({"detail": "Создайте новое рабочее место для другого планшета."})
    return Response(issue(row, venue_host(request)))


@api_view(["POST"])
@permission_classes([IsAdminRole])
@transaction.atomic
def disconnect(request, pk):
    row = get_object_or_404(Workplace.objects.select_for_update(), pk=pk)
    if not row.revoked_at:
        row.revoked_at = timezone.now()
        row.invite_digest = None
        row.invite_expires_at = None
        row.save(update_fields=["revoked_at", "invite_digest", "invite_expires_at"])
    return Response(describe(row))


@api_view(["POST"])
@permission_classes([IsStaffRole])
def device(request):
    proof = tablet.CommandProof(data=request.data)
    proof.is_valid(raise_exception=True)
    signed = proof.validated_data
    tablet.verify(request, signed)
    action, key = signed["action"], signed["public_key"]
    if action == "workplace-status":
        row = Workplace.objects.filter(public_key=key, revoked_at__isnull=True).first()
        if row is None:
            revoked = Workplace.objects.filter(public_key=key, revoked_at__isnull=False).exists()
            return Response({"workplace": None, "disconnected": revoked})
        return workplace_for_employee(request, row)
    command, _, code = action.partition(":")
    if command != "workplace-pair" or not CODE.fullmatch(code):
        raise ValidationError({"detail": "Проверьте код подключения."})
    check_registration(request)
    return pair(request, key, code)


def workplace_for_employee(request, row):
    compatible = request.user.role in WORKPLACE_ROLES[row.purpose]
    enabled = cafe() and (row.purpose == Workplace.Purpose.ORDERS or "stations" in features())
    return Response({"workplace": describe(row), "allowed": compatible and enabled})


@transaction.atomic
def pair(request, key, code):
    Organization.objects.select_for_update().get(pk=request.organization.pk)
    row = Workplace.objects.select_for_update().filter(invite_digest=digest(request.organization.pk, code)).first()
    if row is None or row.revoked_at or not row.invite_expires_at or row.invite_expires_at <= timezone.now():
        raise ValidationError({"detail": "Код недействителен или просрочен. Запросите новый у владельца."})
    if request.user.role not in WORKPLACE_ROLES[row.purpose]:
        raise PermissionDenied("Войдите под сотрудником с правами для этого рабочего места.")
    if row.purpose != Workplace.Purpose.ORDERS and "stations" not in features():
        raise PermissionDenied("Экраны кухни и бара недоступны на текущем тарифе.")
    if row.public_key and row.public_key != key:
        raise ValidationError({"detail": "Этот код уже использован."})
    if row.public_key is None:
        if Workplace.objects.filter(public_key=key, revoked_at__isnull=True).exists():
            raise ValidationError({"detail": "Сначала отключите прежнее рабочее место в кабинете владельца."})
        row.public_key = key
        row.paired_at = timezone.now()
        row.save(update_fields=["public_key", "paired_at"])
    return workplace_for_employee(request, row)
