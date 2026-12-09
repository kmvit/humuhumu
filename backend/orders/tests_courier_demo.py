import json
import uuid
from datetime import time, timedelta
from unittest.mock import patch

import httpx
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from catalog.models import Category, Product, ProductVariant
from core.models import Organization
from core.tenancy import organization_context
from users.models import User

from payments.journal import day_orders
from .models import CourierDemoClaim, FulfillmentSettings, Order, OrderFulfillment, OrderItem
from .yandex_delivery import YandexDeliveryClient


@override_settings(DEBUG=True)
class CourierDemoTests(APITestCase):
    url = "/api/fulfillment/courier-demo/"

    def setUp(self):
        self.owner = User.objects.create_user(username="owner", role=User.Role.ADMIN)
        self.client.force_authenticate(self.owner)

    def create(self, scenario="deliver", request_id=None, order_id=None):
        return self.client.post(
            self.url, {
                "request_id": str(request_id or uuid.uuid4()),
                "scenario": scenario,
                "order_id": order_id,
            },
            format="json",
        )

    def move(self, claim, action="advance"):
        response = self.client.post(
            f"{self.url}{claim['id']}/",
            {"action": action, "expected_status": claim["status"]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def accepted(self, scenario="deliver"):
        claim = self.create(scenario).data
        claim = self.move(self.move(claim))
        self.assertEqual(claim["status"], "ready_for_approval")
        self.assertEqual(claim["offer_price"], "250.00")
        return self.move(claim, "accept")

    def test_delivery_history_and_report_use_final_price_without_creating_order(self):
        request_id = uuid.uuid4()
        created = self.create(request_id=request_id)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(self.create(request_id=request_id).status_code, 200)
        self.assertEqual(CourierDemoClaim.objects.count(), 1)

        claim = self.accepted()
        while claim["can_advance"]:
            claim = self.move(claim)
        self.assertEqual(claim["status"], "delivered_finish")
        self.assertEqual(claim["history"][0]["status"], "new")
        self.assertEqual(claim["history"][-1]["status"], "delivered_finish")
        self.assertEqual(claim["final_price"], "275.00")
        report = self.client.get(self.url, {"days": 1})
        self.assertEqual(report.data["report"], {
            "total": 2, "active": 1, "delivered": 1, "returned": 0,
            "cancelled": 0, "failed": 0, "final_cost": "275.00",
        })
        self.assertFalse(Order.objects.exists())

    def test_status_conflict_does_not_skip_steps_and_cancel_after_arrival_has_fee(self):
        accepted = self.accepted()
        lookup = self.move(accepted)
        stale = self.client.post(
            f"{self.url}{accepted['id']}/",
            {"action": "advance", "expected_status": "accepted"}, format="json",
        )
        self.assertEqual(stale.status_code, 409)
        at_cafe = self.move(self.move(lookup))
        self.assertEqual(at_cafe["status"], "pickup_arrived")
        self.assertEqual(at_cafe["cancellation"], {"fee": "99.00", "paid": True})
        cancelled = self.move(at_cafe, "cancel")
        self.assertEqual(cancelled["status"], "cancelled_with_payment")
        self.assertEqual(self.client.get(self.url).data["report"]["final_cost"], "99.00")

    def test_no_courier_and_return_are_counted_separately(self):
        failed = self.move(self.move(self.accepted("no_courier")))
        self.assertEqual(failed["status"], "performer_not_found")
        returned = self.accepted("return")
        while returned["can_advance"]:
            returned = self.move(returned)
        self.assertEqual(returned["status"], "returned_finish")
        report = self.client.get(self.url).data["report"]
        self.assertEqual((report["failed"], report["returned"], report["delivered"]), (1, 1, 0))

    def test_only_owner_and_debug_can_access_simulation(self):
        with override_settings(DEBUG=False):
            self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.force_authenticate(User.objects.create_user(username="waiter", role=User.Role.WAITER))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_linked_delivery_reaches_shift_and_report_on_server_clock(self):
        order = Order.objects.create(daily_number=42, status=Order.Status.OPEN)
        category = Category.objects.create(name="Кофе")
        product = Product.objects.create(name="Латте", category=category)
        variant = ProductVariant.objects.create(product=product, price=250)
        OrderItem.objects.create(order=order, variant=variant, quantity=2, unit_price=250)
        waiter = User.objects.create_user(username="cashier", role=User.Role.WAITER)
        start = timezone.now()
        with patch("orders.courier_demo.timezone.now", return_value=start):
            request_id = uuid.uuid4()
            options = self.client.get(f"{self.url}orders/")
            self.assertEqual(options.data[0]["id"], order.pk)
            created = self.create(request_id=request_id, order_id=order.pk)
            self.assertEqual(created.status_code, 201)
            self.assertFalse(created.data["can_advance"])
            self.assertEqual(self.create(request_id=request_id, order_id=order.pk).status_code, 200)
            self.assertEqual(self.create(order_id=order.pk).status_code, 409)

        with patch("orders.courier_demo.timezone.now", return_value=start + timedelta(seconds=12)):
            self.client.force_authenticate(waiter)
            self.assertEqual(self.client.get(f"{self.url}orders/").status_code, 403)
            shift_claim = self.client.get(f"{self.url}shift/").data["claims"][0]
            self.assertEqual(shift_claim["order"]["number"], 42)
            self.assertEqual(shift_claim["items"][0]["quantity"], 2)
            self.assertEqual(shift_claim["status"], "ready_for_approval")
            self.client.force_authenticate(self.owner)
            self.move(shift_claim, "accept")

        with patch("orders.courier_demo.timezone.now", return_value=start + timedelta(seconds=60)):
            self.client.force_authenticate(waiter)
            completed = self.client.get(f"{self.url}shift/?view=history").data["claims"][0]
            self.assertEqual(completed["status"], "delivered_finish")
            self.assertEqual(len(completed["history"]), 11)
            self.assertEqual(completed, self.client.get(f"{self.url}shift/?view=history").data["claims"][0])
            self.client.force_authenticate(self.owner)
            self.assertEqual(self.client.get(self.url).data["report"]["delivered"], 1)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.OPEN)
        self.assertIsNone(order.paid_at)

    def test_order_from_another_venue_cannot_be_linked(self):
        other = Organization.objects.create(name="Соседнее кафе", slug="other")
        with organization_context(other):
            other_order = Order.objects.create()
        with organization_context(self.owner.organization):
            self.assertEqual(self.create(order_id=other_order.pk).status_code, 404)

    def test_shift_pages_keep_older_active_orders_separate_from_history(self):
        order_ids = {}
        for status, count in (("ready_for_approval", 31), ("delivered_finish", 35)):
            orders = Order.objects.bulk_create([Order(status=Order.Status.OPEN) for _ in range(count)])
            order_ids[status] = [order.pk for order in orders]
            CourierDemoClaim.objects.bulk_create([
                CourierDemoClaim(order=order, status=status, scenario="deliver") for order in orders
            ])

        url = f"{self.url}shift/"
        active = self.client.get(url).data
        self.assertEqual(active["counts"], {"active": 31, "history": 35})
        self.assertEqual(active["pages"], 3)
        self.assertEqual([claim["order"]["id"] for claim in active["claims"]], order_ids["ready_for_approval"][:12])
        last_active = self.client.get(url, {"page": 3}).data
        self.assertEqual([claim["order"]["id"] for claim in last_active["claims"]], order_ids["ready_for_approval"][24:])
        history = self.client.get(url, {"view": "history"}).data
        self.assertEqual(history["pages"], 3)
        self.assertEqual([claim["order"]["id"] for claim in history["claims"]], order_ids["delivered_finish"][::-1][:12])


@override_settings(DEBUG=True)
class GuestDeliveryTests(APITestCase):
    base = "/api/fulfillment/courier-demo/"

    def setUp(self):
        category = Category.objects.create(name="Кофе")
        product = Product.objects.create(name="Капучино", category=category)
        variant = ProductVariant.objects.create(product=product, price=250)
        self.settings = FulfillmentSettings.objects.create(
            delivery_enabled=True, ordering_opens_at=time(0), ordering_closes_at=time(23, 59),
            delivery_minimum=700, delivery_fee=199,
        )
        self.payload = {
            "request_id": str(uuid.uuid4()),
            "address": "Москва, Тестовая улица, 5",
            "phone": "8 (999) 000-00-00",
            "delivery_note": "Домофон 5",
            "items": [{"variant": variant.pk, "quantity": 3}],
        }
        self.start = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)

    def create(self, **overrides):
        return self.client.post(f"{self.base}checkout/", {**self.payload, **overrides}, format="json")

    def track(self, token):
        return self.client.post(f"{self.base}track/", {"token": str(token)}, format="json")

    def payment(self, token, action):
        return self.client.post(
            f"{self.base}payment/", {"token": str(token), "action": action}, format="json",
        )

    def test_guest_creates_and_tracks_delivery_and_shift_confirms_it(self):
        cashier = User.objects.create_user(username="cashier", role=User.Role.WAITER)
        cook = User.objects.create_user(username="cook", role=User.Role.COOK)
        with patch("orders.courier_demo.timezone.now", return_value=self.start):
            created = self.create()
            self.assertEqual(created.status_code, 201, created.data)
            self.assertEqual(created.data["total"], "949.00")
            token = created.data["token"]
            self.assertEqual(self.create().data["token"], token)
            self.assertEqual(Order.objects.count(), 1)
            self.assertEqual(self.track(token).data["status_label"], "Ожидает оплаты")
            self.assertEqual(self.track(uuid.uuid4()).status_code, 404)
            fulfillment = OrderFulfillment.objects.get()
            self.assertEqual(fulfillment.contact_phone, "+79990000000")
            self.assertEqual(fulfillment.order.table, "")
            self.assertIsNone(fulfillment.order.public_token)
            self.client.force_authenticate(cashier)
            self.assertEqual(self.client.get(f"{self.base}shift/").data["claims"], [])
            self.client.force_authenticate(None)
            self.assertEqual(self.payment(token, "decline").data["payment_status"], "declined")
            self.assertEqual(self.payment(token, "pay").data["payment_status"], "paid")
            self.assertEqual(self.payment(token, "pay").data["payment_status"], "paid")

        with patch("orders.courier_demo.timezone.now", return_value=self.start + timedelta(seconds=12)):
            self.assertEqual(self.track(token).data["status_label"], "Ждём подтверждения кафе")
            self.client.force_authenticate(cook)
            claim = self.client.get(f"{self.base}shift/").data["claims"][0]
            self.assertEqual(claim["items"][0]["quantity"], 3)
            self.assertIsNone(claim["contact"])
            self.assertFalse(claim["can_dispatch"])
            accept = f"{self.base}shift/{claim['id']}/accept/"
            self.assertEqual(self.client.post(accept).status_code, 403)
            self.client.force_authenticate(cashier)
            claim = self.client.get(f"{self.base}shift/").data["claims"][0]
            self.assertEqual(claim["contact"]["address"], self.payload["address"])
            self.assertTrue(claim["can_dispatch"])
            self.assertEqual(self.client.post(accept).data["status"], "accepted")
            self.assertEqual(self.client.post(accept).status_code, 200)
            self.assertEqual(self.client.get(f"/api/orders/{fulfillment.order_id}/").status_code, 404)
            self.assertEqual(day_orders(self.start.date()), [])

        self.client.force_authenticate(None)
        with patch("orders.courier_demo.timezone.now", return_value=self.start + timedelta(seconds=60)):
            completed = self.track(token).data
            self.assertEqual(completed["status_label"], "Доставка завершена")
            self.assertTrue(completed["finished"])
            self.assertNotIn("phone", completed)
            self.client.force_authenticate(cashier)
            self.assertEqual(self.client.post(accept.replace("/accept/", "/cancel/")).status_code, 409)
            refund = accept.replace("/accept/", "/refund/")
            self.assertEqual(self.client.post(refund).status_code, 200)
            self.assertEqual(self.client.post(refund).status_code, 200)
            self.assertEqual(self.track(token).data["payment_status"], "refunded")
            self.assertEqual(self.track(token).data["status_label"], "Доставка завершена")

    def test_guest_cancel_before_payment_works_without_refund(self):
        with patch("orders.courier_demo.timezone.now", return_value=self.start):
            token = self.create().data["token"]
            cancelled = self.payment(token, "cancel")
            self.assertEqual(cancelled.data["status"], "cancelled")
            self.assertEqual(cancelled.data["payment_status"], "pending")
            self.assertEqual(self.payment(token, "cancel").status_code, 200)
            self.assertEqual(self.payment(token, "pay").status_code, 409)

    def test_cancel_paid_order_refunds_guest_even_with_courier_fee(self):
        cashier = User.objects.create_user(username="cashier", role=User.Role.WAITER)
        with patch("orders.courier_demo.timezone.now", return_value=self.start):
            created = self.create()
            token = created.data["token"]
            self.payment(token, "pay")
        with patch("orders.courier_demo.timezone.now", return_value=self.start + timedelta(seconds=12)):
            self.client.force_authenticate(cashier)
            claim = self.client.get(f"{self.base}shift/").data["claims"][0]
            action = f"{self.base}shift/{claim['id']}"
            self.assertEqual(self.client.post(f"{action}/accept/").status_code, 200)
            self.assertEqual(self.payment(token, "cancel").status_code, 409)
        with patch("orders.courier_demo.timezone.now", return_value=self.start + timedelta(seconds=28)):
            self.assertEqual(self.client.post(f"{action}/cancel/").data["status"], "cancelled_with_payment")
            self.assertEqual(self.client.post(f"{action}/cancel/").status_code, 200)
            refunded = self.track(token).data
            self.assertEqual(refunded["payment_status"], "refunded")
            self.assertEqual(refunded["total"], "949.00")
            claim = self.client.get(f"{self.base}shift/?view=history").data["claims"][0]
            self.assertEqual(claim["final_price"], "99.00")
            order = Order.objects.get()
            self.assertIsNone(order.paid_at)
            self.assertIsNone(order.refunded_at)

    def test_guest_can_cancel_after_payment_before_confirmation(self):
        with patch("orders.courier_demo.timezone.now", return_value=self.start):
            token = self.create().data["token"]
            self.payment(token, "pay")
            self.assertEqual(self.payment(token, "cancel").data["payment_status"], "refunded")

    def test_checkout_rejects_address_outside_configured_area(self):
        self.settings.delivery_address_prefixes = "Москва, Тестовая улица, 5"
        self.settings.save(update_fields=["delivery_address_prefixes"])
        with patch("orders.courier_demo.timezone.now", return_value=self.start):
            rejected = self.create(address="Москва, Тестовая улица, 50")
            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(rejected.data["code"], "outside_delivery_area")
            self.assertFalse(Order.objects.exists())
            self.assertEqual(self.create().status_code, 201)

    def test_invalid_or_unavailable_checkout_leaves_no_order(self):
        with patch("orders.courier_demo.timezone.now", return_value=self.start):
            self.assertEqual(self.create(phone="123").status_code, 400)
            self.payload["items"][0]["quantity"] = 1
            self.assertEqual(self.create().status_code, 400)
            self.assertFalse(Order.objects.exists())
            self.assertFalse(OrderItem.objects.exists())
            self.settings.delivery_paused = True
            self.settings.save(update_fields=["delivery_paused"])
            self.assertEqual(self.create().status_code, 400)
        with override_settings(DEBUG=False):
            self.assertEqual(self.create().status_code, 404)


class YandexDeliveryClientTests(SimpleTestCase):
    def test_documented_http_contract_uses_query_ids_and_versioned_actions(self):
        request_id = "request-123"
        claim_id = "a" * 32
        requests = []

        def fake_api(request):
            requests.append((
                request.method,
                request.url.path.removeprefix("/b2b/cargo/integration/v2/"),
                dict(request.url.params),
                json.loads(request.content) if request.content else None,
            ))
            self.assertEqual(request.headers["Authorization"], "Bearer contract-test")
            return httpx.Response(200, json={"id": claim_id})

        with YandexDeliveryClient.connect("contract-test", transport=httpx.MockTransport(fake_api)) as api:
            api.offers({"route_points": []})
            api.create(request_id, {"route_points": []})
            api.info(claim_id)
            api.accept(claim_id, 3)
            api.cancel_info(claim_id)
            api.cancel(claim_id, 3, "paid")
            api.tracking_links(claim_id)
            api.journal("next")

        params = {"claim_id": claim_id}
        self.assertEqual(requests, [
            ("POST", "offers/calculate", {}, {"route_points": []}),
            ("POST", "claims/create", {"request_id": request_id}, {"route_points": []}),
            ("POST", "claims/info", params, None),
            ("POST", "claims/accept", params, {"version": 3}),
            ("POST", "claims/cancel-info", params, None),
            ("POST", "claims/cancel", params, {"version": 3, "cancel_state": "paid"}),
            ("GET", "claims/tracking-links", params, None),
            ("POST", "claims/journal", {}, {"cursor": "next"}),
        ])

    def test_real_client_requires_token(self):
        with self.assertRaises(ValueError):
            YandexDeliveryClient.connect("")
