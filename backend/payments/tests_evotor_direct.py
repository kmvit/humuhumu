from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.hashers import make_password
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APITestCase, APITransactionTestCase

from catalog.models import Category, Product, ProductVariant
from core.models import Organization, SiteSettings
from core.tenancy import organization_context
from orders.models import Order
from users.models import User

from . import evotor_checkout as direct
from . import tests_evotor_cloud, tests_evotor_refunds, tests_kassa, tests_order_payment_races
from .evotor_cloud_orders import reserve
from .models import AcquiringCredentials, EvotorCheckout, EvotorDevice, EvotorLanTransfer, EvotorReceiptAttempt, Payment
from .services import PaymentError, record_manual_payment, start_terminal_payment


class Fixture:
    call = tests_evotor_cloud.CloudBridgeTests.call

    def setUp(self):
        tests_evotor_cloud.CloudBridgeTests.setUp(self)
        self.site = SiteSettings.load()
        self.site.plan = self.site.service_mode = "hall"
        self.site.workplaces = ["orders"]
        self.site.evotor_backend = "direct"
        self.site.save()
        self.order.table = "7"
        self.order.save(update_fields=["table"])
        self.device = EvotorDevice.objects.create(name="ST-5", token_hash=make_password("local-token"))
        self.args = dict(amount=Decimal("246.90"), tax="NO_VAT", request_id=uuid4())
        self.receipt = str(uuid4())
        self.attempt = uuid4()

    def enqueue(self):
        return direct.enqueue(self.order.pk, self.device.pk, self.user, **self.args)

    def open(self):
        checkout = self.enqueue()
        direct.claim(checkout.pk, self.device.pk, self.user)
        return direct.begin_opening(checkout.pk, self.device.pk, self.user, attempt_id=self.attempt)

    def result(self, status, **changes):
        data = dict(status=status, receipt_uuid=self.receipt)
        if status == "receipt_paid":
            data.update(order_id=self.order.pk, device_id=str(self.device.pk), session_number=7,
                        receipt_number="13", method="card", amount="246.90")
        data.update(changes)
        return direct.record_attempt(self.args["request_id"], self.device.pk, self.attempt, data)


@override_settings(ALLOWED_HOSTS=["demo.padacha.ru"])
class DirectTests(Fixture, APITestCase):
    def test_isolated_device_and_staff(self):
        self.assertEqual(direct.authenticate_device(self.device.pk, "local-token"), self.device)
        with self.assertRaises(PermissionDenied):
            direct.authenticate_device(self.device.pk, "wrong")
        cook = User.objects.create_user("cook-direct", role="cook")
        with self.assertRaises(PermissionDenied):
            direct.enqueue(self.order.pk, self.device.pk, cook, **self.args)
        checkout = self.enqueue()
        other = Organization.objects.create(name="Другая", slug="other-direct", domain="other.example")
        with organization_context(other):
            self.assertFalse(EvotorCheckout.objects.exists())
            with self.assertRaises(PermissionDenied):
                direct.authenticate_device(self.device.pk, "local-token")
            foreign = User.objects.create_user("other-admin", role="admin")
        with organization_context(self.org):
            with self.assertRaises(PermissionDenied):
                direct.claim(checkout.pk, self.device.pk, foreign)
            self.device.revoked_at = timezone.now()
            self.device.save()
            with self.assertRaises(PermissionDenied):
                direct.claim(checkout.pk, self.device.pk, self.user)

    def test_legacy_order_survives_direct_switch(self):
        self.site.evotor_backend = "legacy"
        self.site.save()
        body = {"order_id": self.order.pk, **self.body}
        transfer = self.call("prepare", body)
        self.assertEqual(transfer.status_code, 200, transfer.data)
        self.site.evotor_backend = "direct"
        self.site.save()
        with self.assertRaises(ValidationError):
            self.enqueue()
        tests_evotor_cloud.CloudBridgeTests.check_cloud_lifecycle(self)
        self.assertFalse(EvotorCheckout.objects.exists())

    def test_three_providers_share_database_without_sharing_checkout(self):
        self.open()
        legacy = Organization.objects.create(name="Стойка", slug="old-counter", domain="old.example")
        aqsi = Organization.objects.create(name="Зал", slug="aqsi-hall", domain="aqsi.example")
        with organization_context(legacy):
            site = SiteSettings.load()
            site.kassa = "evotor_cloud"
            site.service_mode = "counter"
            site.save()
            reserve(Order.objects.create(total=100), site)
            self.assertNotIn("backend", EvotorLanTransfer.objects.get().payload)
            self.assertFalse(EvotorCheckout.objects.exists())
            self.assertFalse(EvotorDevice.objects.exists())
        with organization_context(aqsi):
            site = SiteSettings.load()
            site.kassa = "aqsi"
            site.evotor_backend = "direct"
            site.save()
            credentials = AcquiringCredentials(provider="aqsi")
            credentials.set_values({"api_key": tests_kassa.KEY})
            credentials.save()
            order = Order.objects.create(total=100)
            product = Product.objects.create(name="Латте", category=Category.objects.create(name="Кофе"))
            variant = ProductVariant.objects.create(product=product, price=100)
            order.items.create(variant=variant, unit_price=100, quantity=1)
            reserve(order, site)
            with patch("payments.providers.httpx.request", side_effect=tests_kassa.FakeAqsi()):
                self.assertEqual(start_terminal_payment(order).provider, "aqsi")
            self.assertFalse(EvotorLanTransfer.objects.exists())
            self.assertFalse(EvotorCheckout.objects.exists())
            self.assertFalse(EvotorReceiptAttempt.objects.exists())
        with organization_context(self.org):
            self.result("receipt_paid")
            self.assertEqual(Payment.objects.get().order_id, self.order.pk)

    def test_repeated_confirmation_preserves_stock_and_rejects_changed_discount(self):
        tests_evotor_refunds.RefundTests.stock(self)
        self.open()
        Order.objects.filter(pk=self.order.pk).update(bonus_spent=1)
        with self.assertRaises(ValidationError):
            self.result("receipt_paid")
        self.assertFalse(Payment.objects.exists())
        Order.objects.filter(pk=self.order.pk).update(bonus_spent=0)
        self.result("receipt_paid")
        self.result("receipt_paid")
        self.ingredient.refresh_from_db()
        self.assertEqual(self.ingredient.quantity, Decimal("9.964"))
        self.assertEqual(Payment.objects.count(), 1)

    def test_postpay_order_waits_for_readiness(self):
        self.site.service_mode = self.site.plan = "counter"
        self.site.prepay_required = False
        self.site.save()
        reserve(self.order, self.site)
        with self.assertRaises(ValidationError):
            self.enqueue()
        self.order.items.update(status="ready")
        self.order.food_ready_at = self.order.drinks_ready_at = timezone.now()
        self.order.save()
        checkout, allowed = self.open()
        self.assertTrue(allowed)
        self.assertEqual(checkout.payment_timing, "after")
        self.result("receipt_paid")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "open")
        self.assertIsNone(self.order.closed_at)

    def test_queued_bill_protects_table_and_legacy_routes(self):
        checkout = self.enqueue()
        self.assertEqual(self.enqueue().pk, checkout.pk)
        self.assertEqual(self.call("prepare", {"order_id": self.order.pk, **self.body}).status_code, 400)
        for action, data in [("move", {"table": "8"}), ("item_qty", {"item_id": self.item.pk, "quantity": 3})]:
            response = self.client.patch(f"/api/orders/{self.order.pk}/{action}/", data, format="json", **self.headers)
            self.assertEqual(response.status_code, 400, response.data)
        direct.return_bill(checkout.pk, self.device.pk, self.user)
        self.assertFalse(EvotorLanTransfer.objects.exists())
        self.assertEqual(self.enqueue().state, "returned")
        self.args["request_id"] = uuid4()
        self.assertEqual(self.enqueue().state, "queued")

    def test_stale_price_pending_payment_and_modified_guest(self):
        self.args["amount"] = Decimal("1.00")
        with self.assertRaises(ValidationError):
            self.enqueue()
        self.args["amount"] = Decimal("246.90")
        pending = Payment.objects.create(order=self.order, purpose="order", amount=self.args["amount"], provider="aqsi")
        with self.assertRaises(ValidationError):
            self.enqueue()
        pending.status = "cancelled"
        pending.save()
        checkout = self.enqueue()
        direct.claim(checkout.pk, self.device.pk, self.user)
        self.order.items.update(guest=2)
        with self.assertRaises(ValidationError):
            direct.begin_opening(checkout.pk, self.device.pk, self.user, attempt_id=self.attempt)
        self.assertFalse(EvotorReceiptAttempt.objects.exists())

    def test_marked_water_is_held_before_sdk(self):
        self.variant.water_gtin = "04601234567893"
        self.variant.save()
        checkout, allowed = self.open()
        self.assertEqual((checkout.state, allowed), ("marking", False))
        self.assertFalse(EvotorReceiptAttempt.objects.exists())
        direct.return_bill(checkout.pk, self.device.pk, self.user)

    def test_reconcile_requires_matching_clearance_and_new_attempt(self):
        checkout, allowed = self.open()
        self.assertTrue(allowed)
        args = checkout.pk, self.device.pk, self.user
        self.assertFalse(direct.begin_opening(*args, attempt_id=self.attempt)[1])
        self.result("receipt_opened")
        self.assertEqual(self.result("error").state, "reconcile")
        with self.assertRaises(ValidationError):
            direct.return_bill(*args)
        with self.assertRaises(ValidationError):
            direct.begin_opening(*args, attempt_id=uuid4())
        with self.assertRaises(ValidationError):
            self.result("receipt_cleared", receipt_uuid=str(uuid4()), clear_evidence="empty_unpaid_draft")
        with self.assertRaises(ValidationError):
            self.result("receipt_cleared")
        self.result("receipt_cleared", clear_evidence="deleted_event_and_absent")
        self.assertFalse(direct.begin_opening(*args, attempt_id=self.attempt)[1])
        self.attempt = uuid4()
        self.assertTrue(direct.begin_opening(*args, attempt_id=self.attempt)[1])
        with self.assertRaises(ValidationError):
            self.result("receipt_paid")
        self.receipt = str(uuid4())
        self.result("receipt_paid")
        self.assertEqual(Payment.objects.count(), 1)

    def test_switch_to_aqsi_preserves_pending_direct_sale(self):
        self.open()
        self.site.kassa = "aqsi"
        self.site.save()
        with self.assertRaises(PaymentError):
            start_terminal_payment(self.order)
        with self.assertRaises(PaymentError):
            record_manual_payment(self.order, "cash")
        with self.assertRaises(ValidationError):
            self.result("receipt_paid", amount="1.00")
        self.assertFalse(Payment.objects.exists())
        for _ in range(2):
            self.assertEqual(self.result("receipt_paid").state, "paid")
        self.assertEqual(Payment.objects.get().provider, "evotor_cloud")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "paid")

    def test_counter_prepayment_keeps_order_until_handoff(self):
        self.site.service_mode = self.site.plan = "counter"
        self.site.prepay_required = True
        self.site.save()
        reserve(self.order, self.site)
        bill = self.enqueue()
        direct.return_bill(bill.pk, self.device.pk, self.user)
        self.assertTrue(EvotorLanTransfer.objects.get().payload["lifecycle"])
        self.args["request_id"] = uuid4()
        self.open()
        self.result("receipt_paid")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "open")
        self.assertIsNotNone(self.order.paid_at)
        self.assertIsNone(self.order.closed_at)

    def test_database_guards_device_checkout_and_receipt(self):
        checkout, _ = self.open()
        other = Order.objects.create(table="8", total="246.90")
        fields = dict(device=self.device, created_by=self.user, amount=checkout.amount,
                      mode="hall", snapshot=checkout.snapshot)
        with self.assertRaises(IntegrityError), transaction.atomic():
            EvotorCheckout.objects.create(order=self.order, **fields)
        queued = EvotorCheckout.objects.create(order=other, **fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            EvotorReceiptAttempt.objects.create(checkout=queued, device=self.device)
        self.result("receipt_paid")
        with self.assertRaises(IntegrityError), transaction.atomic():
            EvotorReceiptAttempt.objects.create(checkout=queued, device=self.device, receipt_uuid=self.receipt)


class DirectRaces(Fixture, APITransactionTestCase):
    parallel = tests_order_payment_races.OrderPaymentRaceTests.parallel

    def test_concurrent_retries(self):
        first, second = self.parallel(self.enqueue)
        self.assertEqual(first.pk, second.pk)
        direct.claim(first.pk, self.device.pk, self.user)
        attempts = self.parallel(lambda: direct.begin_opening(
            first.pk, self.device.pk, self.user, attempt_id=self.attempt,
        ))
        self.assertCountEqual([allowed for _, allowed in attempts], [True, False])
        self.parallel(lambda: self.result("receipt_paid"))
        self.assertEqual(Payment.objects.count(), 1)
