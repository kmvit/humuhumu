from uuid import uuid4

from django.test import override_settings

from core.models import SiteSettings
from orders.models import Order
from payments.models import EvotorLanTransfer
from .tests import LoyaltyBase


@override_settings(ALLOWED_HOSTS=["demo.padacha.ru", "neighbor.example"])
class EvotorCounterLoyaltyTests(LoyaltyBase):
    def setUp(self):
        super().setUp()
        self.site = SiteSettings.load()
        self.site.organization.domain = "demo.padacha.ru"
        self.site.organization.save(update_fields=["domain"])
        self.site.kassa = SiteSettings.Kassa.EVOTOR
        self.site.service_mode = SiteSettings.ServiceMode.COUNTER
        self.site.prepay_required = True
        self.site.save()
        self.member = self.guest()
        self.client.defaults["HTTP_HOST"] = self.site.organization.domain
        self.auth(self.waiter)

    def create(self, **fields):
        return self.client.post("/api/orders/tablet-create/", {
            "tablet_request_id": str(uuid4()),
            "items": [{"variant": self.latte.variants.first().pk, "quantity": 2}],
            **fields,
        }, format="json")

    def test_create_and_extra_redemption_use_the_same_unpaid_order(self):
        self.assertTrue(self.client.get("/api/site/").data["evotor_bonus_redemption"])
        result = self.create(phone=self.member.user.phone, bonus="25")
        self.assertEqual(result.status_code, 201, result.data)
        order = Order.objects.get(pk=result.data["id"])
        self.assertEqual(order.status, Order.Status.AWAITING)
        self.assertEqual(order.payable, 455)
        path = f"/api/orders/{order.pk}/bonus/"
        body = {"amount": 10, "expected_bonus_spent": "25.00"}
        self.assertEqual(self.client.post(path, body, format="json").status_code, 200)
        self.assertEqual(self.client.post(path, body, format="json").status_code, 409)
        order.refresh_from_db()
        self.member.refresh_from_db()
        self.assertEqual(order.bonus_spent, 35)
        self.assertEqual(self.member.balance, 165)

    def test_guest_can_be_attached_only_before_receipt_submission(self):
        order = Order.objects.get(pk=self.create().data["id"])
        self.assertEqual(self.client.post(f"/api/orders/{order.pk}/guest/",
                                         {"phone": self.member.user.phone}).status_code, 200)
        transfer = EvotorLanTransfer.objects.get(order=order)
        transfer.payload["positions"] = []
        transfer.save(update_fields=["payload"])
        self.assertEqual(self.client.post(f"/api/orders/{order.pk}/bonus/",
                                         {"amount": 10}, format="json").status_code, 400)
        order.refresh_from_db()
        self.member.refresh_from_db()
        self.assertEqual(order.bonus_spent, 0)
        self.assertEqual(order.client_id, self.member.user_id)
        self.assertEqual(self.member.balance, 200)

    def test_unrepresentable_discount_keeps_balance_and_order_unchanged(self):
        order = Order.objects.get(pk=self.create().data["id"])
        item = order.items.get()
        item.quantity = 1
        item.save(update_fields=["quantity"])
        item.pk = None
        item.save()
        result = self.client.post(f"/api/orders/{order.pk}/bonus/", {
            "phone": self.member.user.phone, "amount": "10", "expected_bonus_spent": "0",
        }, format="json")
        self.assertEqual(result.status_code, 400, result.data)
        order.refresh_from_db()
        self.member.refresh_from_db()
        self.assertIsNone(order.client_id)
        self.assertEqual(order.bonus_spent, 0)
        self.assertEqual(self.member.balance, 200)

    def test_unsupported_venue_cannot_create_discounted_evotor_order(self):
        self.site.organization.domain = "neighbor.example"
        self.site.organization.save(update_fields=["domain"])
        self.client.defaults["HTTP_HOST"] = self.site.organization.domain
        self.assertFalse(self.client.get("/api/site/").data["evotor_bonus_redemption"])
        self.assertEqual(self.create(phone=self.member.user.phone, bonus=50).status_code, 400)
        self.assertFalse(Order.objects.exists())
        self.member.refresh_from_db()
        self.assertEqual(self.member.balance, 200)

    def test_existing_web_redemption_in_another_cafe_is_preserved(self):
        self.site.organization.domain = "neighbor.example"
        self.site.organization.save(update_fields=["domain"])
        self.site.prepay_required = False
        self.site.save(update_fields=["prepay_required"])
        self.client.defaults["HTTP_HOST"] = self.site.organization.domain
        self.assertFalse(self.client.get("/api/site/").data["evotor_bonus_redemption"])
        for reserved in (True, False):
            with self.subTest(reserved=reserved):
                order = Order.objects.get(pk=self.create().data["id"])
                if not reserved:
                    EvotorLanTransfer.objects.filter(order=order).delete()
                response = self.client.post(f"/api/orders/{order.pk}/bonus/", {
                    "phone": self.member.user.phone, "amount": 10,
                }, format="json")
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["order"]["payable"], "470.00")
