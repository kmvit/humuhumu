from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APITestCase

from catalog.models import Category, Product, ProductVariant
from core.demo_access import DEMO_HOST
from core.models import Organization
from payments.models import Payment
from users.models import User
from .models import Order, TrainingDelivery, YandexDispatch


@override_settings(ALLOWED_HOSTS=[DEMO_HOST, "testserver"])
class TrainingDeliveryTests(APITestCase):
    def test_isolated_checkout_and_staff_actions(self):
        # Учебная доставка и демонстрация курьера используют общий лимит запросов.
        self.client.defaults["REMOTE_ADDR"] = "192.0.2.37"
        org = Organization.objects.first() or Organization.objects.create(name="Компас", slug="kompas")
        org.domain = DEMO_HOST
        org.save()
        category = Category.objects.create(name="Кухня", station="kitchen")
        variant = ProductVariant.objects.create(product=Product.objects.create(name="Суп", category=category), price=150)
        payload = {"request_id": str(uuid4()), "items": [{"variant": variant.pk, "quantity": 2}]}
        url = "/api/fulfillment/training/"
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 404)
        self.client.defaults["HTTP_HOST"] = DEMO_HOST
        result = self.client.post(url, payload, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(self.client.post(url, payload, format="json").data, result.data)
        record = TrainingDelivery.objects.get()
        self.assertEqual(record.total, 300)
        detail = f"{url}{record.pk}/"
        self.assertIn(self.client.get(detail).status_code, (401, 403))
        self.client.force_authenticate(User.objects.create_user(username="staff", role=User.Role.WAITER))
        self.assertEqual(self.client.post(detail, {"action": "accept"}).status_code, 409)
        terminal = f"/api/orders/0/work_status/?training_id={record.pk}"
        self.assertEqual(self.client.get(f"/api/orders/0/?training_id={record.pk}").data["id"], -record.pk)
        self.assertEqual(self.client.patch(terminal, {"action": "start"}, format="json").data["training_state"], "preparing")
        for action in ("start", "ready", "calculate", "calculate", "accept"):
            result = self.client.post(detail, {"action": action}, format="json")
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data["training_price"], "250.00")
        self.assertIsNone(result.data["paid_at"])
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(YandexDispatch.objects.exists())
