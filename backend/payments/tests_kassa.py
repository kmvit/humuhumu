"""Тесты оплаты через кассу aQsi.

Сеть не трогаем: подменяется httpx.request в providers.py, а подмена
отвечает как кабинет aQsi — по методу и пути. Проверяем то, что ломается
молча и дорого: заказ уходит на кассу с правильной суммой, оплата на
кассе пускает заказ в работу ровно один раз, а заказ, оплаченный или
отменённый мимо кассы, с неё снимается — иначе кассир возьмёт деньги
второй раз.
"""
import json
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import httpx
from django.utils import timezone
from rest_framework.test import APITestCase

from catalog.models import Category, Modifier, ModifierGroup, Product, ProductVariant
from core.models import Organization, SiteSettings
from orders.models import Order, OrderItemModifier, Table
from users.models import User

from .models import AcquiringCredentials, EvotorCheckout, EvotorLanTransfer, EvotorReceiptAttempt, Payment
from .providers import AqsiProvider
from .services import settle_order

KEY = "aqsi-key-0123456789abcdef"


class FakeAqsi:
    """Кабинет aQsi в памяти: магазины, отложенные заказы и их статусы."""

    def __init__(self):
        self.shops = [{"id": "shop-1", "name": "Монти"}]
        self.orders: dict[str, dict] = {}
        # Regression model for the uniqueness refusal seen after DELETE:
        # deleting an order must not free its external identity for another id.
        # Account/external_system are fixed in this fake.
        self.identities: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[str, str]] = []
        self.key_ok = True

    def paid(self, order_id, pay_type=1):
        payment = {"type": pay_type, "amount": 1}
        if pay_type == 1:
            # Так выглядит карточная оплата в чеке aQsi: слип в acquiringData.
            payment["acquiringData"] = {"id": "slip-7f3a", "rrn": "427311223344", "type": "purchase"}
        self.orders[order_id]["status"] = "Оплачен"
        self.orders[order_id]["receipts"] = [{
            "id": "rcpt-0c91",
            "documentNumber": 117,
            "fp": "3522713744",
            "content": {"type": 1, "checkClose": {"payments": [payment]}},
        }]

    def __call__(self, method, url, json=None, headers=None, timeout=None):
        path = url.split("/pub", 1)[1]
        self.calls.append((method, path))
        request = httpx.Request(method, url)
        if headers.get("x-client-key") != f"Application {KEY}" or not self.key_ok:
            return httpx.Response(401, request=request)
        if method == "GET" and path == "/v2/Shops/list":
            return httpx.Response(200, json=self.shops, request=request)
        if method == "POST" and path == "/v2/Orders/simple":
            identity = (json["number"], json["dateTime"])
            previous = self.identities.get(identity)
            if previous is not None and previous != json["id"]:
                return httpx.Response(400, json={"errors": [
                    "account_id must be unique", "number must be unique",
                    "external_system must be unique", "date_time must be unique",
                ]}, request=request)
            self.identities[identity] = json["id"]
            self.orders[json["id"]] = {**json, "status": "Отложен", "receipts": []}
            return httpx.Response(201, json={"guid": json["id"]}, request=request)
        order_id = path.rsplit("/", 1)[1]
        if method == "GET":
            if order_id not in self.orders:
                # Так отвечает боевой кабинет aQsi (проверено 30.09.2026).
                return httpx.Response(412, json={
                    "message": "Запрос содержит некорректные параметры",
                    "errors": ["Заказ не найден"],
                }, request=request)
            return httpx.Response(200, json=self.orders[order_id], request=request)
        if method == "DELETE":
            self.orders.pop(order_id, None)
            return httpx.Response(204, request=request)
        return httpx.Response(404, request=request)


class KassaBase(APITestCase):
    def setUp(self):
        cat = Category.objects.create(name="Кофе", station="bar")
        self.latte = Product.objects.create(category=cat, name="Латте")
        self.variant = ProductVariant.objects.create(product=self.latte, price=Decimal("240"))

        site = SiteSettings.load()
        site.service_mode = SiteSettings.ServiceMode.COUNTER
        site.prepay_required = True
        site.kassa = SiteSettings.Kassa.AQSI
        site.save()
        row = AcquiringCredentials(provider="aqsi")
        row.set_values({"api_key": KEY})
        row.save()

        self.aqsi = FakeAqsi()
        patcher = mock.patch("payments.providers.httpx.request", side_effect=self.aqsi)
        patcher.start()
        self.addCleanup(patcher.stop)

    def place(self):
        """Гость оформляет заказ по QR — на стойке с кассой он ждёт оплаты."""
        response = self.client.post(
            "/api/orders/place/",
            {"customer_name": "Аня", "items": [{"product": self.latte.id, "quantity": 2}]},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return Order.objects.get(pk=response.data["id"])

    def to_kassa(self, order):
        return self.client.post(
            "/api/orders/pay_at_kassa/", {"token": str(order.public_token)}, format="json"
        )

    @staticmethod
    def age(order):
        """Пауза между опросами кассы прошла."""
        Payment.objects.filter(order=order).update(
            updated_at=timezone.now() - timedelta(minutes=1)
        )

    def kassa_order(self, order) -> dict:
        payment = Payment.objects.get(order=order, provider="aqsi")
        return self.aqsi.orders[payment.external_id]


class PayAtKassaTests(KassaBase):
    def test_prepay_works_with_kassa_alone(self):
        """Без онлайн-оплаты предоплата всё равно включается: платить есть где."""
        order = self.place()
        self.assertEqual(order.status, Order.Status.UNPAID)
        self.assertTrue(self.client.get("/api/site/").data["kassa_payment"])

    def test_order_goes_to_kassa_with_positions(self):
        order = self.place()
        response = self.to_kassa(order)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["kassa_waiting"])
        # Заказ на кассе ждёт оплаты, но готовить его ещё рано.
        self.assertEqual(response.data["status"], Order.Status.UNPAID)

        sent = self.kassa_order(order)
        self.assertEqual(sent["number"], str(order.pk))
        self.assertEqual(sent["shop"], "shop-1")
        self.assertFalse(sent["isEditableByDevice"])
        [position] = sent["content"]["positions"]
        self.assertEqual(position["text"], "Латте")
        self.assertEqual(position["quantity"], 2)
        self.assertEqual(position["price"], 240.0)
        self.assertEqual(position["tax"], 6)

    def test_price_includes_options_and_bonuses_are_a_discount(self):
        order = self.place()
        milk = ModifierGroup.objects.create(name="Молоко")
        oat = Modifier.objects.create(group=milk, name="Овсяное", price_delta=Decimal("50"))
        item = order.items.get()
        OrderItemModifier.objects.create(order_item=item, modifier=oat, name="Овсяное",
                                         price_delta=Decimal("50"))
        order.recalc_total()
        order.bonus_spent = Decimal("100")
        order.save()

        self.assertEqual(self.to_kassa(order).status_code, 200)
        sent = self.kassa_order(order)
        [position] = sent["content"]["positions"]
        self.assertEqual(position["text"], "Латте (Овсяное)")
        self.assertEqual(position["price"], 290.0)
        self.assertEqual(sent["content"]["discountMoney"], 100.0)
        # Сумма на кассе = то, что гость должен деньгами.
        total = position["price"] * position["quantity"] - sent["content"]["discountMoney"]
        self.assertEqual(Decimal(str(total)), order.payable)

    def test_second_tap_does_not_duplicate(self):
        order = self.place()
        self.to_kassa(order)
        self.to_kassa(order)
        self.assertEqual(Payment.objects.filter(order=order).count(), 1)
        self.assertEqual(len(self.aqsi.orders), 1)

    def test_changed_sum_replaces_order_on_kassa(self):
        """Сумма изменилась — прежний заказ снимаем, иначе кассир возьмёт старую."""
        order = self.place()
        self.to_kassa(order)
        original = self.kassa_order(order)
        order.bonus_spent = Decimal("40")
        order.save()
        response = self.to_kassa(order)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(self.aqsi.orders), 1)
        live = Payment.objects.get(order=order, status=Payment.Status.PENDING)
        self.assertEqual(live.amount, Decimal("440"))
        sent = self.aqsi.orders[live.external_id]
        self.assertEqual(sent["number"], original["number"])
        self.assertNotEqual(sent["dateTime"], original["dateTime"])
        self.assertNotEqual(sent["id"], original["id"])

    def test_kassa_unavailable_is_honest(self):
        site = SiteSettings.load()
        site.kassa = SiteSettings.Kassa.NONE
        site.save()
        order = self.place()
        response = self.to_kassa(order)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.filter(order=order).exists())

    def test_kassa_error_leaves_no_pending_payment(self):
        order = self.place()
        self.aqsi.key_ok = False
        response = self.to_kassa(order)
        self.assertEqual(response.status_code, 400)
        # Причина («не приняла API-ключ») — владельцу, не гостю: см. KassaRefusalTests.
        self.assertNotIn("API-ключ", response.data["detail"])
        self.assertFalse(Payment.objects.filter(order=order).exists())


class KassaSettleTests(KassaBase):
    def test_paid_at_kassa_starts_order_once(self):
        order = self.place()
        self.to_kassa(order)
        payment = Payment.objects.get(order=order)
        self.aqsi.paid(payment.external_id, pay_type=0)
        self.age(order)

        settle_order(Order.objects.get(pk=order.pk))
        order.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(order.status, Order.Status.OPEN)  # в работе
        self.assertIsNotNone(order.daily_number)
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.pay_method, Order.PayMethod.CASH)
        self.assertEqual(payment.method, Payment.Method.CASH)
        self.assertEqual(payment.status, Payment.Status.SUCCEEDED)
        self.assertEqual(order.fiscal_receipt, "ФД 117, ФП 3522713744")
        # Наличные: чек есть, слипа нет — возвращать на карту нечего.
        self.assertEqual(payment.kassa_receipt_id, "rcpt-0c91")
        self.assertEqual(payment.kassa_slip_id, "")

        # Повторный опрос ничего не переписывает.
        paid_at = order.paid_at
        self.age(order)
        settle_order(order)
        order.refresh_from_db()
        self.assertEqual(order.paid_at, paid_at)
        self.assertEqual(Payment.objects.filter(order=order).count(), 1)

    def test_card_payment_keeps_slip_for_refund(self):
        """Слип и RRN сохраняются: по ним касса потом вернёт деньги на карту."""
        order = self.place()
        self.to_kassa(order)
        payment = Payment.objects.get(order=order)
        self.aqsi.paid(payment.external_id, pay_type=1)
        self.age(order)
        settle_order(order)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.SUCCEEDED)
        self.assertEqual(payment.method, Payment.Method.CARD)
        self.assertEqual(payment.kassa_receipt_id, "rcpt-0c91")
        self.assertEqual(payment.kassa_slip_id, "slip-7f3a")
        self.assertEqual(payment.kassa_rrn, "427311223344")

    def test_barista_board_polls_kassa(self):
        """Доска баристы сама узнаёт об оплате на кассе."""
        order = self.place()
        self.to_kassa(order)
        payment = Payment.objects.get(order=order)
        self.aqsi.paid(payment.external_id)
        self.age(order)

        barista = User.objects.create_user("barista-k", password="Sh4-staff", role=User.Role.WAITER)
        self.client.force_authenticate(barista)
        response = self.client.get("/api/orders/?status=open&with_unpaid=1")
        self.assertEqual(response.status_code, 200)
        row = next(o for o in response.data if o["id"] == order.pk)
        self.assertEqual(row["status"], Order.Status.OPEN)
        self.assertFalse(row["kassa_waiting"])
        self.assertEqual(row["pay_method"], Order.PayMethod.CARD)

    def test_manual_prepaid_is_refused_with_kassa(self):
        """При кассе оплата только через неё: ручной отметки нет вовсе."""
        order = self.place()
        self.to_kassa(order)
        barista = User.objects.create_user("barista-m", password="Sh4-staff", role=User.Role.WAITER)
        self.client.force_authenticate(barista)
        response = self.client.post(f"/api/orders/{order.pk}/prepaid/", {"pay_method": "cash"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("только через кассу", response.data["detail"])
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.UNPAID)
        self.assertFalse(Payment.objects.filter(order=order, status="succeeded").exists())
        # Заказ на кассе не тронут — его по-прежнему можно там оплатить.
        self.assertEqual(len(self.aqsi.orders), 1)

    def test_stale_order_on_kassa_is_not_cancelled(self):
        """Заказ на кассе ждёт сколько угодно: касса могла лечь, гость в очереди."""
        from orders.tasks import cancel_stale_unpaid_orders_task

        waiting, forgotten = self.place(), self.place()
        self.to_kassa(waiting)
        Order.objects.filter(pk__in=[waiting.pk, forgotten.pk]).update(
            created_at=timezone.now() - timedelta(hours=2)
        )
        cancel_stale_unpaid_orders_task()
        waiting.refresh_from_db()
        forgotten.refresh_from_db()
        self.assertEqual(waiting.status, Order.Status.UNPAID)
        self.assertEqual(len(self.aqsi.orders), 1)
        self.assertEqual(forgotten.status, Order.Status.CANCELLED)

    def test_barista_cancels_order_on_kassa(self):
        """Гость ушёл — бариста отменяет, заказ снимается и с кассы."""
        order = self.place()
        self.to_kassa(order)
        barista = User.objects.create_user("barista-c", password="Sh4-staff", role=User.Role.WAITER)
        self.client.force_authenticate(barista)
        response = self.client.patch(f"/api/orders/{order.pk}/cancel/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Order.Status.CANCELLED)
        self.assertEqual(self.aqsi.orders, {})

    def test_guest_cancel_removes_order_from_kassa(self):
        order = self.place()
        self.to_kassa(order)
        response = self.client.post(
            "/api/orders/cancel_request/", {"token": str(order.public_token)}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.aqsi.orders, {})

    def test_cancelled_on_kassa_keeps_order_waiting(self):
        """Кассир снял заказ — гость может заплатить иначе, заказ не теряется."""
        order = self.place()
        self.to_kassa(order)
        payment = Payment.objects.get(order=order)
        self.aqsi.orders[payment.external_id]["status"] = "Отменен"
        self.age(order)
        settle_order(order)
        order.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.CANCELLED)
        self.assertEqual(order.status, Order.Status.UNPAID)

    def test_order_deleted_on_kassa_stops_waiting(self):
        """Кассир удалил заказ у себя — у нас он перестаёт быть «на кассе»."""
        order = self.place()
        self.to_kassa(order)
        self.aqsi.orders.clear()
        self.age(order)
        settle_order(order)
        order.refresh_from_db()
        self.assertEqual(Payment.objects.get(order=order).status, Payment.Status.CANCELLED)
        self.assertEqual(order.status, Order.Status.UNPAID)



class KassaSettingsApiTests(KassaBase):
    def setUp(self):
        super().setUp()
        site = SiteSettings.load()
        site.kassa = SiteSettings.Kassa.NONE
        site.save()
        AcquiringCredentials.objects.filter(provider="aqsi").delete()
        self.owner = User.objects.create_user("owner-k", password="Sh4-owner", role=User.Role.ADMIN)
        self.client.force_authenticate(self.owner)

    def test_owner_connects_kassa_without_seeing_key(self):
        response = self.client.put(
            "/api/kassa/", {"provider": "aqsi", "values": {"api_key": KEY, "vat": "7"}},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["ready"])
        self.assertEqual(response.data["filled"]["api_key"], True)
        self.assertEqual(response.data["values"]["vat"], "7")
        self.assertNotIn(KEY, json.dumps(response.data))
        self.assertEqual(SiteSettings.load().kassa, "aqsi")

    def test_wrong_key_is_not_saved(self):
        self.aqsi.key_ok = False
        response = self.client.put(
            "/api/kassa/", {"provider": "aqsi", "values": {"api_key": KEY}}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(AcquiringCredentials.objects.filter(provider="aqsi").exists())
        self.assertEqual(SiteSettings.load().kassa, "none")

    def test_several_shops_need_a_choice(self):
        self.aqsi.shops.append({"id": "shop-2", "name": "Второй зал"})
        response = self.client.put(
            "/api/kassa/", {"provider": "aqsi", "values": {"api_key": KEY}}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("несколько магазинов", response.data["detail"])
        response = self.client.put(
            "/api/kassa/",
            {"provider": "aqsi", "values": {"api_key": KEY, "shop_id": "Второй зал"}},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_staff_cannot_touch_kassa(self):
        barista = User.objects.create_user("barista-s", password="Sh4-staff", role=User.Role.WAITER)
        self.client.force_authenticate(barista)
        self.assertEqual(self.client.get("/api/kassa/").status_code, 403)

    def test_wipe_disconnects(self):
        self.client.put(
            "/api/kassa/", {"provider": "aqsi", "values": {"api_key": KEY}}, format="json"
        )
        response = self.client.delete("/api/kassa/")
        self.assertEqual(response.data["provider"], "none")
        self.assertFalse(AcquiringCredentials.objects.filter(provider="aqsi").exists())


class AqsiReceiptParsingTests(APITestCase):
    def test_mixed_payment_counts_as_card(self):
        info = AqsiProvider._from_receipts([
            {"content": {"type": 1, "checkClose": {"payments": [{"type": 0}, {"type": 1}]}}}
        ])
        self.assertEqual(info["method"], "card")

    def test_slip_of_card_payment_is_kept(self):
        info = AqsiProvider._from_receipts([{
            "id": "rcpt-1",
            "content": {"type": 1, "checkClose": {"payments": [
                {"type": 0, "amount": 100},
                {"type": 1, "amount": 200, "acquiringData": {"id": "slip-1", "rrn": "123456789012"}},
            ]}},
        }])
        self.assertEqual(info["receipt_id"], "rcpt-1")
        self.assertEqual(info["slip_id"], "slip-1")
        self.assertEqual(info["rrn"], "123456789012")

    def test_refund_receipt_is_ignored(self):
        """Чек возврата (type 2) — не оплата: его слип не тот, что возвращать."""
        info = AqsiProvider._from_receipts([{
            "id": "rcpt-back",
            "content": {"type": 2, "checkClose": {"payments": [
                {"type": 1, "acquiringData": {"id": "slip-back"}},
            ]}},
        }])
        self.assertEqual(info["slip_id"], "")
        self.assertEqual(info["receipt_id"], "")

    def test_order_id_is_stable(self):
        p = Payment(pk=42)
        self.assertEqual(AqsiProvider().order_id(p), AqsiProvider().order_id(p))
        uuid.UUID(AqsiProvider().order_id(p))


class BaristaOrderKassaTests(KassaBase):
    """Заказ, принятый баристой на словах, при кассе тоже оплачивается на ней."""

    def setUp(self):
        super().setUp()
        self.barista = User.objects.create_user("barista-o", password="Sh4-staff", role=User.Role.WAITER)
        self.client.force_authenticate(self.barista)

    def create(self):
        return self.client.post(
            "/api/orders/", {"items": [{"product": self.latte.id, "quantity": 1}]}, format="json"
        )

    def test_barista_order_goes_to_kassa(self):
        response = self.create()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], Order.Status.UNPAID)
        self.assertTrue(response.data["kassa_waiting"])
        # Номер выдачи — только после оплаты, как у заказа с сайта.
        self.assertIsNone(response.data["daily_number"])
        self.assertEqual(len(self.aqsi.orders), 1)

    def test_adding_to_order_on_kassa_replaces_the_payment(self):
        order = Order.objects.get(pk=self.create().data["id"])
        previous = Payment.objects.get(order=order)
        response = self.client.post(
            f"/api/orders/{order.pk}/add_items/",
            {"items": [{"variant": self.variant.pk, "quantity": 1}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["kassa_waiting"])
        previous.refresh_from_db()
        self.assertEqual(previous.status, Payment.Status.CANCELLED)
        current = Payment.objects.get(order=order, status=Payment.Status.PENDING)
        self.assertEqual(current.amount, previous.amount + self.variant.price)
        self.assertEqual(set(self.aqsi.orders), {current.external_id})

    def test_adding_to_order_just_paid_on_kassa_is_refused(self):
        order = Order.objects.get(pk=self.create().data["id"])
        payment = Payment.objects.get(order=order)
        self.aqsi.paid(payment.external_id)
        response = self.client.post(
            f"/api/orders/{order.pk}/add_items/",
            {"items": [{"variant": self.variant.pk, "quantity": 1}]},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.data)
        order.refresh_from_db()
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.items.count(), 1)

    def test_legacy_order_awaiting_kassa_can_be_edited(self):
        order = Order.objects.create(status=Order.Status.OPEN, total=self.variant.price)
        first = order.items.create(variant=self.variant, quantity=1, unit_price=self.variant.price)
        url = f"/api/orders/{order.pk}"
        sent = self.client.post(f"{url}/pay_terminal/", {})
        self.assertEqual(sent.data["status"], Order.Status.AWAITING)

        added = self.client.post(f"{url}/add_items/", {
            "items": [{"variant": self.variant.pk, "quantity": 2}],
        }, format="json")
        self.assertEqual(added.status_code, 200, added.data)
        self.assertEqual(added.data["status"], Order.Status.AWAITING)
        self.assertTrue(added.data["kassa_waiting"])
        self.assertEqual(Payment.objects.get(order=order, status=Payment.Status.PENDING).amount, self.variant.price * 3)

        cancelled = self.client.post(f"{url}/remove_item/", {"item_id": first.pk})
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        self.assertTrue(cancelled.data["kassa_waiting"])
        payment = Payment.objects.get(order=order, status=Payment.Status.PENDING)
        self.assertEqual(payment.amount, self.variant.price * 2)
        self.assertEqual(set(self.aqsi.orders), {payment.external_id})

    def test_paid_at_kassa_goes_to_work(self):
        order = Order.objects.get(pk=self.create().data["id"])
        self.aqsi.paid(Payment.objects.get(order=order).external_id, pay_type=0)
        self.age(order)
        settle_order(order)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.OPEN)
        self.assertIsNotNone(order.daily_number)
        self.assertEqual(order.pay_method, Order.PayMethod.CASH)

    def test_kassa_down_keeps_order_waiting(self):
        self.aqsi.key_ok = False
        response = self.create()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["status"], Order.Status.UNPAID)
        self.assertFalse(response.data["kassa_waiting"])
        self.aqsi.key_ok = True
        again = self.client.post(f"/api/orders/{response.data['id']}/pay_terminal/", {})
        self.assertEqual(again.status_code, 200, again.data)
        self.assertTrue(again.data["kassa_waiting"])

    def test_hand_out_without_kassa_payment_is_refused(self):
        """«Выдал, взял картой» без кассы при кассе запрещено."""
        order = Order.objects.create(status=Order.Status.OPEN, total=Decimal("240"))
        order.items.create(variant=self.variant, quantity=1, unit_price=self.variant.price)
        response = self.client.post(f"/api/orders/{order.pk}/close/", {"pay_method": "card"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("через кассу", response.data["detail"])
        self.assertFalse(Payment.objects.filter(order=order).exists())

    def test_hand_out_of_paid_order_works(self):
        order = Order.objects.get(pk=self.create().data["id"])
        self.aqsi.paid(Payment.objects.get(order=order).external_id)
        self.age(order)
        settle_order(order)
        self.assertEqual(self.client.post(f"/api/orders/{order.pk}/close/").status_code, 409)
        order.items.update(status=Order.StationStatus.READY)
        response = self.client.post(f"/api/orders/{order.pk}/close/", {"pay_method": "card"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Order.Status.PAID)
        self.assertEqual(Payment.objects.filter(order=order, status="succeeded").count(), 1)


class KassaRefusalTests(KassaBase):
    """Касса не приняла заказ: гостю — что делать, владельцу — почему."""

    def setUp(self):
        super().setUp()
        self.aqsi.key_ok = False  # ключ отозвали в кабинете aQsi
        self.owner = User.objects.create_user(
            "owner", password="Sh4-owner", role=User.Role.ADMIN,
            organization=Organization.objects.order_by("pk").first(),
        )

    def panel(self):
        self.client.force_authenticate(self.owner)
        try:
            return self.client.get("/api/kassa/").data
        finally:
            self.client.force_authenticate(None)

    def test_guest_gets_a_plain_instruction(self):
        order = self.place()
        response = self.to_kassa(order)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Подойдите к баристе", response.data["detail"])
        self.assertNotIn("ключ", response.data["detail"])
        # Заказ записан и ждёт оплаты — бариста отправит его сам.
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.UNPAID)
        self.assertFalse(Payment.objects.filter(order=order).exists())

    def test_staff_still_gets_the_reason(self):
        """Бариста отправляет на кассу сам — ему причина нужна, чтобы позвать владельца."""
        from .services import ProviderRefused, start_terminal_payment

        order = self.place()
        with self.assertRaises(ProviderRefused) as caught:
            start_terminal_payment(order)
        self.assertIn("ключ", str(caught.exception))

    def test_owner_sees_the_reason(self):
        order = self.place()
        self.to_kassa(order)
        error = self.panel()["last_error"]
        self.assertIn("ключ", error["error"])
        self.assertEqual(error["order"], order.pk)

    def test_error_disappears_when_kassa_works_again(self):
        self.to_kassa(self.place())
        self.aqsi.key_ok = True
        self.assertEqual(self.to_kassa(self.place()).status_code, 200)
        self.assertIsNone(self.panel()["last_error"])


class HallRegisterTests(KassaBase):
    def setUp(self):
        super().setUp()
        site = SiteSettings.load()
        site.plan = site.service_mode = "hall"
        site.prepay_required = False
        site.workplaces = ["orders", "kitchen"]
        site.save()
        self.client.force_authenticate(User.objects.create_user("cashier", role="waiter"))
        Table.objects.create(name="12")

    def create_table_order(self):
        result = self.client.post("/api/orders/tablet-create/", {
            "table": "12", "tablet_request_id": str(uuid.uuid4()),
            "items": [{"variant": self.variant.pk, "quantity": 1}],
        }, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        return Order.objects.get(pk=result.data["id"])

    def send(self, order, table="12", amount="240.00"):
        return self.client.post(f"/api/orders/{order.pk}/pay_terminal/", {
            "expected_table": table, "expected_payable": amount,
        }, format="json")

    def test_table_waits_for_each_receipt(self):
        first, second = self.create_table_order(), self.create_table_order()
        for order in (first, second):
            result = self.send(order)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertTrue(result.data["kassa_waiting"])
            self.assertEqual(result.data["status"], "awaiting")
            self.assertEqual(Payment.objects.get(order=order).status, Payment.Status.PENDING)
        self.send(first)
        fake = self.client.post(f"/api/orders/{first.pk}/pay_result/", {"result": "success"})
        self.assertEqual(fake.status_code, 409)
        self.assertEqual(len(self.aqsi.orders), 2)
        self.assertEqual(Payment.objects.count(), 2)
        for order in (first, second):
            self.aqsi.paid(Payment.objects.get(order=order).external_id)
            self.age(order)
            board = self.client.get("/api/orders/?status=open")
            self.assertEqual([o["id"] for o in board.data], [second.pk] if order == first else [])
            order.refresh_from_db()
            self.assertEqual(order.status, Order.Status.PAID)
            self.assertEqual(Payment.objects.get(order=order).provider, "aqsi")

    def test_failure_does_not_allow_manual_payment(self):
        order = self.create_table_order()
        self.assertEqual(self.send(order, table="14").status_code, 409)
        self.assertEqual(self.send(order, amount="100.00").status_code, 409)
        self.aqsi.key_ok = False
        self.assertEqual(self.send(order).status_code, 400)
        self.assertEqual(self.client.post("/api/orders/close_table/", {"table": "12"}).status_code, 409)
        self.assertEqual(self.client.post(f"/api/orders/{order.pk}/close/", {}).status_code, 409)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.OPEN)
        self.assertFalse(Payment.objects.exists())

    def test_no_register_manual_payment(self):
        order = self.create_table_order()
        site = SiteSettings.load()
        site.kassa = SiteSettings.Kassa.NONE
        site.save()
        self.assertEqual(self.send(order).status_code, 409)
        result = self.client.post("/api/orders/close_table/", {"table": "12", "pay_method": "cash"})
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(Payment.objects.get(order=order).provider, "manual")

    def grouped(self, *guests):
        order = self.create_table_order()
        order.items.update(guest=guests[0], status="ready")
        for guest in guests[1:]:
            order.items.create(variant=self.variant, unit_price=240, quantity=1, guest=guest, status="ready")
        order.drinks_served_at = order.drinks_ready_at = timezone.now()
        order.recalc_total()
        order.save()
        return order

    def selection(self, guest, *orders, route="aqsi"):
        lines = [[o.pk, i.pk, i.quantity, i.guest or 0] for o in orders for i in o.items.all()
                 if guest is None or (i.guest or 0) == guest]
        return dict(table="12", guest=guest, lines=lines, amount=str(240 * len(lines)), route=route, method="cash")

    def checkout(self, data, expected=200):
        result = self.client.post("/api/orders/table_bill/", data, format="json")
        self.assertEqual(result.status_code, expected, result.data)
        if expected == 200:
            return Order.objects.get(pk=result.data["order_id"])

    def test_guest_from_two_orders_then_remaining_table(self):
        a, b = self.grouped(1, 2), self.grouped(1, None)
        data = self.selection(1, a, b)
        first = self.checkout(data)
        self.assertEqual(first.total, 480)
        self.assertEqual(first.status, "awaiting")
        self.assertTrue(first.drinks_served_at)
        self.assertEqual(list(first.items.values_list("guest", flat=True)), [1, 1])
        self.assertEqual(len(self.aqsi.orders), 1)
        self.checkout(data, 409)
        self.assertEqual(len(self.aqsi.orders), 1)
        self.aqsi.paid(Payment.objects.get(order=first).external_id)
        self.age(first)
        self.assertEqual(len(self.client.get("/api/orders/?status=open").data), 2)
        rest = self.checkout(self.selection(None, a, b))
        self.assertEqual(rest.total, 480)
        self.assertCountEqual(rest.items.values_list("guest", flat=True), [2, None])
        self.assertEqual(Order.objects.get(status="merged").merged_into_id, rest.pk)
        self.assertEqual(len(self.aqsi.orders), 2)
        self.assertEqual(Payment.objects.count(), 2)

    def test_shared_then_guest_manual(self):
        site = SiteSettings.load()
        site.kassa = SiteSettings.Kassa.NONE
        site.save()
        order = self.grouped(None, 2)
        data = self.selection(0, order, route="manual")
        shared = self.checkout(data)
        self.checkout(data, 409)
        self.assertEqual(shared.status, "paid")
        self.assertIsNone(shared.items.get().guest)
        order.refresh_from_db()
        self.assertEqual((order.status, order.total), ("open", 240))
        final = self.checkout(self.selection(2, order, route="manual"))
        self.assertEqual(final.status, "paid")
        self.assertEqual(Payment.objects.filter(provider="manual").count(), 2)

    def test_stale_or_failed_split_preserves_original_order(self):
        order = self.grouped(1, 2)
        data = self.selection(1, order)
        self.checkout(dict(data, amount="1"), 409)
        self.checkout(dict(data, route="manual"), 409)
        self.checkout(dict(data, guest=2), 409)
        self.aqsi.key_ok = False
        self.checkout(data, 409)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(order.items.count(), 2)
        self.assertFalse(Payment.objects.exists())

    def test_guest_bill_evotor_waits_for_receipt(self):
        site = SiteSettings.load()
        site.kassa = SiteSettings.Kassa.EVOTOR
        site.save()
        order = self.grouped(1, 2)
        guest = self.checkout(self.selection(2, order, route="cloud"))
        self.assertEqual(guest.total, 240)
        self.assertEqual(guest.items.get().guest, 2)
        self.assertEqual(guest.status, "open")
        self.assertEqual(order.items.get().guest, 1)
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(self.client.post(f"/api/orders/{guest.pk}/close/", {}).status_code, 409)

    def test_aqsi_rejects_stale_evotor_route_before_splitting_bill(self):
        order = self.grouped(1, 2)
        calls = list(self.aqsi.calls)
        for route in ("cloud", "lan"):
            with self.subTest(route=route):
                self.checkout(self.selection(1, order, route=route), 409)
                self.assertEqual(Order.objects.count(), 1)
                self.assertCountEqual(order.items.values_list("guest", flat=True), [1, 2])
                self.assertEqual(self.aqsi.calls, calls)
                self.assertFalse(Payment.objects.exists())
                self.assertFalse(EvotorLanTransfer.objects.exists())
                self.assertFalse(EvotorCheckout.objects.exists())
                self.assertFalse(EvotorReceiptAttempt.objects.exists())

    def test_aqsi_table_payment_without_evotor_queue(self):
        site = SiteSettings.load()
        self.assertEqual(site.evotor_backend, "legacy")
        site.evotor_backend = "direct"
        site.save(update_fields=["evotor_backend"])
        self.assertFalse(site.uses_direct_evotor)
        with self.settings(EVOTOR_CLOUD_QUEUE_DB=None, EVOTOR_LAN_PAYMENT_HOSTS=[]):
            first, second = self.grouped(1), self.grouped(2)
            bill = self.checkout(self.selection(None, first, second))
            payment = Payment.objects.get(order=bill)
            self.assertEqual((payment.provider, payment.amount), ("aqsi", 480))
            self.assertEqual(list(self.aqsi.orders), [payment.external_id])
            self.aqsi.paid(payment.external_id)
            self.age(bill)
            for _ in range(2):
                self.assertEqual(self.client.get("/api/orders/?status=open").data, [])
            bill.refresh_from_db()
            self.assertEqual(bill.status, Order.Status.PAID)
            self.assertEqual(Payment.objects.count(), 1)
            self.assertFalse(EvotorLanTransfer.objects.exists())
            self.assertFalse(EvotorCheckout.objects.exists())
            self.assertFalse(EvotorReceiptAttempt.objects.exists())

    def test_bill_unavailable_on_counter_and_for_cook(self):
        order = self.grouped(1, 2)
        data = self.selection(1, order)
        self.client.force_authenticate(User.objects.create_user("cook-bill", role="cook"))
        self.checkout(data, 403)
        self.client.force_authenticate(User.objects.get(username="cashier"))
        site = SiteSettings.load()
        site.plan = site.service_mode = "counter"
        site.save()
        self.checkout(data, 409)
        self.assertFalse(Payment.objects.exists())
