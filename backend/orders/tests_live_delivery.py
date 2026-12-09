from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import httpx
from django.utils import timezone
from rest_framework.test import APITestCase

from catalog.models import Category, Product, ProductVariant
from core.models import SiteSettings
from finance.services import report
from inventory.models import Receipt, ReceiptItem, RecipeItem, StockCategory, StockItem, StockMovement
from inventory.services import write_off_order_item
from payments.models import Payment
from payments.receipt import lines
from payments.services import apply_payment_result, refund_order
from shifts.services import day_revenue
from users.models import User

from .dashboard import totals
from .models import FulfillmentSettings, Order, YandexDispatch
from .sales import sales_report


class LiveDeliveryTests(APITestCase):
    checkout_url = "/api/fulfillment/checkout/"
    credentials_url = "/api/fulfillment/yandex/"
    queue_url = "/api/fulfillment/live/"

    def setUp(self):
        category = Category.objects.create(name="Кухня", station=Category.Station.KITCHEN)
        variant = ProductVariant.objects.create(product=Product.objects.create(name="Сэндвич", category=category), price=250)
        site = SiteSettings.load()
        site.address = "Москва, Первая улица, 10"
        site.phone = "+79990000001"
        site.email = "cafe@example.org"
        site.online_payment_on = True
        site.save()
        self.config = FulfillmentSettings.objects.create(
            pickup_enabled=True, delivery_enabled=True, delivery_fee=199, delivery_minimum=400,
            delivery_address_prefixes="Москва, Вторая улица", ordering_opens_at=time(0), ordering_closes_at=time(23, 59),
        )
        self.admin = User.objects.create_user(username="owner", role=User.Role.ADMIN)
        self.waiter = User.objects.create_user(username="waiter", role=User.Role.WAITER)
        self.cook = User.objects.create_user(username="cook", role=User.Role.COOK)
        self.payload = {
            "request_id": str(uuid4()), "method": "delivery", "name": "Иван", "phone": "+79990000002",
            "address": "Москва, Вторая улица, 2", "delivery_note": "Квартира 5",
            "items": [{"variant": variant.pk, "quantity": 2}],
        }
        online = patch("payments.acquiring.online_payment_available", return_value=True)
        online.start()
        self.addCleanup(online.stop)
        geocode = patch("orders.live_delivery.geocode_address", side_effect=lambda address, key: {
            "fullname": address, "coordinates": [37.6, 55.8],
        })
        geocode.start()
        self.addCleanup(geocode.stop)

    def save_credentials(self):
        self.client.force_authenticate(self.admin)
        result = self.client.patch(self.credentials_url, {"token": "secret-delivery-token", "geocoder_key": "secret-map-key"})
        self.client.force_authenticate(None)
        return result

    def place(self, **overrides):
        return self.client.post(self.checkout_url, {**self.payload, **overrides}, format="json")

    def ready_order(self):
        self.assertEqual(self.save_credentials().status_code, 200)
        placed = self.place()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get(pk=placed.data["id"])
        payment = Payment.objects.create(
            order=order, purpose=Payment.Purpose.ORDER, provider="tbank",
            status=Payment.Status.PENDING, amount=order.payable,
        )
        apply_payment_result(payment, success=True)
        order.refresh_from_db()
        order.items.update(status=Order.StationStatus.READY)
        return order

    def test_owner_keys_are_write_only_and_encrypted(self):
        self.assertIn(self.save_credentials().status_code, (200,))
        self.config.refresh_from_db()
        self.assertNotIn("secret-delivery-token", self.config.yandex_credentials)
        self.assertNotIn("secret-map-key", self.config.yandex_credentials)
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.client.get(self.credentials_url).status_code, 403)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(self.credentials_url).data, {
            "has_token": True, "has_geocoder_key": True, "sender_ready": True,
        })

    def test_checkout_is_idempotent_and_fiscal_total_includes_delivery(self):
        self.assertEqual(self.place().status_code, 400)
        self.save_credentials()
        rejected = self.place(address="Москва, Третья улица, 2")
        self.assertEqual(rejected.data["code"], "outside_delivery_area")
        result = self.place()
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(self.place().data["public_token"], result.data["public_token"])
        self.assertEqual(Order.objects.count(), 1)
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.UNPAID)
        self.assertEqual(order.total, Decimal("699"))
        self.assertEqual(order.recalc_total(), order.total)
        receipt_lines = lines(order, order.payable)
        self.assertTrue(receipt_lines[-1].service)
        self.assertEqual(receipt_lines[-1].price, Decimal("199"))
        self.assertEqual(sum(line.total for line in receipt_lines), order.payable)
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.client.get(self.queue_url).data, [])
        self.client.force_authenticate(self.cook)
        self.assertEqual(self.client.get(self.queue_url).status_code, 403)

    def test_reports_and_stock_for_paid_delivery_refunded_before_handoff(self):
        order = self.ready_order()
        item = order.items.get()
        stock = StockItem.objects.create(
            name="Хлеб", unit="g", category=StockCategory.objects.create(name="Продукты"),
        )
        RecipeItem.objects.create(variant=item.variant, item=stock, quantity=Decimal("100"))
        receipt = Receipt.objects.create()
        ReceiptItem.objects.create(receipt=receipt, item=stock, quantity=1000, unit_cost=1)

        write_off_order_item(item, user=self.waiter)
        write_off_order_item(item, user=self.waiter)
        movements = StockMovement.objects.filter(item=stock, kind__in=(StockMovement.Kind.SALE, StockMovement.Kind.RETURN))
        self.assertEqual(list(movements.values_list("delta", flat=True)), [Decimal("-200")])

        day = timezone.localdate(order.paid_at)
        start = timezone.make_aware(datetime.combine(day, time.min))
        end = start + timedelta(days=1)
        self.assertIsNone(order.closed_at)
        self.assertEqual(totals("", start, end)["online"], Decimal("699"))
        self.assertEqual(day_revenue(day), Decimal("699"))
        self.assertEqual(sales_report(day, day)["totals"]["amount"], Decimal("500"))
        finance = report(day)
        self.assertEqual(finance["revenue"], "699.00")
        self.assertEqual(finance["cogs"], "200.00")
        self.assertEqual(finance["cost_coverage"], 100.0)

        with patch("payments.services.get_acquirer") as get_acquirer:
            get_acquirer.return_value.refund.return_value = "delivered-test-refund"
            refund_order(order, user=self.admin, return_to_stock=True)
        self.assertEqual(totals("", start, end)["revenue"], Decimal("0"))
        self.assertEqual(day_revenue(day), Decimal("0"))
        self.assertEqual(sales_report(day, day)["totals"]["returned_amount"], Decimal("500"))
        self.assertEqual(report(day)["revenue"], "0.00")
        self.assertEqual(report(day)["cogs"], "0.00")
        self.assertEqual(sum(movements.values_list("delta", flat=True)), 0)

    def test_staff_confirms_exact_offer_and_status_closes_order(self):
        order = self.ready_order()
        url = f"{self.credentials_url}{order.pk}/"
        self.assertIn(self.client.post(url, {"action": "calculate"}).status_code, (401, 403))
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.client.get(self.queue_url).data[0]["order"]["id"], order.pk)
        claim_id = "12345678901234567890123456789012"
        offer = {
            "id": claim_id, "version": 1, "status": "ready_for_approval",
            "pricing": {"offer": {"offer_id": "first", "price": "250.00",
                                  "valid_until": (timezone.now() + timedelta(minutes=5)).isoformat()}},
        }
        with patch("orders.live_delivery.YandexDeliveryClient.connect") as connect:
            provider = connect.return_value.__enter__.return_value
            provider.create.return_value = offer
            provider.info.return_value = offer
            result = self.client.post(url, {"action": "calculate"})
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["offer"]["price"], "250.00")
            provider.accept.assert_not_called()
            self.assertFalse(provider.create.call_args.args[1]["auto_accept"])
            self.assertEqual(provider.create.call_args.args[1]["route_points"][1]["address"]["comment"], "Квартира 5")

            stale = self.client.post(url, {"action": "accept", "offer_id": "first", "price": "1", "version": 1})
            self.assertIn("notice", stale.data)
            provider.accept.assert_not_called()
            provider.accept.return_value = {"id": claim_id, "status": "accepted"}
            accepted = self.client.post(url, {"action": "accept", "offer_id": "first", "price": "250", "version": 1})
            self.assertEqual(accepted.data["status"], "accepted")
            provider.accept.assert_called_once_with(claim_id, 1)
            provider.info.return_value = {"id": claim_id, "status": "accepted"}
            self.client.post(url, {"action": "accept", "offer_id": "first", "price": "250", "version": 1})
            provider.accept.assert_called_once()
            provider.info.return_value = {"id": claim_id, "status": "delivered_finish"}
            self.assertEqual(self.client.post(url, {"action": "refresh"}).status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertEqual(order.fulfillment.status, "completed")
        self.assertEqual(Payment.objects.filter(order=order).count(), 1)

    def test_reuses_provider_request_id_after_timeout(self):
        order = self.ready_order()
        url = f"{self.credentials_url}{order.pk}/"
        self.client.force_authenticate(self.waiter)
        with patch("orders.live_delivery.YandexDeliveryClient.connect") as connect:
            provider = connect.return_value.__enter__.return_value
            provider.create.side_effect = httpx.ReadTimeout("timeout")
            self.assertEqual(self.client.post(url, {"action": "calculate"}).status_code, 502)
            request_id = str(YandexDispatch.objects.get().request_id)
            provider.create.side_effect = None
            provider.create.return_value = {"id": "12345678901234567890123456789012", "status": "estimating"}
            self.assertEqual(self.client.post(url, {"action": "calculate"}).status_code, 200)
            self.assertEqual([call.args[0] for call in provider.create.call_args_list], [request_id, request_id])
