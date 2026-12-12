from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import ec
from django.test import override_settings

from core.models import SiteSettings
from core.test_tablet import signed_proof
from payments.models import Payment
from payments.tablet_simulator import PROVIDER
from users.models import User

from .models import Order
from .tests import OrderFlowBase


@override_settings(DEBUG=True, DEMO_STAND=True, POS_PAYMENT_SIMULATOR=True, ALLOWED_HOSTS=["*"])
class TabletPaymentSimulatorTests(OrderFlowBase):
    def setUp(self):
        super().setUp()
        site = SiteSettings.load()
        site.service_mode = SiteSettings.ServiceMode.HALL
        site.kassa = SiteSettings.Kassa.NONE
        site.online_payment_on = False
        site.save()
        self.client.force_authenticate(self.waiter)
        self.client.defaults["HTTP_HOST"] = "localhost"
        created = self.client.post("/api/orders/", {
            "table": "12", "items": [{"variant": self.latte_v.pk, "quantity": 1}],
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.order = Order.objects.get(pk=created.data["id"])
        self.order.items.update(status=Order.StationStatus.READY)
        self.url = f"/api/orders/{self.order.pk}/tablet-payment/"

    def start(self, scenario, key=None, amount="240.00"):
        return self.client.post(self.url, {
            "action": "start", "scenario": scenario, "method": "card",
            "key": str(key or uuid4()), "expected_payable": amount,
        }, format="json")

    def test_water_requires_signed_matching_units_before_simulated_charge(self):
        import hashlib
        gtin = "05391546970007"
        self.latte_v.water_gtin = gtin
        self.latte_v.save(update_fields=["water_gtin"])
        self.assertEqual(self.start("success").status_code, 409)
        self.assertFalse(Payment.objects.exists())
        key = ec.generate_private_key(ec.SECP256R1())
        self.client.force_authenticate(User.objects.create_user(username="water-owner", role=User.Role.ADMIN))
        self.assertEqual(self.client.post("/api/pos/tablet/binding/",
                         signed_proof(self.client, key, "bind", 0)).status_code, 200)
        self.client.force_authenticate(self.waiter)
        attempt = str(uuid4())
        item = self.order.items.get()
        unit = f"{item.pk}:{gtin}:" + "a" * 64
        body = {"action": "start", "scenario": "success", "method": "card", "key": attempt,
                "expected_payable": "240.00", "water_units": unit}
        self.assertNotEqual(self.client.post(self.url, body, format="json").status_code, 200)
        for units, status in [(unit + ";" + unit, 409), (unit, 200)]:
            body["water_units"] = units
            digest = hashlib.sha256(units.encode()).hexdigest()
            body["water_proof"] = signed_proof(self.client, key, f"water:{self.order.pk}:{attempt}:{digest}", 1)
            self.assertFalse(Payment.objects.exists())
            result = self.client.post(self.url, body, format="json")
            self.assertEqual(result.status_code, status, result.data)

    def test_flag_localhost_and_hardware_are_checked(self):
        self.assertEqual(self.client.get(self.url, HTTP_HOST="outside.example").status_code, 404)
        with override_settings(POS_PAYMENT_SIMULATOR=False):
            self.assertEqual(self.client.get(self.url).status_code, 404)
        for provider in (SiteSettings.Kassa.AQSI, SiteSettings.Kassa.EVOTOR):
            site = SiteSettings.load()
            site.kassa = provider
            site.save(update_fields=["kassa"])
            self.assertEqual(self.start("success").status_code, 404)
        self.assertFalse(Payment.objects.exists())

    def test_lost_result_blocks_new_attempt_and_can_be_reconciled_only_once(self):
        key = uuid4()
        started = self.start("lost", key)
        self.assertEqual(started.status_code, 200, started.data)
        self.assertEqual(started.data["state"], "reconcile")
        attempt = started.data["attempt_id"]
        for tried in (self.start("lost", key), self.start("success")):
            self.assertEqual(tried.data["attempt_id"], attempt)
            self.assertEqual(tried.data["state"], "reconcile")
        self.assertEqual(self.client.get(self.url).data["attempt_id"], attempt)
        self.assertEqual(self.client.get("/api/orders/?status=open").data[0]["tablet_payment_state"], "reconcile")
        self.assertFalse(Order.objects.get(pk=self.order.pk).paid_at)
        self.assertEqual(self.client.post(f"/api/orders/{self.order.pk}/close/").status_code, 409)
        self.assertEqual(self.client.post(f"/api/orders/{self.order.pk}/pay_result/", {"result": "success"}).status_code, 400)
        for _ in range(2):
            result = self.client.post(self.url, {"action": "reconcile", "attempt_id": attempt})
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["state"], "paid")
            self.assertEqual(result.data["order"]["status"], "open")
        self.assertEqual(self.client.post(f"/api/orders/{self.order.pk}/close/").status_code, 200)
        self.assertEqual(Payment.objects.filter(provider=PROVIDER, status=Payment.Status.SUCCEEDED).count(), 1)

    def test_only_ready_current_total_is_charged_and_decline_allows_new_attempt(self):
        self.order.items.update(status=Order.StationStatus.NEW)
        self.assertEqual(self.start("success").status_code, 409)
        self.order.items.update(status=Order.StationStatus.READY)
        self.assertEqual(self.start("success", amount="100.00").status_code, 409)
        self.client.force_authenticate(User.objects.create_user(username="cook-pos", role=User.Role.COOK))
        self.assertEqual(self.start("success").status_code, 403)
        self.client.force_authenticate(self.waiter)
        key = uuid4()
        refused = self.start("declined", key)
        self.assertEqual(refused.data["state"], "declined")
        self.assertEqual(self.start("success", key).data["attempt_id"], refused.data["attempt_id"])
        paid = self.start("success")
        self.assertEqual(paid.data["state"], "paid")
        self.assertNotEqual(paid.data["attempt_id"], refused.data["attempt_id"])
        self.assertEqual(Payment.objects.filter(provider=PROVIDER).count(), 2)

    def test_browser_request_reuses_snapshot_and_only_current_tablet_can_start_it(self):
        admin = User.objects.create_user(username="queue-owner", role=User.Role.ADMIN)
        key = ec.generate_private_key(ec.SECP256R1())
        second = ec.generate_private_key(ec.SECP256R1())
        route = f"/api/orders/{self.order.pk}/payment-request/"
        queue = "/api/orders/payment-queue/"
        binding = "/api/pos/tablet/binding/"
        requested = self.client.post(route, {})
        self.assertEqual(requested.status_code, 200, requested.data)
        self.assertEqual(self.client.post(route, {}).data["id"], requested.data["id"])
        self.assertEqual(self.client.post(queue, signed_proof(self.client, key, "payment-queue", 0)).status_code, 403)
        self.client.force_authenticate(admin)
        self.assertEqual(self.client.post(binding, signed_proof(self.client, key, "bind", 0)).status_code, 200)
        self.assertEqual(self.client.post(binding, signed_proof(self.client, second, "replace", 1)).status_code, 200)
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.client.post(queue, signed_proof(self.client, key, "payment-queue", 1)).status_code, 403)
        self.assertEqual(self.client.post(queue, signed_proof(self.client, second, "payment-queue", 2)).data[0]["id"],
                         requested.data["id"])

        self.order.items.update(guest=1)
        current = self.client.post(queue, signed_proof(self.client, second, "payment-queue", 2)).data[0]
        self.assertEqual(current["state"], "stale")
        original = {
            "action": "start", "scenario": "success", "method": "card", "key": str(uuid4()),
            "expected_payable": "240.00", "request_id": requested.data["id"],
        }
        original["proof"] = signed_proof(self.client, second, f'payment-start:{original["request_id"]}:success:card', 2)
        self.assertEqual(self.client.post(self.url, original, format="json").status_code, 409)
        self.assertFalse(Payment.objects.exists())
        refreshed = self.client.post(route, {"replace": original["request_id"]}).data
        self.assertNotEqual(refreshed["id"], original["request_id"])
        current = {**original, "request_id": refreshed["id"]}
        current["proof"] = signed_proof(self.client, second, f'payment-start:{refreshed["id"]}:success:card', 2)
        self.assertEqual(self.start("success").status_code, 409)
        for _ in range(2):
            started = self.client.post(self.url, current, format="json")
            self.assertEqual(started.status_code, 200, started.data)
            self.assertEqual(started.data["payment_request"]["state"], "paid")
        self.assertEqual(Payment.objects.filter(provider=PROVIDER).count(), 1)
