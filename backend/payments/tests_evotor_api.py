from datetime import timedelta
from uuid import uuid4

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from catalog.models import Modifier, ModifierGroup
from core.models import Organization, SiteSettings
from core.tenancy import organization_context
from orders.models import Order
from users.models import User
from . import tests_evotor_direct
from .evotor_cloud_orders import reserve
from .models import EvotorCheckout, EvotorConnection, EvotorDevice, Payment


@override_settings(ALLOWED_HOSTS=[".padacha.ru"], PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DirectApiTests(tests_evotor_direct.Fixture, APITestCase):
    def setUp(self):
        super().setUp()
        self.org.domain = "local-cafe.padacha.ru"
        self.org.save()
        self.headers["HTTP_HOST"] = self.org.domain
        self.site.kassa = "none"
        self.site.evotor_backend = "legacy"
        self.site.save()
        self.code = self.admin("pair").data["code"]
        self.secret = "d" * 64
        self.pair_body = dict(secret=self.secret, code=self.code, version_code=33)
        pair = self.pair()
        self.assertEqual(pair.status_code, 200, pair.data)
        self.device = EvotorDevice.objects.get(pk=pair.data["device_id"])
        self.settings_body = dict(device_id=str(self.device.pk), tax="NO_VAT", revision=0)
        self.assertEqual(self.admin("settings-save", **self.settings_body).status_code, 200)
        self.site.refresh_from_db()
        self.assertTrue(self.site.uses_direct_evotor)
        self.auth = dict(HTTP_HOST=self.org.domain, HTTP_X_PADACHA_DEVICE=str(self.device.pk),
                         HTTP_X_PADACHA_DEVICE_TOKEN=self.secret, HTTP_X_PADACHA_VERSION="33",
                         HTTP_AUTHORIZATION="Bearer proxy",
                         HTTP_X_PADACHA_CASHIER_TOKEN=str(AccessToken.for_user(self.user)))

    def admin(self, action, **data):
        return self.call("device-admin", dict(action=action, **data))

    def pair(self, **changes):
        return self.client.post("/api/evotor/pair/", {**self.pair_body, **changes},
                                format="json", HTTP_HOST=self.org.domain)

    def api(self, path, body=None, **headers):
        url = f"/api/evotor/{path}/"
        auth = {**self.auth, **headers}
        if body is None:
            return self.client.get(url, **auth)
        return self.client.post(url, body, format="json", **auth)

    def board(self, view):
        response = self.client.get("/api/evotor/checkouts/", {"view": view}, **self.auth)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_counter_both_timings_freeze_at_creation_and_handoff_once(self):
        self.site.plan = self.site.service_mode = "counter"
        for prepay in (True, False):
            self.site.prepay_required = prepay
            self.site.save()
            created = self.client.post("/api/orders/", {"items": [{"variant": self.variant.pk, "quantity": 1}]},
                                       format="json", **self.auth)
            self.assertEqual(created.status_code, 201, created.data)
            order_id = created.data["id"]
            self.site.prepay_required = not prepay
            self.site.save()
            path = f"counter/{order_id}"
            revision = self.api(path).data["revision"]
            request = {"revision": revision}
            self.assertEqual(self.api(path, {"revision": "stale"}).status_code, 409)
            def cook():
                for state in ("in_progress", "ready"):
                    update = self.client.patch(f"/api/orders/{order_id}/work_status/", {"status": state},
                                               format="json", **self.auth)
                    self.assertEqual(update.status_code, 200, update.data)
            if not prepay:
                self.assertEqual(self.api(path, request).status_code, 400)
                cook()
            bill = self.api(path, request)
            self.assertEqual(bill.status_code, 200, bill.data)
            self.assertEqual(bill.data["state"], "claimed")
            self.assertEqual(self.api(path, request).data["id"], bill.data["id"])
            self.assertEqual(self.api(path).data["checkout"]["id"], bill.data["id"])
            opening = {"attempt_id": str(uuid4())}
            accepted = self.api(f"checkouts/{bill.data['id']}/open", opening)
            self.assertTrue(accepted.data["open_allowed"])
            event = dict(status="receipt_paid", receipt_uuid=str(uuid4()), order_id=order_id,
                         positions=accepted.data["receipt"]["positions"], discount="0",
                         method="cash" if prepay else "card", device_id=str(self.device.pk),
                         amount="123.45", session_number=2, receipt_number=str(order_id))
            for _ in range(2):
                self.assertEqual(self.api("result", dict(opening, result=event)).data["state"], "paid")
            self.assertEqual(Order.objects.get(pk=order_id).status, "open")
            if prepay:
                cook()
            closed = self.client.post(f"/api/orders/{order_id}/close/", {"require_ready": True},
                                      format="json", **self.auth)
            self.assertEqual(closed.status_code, 200, closed.data)
            self.assertEqual(closed.data["status"], "paid")
            self.assertEqual(Payment.objects.filter(order_id=order_id).count(), 1)

    def test_direct_discounted_sale_partial_and_full_refund_after_restart(self):
        from decimal import Decimal
        from loyalty.models import LoyaltyMember
        from loyalty.services import redeem
        from .tests_evotor_refunds import RefundTests

        self.site.plan = self.site.service_mode = "counter"
        self.site.bonus_enabled = True
        self.site.bonus_earn_percent = 0
        self.site.save()
        self.order.client = self.user
        self.order.total = Decimal("246.90")
        reserve(self.order, self.site)
        self.order.save()
        member = LoyaltyMember.objects.create(user=self.user, balance=10)
        redeem(member.pk, Decimal(1), self.order)
        RefundTests.stock(self)
        path = f"counter/{self.order.pk}"
        bill = self.api(path, {"revision": self.api(path).data["revision"]})
        self.assertEqual(bill.status_code, 200, bill.data)
        opening = {"attempt_id": str(self.attempt)}
        sale = self.api(f"checkouts/{bill.data['id']}/open", opening).data["receipt"]
        paid = dict(status="receipt_paid", receipt_uuid=self.receipt, order_id=self.order.pk,
                    positions=sale["positions"], discount="0", amount="245.90", method="card",
                    device_id=str(self.device.pk), session_number=3, receipt_number="42")
        self.assertEqual(self.api("result", dict(opening, result=paid)).status_code, 200)
        for index in range(2):
            event = dict(status="receipt_refunded", receipt_uuid=str(uuid4()), base_receipt_uuid=self.receipt,
                         amount="122.95", method="card", session_number=3, receipt_number=str(43+index),
                         completed_at=int(timezone.now().timestamp()*1000), discount="0",
                         positions=[dict(name=sale["positions"][0]["name"], quantity="1", price="122.95")])
            for _ in range(2):
                response = self.api("refund", {"result":event}, HTTP_X_PADACHA_CASHIER_TOKEN="")
                self.assertEqual(response.status_code, 200, response.data)
            self.ingredient.refresh_from_db()
            self.assertEqual(self.ingredient.quantity, Decimal("9.982") + index*Decimal(".018"))
        member.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(member.balance, 10)
        self.assertEqual(self.order.status, "refunded")
        self.assertEqual(Payment.objects.filter(order=self.order, purpose="refund").count(), 2)

    def test_tablet_without_sqlite_and_aqsi_isolation(self):
        def post(action, body):
            return self.client.post(f"/api/evotor-cloud/admin/{action}/", body, format="json", **self.headers)
        self.assertTrue(post("status", {}).data["connected"])
        self.assertEqual(post("settings", {}).data["device_id"], str(self.device.pk))
        first = post("order", {"order_id":self.order.pk})
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(post("order-status", {"order_id": self.order.pk}).data["id"], first.data["id"])
        self.assertEqual(len(post("status", {}).data["commands"]), 1)
        self.site.kassa = "aqsi"
        self.site.save()
        self.assertEqual(post("order", {"order_id":self.order.pk}).status_code, 409)
        self.assertEqual(post("settings-save", self.settings_body).status_code, 409)
        self.assertEqual(SiteSettings.load().kassa, "aqsi")

    def test_each_marked_group_blocks_unverified_sdk_sale(self):
        for group in ("WATER_MARKED", "DAIRY_MARKED", "JUICE_MARKED"):
            self.variant.marking_type = group
            self.variant.gtin = "04601234567893"
            self.variant.save()
            self.args["request_id"] = uuid4()
            self.attempt = uuid4()
            checkout, allowed = self.open()
            self.assertFalse(allowed)
            self.assertEqual(checkout.snapshot["lines"][0]["marking_type"], group)
            self.assertEqual(self.api(f"checkouts/{checkout.pk}/return", {}).status_code, 200)
        self.assertFalse(Payment.objects.exists())

    def test_five_bills_offline_and_competing_cashiers(self):
        self.order.waiter = self.user
        self.order.save()
        self.order.items.update(guest=2)
        self.device.last_seen = timezone.now() - timedelta(hours=2)
        self.device.save()
        for i in range(5):
            order = self.order if not i else Order.objects.create(table="7", total="123.45")
            if i:
                order.items.create(variant=self.variant, unit_price="123.45")
            response = self.call("tablet-order", {"order_id": order.pk})
            self.assertEqual(response.status_code, 200, response.data)
        EvotorCheckout.objects.update(created_at=timezone.now() - timedelta(minutes=10))
        bills = self.board("bills")["bills"]
        self.assertEqual(len(bills), 5)
        guest = next(b for b in bills if b["order_id"] == self.order.pk)
        self.assertEqual((guest["waiter"], guest["guest"]), (self.user.username, 2))
        target = f"checkouts/{guest['id']}"
        self.assertEqual(self.api(target + "/claim", {}).status_code, 200)
        second = User.objects.create_user("other-cashier", role="waiter")
        denied = self.api(target + "/claim", {}, HTTP_X_PADACHA_CASHIER_TOKEN=str(AccessToken.for_user(second)))
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.api(target + "/return", {}).data["state"], "returned")
        state = self.board("orders")
        self.assertEqual(len(state["bills"]), 4)
        self.assertEqual(len(state["orders"]), 5)
        self.assertFalse(Payment.objects.exists())

    def test_cashier_checks_composition_and_keeps_each_line(self):
        group = ModifierGroup.objects.create(name="Молоко")
        self.order.items.update(quantity=1)
        second = self.order.items.create(variant=self.variant, unit_price="123.45")
        for item, name in [(self.item, "Овсяное"), (second, "Обычное")]:
            option = Modifier.objects.create(group=group, name=name)
            item.modifiers.create(name=name, modifier=option, price_delta=0)
        url = f"orders/{self.order.pk}"
        before = self.api(url).data
        self.order.items.update(guest=3)
        self.assertEqual(self.api(url, {"revision": before["revision"]}).status_code, 409)
        current = self.api(url).data
        self.order.items.filter(pk=second.pk).update(status="ready")
        for _ in range(2):
            response = self.api(url, {"revision": current["revision"]})
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(EvotorCheckout.objects.count(), 1)
        data = response.data
        self.assertEqual([i["options"] for i in data["items"]], [["Овсяное"], ["Обычное"]])
        self.assertEqual([i["status"] for i in data["items"]], ["new", "ready"])
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["guest"], 3)
        self.assertEqual(self.board("orders")["orders"][0]["checkout_id"], data["id"])
        self.assertFalse(Payment.objects.exists())

    def test_history_includes_actual_session_receipt_and_partial_return(self):
        other = Order.objects.create(table="7", total="123.45")
        other.items.create(variant=self.variant, unit_price="123.45")
        bill, _ = self.open()
        self.result("receipt_paid")
        row = self.board("history")["history"][0]
        self.assertEqual((row["session_number"], row["receipt_number"], row["method"]), (7, "13", "card"))
        self.assertEqual([o["order_id"] for o in self.board("orders")["orders"]], [other.pk])
        position = bill.snapshot["fiscal"]["positions"][0]
        event = dict(status="receipt_refunded", receipt_uuid=str(uuid4()), base_receipt_uuid=self.receipt,
                     amount="123.45", method="card", session_number=7, receipt_number="14",
                     completed_at=int(timezone.now().timestamp() * 1000), discount="0",
                     positions=[dict(name=position["name"], quantity="1", price="123.45")])
        refund = self.api("refund", {"result": event})
        self.assertEqual(refund.status_code, 200, refund.data)
        self.assertEqual(self.board("history")["history"][0]["returned"], "123.45")
        self.assertEqual(self.api(f"checkouts/{bill.pk}").data["returned"], "123.45")
        self.variant.product.name = "Другое название"
        self.variant.product.save()
        detail = self.api(f"checkouts/{bill.pk}").data
        self.assertEqual(detail["items"][0]["name"], "Капучино")
        self.assertEqual(detail["cashier"], self.user.username)
        self.assertEqual(detail["queue_ids"], [])

    def test_pair_retry_expiration_and_optimistic_settings(self):
        self.assertEqual(self.pair().data["device_id"], str(self.device.pk))
        self.assertEqual(self.pair(secret="a" * 64).status_code, 403)
        self.assertEqual(self.pair(version_code=32).status_code, 409)
        self.assertEqual(self.admin("settings-save", **self.settings_body).status_code, 409)
        self.assertEqual(self.api("heartbeat", {}).data["orders_enabled"], True)
        self.assertEqual(self.api("heartbeat", {}, HTTP_X_PADACHA_VERSION="32").status_code, 409)
        self.assertEqual(self.admin("settings").data["revision"], 1)
        self.assertEqual(self.call("tablet-status", {}).data["connected"], True)
        EvotorConnection.objects.update(expires_at=timezone.now() - timedelta(seconds=2))
        self.assertEqual(self.pair().status_code, 403)
        self.code = self.admin("pair").data["code"]
        for _ in range(5):
            self.assertEqual(self.pair(code="bad").status_code, 403)
        self.assertEqual(self.pair(code=self.code).status_code, 403)

    def test_aqsi_cannot_be_overwritten(self):
        self.site.kassa = "aqsi"
        self.site.save()
        self.assertEqual(self.admin("pair").status_code, 409)
        self.assertEqual(self.admin("settings-save", **dict(self.settings_body, revision=1)).status_code, 409)
        self.assertFalse(self.api("heartbeat", {}).data["orders_enabled"])
        self.assertEqual(self.api("checkouts").status_code, 403)
        self.site.refresh_from_db()
        self.assertEqual(self.site.kassa, "aqsi")

    @override_settings(EVOTOR_DIRECT_HOSTS=("demo.padacha.ru",))
    def test_pilot_scope_blocks_non_demo_enrollment_and_cashier(self):
        self.assertEqual(self.admin("pair").status_code, 409)
        self.assertEqual(self.api("heartbeat", {}).status_code, 404)
        self.assertEqual(self.pair().status_code, 403)
        self.assertEqual(self.api("checkouts").status_code, 404)

    def test_tenant_role_proxy_and_refresh(self):
        self.assertEqual(self.client.get("/api/users/me/", **self.auth).data["id"], self.user.pk)
        self.assertEqual(self.api("checkouts", HTTP_X_PADACHA_DEVICE_TOKEN="wrong").status_code, 403)
        self.assertEqual(self.api("checkouts", HTTP_X_PADACHA_CASHIER_TOKEN="").status_code, 401)
        refresh = RefreshToken.for_user(self.user)
        token = self.client.post("/api/auth/token/refresh/", {"refresh": str(refresh)},
                                 HTTP_HOST=self.org.domain, format="json").data["access"]
        self.assertEqual(self.api("checkouts", HTTP_X_PADACHA_CASHIER_TOKEN=token).status_code, 200)
        cook = User.objects.create_user("cook", role="cook")
        self.assertEqual(self.api("checkouts", HTTP_X_PADACHA_CASHIER_TOKEN=str(AccessToken.for_user(cook))).status_code, 403)
        other = Organization.objects.create(name="B", slug="other", domain="other.padacha.ru")
        with organization_context(other):
            foreign = User.objects.create_user("waiter", role="waiter")
        self.assertEqual(self.api("heartbeat", {}, HTTP_HOST=other.domain).status_code, 403)
        self.assertEqual(self.api("checkouts", HTTP_X_PADACHA_CASHIER_TOKEN=str(AccessToken.for_user(foreign))).status_code, 401)

    def test_release_and_revoke(self):
        bill = self.enqueue()
        path = f"checkouts/{bill.pk}"
        self.assertEqual(self.api(path).data["snapshot"]["table"], "7")
        self.assertEqual(self.api(path + "/claim", {}).data["state"], "claimed")
        self.assertEqual(self.admin("revoke", device_id=str(self.device.pk)).status_code, 409)
        self.assertEqual(self.api("unpair", {}).status_code, 409)
        self.assertEqual(self.api(path + "/return", {}).data["state"], "returned")
        self.assertEqual(self.api("checkouts").data["bills"], [])
        for _ in range(2):
            self.assertEqual(self.api("unpair", {}).status_code, 200)
        self.assertEqual(self.api("heartbeat", {}).status_code, 403)
        self.assertEqual(self.pair().status_code, 403)

    def test_single_open_and_late_result_after_staff_change(self):
        bill = self.enqueue()
        path = f"checkouts/{bill.pk}"
        self.assertEqual(self.api("checkouts").data["bills"][0]["id"], str(bill.pk))
        self.api(path + "/claim", {})
        other = User.objects.create_user("next-staff", role="waiter")
        opening = {"attempt_id": str(self.attempt)}
        self.assertEqual(self.api(path + "/open", opening,
                                  HTTP_X_PADACHA_CASHIER_TOKEN=str(AccessToken.for_user(other))).status_code, 403)
        for expected in (True, False):
            self.assertEqual(self.api(path + "/open", opening).data["open_allowed"], expected)
        self.assertEqual(len(self.api("reconciliation").data["attempts"]), 1)
        self.user.is_active = False
        self.user.save()
        event = dict(status="receipt_paid", receipt_uuid=str(uuid4()), order_id=self.order.pk,
                     positions=bill.snapshot["fiscal"]["positions"], discount="0",
                     method="cash", device_id=str(self.device.pk), amount="246.90", session_number=7, receipt_number="1")
        for _ in range(2):
            res = self.api("result", dict(opening, result=event), HTTP_X_PADACHA_CASHIER_TOKEN="", HTTP_X_PADACHA_VERSION="32")
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data["state"], "paid")
        self.assertEqual(Payment.objects.count(), 1)

    def test_loss_before_sdk_fences_delayed_open_and_allows_new_attempt(self):
        bill = self.enqueue()
        path = f"checkouts/{bill.pk}"
        self.api(path + "/claim", {})
        for request_arrived in (False, True):
            opening = {"attempt_id": str(uuid4())}
            cancel = dict(opening, checkout_id=str(bill.pk), result={"status": "not_started"})
            if request_arrived:
                self.assertTrue(self.api(path + "/open", opening).data["open_allowed"])
            for _ in range(2):
                self.assertEqual(self.api("result", cancel).data["state"], "claimed")
            self.assertFalse(self.api(path + "/open", opening).data["open_allowed"])
            self.assertEqual(self.api("reconciliation").data["attempts"], [])
        self.assertFalse(Payment.objects.exists())

    def test_crash_and_lost_ack_reconcile_exact_receipt(self):
        bill = self.enqueue()
        path = f"checkouts/{bill.pk}"
        self.api(path + "/claim", {})
        opening = {"attempt_id": str(self.attempt)}
        first = self.api(path + "/open", opening)
        self.assertTrue(first.data["open_allowed"])
        self.assertEqual(self.api("result", dict(opening, result={"status": "needs_review"})).data["state"], "reconcile")
        self.assertFalse(self.api(path + "/open", opening).data["open_allowed"])
        self.assertEqual(self.api(path + "/open", {"attempt_id": str(uuid4())}).status_code, 400)
        opened = dict(status="receipt_opened", receipt_uuid=self.receipt)
        self.assertEqual(self.api("result", dict(opening, result=opened)).status_code, 200)
        self.assertEqual(self.api("result", dict(opening, checkout_id=str(bill.pk),
                                                  result={"status": "not_started"})).status_code, 400)
        rows = first.data["receipt"]["positions"]
        event = dict(status="receipt_paid", receipt_uuid=self.receipt, order_id=self.order.pk,
                     positions=rows, discount="0", method="card", device_id=str(self.device.pk),
                     amount="246.90", session_number=7, receipt_number="1")
        for changes in ({"positions": []}, {"positions": [dict(rows[0], name="Другой товар")]},
                        {"positions": [dict(rows[0], tax="VAT_10")]}, {"discount": "1"},
                        {"session_number": 0}, {"receipt_uuid": str(uuid4())}):
            response = self.api("result", dict(opening, result={**event, **changes}))
            self.assertEqual(response.status_code, 400, response.data)
            self.assertFalse(Payment.objects.exists())
        for _ in range(2):
            self.assertEqual(self.api("result", dict(opening, result=event)).data["state"], "paid")
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(self.api("reconciliation").data["attempts"], [])

    def test_clear_requires_opened_ack_and_evidence(self):
        bill = self.enqueue()
        path = f"checkouts/{bill.pk}"
        self.api(path + "/claim", {})
        opening = {"attempt_id": str(self.attempt)}
        self.api(path + "/open", opening)
        cleared = dict(status="receipt_cleared", receipt_uuid=self.receipt, clear_evidence="empty_unpaid_draft")
        self.assertEqual(self.api("result", dict(opening, result=cleared)).status_code, 400)
        opened = dict(status="receipt_opened", receipt_uuid=self.receipt)
        for _ in range(2):
            self.assertEqual(self.api("result", dict(opening, result=opened)).status_code, 200)
        self.assertEqual(self.api("result", dict(opening, result=dict(cleared, clear_evidence=""))).status_code, 400)
        for _ in range(2):
            self.assertEqual(self.api("result", dict(opening, result=cleared)).data["state"], "claimed")
        self.assertFalse(Payment.objects.exists())
