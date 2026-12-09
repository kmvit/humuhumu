"""Payment retries use separate database connections and an in-memory bank."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.db import close_old_connections, connection, connections
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Organization, SiteSettings
from core.tenancy import organization_context
from orders.models import Order
from users.models import User
from .acquiring import Result
from .journal import day_journal
from .models import Payment
from .services import apply_bank_result


class OrderPaymentRaceTests(TransactionTestCase):
    def setUp(self):
        self.org = Organization.objects.first() or Organization.objects.create(name="Test", slug="test")
        self.org.domain = "testserver"
        self.org.save()
        site = SiteSettings.load()
        site.workplaces = ["orders"]
        site.online_payment_on = True
        site.save()
        self.order = Order.objects.create(total=Decimal("290"), status=Order.Status.UNPAID,
                                          payment_timing="before", public_token=uuid4())
        self.waiter = User.objects.create_user("waiter", role=User.Role.WAITER)
        bank_patch = patch("payments.services.get_acquirer")
        self.bank = bank_patch.start().return_value
        self.addCleanup(bank_patch.stop)
        self.bank.name = "yookassa"
        self.bank.receipt_required.return_value = False
        self.bank.create.side_effect = self.create_link
        self.bank.refund.return_value = "refund-1"

    @staticmethod
    def create_link(payment, *, return_url):
        payment.external_id = str(payment.pk)
        payment.save(update_fields=["external_id"])
        return f"https://bank.invalid/pay/{payment.pk}"

    def pay(self):
        return APIClient().post("/api/orders/pay_online/", {"token": str(self.order.public_token)})

    def parallel(self, action):
        if connection.vendor != "postgresql":
            self.skipTest("Проверка блокировок строк PostgreSQL")
        barrier = Barrier(2, timeout=10)

        def worker():
            close_old_connections()
            try:
                with organization_context(self.org):
                    barrier.wait()
                    return action()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            return [future.result(timeout=20) for future in futures]

    def test_parallel_checkout_reuses_one_link(self):
        responses = self.parallel(self.pay)
        self.assertEqual([r.status_code for r in responses], [200, 200])
        self.assertEqual(responses[0].data["payment_url"], responses[1].data["payment_url"])
        self.assertEqual(Payment.objects.filter(order=self.order).count(), 1)
        self.bank.create.assert_called_once()

    def test_refusal_allows_new_attempt(self):
        self.assertEqual(self.pay().status_code, 200)
        old = Payment.objects.get(order=self.order)
        apply_bank_result(old, Result(external_id=old.external_id, success=False))
        self.assertEqual(self.pay().status_code, 200)
        self.assertEqual(self.bank.create.call_count, 2)

    def test_legacy_pending_without_link_is_not_duplicated(self):
        Payment.objects.create(order=self.order, provider="yookassa", external_id="legacy",
                               purpose="order", amount=self.order.total)
        self.assertEqual(self.pay().status_code, 400)
        self.bank.create.assert_not_called()

    def test_confirmation_after_guest_cancels(self):
        self.assertEqual(self.pay().status_code, 200)
        payment = Payment.objects.get(order=self.order)
        response = APIClient().post("/api/orders/cancel_request/", {"token": str(self.order.public_token)})
        self.assertEqual(response.status_code, 200)
        self.order.refresh_from_db()
        closed_at = self.order.closed_at
        result = Result(external_id=payment.external_id, success=True)
        self.assertTrue(apply_bank_result(payment, result))
        self.assertFalse(apply_bank_result(payment, result))
        self.order.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CANCELLED)
        self.assertEqual(self.order.closed_at, closed_at)
        self.assertIsNone(self.order.daily_number)
        self.assertEqual(payment.status, Payment.Status.SUCCEEDED)
        self.assertIn("Нужна сверка", day_journal(timezone.localdate())["rows"][0]["status_display"])

    def test_second_historical_charge_keeps_first_payment_and_flags_extra(self):
        self.assertEqual(self.pay().status_code, 200)
        first = Payment.objects.get(order=self.order)
        extra = Payment.objects.create(order=self.order, purpose="order", provider="yookassa",
                                       amount=self.order.total, external_id="older-link")
        apply_bank_result(first, Result(external_id=first.external_id, success=True))
        self.order.refresh_from_db()
        paid_at = self.order.paid_at
        apply_bank_result(extra, Result(external_id=extra.external_id, success=True))
        self.order.refresh_from_db()
        extra.refresh_from_db()
        self.assertEqual(self.order.paid_at, paid_at)
        self.assertEqual(extra.status, Payment.Status.SUCCEEDED)
        self.assertTrue(extra.review_reason)

    def test_parallel_refund_goes_to_bank_once(self):
        self.assertEqual(self.pay().status_code, 200)
        payment = Payment.objects.get(order=self.order)
        apply_bank_result(payment, Result(external_id=payment.external_id, success=True))

        def refund():
            client = APIClient()
            client.force_authenticate(self.waiter)
            return client.post(f"/api/orders/{self.order.pk}/refund/")

        responses = self.parallel(refund)
        self.assertEqual(sorted(r.status_code for r in responses), [200, 400])
        self.bank.refund.assert_called_once()
        self.assertEqual(Payment.objects.filter(order=self.order, purpose=Payment.Purpose.REFUND).count(), 1)
