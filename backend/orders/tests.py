from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from catalog.models import (
    Category,
    Modifier,
    ModifierEffect,
    ModifierGroup,
    Product,
    ProductVariant,
)
from core.models import SiteSettings
from inventory.models import RecipeItem, StockCategory, StockItem, StockMovement
from payments.acquiring import YooKassaAcquirer
from payments.models import Payment
from payments.services import apply_payment_result
from users.models import User

from .models import Order, OrderItem, OrderItemCancellation
from .tasks import cancel_stale_unpaid_orders_task


class OrderFlowBase(APITestCase):
    """Общая обвязка для сценариев заказа: меню, бариста, вход, отправка."""

    def setUp(self):
        cat = Category.objects.create(name="Кофе", station="bar")
        self.latte = Product.objects.create(category=cat, name="Латте")
        self.latte_v = ProductVariant.objects.create(
            product=self.latte, price=Decimal("240")
        )
        self.waiter = User.objects.create_user(
            username="barista", password="demo12345", role=User.Role.WAITER
        )

    def set_mode(self, mode):
        site = SiteSettings.load()
        site.service_mode = mode
        site.save()

    def place(self, table=""):
        return self.client.post(
            "/api/orders/place/",
            {"customer_name": "Гость", "items": [{"product": self.latte.id, "quantity": 1}],
             **({"table": table} if table else {})},
            format="json",
        )

    def auth(self, user):
        res = self.client.post(
            "/api/auth/token/",
            {"username": user.username, "password": "demo12345"},
            format="json",
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}")


class HallServingTests(OrderFlowBase):
    def setUp(self):
        super().setUp()
        site = SiteSettings.load()
        site.plan = site.service_mode = "hall"
        site.workplaces = ["orders", "bar", "kitchen"]
        site.save()
        self.client.force_authenticate(self.waiter)
        self.order = Order.objects.create(table="7", waiter=self.waiter, total=240)
        self.first = self.order.items.create(variant=self.latte_v, unit_price=240, status="ready")
        self.order.drinks_ready_at = timezone.now()
        self.order.save()
        self.url = f"/api/orders/{self.order.pk}/"

    def test_only_new_items_reappear_after_serving(self):
        for _ in range(2):
            self.assertEqual(self.client.patch(self.url + "serve/", {"station": "bar"}).status_code, 200)
        added = self.client.post(self.url + "add_items/", {"items": [
            {"variant": self.latte_v.pk, "quantity": 1}]}, format="json")
        self.assertEqual(added.status_code, 200, added.data)
        self.assertEqual(self.client.patch(self.url + "serve/", {"station": "bar"}).status_code, 409)
        second = self.order.items.last()
        self.client.force_authenticate(User.objects.create_user("bar", role="bar"))
        ready = self.client.patch(self.url + "drinks_status/", {"status": "ready"})
        self.assertEqual(ready.status_code, 200, ready.data)
        self.client.force_authenticate(self.waiter)
        serving = self.client.get("/api/orders/?serve=1").data
        self.assertEqual([i["id"] for i in serving[0]["items"]], [second.pk])
        full = self.client.get(self.url).data
        self.assertEqual(len(full["items"]), 2)
        self.assertEqual(full["payable"], "480.00")
        self.assertTrue(full["items"][0]["served_at"])
        self.assertIsNone(full["items"][1]["served_at"])
        for ids, expected in (([self.first.pk], 409), ([second.pk], 200)):
            reply = self.client.patch(self.url + "serve/", {"station": "bar", "item_ids": ids}, format="json")
            self.assertEqual(reply.status_code, expected, reply.data)
        self.assertEqual(self.client.get("/api/orders/?serve=1").data, [])

    def test_old_counter_order_stays_out_of_hall_lists(self):
        old = Order.objects.create(payment_timing="before", paid_at=timezone.now(), drinks_ready_at=timezone.now())
        old.items.create(variant=self.latte_v, unit_price=240, status="ready")
        for query in ("status=open", "serve=1", "station=bar"):
            if query == "station=bar":
                self.client.force_authenticate(User.objects.create_user("bar", role="bar"))
            response = self.client.get("/api/orders/?" + query)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual([row["id"] for row in response.data], [self.order.pk])
        self.assertTrue(Order.objects.filter(pk=old.pk).exists())


class CounterModeTests(OrderFlowBase):
    """Стойка: гость заказывает по QR и забирает по номеру.

    Отличия от зала: нет стола, нет подтверждения официантом, заказ сразу
    уходит в работу и получает номер, который обнуляется каждый день.
    """

    # ——— зал: поведение не должно измениться ———

    def test_hall_order_waits_for_waiter(self):
        self.set_mode("hall")
        res = self.place(table="5")
        self.assertEqual(res.status_code, 201)
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.REQUESTED)
        self.assertEqual(order.table, "5")

    # ——— стойка ———

    def test_counter_order_goes_straight_to_work(self):
        self.set_mode("counter")
        res = self.place()
        self.assertEqual(res.status_code, 201)
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.OPEN)

    def test_archived_product_keeps_order_stock_and_sales_history(self):
        self.set_mode("counter")
        admin = User.objects.create_user("owner", role=User.Role.ADMIN)
        beans = StockItem.objects.create(
            category=StockCategory.objects.create(name="Бар"),
            name="Зерно", unit="g", quantity=Decimal("200"),
        )
        RecipeItem.objects.create(variant=self.latte_v, item=beans, quantity=Decimal("18"))
        options = ModifierGroup.objects.create(name="Добавки", max_choices=1)
        options.products.add(self.latte)
        shot = Modifier.objects.create(group=options, name="Шот", price_delta=Decimal("60"))
        ModifierEffect.objects.create(
            modifier=shot, kind=ModifierEffect.Kind.ADD, item=beans, quantity=Decimal("18"),
        )
        cart = {"items": [{"variant": self.latte_v.id, "quantity": 2, "modifiers": [shot.id]}]}
        placed = self.client.post("/api/orders/place/", cart, format="json")
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get()
        url = f"/api/orders/{order.id}"

        self.client.force_authenticate(admin)
        archive = self.client.patch(
            f"/api/products/{self.latte.id}/", {"is_archived": True}, format="json",
        )
        self.assertEqual(archive.status_code, 200, archive.data)
        self.assertTrue(archive.data["is_archived"])
        self.assertEqual(RecipeItem.objects.get(variant=self.latte_v).quantity, Decimal("18"))
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post("/api/orders/place/", cart, format="json").status_code, 400)

        self.client.force_authenticate(self.waiter)
        for _ in range(2):
            ready = self.client.patch(f"{url}/work_status/", {"status": "ready"}, format="json")
            self.assertEqual(ready.status_code, 200, ready.data)
            self.assertEqual(ready.data["items"][0]["product_name"], "Латте")
        beans.refresh_from_db()
        self.assertEqual(beans.quantity, Decimal("128"))
        self.assertEqual(beans.movements.get(kind=StockMovement.Kind.SALE).delta, Decimal("-72"))
        closed = self.client.post(f"{url}/close/", {"method": "cash"}, format="json")
        self.assertEqual(closed.status_code, 200, closed.data)
        self.assertEqual(closed.data["status"], Order.Status.PAID)

        self.client.force_authenticate(admin)
        day = timezone.localdate().isoformat()
        sales_url = f"/api/orders/sales/?start={day}&end={day}"
        sales = self.client.get(sales_url).data
        self.assertEqual(sales["rows"][0]["name"], "Латте")
        self.assertEqual(sales["totals"]["quantity"], 2)
        self.assertEqual(sales["totals"]["amount"], Decimal("600"))
        dashboard = self.client.get("/api/dashboard/?period=today").data
        self.assertEqual(dashboard["current"]["revenue"], Decimal("600"))
        self.assertEqual(dashboard["top"][0]["name"], "Латте")

        refund = self.client.post(f"{url}/refund/", {"return_to_stock": True}, format="json")
        self.assertEqual(refund.status_code, 200, refund.data)
        self.assertEqual(refund.data["status"], Order.Status.REFUNDED)
        beans.refresh_from_db()
        self.assertEqual(beans.quantity, Decimal("200"))
        self.assertEqual(beans.movements.get(kind=StockMovement.Kind.RETURN).delta, Decimal("72"))
        sales = self.client.get(sales_url).data
        self.assertEqual(sales["totals"]["amount"], Decimal("600"))
        self.assertEqual(sales["totals"]["returned_quantity"], 2)
        self.assertEqual(sales["totals"]["returned_amount"], Decimal("600"))
        self.assertEqual(
            self.client.get("/api/dashboard/?period=today").data["current"]["revenue"],
            Decimal("0"),
        )

    def test_counter_ignores_table_from_qr(self):
        """У будки столов нет — даже если стол пришёл в запросе."""
        self.set_mode("counter")
        self.place(table="7")
        self.assertEqual(Order.objects.get().table, "")

    def test_daily_number_counts_from_one(self):
        self.set_mode("counter")
        for _ in range(3):
            self.place()
        self.assertEqual(
            list(Order.objects.order_by("id").values_list("daily_number", flat=True)),
            [1, 2, 3],
        )

    def test_guest_sees_own_number(self):
        self.set_mode("counter")
        token = self.place().data["public_token"]
        res = self.client.get(f"/api/orders/track/?token={token}")
        self.assertEqual(res.data["daily_number"], 1)

    # ——— экран стойки ———

    def test_work_status_moves_whole_order(self):
        """Одно действие на стойке меняет готовность и блюда, и напитка."""
        self.set_mode("counter")
        kitchen = Category.objects.create(name="Блюда", station="kitchen")
        meal = Product.objects.create(name="Омлет", category=kitchen)
        ProductVariant.objects.create(product=meal, price=350)
        response = self.client.post("/api/orders/place/", {
            "customer_name": "Гость",
            "items": [{"product": p.pk, "quantity": 1} for p in (self.latte, meal)],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        order = Order.objects.get()
        self.assertEqual(order.items.count(), 2)
        self.auth(self.waiter)
        res = self.client.patch(
            f"/api/orders/{order.id}/work_status/", {"status": "ready"}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(all(i["status"] == "ready" for i in res.data["items"]))
        self.assertTrue(res.data["is_ready"])

    def test_work_status_rejects_garbage(self):
        self.set_mode("counter")
        self.place()
        order = Order.objects.get()
        self.auth(self.waiter)
        res = self.client.patch(
            f"/api/orders/{order.id}/work_status/", {"status": "готово"}, format="json"
        )
        self.assertEqual(res.status_code, 400)


class StaffOrderTests(OrderFlowBase):
    """Заказ, который заводит сам сотрудник: гость сказал на словах.

    В зале это заказ на стол, на стойке — заказ с номером и без стола.
    Без номера бариста не сможет позвать гостя, а гость — понять, что готово.
    """

    def create(self, table=""):
        self.auth(self.waiter)
        return self.client.post(
            "/api/orders/",
            {"items": [{"product": self.latte.id, "quantity": 1}],
             **({"table": table} if table else {})},
            format="json",
        )

    def test_counter_staff_order_gets_number(self):
        self.set_mode("counter")
        res = self.create()
        self.assertEqual(res.status_code, 201)
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.OPEN)
        self.assertEqual(order.daily_number, 1)
        self.assertEqual(order.table, "")

    def test_counter_numbers_shared_with_guest_orders(self):
        """Гостевые и принятые на словах заказы идут одной очередью номеров."""
        self.set_mode("counter")
        self.place()  # заказ гостя по QR → №1
        self.create()  # заказ на словах → №2
        self.assertEqual(
            list(Order.objects.order_by("id").values_list("daily_number", flat=True)), [1, 2]
        )

    def test_hall_staff_order_keeps_table_and_no_number(self):
        """В зале ничего не меняется: стол на месте, номер не нужен."""
        self.set_mode("hall")
        res = self.create(table="7")
        self.assertEqual(res.status_code, 201)
        order = Order.objects.get()
        self.assertEqual(order.table, "7")
        self.assertIsNone(order.daily_number)


class OrderingPauseTests(OrderFlowBase):
    """Технический перерыв: заказы с сайта выключены, заведение работает.

    Смысл в том, чтобы закрыть ровно гостевую дверь: кофемашина встала —
    приём по QR останавливают, а официант принимает заказы как обычно.
    """

    def pause(self, note=""):
        site = SiteSettings.load()
        site.ordering_paused = True
        site.ordering_pause_note = note
        site.save()

    def test_guest_order_rejected_with_reason(self):
        self.pause("Кофемашина на профилактике, ждём к 14:00")
        res = self.place()
        self.assertEqual(res.status_code, 400)
        self.assertIn("Кофемашина", res.data["detail"])
        self.assertFalse(Order.objects.exists())

    def test_guest_order_rejected_without_note(self):
        """Причину написать забыли — гость всё равно должен понять, что к чему."""
        self.pause()
        res = self.place()
        self.assertEqual(res.status_code, 400)
        self.assertIn("Технический перерыв", res.data["detail"])

    def test_staff_order_still_works(self):
        self.pause()
        self.auth(self.waiter)
        res = self.client.post(
            "/api/orders/",
            {"items": [{"product": self.latte.id, "quantity": 1}], "table": "3"},
            format="json",
        )
        self.assertEqual(res.status_code, 201)

    def test_guest_orders_again_after_pause_lifted(self):
        self.pause("Перерыв")
        self.place()
        site = SiteSettings.load()
        site.ordering_paused = False
        site.save()
        self.assertEqual(self.place().status_code, 201)


class MoveItemsTests(OrderFlowBase):
    """Перенос отдельных позиций на другой стол: пересела часть компании.

    Позиции уходят в открытый заказ целевого стола, а без него — в новый.
    Суммы обоих заказов пересчитываются; выбор всех позиций — обычный move.
    """

    def setUp(self):
        super().setUp()
        self.set_mode("hall")
        self.auth(self.waiter)

    def create_order(self, table, lines=2):
        res = self.client.post(
            "/api/orders/",
            {"table": table,
             "items": [{"product": self.latte.id, "quantity": 1}] * lines},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        return Order.objects.get(pk=res.data["id"])

    def move(self, order, table, item_ids):
        return self.client.post(
            f"/api/orders/{order.id}/move_items/",
            {"table": table, "item_ids": item_ids},
            format="json",
        )

    def test_prepaid_orders_keep_items_and_total(self):
        order = self.create_order("5")
        target = self.create_order("7", lines=1)
        target.paid_at = timezone.now()
        target.save(update_fields=["paid_at"])
        item = order.items.first()
        self.assertEqual(self.move(order, "7", [item.pk]).status_code, 409)
        order.paid_at = timezone.now()
        order.save(update_fields=["paid_at"])
        self.assertEqual(self.move(order, "8", [item.pk]).status_code, 409)
        response = self.client.patch(f"/api/orders/{order.pk}/item_qty/",
                                     {"item_id": item.pk, "quantity": 2}, format="json")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.client.patch(f"/api/orders/{order.pk}/", {"total": 1}).status_code, 400)
        order.refresh_from_db()
        target.refresh_from_db()
        self.assertEqual((order.items.count(), order.total), (2, Decimal("480")))
        self.assertEqual((target.items.count(), target.total), (1, Decimal("240")))

    def test_subset_moves_to_new_order_on_free_table(self):
        order = self.create_order("5")
        moved, kept = order.items.all()
        res = self.move(order, "7", [moved.id])
        self.assertEqual(res.status_code, 200)
        target = Order.objects.exclude(pk=order.pk).get()
        self.assertEqual(target.table, "7")
        self.assertEqual(target.status, Order.Status.OPEN)
        self.assertEqual(target.waiter, self.waiter)
        self.assertEqual(list(target.items.all()), [moved])
        order.refresh_from_db()
        self.assertEqual(list(order.items.all()), [kept])
        self.assertEqual(order.total, Decimal("240"))
        self.assertEqual(target.total, Decimal("240"))

    def test_subset_merges_into_open_order_of_target_table(self):
        target = self.create_order("7", lines=1)
        order = self.create_order("5")
        moved = order.items.first()
        res = self.move(order, "7", [moved.id])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Order.objects.count(), 2)  # новый заказ не создан
        target.refresh_from_db()
        self.assertEqual(target.items.count(), 2)
        self.assertEqual(target.total, Decimal("480"))

    def test_all_items_just_retable_the_order(self):
        order = self.create_order("5")
        res = self.move(order, "7", [i.id for i in order.items.all()])
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.table, "7")
        self.assertEqual(Order.objects.count(), 1)

    def test_rejects_same_table_and_empty_selection(self):
        order = self.create_order("5")
        self.assertEqual(self.move(order, "5", [order.items.first().id]).status_code, 400)
        self.assertEqual(self.move(order, "7", []).status_code, 400)

    def test_rejects_foreign_item(self):
        other = self.create_order("9", lines=1)
        order = self.create_order("5")
        res = self.move(order, "7", [other.items.first().id])
        self.assertEqual(res.status_code, 404)


class RemoveItemBase(OrderFlowBase):
    def setUp(self):
        from core.models import Organization
        if not Organization.objects.exists():
            Organization.objects.create(name="Тестовая стойка", slug="counter", domain="testserver")
        super().setUp()
        self.set_mode("hall")
        self.auth(self.waiter)

    def create_order(self):
        res = self.client.post(
            "/api/orders/",
            {"table": "5", "items": [{"product": self.latte.id, "quantity": 1}]},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        return Order.objects.get(pk=res.data["id"])

    def start_item(self, order):
        item = order.items.first()
        item.status = Order.StationStatus.IN_PROGRESS
        item.save(update_fields=["status"])
        return item

    def remove(self, order, item, code=None):
        payload = {"item_id": item.id}
        if code is not None:
            payload["code"] = code
        return self.client.post(f"/api/orders/{order.id}/remove_item/", payload, format="json")


class RemoveItemCodeTests(RemoveItemBase):
    """В зале официант убирает позицию в работе по коду из настроек."""

    def test_new_item_removed_without_code(self):
        order = self.create_order()
        item = order.items.first()
        res = self.remove(order, item)
        self.assertEqual(res.status_code, 200)

    def test_in_progress_item_needs_code_when_none_configured(self):
        """Код не задан в настройках — удаление позиции в работе запрещено всем."""
        order = self.create_order()
        item = self.start_item(order)
        res = self.remove(order, item, code="0000")
        self.assertEqual(res.status_code, 403)
        self.assertTrue(OrderItem.objects.filter(pk=item.pk).exists())

    def test_in_progress_item_rejects_wrong_code(self):
        SiteSettings.load()
        site = SiteSettings.load()
        site.item_remove_code = "4321"
        site.save()
        order = self.create_order()
        item = self.start_item(order)
        res = self.remove(order, item, code="0000")
        self.assertEqual(res.status_code, 403)
        self.assertTrue(OrderItem.objects.filter(pk=item.pk).exists())

    def test_in_progress_item_removed_with_correct_code(self):
        site = SiteSettings.load()
        site.item_remove_code = "4321"
        site.save()
        order = self.create_order()
        item = self.start_item(order)
        res = self.remove(order, item, code="4321")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(OrderItem.objects.filter(pk=item.pk).exists())

    def test_admin_removes_in_progress_item_without_code(self):
        admin = User.objects.create_user(
            username="boss", password="demo12345", role=User.Role.ADMIN
        )
        order = self.create_order()
        item = self.start_item(order)
        self.auth(admin)
        res = self.remove(order, item)
        self.assertEqual(res.status_code, 200)


class CounterRemoveItemTests(RemoveItemBase):
    def setUp(self):
        super().setUp()
        self.set_mode("counter")

    def test_barista_cancels_items_without_code_even_if_a_code_is_configured(self):
        site = SiteSettings.load()
        site.item_remove_code = "4321"
        site.save(update_fields=["item_remove_code"])
        for state in Order.StationStatus.values:
            with self.subTest(state=state):
                order = self.create_order()
                item = order.items.first()
                item.status = state
                item.save(update_fields=["status"])

                response = self.remove(order, item)

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["status"], Order.Status.CANCELLED)
                self.assertEqual(order.item_cancellations.get().cancelled_by, "barista")

    def test_unpaid_last_item_cancels_order(self):
        order = self.create_order()
        order.status = Order.Status.UNPAID
        order.save(update_fields=["status"])
        res = self.remove(order, order.items.first())
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(order.total, 0)
        self.assertEqual(order.item_cancellations.get().product_name, "Латте")

    def test_removing_one_line_recalculates_total(self):
        order = self.create_order()
        item = order.items.first()
        item.pk = None
        item.quantity = 2
        item.save()
        res = self.remove(order, item)
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.total, Decimal("240"))
        self.assertEqual(order.items.count(), 1)

    def test_cancelled_line_is_visible_in_dashboard_once(self):
        order = self.create_order()
        item = order.items.first()
        item.quantity = 2
        item.save(update_fields=["quantity"])
        group = ModifierGroup.objects.create(name="Молоко", max_choices=1)
        modifier = Modifier.objects.create(group=group, name="Овсяное")
        item.modifiers.create(modifier=modifier, name=modifier.name, price_delta=Decimal("60"))
        self.assertEqual(self.remove(order, item).status_code, 200)
        self.assertEqual(self.remove(order, item).status_code, 400)
        self.assertEqual(OrderItemCancellation.objects.filter(order=order).count(), 1)
        self.assertEqual(self.client.get("/api/dashboard/").status_code, 403)
        admin = User.objects.create_user(username="owner", role=User.Role.ADMIN)
        self.client.force_authenticate(admin)
        dashboard = self.client.get("/api/dashboard/?period=today")
        self.assertEqual(dashboard.status_code, 200)
        [entry] = dashboard.data["cancelled_items"]
        self.assertEqual(entry["order_id"], order.pk)
        self.assertEqual(entry["product_name"], "Латте")
        self.assertEqual(entry["options_text"], "Овсяное")
        self.assertEqual(entry["quantity"], 2)
        self.assertEqual(entry["subtotal"], Decimal("600"))
        self.assertEqual(entry["cancelled_by"], "barista")
        self.assertEqual(dashboard.data["current"]["revenue"], Decimal("0"))

    def add(self, order):
        return self.client.post(
            f"/api/orders/{order.pk}/add_items/",
            {"items": [{"variant": self.latte_v.pk, "quantity": 2}]},
            format="json",
        )

    def test_staff_and_qr_orders_are_editable_without_payment_integration(self):
        site = SiteSettings.load()
        site.kassa = SiteSettings.Kassa.NONE
        site.online_payment_on = False
        site.prepay_required = True
        site.save(update_fields=["kassa", "online_payment_on", "prepay_required"])

        for source in ("staff", "qr"):
            with self.subTest(source=source):
                if source == "staff":
                    order = self.create_order()
                else:
                    placed = self.place()
                    self.assertEqual(placed.status_code, 201, placed.data)
                    order = Order.objects.get(pk=placed.data["id"])
                self.assertEqual(order.status, Order.Status.OPEN)
                self.assertIsNotNone(order.daily_number)
                added = self.add(order)
                self.assertEqual(added.status_code, 200, added.data)
                self.assertEqual(added.data["total"], "720.00")
                cancelled = self.remove(order, order.items.first())
                self.assertEqual(cancelled.status_code, 200, cancelled.data)
                self.assertEqual(cancelled.data["total"], "480.00")
                self.assertTrue(order.item_cancellations.exists())
                self.assertFalse(Payment.objects.filter(order=order).exists())
                url = f"/api/orders/{order.pk}"
                for work_status in ("in_progress", "ready"):
                    moved = self.client.patch(f"{url}/work_status/", {"status": work_status})
                    self.assertEqual(moved.status_code, 200, moved.data)
                closed = self.client.post(f"{url}/close/", {"pay_method": "cash"})
                self.assertEqual(closed.status_code, 200, closed.data)
                self.assertEqual(Payment.objects.get(order=order).provider, "manual")

    def test_addition_to_unpaid_order_recalculates_total(self):
        order = self.create_order()
        order.status = Order.Status.UNPAID
        order.save(update_fields=["status"])
        result = self.add(order)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data["status"], Order.Status.UNPAID)
        self.assertEqual(result.data["total"], "720.00")
        self.assertEqual(len(result.data["items"]), 2)

    def test_addition_after_ready_reopens_station(self):
        order = self.create_order()
        order.items.update(status=Order.StationStatus.READY)
        order.drinks_ready_at = timezone.now()
        order.save(update_fields=["drinks_ready_at"])
        result = self.add(order)
        self.assertEqual(result.status_code, 200)
        order.refresh_from_db()
        self.assertIsNone(order.drinks_ready_at)
        self.assertEqual(order.items.last().status, Order.StationStatus.NEW)

    def test_paid_order_cannot_be_edited(self):
        order = self.create_order()
        order.paid_at = timezone.now()
        order.save(update_fields=["paid_at"])
        item = order.items.first()
        self.assertEqual(self.remove(order, item).status_code, 400)
        self.assertEqual(self.add(order).status_code, 400)
        self.assertTrue(OrderItem.objects.filter(pk=item.pk).exists())

    def test_pending_online_payment_keeps_item(self):
        order = self.create_order()
        item = order.items.first()
        Payment.objects.create(order=order, purpose="order", provider="tbank", amount=order.total)
        self.assertEqual(self.remove(order, item).status_code, 400)
        self.assertEqual(self.add(order).status_code, 400)
        self.assertTrue(OrderItem.objects.filter(pk=item.pk).exists())

    @override_settings(EVOTOR_LAN_HOSTS=["testserver"])
    def test_evotor_draft_keeps_item(self):
        from payments.models import EvotorLanTransfer
        order = self.create_order()
        item = order.items.first()
        EvotorLanTransfer.objects.create(order=order, payload={})
        self.assertEqual(self.remove(order, item).status_code, 400)
        self.assertTrue(OrderItem.objects.filter(pk=item.pk).exists())

    @override_settings(EVOTOR_LAN_HOSTS=["demo.padacha.ru"])
    def test_old_evotor_draft_does_not_block_when_integration_disabled(self):
        from payments.models import EvotorLanTransfer
        order = self.create_order()
        item = order.items.first()
        transfer = EvotorLanTransfer.objects.create(order=order, payload={})
        self.assertEqual(self.remove(order, item).status_code, 200)
        self.assertFalse(OrderItem.objects.filter(pk=item.pk).exists())
        self.assertTrue(EvotorLanTransfer.objects.filter(pk=transfer.pk).exists())

    @mock.patch("payments.services.withdraw_from_kassa")
    @mock.patch("orders.views.start_terminal_payment")
    @mock.patch("payments.services.pending_kassa_payments")
    def test_kassa_updated_after_removal(self, pending, start, withdraw):
        pending.return_value.exists.return_value = True
        pending.return_value.values.return_value = []
        order = self.create_order()
        item = order.items.first()
        item.pk = None
        item.save()
        self.assertEqual(self.remove(order, item).status_code, 200)
        withdraw.assert_called_once()
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0].total, Decimal("240"))

    @mock.patch("payments.services.withdraw_from_kassa")
    @mock.patch("payments.services.pending_kassa_payments")
    def test_kassa_failure_keeps_item(self, pending, withdraw):
        from payments.services import PaymentError
        pending.return_value.exists.return_value = True
        pending.return_value.values.return_value = []
        withdraw.side_effect = PaymentError("Касса недоступна")
        order = self.create_order()
        item = order.items.first()
        self.assertEqual(self.remove(order, item).status_code, 400)
        self.assertTrue(OrderItem.objects.filter(pk=item.pk).exists())


class ModifierOrderTests(APITestCase):
    """Опции в заказе: цена с надбавкой и проверки выбора на сервере."""

    def setUp(self):
        cat = Category.objects.create(name="Кофе", station="bar")
        self.product = Product.objects.create(category=cat, name="Латте")
        self.variant = ProductVariant.objects.create(
            product=self.product, price=Decimal("300")
        )
        self.milk = ModifierGroup.objects.create(
            name="Молоко", min_choices=1, max_choices=1
        )
        self.milk.products.add(self.product)
        self.cow = Modifier.objects.create(group=self.milk, name="Коровье")
        self.oat = Modifier.objects.create(
            group=self.milk, name="Овсяное", price_delta=Decimal("60")
        )
        extras = ModifierGroup.objects.create(name="Добавки", max_choices=2)
        extras.products.add(self.product)
        self.shot = Modifier.objects.create(
            group=extras, name="+ шот", price_delta=Decimal("80")
        )
        # опция чужого блюда — её подставлять нельзя
        other = Product.objects.create(category=cat, name="Чай")
        ProductVariant.objects.create(product=other, price=Decimal("200"))
        alien_group = ModifierGroup.objects.create(name="Чайное", max_choices=1)
        alien_group.products.add(other)
        self.alien = Modifier.objects.create(
            group=alien_group, name="Лимон", price_delta=Decimal("-500")
        )

    def _place(self, modifiers, quantity=1):
        return self.client.post(
            "/api/orders/place/",
            {"customer_name": "Гость", "table": "5",
             "items": [{"variant": self.variant.id, "quantity": quantity,
                        "modifiers": modifiers}]},
            format="json",
        )

    def test_price_includes_options(self):
        res = self._place([self.oat.id, self.shot.id])
        self.assertEqual(res.status_code, 201)
        order = Order.objects.latest("id")
        item = order.items.get()
        self.assertEqual(item.unit_price, Decimal("300"))     # цена варианта как была
        self.assertEqual(item.modifiers_total, Decimal("140"))
        self.assertEqual(item.subtotal, Decimal("440"))
        self.assertEqual(order.total, Decimal("440"))

    def test_options_multiply_with_quantity(self):
        self._place([self.oat.id], quantity=3)
        self.assertEqual(Order.objects.latest("id").total, Decimal("1080"))  # (300+60)×3

    def test_required_group_must_be_chosen(self):
        res = self._place([])
        self.assertEqual(res.status_code, 400)
        self.assertIn("Молоко", str(res.data))

    def test_only_one_from_exclusive_group(self):
        res = self._place([self.cow.id, self.oat.id])
        self.assertEqual(res.status_code, 400)

    def test_option_of_another_dish_is_refused(self):
        """Иначе подставленная опция чужого блюда стоила бы заведению денег."""
        res = self._place([self.cow.id, self.alien.id])
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_stopped_option_is_refused(self):
        self.oat.is_stopped = True
        self.oat.save(update_fields=["is_stopped"])
        res = self._place([self.oat.id])
        self.assertEqual(res.status_code, 400)

    def test_snapshot_survives_price_change(self):
        self._place([self.cow.id, self.shot.id])
        item = Order.objects.latest("id").items.get()
        self.shot.price_delta = Decimal("120")
        self.shot.name = "+ двойной шот"
        self.shot.save()
        item.refresh_from_db()
        chosen = item.modifiers.get(modifier=self.shot)
        self.assertEqual(chosen.price_delta, Decimal("80"))   # чек не поехал
        self.assertEqual(chosen.name, "+ шот")

    def test_guest_sees_his_options_in_the_order(self):
        self._place([self.oat.id])
        order = Order.objects.latest("id")
        res = self.client.get(f"/api/orders/track/?token={order.public_token}")
        self.assertEqual(res.status_code, 200)
        item = res.data["items"][0]
        self.assertEqual(item["options_text"], "Овсяное")
        self.assertEqual(item["subtotal"], "360.00")

    def test_menu_carries_option_groups(self):
        res = self.client.get("/api/products/")
        card = [p for p in res.data if p["id"] == self.product.id][0]
        groups = {g["name"]: g for g in card["modifier_groups"]}
        self.assertEqual(set(groups), {"Молоко", "Добавки"})
        self.assertTrue(groups["Молоко"]["is_required"])
        self.assertEqual(
            sorted(m["name"] for m in groups["Молоко"]["modifiers"]),
            ["Коровье", "Овсяное"],
        )



class PrepayCounterTests(OrderFlowBase):
    """Стойка с предоплатой: бар не готовит, пока не заплатили.

    Причина простая и денежная: у окна выдачи никто не отвечает за гостя,
    который назаказывал и не пришёл. В зале за стол отвечает официант,
    поэтому там всё должно остаться как было.
    """

    ENV = {"YOOKASSA_SHOP_ID": "100500", "YOOKASSA_SECRET_KEY": "live_AbCd0123456789xyz"}

    def setUp(self):
        super().setUp()
        self.set_mode("counter")
        site = SiteSettings.load()
        site.acquiring = SiteSettings.Acquiring.YOOKASSA
        site.online_payment_on = True
        site.prepay_required = True
        site.save()
        env = mock.patch.dict("os.environ", self.ENV)
        env.start()
        self.addCleanup(env.stop)

    def pay(self, order, success=True):
        """Банк подтвердил оплату — тем же путём, что и настоящий вебхук."""
        payment = Payment.objects.create(
            purpose=Payment.Purpose.ORDER,
            status=Payment.Status.PENDING,
            amount=order.payable,
            order=order,
            method=Payment.Method.CARD,
            provider="yookassa",
            external_id=f"ext-{order.pk}",
        )
        return apply_payment_result(payment, success=success)

    # ——— заказ ждёт денег ———

    def test_order_waits_for_payment_without_a_number(self):
        self.assertEqual(self.place().status_code, 201)
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.UNPAID)
        # Номер брошенного заказа был бы потрачен зря: в окно выкрикивали
        # бы 47-й при дюжине проданных.
        self.assertIsNone(order.daily_number)
        self.assertIsNone(order.paid_at)

    def test_unpaid_order_does_not_reach_the_stations(self):
        self.place()
        self.auth(self.waiter)
        self.assertEqual(self.client.get("/api/orders/?station=bar").status_code, 403)
        self.assertEqual(len(self.client.get("/api/orders/?status=open").data), 0)

    def test_barista_still_sees_it_in_its_own_column(self):
        """Иначе гостю с наличными некому отдать деньги."""
        self.place()
        self.auth(self.waiter)
        board = self.client.get("/api/orders/?status=open&with_unpaid=1").data
        self.assertEqual([o["status"] for o in board], ["unpaid"])

    # ——— оплата запускает заказ ———

    def test_payment_sends_the_order_to_work(self):
        self.place()
        order = Order.objects.get()
        self.pay(order)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.OPEN)
        self.assertEqual(order.daily_number, 1)
        self.assertIsNotNone(order.paid_at)
        # Закрывать рано: заказ ещё готовят и выдают, а закрытие пишет выручку.
        self.assertIsNone(order.closed_at)

    def test_numbers_go_to_those_who_paid(self):
        """Брошенный заказ не должен съедать номер у оплаченного."""
        self.place()
        second = self.place().data["id"]
        self.pay(Order.objects.get(pk=second))
        self.assertEqual(Order.objects.get(pk=second).daily_number, 1)

    def test_cash_at_the_counter_starts_the_order(self):
        self.place()
        order = Order.objects.get()
        self.auth(self.waiter)

        res = self.client.post(f"/api/orders/{order.id}/prepaid/", {"pay_method": "cash"}, format="json")

        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.OPEN)
        self.assertEqual(order.pay_method, Order.PayMethod.CASH)
        self.assertEqual(Payment.objects.filter(order=order).count(), 1)

    def test_prepaid_order_is_not_charged_twice(self):
        """Выдача уже оплаченного заказа не должна удваивать выручку дня."""
        self.place()
        order = Order.objects.get()
        self.pay(order)
        self.auth(self.waiter)

        self.assertEqual(self.client.post(f"/api/orders/{order.id}/close/").status_code, 409)
        order.items.update(status=Order.StationStatus.READY)
        self.client.post(f"/api/orders/{order.id}/close/", {"pay_method": "cash"}, format="json")

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertEqual(Payment.objects.filter(order=order).count(), 1)
        # Способ оплаты остаётся тем, которым заплатили вперёд.
        self.assertEqual(order.pay_method, Order.PayMethod.CARD)

    def test_guest_can_drop_an_unpaid_order(self):
        token = self.place().data["public_token"]
        res = self.client.post("/api/orders/cancel_request/", {"token": token}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Order.objects.get().status, Order.Status.CANCELLED)

    # ——— протухание ———

    def test_forgotten_order_is_cancelled(self):
        self.place()
        Order.objects.update(created_at=timezone.now() - timedelta(minutes=16))

        cancel_stale_unpaid_orders_task()

        self.assertEqual(Order.objects.get().status, Order.Status.CANCELLED)

    def test_fresh_order_is_left_alone(self):
        self.place()
        cancel_stale_unpaid_orders_task()
        self.assertEqual(Order.objects.get().status, Order.Status.UNPAID)

    def test_payment_in_the_last_minute_saves_the_order(self):
        """Уведомление могло потеряться — перед отменой спрашиваем банк."""
        self.place()
        order = Order.objects.get()
        Payment.objects.create(
            purpose=Payment.Purpose.ORDER,
            status=Payment.Status.PENDING,
            amount=order.payable,
            order=order,
            method=Payment.Method.CARD,
            provider="yookassa",
            external_id="ext-late",
        )
        Order.objects.update(created_at=timezone.now() - timedelta(minutes=16))
        Payment.objects.update(updated_at=timezone.now() - timedelta(minutes=16))

        with mock.patch.object(YooKassaAcquirer, "_get", return_value={"status": "succeeded"}):
            cancel_stale_unpaid_orders_task()

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.OPEN)
        self.assertEqual(order.daily_number, 1)

    def test_bonuses_are_not_spent_after_the_money_is_taken(self):
        """Списание после оплаты разошлось бы с кассой: платёж-то на полную сумму."""
        site = SiteSettings.load()
        site.bonus_enabled = True
        site.bonus_redeem_guest = True
        site.save()
        self.place()
        order = Order.objects.get()
        self.pay(order)

        res = self.client.post(f"/api/orders/{order.id}/bonus/", {"amount": 50}, format="json")

        self.assertEqual(res.status_code, 400)
        self.assertIn("до оплаты", res.data["detail"])

    # ——— где предоплаты быть не должно ———

    def test_hall_is_untouched(self):
        """В зале заявка нужна официанту до оплаты — иначе он не примет гостя."""
        self.set_mode("hall")
        self.place(table="5")
        self.assertEqual(Order.objects.get().status, Order.Status.REQUESTED)

    def test_without_a_working_bank_orders_are_taken_as_before(self):
        """Требовать предоплату, когда платить нечем, — это не работать совсем."""
        site = SiteSettings.load()
        site.online_payment_on = False
        site.save()
        self.place()
        self.assertEqual(Order.objects.get().status, Order.Status.OPEN)

    def test_switch_off_brings_the_old_behaviour_back(self):
        site = SiteSettings.load()
        site.prepay_required = False
        site.save()
        self.place()
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.OPEN)
        self.assertEqual(order.daily_number, 1)


class TabletOrderCreateTests(OrderFlowBase):
    def setUp(self):
        super().setUp()
        from uuid import uuid4

        self.client.force_authenticate(self.waiter)
        self.payload = {
            "tablet_request_id": str(uuid4()),
            "items": [{"variant": self.latte_v.pk, "quantity": 2}],
            "comment": "Тест планшета",
        }

    def send(self):
        return self.client.post("/api/orders/tablet-create/", self.payload, format="json")

    def test_counter_retries_return_one_order_on_the_board(self):
        self.set_mode("counter")
        first = self.send()
        self.assertEqual(first.status_code, 201, first.data)
        again = self.send()
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(first.data["id"], again.data["id"])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(first.data["table"], "")
        self.assertIsNotNone(first.data["daily_number"])
        board = self.client.get("/api/orders/?status=open")
        self.assertIn(first.data["id"], [row["id"] for row in board.data])

    def test_hall_requires_active_table_and_saves_performer(self):
        from .models import Table

        self.set_mode("hall")
        self.payload["table"] = "12"
        self.assertEqual(self.send().status_code, 400)
        Table.objects.create(name="12")
        performer = User.objects.create_user(username="performer", role=User.Role.BAR)
        self.payload["performer"] = performer.pk
        created = self.send()
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["table"], "12")
        self.assertEqual(created.data["performer"], performer.pk)

    def test_tablet_hall_keeps_guest_numbers_on_create_and_addition(self):
        from uuid import uuid4

        from .models import Table

        self.set_mode("hall")
        Table.objects.create(name="12")
        self.payload["table"] = "12"
        line = {"variant": self.latte_v.pk, "quantity": 1}
        self.payload["items"] = [dict(line, guest=guest) for guest in (None, 1, 2)]
        created = self.send()
        self.assertEqual(created.status_code, 201, created.data)
        self.assertCountEqual([row["guest"] for row in created.data["items"]], [None, 1, 2])
        payload = {"tablet_request_id": str(uuid4()), "items": [dict(line, guest=2, quantity=2)]}
        url = f"/api/orders/{created.data['id']}/tablet-add-items/"
        for _ in range(2):
            added = self.client.post(url, payload, format="json")
            self.assertEqual(added.status_code, 200, added.data)
            self.assertCountEqual(
                [(row["guest"], row["quantity"]) for row in added.data["items"]],
                [(None, 1), (1, 1), (2, 1), (2, 2)],
            )
            self.assertEqual(added.data["total"], "1200.00")

    def test_tablet_counter_rejects_table_and_guest_numbers(self):
        self.set_mode("counter")
        self.payload["table"] = "12"
        self.assertEqual(self.send().status_code, 400)
        del self.payload["table"]
        self.payload["items"][0]["guest"] = 1
        self.assertEqual(self.send().status_code, 400)
        del self.payload["items"][0]["guest"]
        created = self.send()
        self.assertEqual(created.status_code, 201, created.data)

        self.payload["items"][0]["guest"] = 1
        result = self.client.post(
            f"/api/orders/{created.data['id']}/tablet-add-items/", self.payload, format="json",
        )
        self.assertEqual(result.status_code, 400)
        self.assertEqual(Order.objects.get().items.count(), 1)

    def test_tablet_addition_retries_do_not_add_items_twice(self):
        from uuid import uuid4

        self.set_mode("counter")
        created = self.send()
        self.assertEqual(created.status_code, 201, created.data)
        order_id = created.data["id"]
        payload = {
            "tablet_request_id": str(uuid4()),
            "items": [{"variant": self.latte_v.pk, "quantity": 1}],
        }
        url = f"/api/orders/{order_id}/tablet-add-items/"
        first = self.client.post(url, payload, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data["total"], "720.00")
        again = self.client.post(url, payload, format="json")
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(again.data["total"], "720.00")
        self.assertEqual(sum(row["quantity"] for row in again.data["items"]), 3)

    def test_tablet_counter_transitions_and_issuance(self):
        self.set_mode("counter")
        created = self.send()
        self.assertEqual(created.status_code, 201, created.data)
        order_id = created.data["id"]
        url = f"/api/orders/{order_id}"
        handout = {"pay_method": "cash", "require_ready": True}
        blocked = self.client.post(f"{url}/close/", handout, format="json")
        self.assertEqual(blocked.status_code, 409)
        for expected, stage in (("new", "in_progress"), ("in_progress", "ready")):
            moved = self.client.patch(f"{url}/work_status/", {
                "expected_status": expected, "status": stage,
            }, format="json")
            self.assertEqual(moved.status_code, 200, moved.data)
            self.assertTrue(all(item["status"] == stage for item in moved.data["items"]))
        stale = self.client.patch(f"{url}/work_status/", {
            "expected_status": "new", "status": "in_progress",
        }, format="json")
        self.assertEqual(stale.status_code, 409, stale.data)
        closed = self.client.post(f"{url}/close/", handout, format="json")
        self.assertEqual(closed.status_code, 200, closed.data)
        self.assertEqual(closed.data["status"], "paid")
        self.assertEqual(self.client.post(f"{url}/close/", handout, format="json").status_code, 400)
        self.assertEqual(Payment.objects.filter(order_id=order_id).count(), 1)
        self.assertNotIn(order_id, [row["id"] for row in self.client.get("/api/orders/?status=open").data])
        self.assertIn(order_id, [
            row["id"] for row in self.client.get("/api/orders/?status=paid&closed=today").data
        ])


    def test_tablet_hall_reopens_one_station_after_addition_and_issues_current_order(self):
        from uuid import uuid4

        from .models import Table

        self.set_mode("hall")
        site = SiteSettings.load()
        site.plan = SiteSettings.Plan.HALL
        site.item_remove_code = "1717"
        site.save(update_fields=["plan", "item_remove_code"])
        Table.objects.create(name="12")
        kitchen = Category.objects.create(name="Кухня", station=Category.Station.KITCHEN)
        omelette = Product.objects.create(name="Омлет", category=kitchen)
        meal = ProductVariant.objects.create(product=omelette, price=Decimal("350"))
        cook = User.objects.create_user("cook17", role=User.Role.COOK)
        bar = User.objects.create_user("bar17", role=User.Role.BAR)
        self.payload.update(table="12", items=[
            {"variant": meal.pk, "quantity": 1, "guest": 1},
            {"variant": self.latte_v.pk, "quantity": 1, "guest": 2},
        ])
        created = self.send()
        self.assertEqual(created.status_code, 201, created.data)
        order_id = created.data["id"]
        url = f"/api/orders/{order_id}"
        initial = {"expected_payable": "590.00", "pay_method": "cash"}
        self.assertEqual(self.client.post(f"{url}/close/", initial, format="json").status_code, 409)

        for employee, endpoint in ((cook, "food_status"), (bar, "drinks_status")):
            self.client.force_authenticate(employee)
            self.assertEqual(
                self.client.patch(f"{url}/{endpoint}/", {"status": "ready"}, format="json").status_code, 200
            )
        self.assertEqual(self.client.post(f"{url}/close/", initial, format="json").status_code, 403)

        self.client.force_authenticate(self.waiter)
        added = self.client.post(f"{url}/tablet-add-items/", {
            "tablet_request_id": str(uuid4()),
            "items": [{"variant": self.latte_v.pk, "quantity": 2, "guest": 2}],
        }, format="json")
        self.assertEqual(added.status_code, 200, added.data)
        self.assertEqual(added.data["food_status"], "ready")
        self.assertNotEqual(added.data["drinks_status"], "ready")
        self.assertEqual(self.client.post(f"{url}/close/", initial, format="json").status_code, 409)
        item = next(row for row in added.data["items"] if row["quantity"] == 2)

        self.client.force_authenticate(bar)
        started = self.client.patch(f"{url}/item_status/", {
            "item_id": item["id"], "status": "in_progress",
        }, format="json")
        self.assertEqual(started.status_code, 200, started.data)
        self.client.force_authenticate(self.waiter)
        remove = {"item_id": item["id"], "code": "wrong"}
        self.assertEqual(self.client.post(f"{url}/remove_item/", remove, format="json").status_code, 403)
        removed = self.client.post(f"{url}/remove_item/", {**remove, "code": "1717"}, format="json")
        self.assertEqual(removed.status_code, 200, removed.data)
        self.assertEqual(removed.data["total"], "590.00")
        self.assertEqual(removed.data["food_status"], "ready")
        self.assertEqual(removed.data["drinks_status"], "ready")

        stale = self.client.post(f"{url}/close/", {**initial, "expected_payable": "1070.00"}, format="json")
        self.assertEqual(stale.status_code, 409)
        payment = Payment.objects.create(order_id=order_id, purpose=Payment.Purpose.ORDER,
            status=Payment.Status.PENDING, provider="manual", amount=Decimal("590.00"))
        self.assertEqual(self.client.post(f"{url}/close/", initial, format="json").status_code, 409)
        payment.delete()
        closed = self.client.post(f"{url}/close/", initial, format="json")
        self.assertEqual(closed.status_code, 200, closed.data)
        self.assertEqual(closed.data["status"], "paid")
        self.assertEqual(self.client.post(f"{url}/close/", initial, format="json").status_code, 400)
        self.assertEqual(Payment.objects.filter(order_id=order_id).count(), 1)

    def test_owner_replaces_item_removal_code_without_exposing_it(self):
        from .models import Table

        self.set_mode("hall")
        Table.objects.create(name="12")
        self.payload["table"] = "12"
        created = self.send()
        self.assertEqual(created.status_code, 201, created.data)
        order_id, item_id = created.data["id"], created.data["items"][0]["id"]
        OrderItem.objects.filter(pk=item_id).update(status=Order.StationStatus.IN_PROGRESS)
        route = "/api/site/item-removal-code/"
        self.assertEqual(self.client.get(route).status_code, 403)
        self.assertEqual(self.client.patch(route, {"code": "0171"}, format="json").status_code, 403)
        owner = User.objects.create_user("code-owner", role=User.Role.ADMIN)
        self.client.force_authenticate(owner)
        self.assertEqual(self.client.patch(route, {"code": "a1"}, format="json").status_code, 400)
        for code in ("0171", "0182"):
            result = self.client.patch(route, {"code": code}, format="json")
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data, {"configured": True})
        self.assertEqual(self.client.get(route).data, {"configured": True})
        self.assertNotIn("item_remove_code", self.client.get("/api/site/").data)
        self.client.force_authenticate(self.waiter)
        url = f"/api/orders/{order_id}/remove_item/"
        self.assertEqual(self.client.post(url, {"item_id": item_id, "code": "0171"}).status_code, 403)
        self.assertEqual(self.client.post(url, {"item_id": item_id, "code": "0182"}).status_code, 200)


class HallPlanTests(OrderFlowBase):
    url = "/api/hall-plan/"

    def setUp(self):
        super().setUp()
        from .models import Table

        self.set_mode("hall")
        self.admin = User.objects.create_user(username="manager", role="admin")
        self.client.force_authenticate(self.admin)
        self.table = Table.objects.create(name="Терраса")
        place = dict(id=self.table.pk, x=300, y=240, seats=4, round=False, turned=True)
        self.payload = dict(revision=0, publish=False, zones=[dict(name="Зал", tables=[place])])

    def save(self):
        return self.client.post(self.url, self.payload, format="json")

    def test_owner_creates_table_for_registry_and_plan(self):
        url = "/api/tables/"
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.client.post(url, {"name": "12"}).status_code, 403)
        self.client.force_authenticate(self.admin)
        created = self.client.post(url, {"name": " 12 "})
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["name"], "12")
        self.assertEqual(self.client.post(url, {"name": "12"}).status_code, 409)
        self.assertEqual(self.client.post(url, {"name": " "}).status_code, 400)
        self.payload["zones"][0]["tables"][0]["id"] = created.data["id"]
        self.assertEqual(self.save().status_code, 200)
        self.client.force_authenticate(self.waiter)
        self.assertIn(created.data, self.client.get(url).data)
        self.client.force_authenticate(self.admin)
        self.set_mode("counter")
        self.assertEqual(self.client.post(url, {"name": "13"}).status_code, 403)

    def test_publication_and_roles(self):
        self.assertEqual(self.save().status_code, 200)
        self.assertEqual(self.save().status_code, 409)
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.client.get(self.url + "?edit=1").data, {"zones": []})
        self.assertEqual(self.save().status_code, 403)
        self.client.force_authenticate(self.admin)
        self.payload.update(revision=1, publish=True)
        self.assertEqual(self.save().status_code, 200)
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.client.get(self.url).data["zones"][0]["tables"][0]["id"], self.table.pk)
        self.table.is_active = False
        self.table.save()
        self.assertEqual(self.client.get(self.url).data["zones"][0]["tables"], [])

    def test_invalid_placements_and_counter(self):
        rows = self.payload["zones"][0]["tables"]
        rows.append(rows[0])
        self.assertEqual(self.save().status_code, 400)
        rows.pop()
        rows[0]["id"] = 999999
        self.assertEqual(self.save().status_code, 400)
        self.set_mode("counter")
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.save().status_code, 404)

    def test_interior_and_dimensions_survive_publication(self):
        zone = self.payload["zones"][0]
        zone["tables"][0].update(width=220, height=110)
        zone["interior"] = [dict(kind="wall", x=200, y=100, width=400, height=10, label="")]
        self.payload["publish"] = True
        self.assertEqual(self.save().status_code, 200)
        saved = self.client.get(self.url).data["zones"][0]
        self.assertEqual(saved["interior"], zone["interior"])
        self.assertEqual(saved["tables"][0]["width"], 220)
        self.payload["revision"] = 1
        zone["interior"][0]["x"] = 10
        self.assertEqual(self.save().status_code, 400)
        self.assertEqual(self.client.get(self.url).data["zones"][0], saved)

    def test_metric_zone_and_rotated_edges(self):
        zone = self.payload["zones"][0]
        zone.update(width_cm=1250, height_cm=725)
        zone["tables"][0].update(x=1100, y=350, angle=27.5)
        zone["interior"] = [dict(kind="wall", x=600, y=100, width=400, height=10, angle=45)]
        self.assertEqual(self.save().status_code, 400)
        zone["interior"][0]["y"] = 200
        self.payload["publish"] = True
        self.assertEqual(self.save().status_code, 200)
        saved = self.client.get(self.url).data["zones"][0]
        self.assertEqual(saved["width_cm"], 1250)
        self.assertEqual(saved["tables"][0]["angle"], 27.5)
        self.assertEqual(saved["interior"][0]["angle"], 45)
