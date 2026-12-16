from core.models import Organization
from core.tenancy import organization_context
from .models import Category
from .tests import CatalogAdminBase


class CategoryTreeTests(CatalogAdminBase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.admin)
        self.food = Category.objects.create(name="Еда", station="kitchen")
        self.panini = Category.objects.create(name="Панини", station="kitchen")

    def move(self, category, **fields):
        return self.client.patch(f"/api/categories/{category.pk}/", fields, format="json")

    def test_create_parent_with_existing_categories_and_reparent_branch(self):
        res = self.client.post("/api/categories/", {
            "name": "Горячее", "station": "kitchen", "parent": self.food.pk,
            "attach": [self.cat.pk, self.panini.pk],
        }, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        hot = Category.objects.get(pk=res.data["id"])
        self.assertEqual(hot.parent_id, self.food.pk)
        self.cat.refresh_from_db()
        self.assertEqual(self.cat.parent_id, hot.pk)
        self.assertEqual(self.cat.station, "bar")
        self.latte.refresh_from_db()
        self.assertEqual(self.latte.category_id, self.cat.pk)
        result = self.client.get(f"/api/products/?category={self.food.pk}").data
        self.assertEqual([p["id"] for p in result], [self.latte.pk])
        self.assertEqual([c["name"] for c in result[0]["category_path"]], ["Еда", "Горячее", "Кофе"])
        self.assertEqual(self.move(hot, parent=None, detach=[self.panini.pk]).status_code, 200)
        self.panini.refresh_from_db()
        self.assertIsNone(self.panini.parent_id)
        self.assertEqual(self.client.get(f"/api/products/?category={self.food.pk}").data, [])
        self.assertEqual(self.move(hot, name="Тёплое").status_code, 200)
        self.cat.refresh_from_db()
        self.assertEqual(self.cat.parent_id, hot.pk)

    def test_cycles_and_cross_tenant_rejected_atomically(self):
        self.move(self.cat, parent=self.food.pk)
        self.move(self.panini, parent=self.cat.pk)
        self.assertEqual(self.move(self.food, parent=self.food.pk).status_code, 400)
        self.assertEqual(self.move(self.food, parent=self.panini.pk, name="Ошибка").status_code, 400)
        self.assertEqual(self.move(self.panini, attach=[self.food.pk]).status_code, 400)
        self.food.refresh_from_db()
        self.assertIsNone(self.food.parent_id)
        self.assertEqual(self.food.name, "Еда")
        Organization.objects.filter(pk=self.admin.organization_id).update(domain="testserver")
        other = Organization.objects.create(slug="elsewhere", domain="elsewhere.example", name="Второе")
        with organization_context(other):
            foreign = Category.objects.create(name="Чужая")
        self.assertEqual(self.move(self.food, parent=foreign.pk).status_code, 400)
        self.assertEqual(self.move(self.food, attach=[foreign.pk]).status_code, 400)
        self.assertEqual(self.client.delete(f"/api/categories/{self.food.pk}/").status_code, 409)
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.move(self.cat, parent=None).status_code, 403)

    def test_hidden_branch_returns_unchanged(self):
        self.move(self.food, attach=[self.cat.pk], is_active=False)
        self.client.force_authenticate(None)
        self.assertEqual([c["id"] for c in self.client.get("/api/categories/").data], [self.panini.pk])
        self.assertEqual(self.client.get("/api/products/").data, [])
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.move(self.food, is_active=True).status_code, 200)
        self.client.force_authenticate(self.waiter)
        self.assertEqual(self.client.get("/api/products/").data[0]["id"], self.latte.pk)

    def test_move_preserves_recipe_old_orders_and_new_routing(self):
        from inventory.models import RecipeItem, StockCategory, StockItem
        from orders.services import create_order

        milk = StockItem.objects.create(
            category=StockCategory.objects.create(name="Продукты"), name="Молоко", unit="ml",
        )
        recipe = RecipeItem.objects.create(variant=self.latte_v, item=milk, quantity=150)
        before = create_order(waiter=self.waiter, table="12", items=[{"variant": self.latte_v.pk}])
        self.assertEqual(self.move(self.food, attach=[self.cat.pk]).status_code, 200)
        # Older clients omit the parent on edits and can still order by product ID.
        self.assertEqual(self.move(self.cat, name="Кофейные напитки").status_code, 200)
        self.cat.refresh_from_db()
        self.assertEqual(self.cat.parent_id, self.food.pk)
        after = create_order(waiter=self.waiter, table="15", items=[{"product": self.latte.pk}])
        for order in (before, after):
            order.refresh_from_db()
            item = order.items.get()
            self.assertEqual(order.total, 240)
            self.assertEqual(item.unit_price, 240)
            self.assertEqual(item.station, "bar")
            self.assertEqual(item.variant_id, self.latte_v.pk)
            self.assertEqual(item.variant.recipe.get().pk, recipe.pk)
        recipe.refresh_from_db()
        self.assertEqual(recipe.quantity, 150)
        self.assertEqual(recipe.item_id, milk.pk)
