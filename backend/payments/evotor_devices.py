"""Подключение Эвотора в пределах одного заведения."""
import re
import secrets
from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from core.models import SiteSettings
from .models import EvotorCheckout, EvotorConnection, EvotorDevice

MIN_VERSION = 33


class Conflict(APIException):
    status_code = 409


def venue_guard(request):
    org = getattr(request, 'organization', None)
    host = request.get_host().split(':')[0].lower()
    if not org or not org.is_active or org.domain != host or host in getattr(settings, 'EVOTOR_CLOUD_EXCLUDED_HOSTS', ()):
        raise PermissionDenied('Подключение кассы для этого заведения недоступно.')
    return org


def host_enabled(domain):
    return not settings.EVOTOR_DIRECT_HOSTS or domain in settings.EVOTOR_DIRECT_HOSTS


def direct_setup(site):
    if settings.EVOTOR_DIRECT_HOSTS:
        # На пилотном домене владелец подключает новую кассу вместо тестовой.
        return host_enabled(site.organization.domain) and site.kassa in (SiteSettings.Kassa.NONE, SiteSettings.Kassa.EVOTOR)
    return site.kassa == SiteSettings.Kassa.NONE or site.uses_direct_evotor


def locked_connection():
    return EvotorConnection.objects.select_for_update().get_or_create(
        organization=SiteSettings.load().organization,
    )[0]


def settings_data(site, link):
    org = site.organization
    return dict(device_id=str(link.device_id or ""), tax=link.tax, revision=link.revision,
                venue_id=str(org.pk), venue_name=org.name, venue_host=org.domain,
                payment_timing="before" if site.prepay_required else "after")


def _idle(device_id):
    if device_id and EvotorCheckout.objects.filter(device_id=device_id).exclude(
        state__in=["paid", "returned"],
    ).exists():
        raise Conflict("Завершите или верните счета этой кассы и сверьте открытый чек.")


def revoke(site, link, device_id):
    device = EvotorDevice.objects.select_for_update().filter(pk=device_id).first()
    if not device:
        raise PermissionDenied("Касса не найдена в этом заведении.")
    _idle(device.pk)
    if not device.revoked_at:
        device.revoked_at = timezone.now()
        device.save(update_fields=["revoked_at"])
    if link.device_id == device.pk:
        link.device = None
        link.tax = ""
        link.revision += 1
        link.save(update_fields=["device", "tax", "revision"])
        if site.uses_direct_evotor:
            site.kassa = SiteSettings.Kassa.NONE
            site.save(update_fields=["kassa"])


@transaction.atomic
def manage(action, body, user):
    if user.role != "admin":
        raise PermissionDenied("Требуются права владельца.")
    site = SiteSettings.objects.select_for_update().get(organization_id=user.organization_id)
    if not direct_setup(site):
        raise Conflict("Сначала отключите прежнюю кассу в настройках оплаты.")
    link = locked_connection()
    if action == "settings":
        return settings_data(site, link)
    if action == "pair":
        code = f"{secrets.randbelow(100000000):08}"
        link.code_hash = make_password(code)
        link.expires_at = timezone.now() + timedelta(minutes=5)
        link.failures = 0
        link.paired = None
        link.save()
        return {"code": code, "expires": link.expires_at.timestamp()}
    try:
        device_id = UUID(str(body["device_id"])) if body.get("device_id") != "" else None
    except (KeyError, ValueError):
        raise ValidationError("Некорректная касса.")
    if action == "revoke":
        revoke(site, link, device_id)
        return {"revoked": True}
    if action != "settings-save":
        raise ValidationError("Неизвестная операция.")
    if type(body.get("revision")) is not int or body["revision"] != link.revision:
        raise Conflict("Настройки изменились. Обновите страницу.")
    tax = body.get("tax")
    if device_id:
        if not EvotorDevice.objects.filter(pk=device_id, revoked_at=None).exists():
            raise ValidationError("Выберите подключённую кассу.")
        if tax not in ("NO_VAT", "VAT_0", "VAT_10"):
            raise ValidationError("Проверьте ставку НДС.")
    elif tax != "":
        raise ValidationError("При отключении очистите ставку НДС.")
    if link.device_id != device_id or link.tax != tax:
        _idle(link.device_id)
    link.device_id, link.tax = device_id, tax
    link.revision += 1
    link.save(update_fields=["device", "tax", "revision"])
    site.kassa = SiteSettings.Kassa.EVOTOR if device_id else SiteSettings.Kassa.NONE
    site.evotor_backend = SiteSettings.EvotorBackend.DIRECT
    site.save(update_fields=["kassa", "evotor_backend"])
    return settings_data(site, link)


@transaction.atomic
def pair(site, body):
    if not direct_setup(site):
        raise PermissionDenied("Подключение Эвотора недоступно.")
    secret, code = body.get("secret"), body.get("code")
    if not isinstance(secret, str) or not re.fullmatch("[0-9a-f]{64}", secret):
        raise ValidationError("Некорректный ключ кассы.")
    link = EvotorConnection.objects.select_for_update().filter(expires_at__gt=timezone.now(), failures__lt=5).first()
    if not link:
        return None
    valid = isinstance(code, str) and re.fullmatch("[0-9]{8}", code) and check_password(code, link.code_hash)
    device = link.paired
    if not valid or (device and (device.revoked_at or not check_password(secret, device.token_hash))):
        link.failures += 1
        link.save(update_fields=["failures"])
        return None  # Зафиксировать неудачную попытку до ответа 403.
    if not device:
        device = EvotorDevice.objects.create(name="Эвотор", token_hash=make_password(secret),
                                             app_version=str(body["version_code"]), last_seen=timezone.now())
        link.paired = device
        link.save(update_fields=["paired"])
    return dict(device_id=str(device.pk), venue_id=str(site.organization_id),
                venue_host=site.organization.domain, venue_name=site.organization.name)


def devices():
    return [dict(id=str(d.pk), active=int(not d.revoked_at), seen=d.last_seen.timestamp() if d.last_seen else None)
            for d in EvotorDevice.objects.all()]
