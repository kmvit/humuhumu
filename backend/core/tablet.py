"""Подписанные запросы регистрации. Статус не даёт прав на платежи."""
import base64
import hashlib
import secrets

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from django.core import signing
from django.db import transaction
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from payments.models import Payment
from users.permissions import IsStaffRole
from .demo_access import DEMO_HOST
from .models import Organization, TabletBinding

SALT = "padacha.pos.tablet.v1"


def latest():
    return TabletBinding.objects.order_by("-generation").first()


def context(request):
    return [request.organization.pk, request.user.pk, request.organization.domain]


@api_view(["POST"])
@permission_classes([IsStaffRole])
def challenge(request):
    token = signing.dumps([context(request), secrets.token_hex(24)], salt=SALT)
    return Response({"challenge": token})


class Proof(serializers.Serializer):
    action = serializers.ChoiceField(choices=["status", "bind", "replace", "revoke"])
    generation = serializers.IntegerField(min_value=0, max_value=2**63 - 1)
    challenge = serializers.CharField(max_length=1024)
    public_key = serializers.CharField(max_length=160)
    signature = serializers.CharField(max_length=128)


class CommandProof(Proof):
    action = serializers.CharField(max_length=120)


def verify_active_command(request, proof, action):
    serializer = CommandProof(data=proof)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    verify(request, data)
    org = Organization.objects.select_for_update().get(pk=request.organization.pk)
    current = latest()
    if (not org.is_active or org.domain != request.organization.domain or data["action"] != action
            or current is None or not current.public_key or current.generation != data["generation"]
            or current.public_key != data["public_key"]):
        raise PermissionDenied("Команда доступна с действующего главного планшета.")


def verify(request, data):
    try:
        scope, _ = signing.loads(data["challenge"], salt=SALT, max_age=90)
        if scope != context(request):
            raise ValueError
        raw = base64.b64decode(data["public_key"], validate=True)
        key = serialization.load_der_public_key(raw)
        if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
            raise ValueError
        canonical = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        if base64.b64encode(canonical).decode() != data["public_key"]:
            raise ValueError
        message = "padacha.pos.v1\n{challenge}\n{action}\n{generation}".format(**data)
        key.verify(base64.b64decode(data["signature"], validate=True), message.encode(), ec.ECDSA(hashes.SHA256()))
    except (ValueError, signing.BadSignature, InvalidSignature, UnsupportedAlgorithm):
        raise PermissionDenied("Подпись устройства недействительна или устарела.")


def result(row, key, demo):
    active = row.public_key if row else ""
    return Response({
        "state": "free" if not active else "mine" if active == key else "other",
        "generation": row.generation if row else 0,
        "fingerprint": hashlib.sha256(active.encode()).hexdigest()[:12] if active else "",
        "demo": demo,
    })


@api_view(["POST"])
@permission_classes([IsStaffRole])
def binding(request):
    from payments.tablet_simulator import enabled

    proof = Proof(data=request.data)
    proof.is_valid(raise_exception=True)
    data = proof.validated_data
    verify(request, data)
    action, key = data["action"], data["public_key"]
    demo = (
        (settings.DEMO_STAND and not enabled(request))
        or request.organization.domain.lower().rstrip(".") == DEMO_HOST
        or Organization.normalize_host(request.get_host()) == DEMO_HOST
    )
    if action == "status":
        return result(latest(), key, demo)
    if demo or request.user.role != "admin":
        raise PermissionDenied()

    # Lock the parent even during first registration, when there is no device row yet.
    with transaction.atomic():
        org = Organization.objects.select_for_update().get(pk=request.organization.pk)
        if not org.is_active or org.domain != request.organization.domain:
            raise PermissionDenied()
        current = latest()
        generation = current.generation if current else 0
        active = current.public_key if current else ""
        if (data["generation"] != generation or (action == "bind") != (not active)
                or (action == "replace" and active == key)):
            return Response({"code": "stale_binding"}, status=409)
        if active and Payment.objects.filter(status=Payment.Status.PENDING).exists():
            return Response({"code": "pending_payment"}, status=409)
        row = TabletBinding.objects.create(
            generation=generation + 1, action=action, actor_id=request.user.pk,
            public_key="" if action == "revoke" else key,
        )
        return result(row, key, False)
