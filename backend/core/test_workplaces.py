from django.test import TestCase
from rest_framework.test import APIClient

from catalog.models import Category, Product, ProductVariant
from core.models import Organization, SiteSettings, TabletBinding
from core.tenancy import organization_context
from orders.models import Order, OrderItem
from users.models import User


class WorkplaceTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.site = SiteSettings.load()
        self.site.plan = "hall"
        self.site.service_mode = "hall"
        self.site.workplaces = ["orders", "bar"]
        self.site.save()
        self.owner = User.objects.create_user(username="owner", role="admin")
        self.waiter = User.objects.create_user(username="cashier", role="waiter")
        self.cook = User.objects.create_user(username="cook", role="cook")
        self.bar = User.objects.create_user(username="bar", role="bar")

    def test_owner_only_and_empty_configuration(self):
        self.api.force_authenticate(User.objects.create_user(username="store", role="warehouse"))
        self.assertEqual(self.api.patch("/api/site/", {"workplaces": []}, format="json").status_code, 403)
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.patch("/api/site/", {"workplaces": ["unknown"]}, format="json").status_code, 400)
        result = self.api.patch("/api/site/", {"workplaces": []}, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data["workplaces"], [])
        self.assertFalse(TabletBinding.objects.exists())
        self.api.force_authenticate(self.waiter)
        self.assertEqual(self.api.get("/api/orders/").status_code, 403)

    def test_new_cafe_starts_empty(self):
        other = Organization.objects.create(name="Новая", slug="new-cafe", domain="new-cafe.padacha.ru")
        with organization_context(other):
            self.assertEqual(SiteSettings.load().workplaces, [])

    def test_mixed_order_goes_to_bar_and_register(self):
        order = Order.objects.create(table="1", status="open")
        items = {}
        for station in ["kitchen", "bar"]:
            category = Category.objects.create(name=station, station=station)
            product = Product.objects.create(name=station, category=category)
            variant = ProductVariant.objects.create(product=product, price=100)
            items[station] = OrderItem.objects.create(order=order, variant=variant, unit_price=100)
        url = f"/api/orders/{order.pk}/"
        self.api.force_authenticate(self.cook)
        self.assertEqual(self.api.get("/api/orders/?station=kitchen").status_code, 403)
        self.assertEqual(self.api.patch(url + "food_status/", {"status": "ready"}).status_code, 403)
        self.api.force_authenticate(self.bar)
        self.assertEqual(self.api.get("/api/orders/?station=bar").data[0]["id"], order.pk)
        self.assertEqual(self.api.patch(url + "drinks_status/", {"status": "ready"}).status_code, 200)
        self.api.force_authenticate(self.waiter)
        for station, expected in [("bar", 403), ("kitchen", 200)]:
            response = self.api.patch(url + "item_status/", {"item_id": items[station].pk, "status": "ready"})
            self.assertEqual(response.status_code, expected, response.data)
        self.assertTrue(order.is_ready)

    def test_register_handles_both_categories_without_stations(self):
        self.api.force_authenticate(self.owner)
        self.api.patch("/api/site/", {"workplaces": ["orders"]}, format="json")
        self.api.force_authenticate(self.waiter)
        order = Order.objects.create(table="2", status="open")
        for station in ["kitchen", "bar"]:
            category = Category.objects.create(name=station, station=station)
            product = Product.objects.create(name=station, category=category)
            variant = ProductVariant.objects.create(product=product, price=100)
            line = OrderItem.objects.create(order=order, variant=variant, unit_price=100)
            response = self.api.patch(f"/api/orders/{order.pk}/item_status/", {
                "item_id": line.pk, "status": "ready",
            })
            self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(order.is_ready)

    def test_counter_only_has_whole_order_preparation(self):
        self.site.service_mode = "counter"
        self.site.plan = "counter"
        self.site.save()
        self.api.force_authenticate(self.bar)
        self.assertEqual(self.api.get("/api/orders/?station=bar").status_code, 403)
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.patch("/api/site/", {"workplaces": ["bar"]}, format="json").status_code, 400)
