from datetime import time
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from catalog.models import Category, Product, ProductVariant
from core.models import Organization, SiteSettings
from core.tenancy import organization_context
from users.models import User

from .models import FulfillmentSettings, Order, OrderFulfillment


@override_settings(ALLOWED_HOSTS=["*"])
class FulfillmentSettingsTests(APITestCase):
    url = "/api/fulfillment/settings/"

    def setUp(self):
        self.venue = Organization.objects.first()
        self.venue.domain = "alpha.padacha.ru"
        self.venue.save(update_fields=["domain"])
        with organization_context(self.venue):
            self.owner = User.objects.create_user("owner", role=User.Role.ADMIN)
            self.waiter = User.objects.create_user("waiter", role=User.Role.WAITER)

    def test_settings_are_off_by_default_and_restricted_to_owner(self):
        host = self.venue.domain
        self.assertEqual(self.client.get(self.url, HTTP_HOST=host).status_code, 401)
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.client.get(self.url, HTTP_HOST=host).status_code, 403)
        self.assertEqual(self.client.patch(self.url, {}, HTTP_HOST=host).status_code, 403)

        self.client.force_authenticate(self.owner)
        response = self.client.get(self.url, HTTP_HOST=host)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["delivery_enabled"])
        self.assertFalse(response.data["pickup_enabled"])
        self.assertFalse(FulfillmentSettings.all_objects.exists())

    def test_partial_update_validates_hours_and_amounts_for_its_venue(self):
        self.client.force_authenticate(self.owner)
        host = self.venue.domain
        response = self.client.patch(self.url, {"delivery_enabled": True}, HTTP_HOST=host)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(FulfillmentSettings.all_objects.exists())

        response = self.client.patch(
            self.url,
            {
                "delivery_enabled": True,
                "ordering_opens_at": "18:00",
                "ordering_closes_at": "01:00",
                "delivery_fee": "199.90",
            },
            HTTP_HOST=host,
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["delivery_fee"], "199.90")
        response = self.client.patch(
            self.url, {"delivery_fee": "-1", "pickup_minutes": 0}, HTTP_HOST=host,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.data), {"delivery_fee", "pickup_minutes"})
        response = self.client.patch(self.url, {"delivery_paused": True}, HTTP_HOST=host)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["delivery_enabled"])
        self.assertTrue(response.data["delivery_paused"])
        self.assertEqual(response.data["delivery_fee"], "199.90")

        other = Organization.objects.create(
            name="Бета", slug="beta", domain="beta.padacha.ru",
        )
        with organization_context(other):
            other_owner = User.objects.create_user("owner", role=User.Role.ADMIN)
        self.client.force_authenticate(other_owner)
        response = self.client.get(self.url, HTTP_HOST=other.domain)
        self.assertFalse(response.data["delivery_enabled"])
        self.assertEqual(response.data["delivery_fee"], "0.00")


class OrderFulfillmentTests(TestCase):
    def test_pickup_cannot_have_courier_status_or_fee(self):
        order = Order.objects.create()
        for invalid in ({"status": OrderFulfillment.Status.IN_TRANSIT}, {"delivery_fee": 1}):
            with self.subTest(invalid=invalid), self.assertRaises(IntegrityError):
                with transaction.atomic():
                    OrderFulfillment.objects.create(
                        order=order,
                        method=OrderFulfillment.Method.PICKUP,
                        contact_phone="79990000000",
                        promised_at=timezone.now(),
                        **invalid,
                    )

    def test_delivery_completion_does_not_change_payment_state(self):
        paid_at = timezone.now()
        order = Order.objects.create(status=Order.Status.PAID, paid_at=paid_at)
        fulfillment = OrderFulfillment.objects.create(
            order=order,
            method=OrderFulfillment.Method.DELIVERY,
            contact_phone="79990000000",
            delivery_address="Тестовая улица, 1",
            promised_at=paid_at,
            delivery_fee=200,
        )
        fulfillment.status = OrderFulfillment.Status.COMPLETED
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                fulfillment.save(update_fields=["status"])
        fulfillment.completed_at = timezone.now()
        fulfillment.save(update_fields=["status", "completed_at"])
        order.refresh_from_db()
        self.assertEqual(order.paid_at, paid_at)
        self.assertEqual(order.status, Order.Status.PAID)


class FulfillmentQuoteTests(APITestCase):
    url = "/api/fulfillment/quote/"

    def setUp(self):
        category = Category.objects.create(name="Кофе")
        product = Product.objects.create(name="Латте", category=category)
        self.variant = ProductVariant.objects.create(product=product, price=250)
        self.settings = FulfillmentSettings.objects.create(
            pickup_enabled=True,
            delivery_enabled=True,
            delivery_fee=199,
            delivery_minimum=700,
            ordering_opens_at=time(18),
            ordering_closes_at=time(1),
        )
        self.clock = patch("orders.fulfillment.timezone.localtime")
        self.clock.start().return_value.time.return_value = time(23)
        self.addCleanup(self.clock.stop)

    def quote(self, method):
        return self.client.post(
            self.url, {"method": method, "items": [{"variant": self.variant.pk, "quantity": 2}]},
            format="json",
        )

    def test_recalculates_cart_with_delivery_fee_and_minimum_without_creating_order(self):
        response = self.quote("delivery")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {
            "subtotal": "500.00", "fee": "199.00", "total": "699.00", "remaining": "200.00",
        })
        self.assertEqual(self.quote("pickup").data["total"], "500.00")
        self.assertFalse(Order.objects.exists())

    def test_delivery_pause_does_not_block_pickup_but_site_pause_blocks_both(self):
        self.settings.delivery_paused = True
        self.settings.save(update_fields=["delivery_paused"])
        self.assertEqual(self.quote("delivery").status_code, 400)
        self.assertEqual(self.quote("pickup").status_code, 200)
        site = SiteSettings.load()
        site.ordering_paused = True
        site.save(update_fields=["ordering_paused"])
        self.assertEqual(self.quote("pickup").status_code, 400)

    def test_checks_address_without_cart_and_keeps_pickup_available(self):
        self.settings.delivery_address_prefixes = "Москва, улица Твёрская, 1"
        self.settings.save(update_fields=["delivery_address_prefixes"])

        accepted = self.client.post(self.url, {
            "method": "delivery", "address": "МОСКВА, улица Тверская, 1, кв. 8", "items": [],
        }, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(accepted.data["fee"], "199.00")

        rejected = self.client.post(self.url, {
            "method": "delivery", "address": "Москва, улица Тверская, 10", "items": [],
        }, format="json")
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.data["code"], "outside_delivery_area")
        self.assertEqual(self.quote("pickup").status_code, 200)
        self.assertFalse(Order.objects.exists())

    def test_refuses_stopped_items(self):
        self.variant.is_stopped = True
        self.variant.save(update_fields=["is_stopped"])
        response = self.quote("delivery")
        self.assertEqual(response.status_code, 400)
        self.assertIn(0, response.data["line_errors"])
