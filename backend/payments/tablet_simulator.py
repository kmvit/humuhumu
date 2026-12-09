from decimal import Decimal
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction

from core.models import SiteSettings
from orders.models import Order

from .models import Payment
from .services import PaymentError, apply_payment_result, pending_order_payments


PROVIDER = "pos_simulator"


def enabled(request, site=None):
    if not (request and settings.DEBUG and settings.DEMO_STAND and settings.POS_PAYMENT_SIMULATOR):
        return False
    host = urlsplit("//" + request.get_host()).hostname
    if host not in {"localhost", "127.0.0.1", "::1", "10.0.2.2"}:
        return False
    site = site or SiteSettings.load()
    return (
        site.kassa == SiteSettings.Kassa.NONE
        and not site.online_payment_on
        and host not in settings.EVOTOR_LAN_HOSTS
        and host not in settings.EVOTOR_LAN_PAYMENT_HOSTS
    )


def latest_attempt(order):
    return Payment.objects.filter(order=order, purpose=Payment.Purpose.ORDER, provider=PROVIDER).order_by("-pk").first()


def attempt_state(payment):
    if payment is None:
        return "idle"
    if payment.status == Payment.Status.PENDING or payment.review_reason:
        return "reconcile"
    if payment.status == Payment.Status.SUCCEEDED:
        return "paid"
    return "declined"


@transaction.atomic
def start(order, *, key, amount: Decimal, scenario, method, user):
    order = Order.objects.select_for_update().get(pk=order.pk)
    external_id = f"pos-sim:{order.pk}:{key}"
    same = Payment.objects.filter(order=order, provider=PROVIDER, external_id=external_id).first()
    if same is not None:
        return same
    current = latest_attempt(order)
    if attempt_state(current) in ("paid", "reconcile"):
        return current
    if order.status != Order.Status.OPEN or order.paid_at or not order.is_ready:
        raise PaymentError("Расчёт доступен для готового неоплаченного заказа.")
    if getattr(getattr(order, "fulfillment", None), "method", None) == "delivery":
        raise PaymentError("Доставка оплачивается в своём разделе.")
    if order.payable != amount:
        raise PaymentError("Сумма изменилась. Обновите заказ перед расчётом.")
    if pending_order_payments(order).exists():
        raise PaymentError("По заказу уже идёт расчёт.")
    payment = Payment.objects.create(
        order=order, purpose=Payment.Purpose.ORDER, provider=PROVIDER,
        status=Payment.Status.PENDING, external_id=external_id, method=method, amount=amount,
        kassa_meta={"simulated_charge": scenario != "declined"},
    )
    if scenario != "lost":
        apply_payment_result(payment, success=scenario == "success", user=user, keep_open=True)
        payment.refresh_from_db()
    return payment


@transaction.atomic
def reconcile(order, *, attempt_id, user):
    order = Order.objects.select_for_update().get(pk=order.pk)
    current = latest_attempt(order)
    if current is None or current.pk != attempt_id:
        raise PaymentError("Попытка изменилась. Обновите статус расчёта.")
    if current.status == Payment.Status.PENDING and current.kassa_meta.get("simulated_charge") is True:
        apply_payment_result(current, success=True, user=user, keep_open=True)
        current.refresh_from_db()
    return current
