import os
import uuid
from unittest.mock import patch
from django.test import override_settings
from rest_framework_simplejwt.tokens import AccessToken
from .tests_evotor_lan import EvotorLanTests
from .models import Payment
from rest_framework.test import APITestCase


@override_settings(ALLOWED_HOSTS=['demo.padacha.ru', 'other.example'])
class CloudBridgeTests(APITestCase):
    # Reuse fixtures only; LAN endpoint tests belong to their own suite.
    def setUp(self):
        EvotorLanTests.setUp(self)
        from core.models import SiteSettings
        site = SiteSettings.load(); site.kassa = SiteSettings.Kassa.EVOTOR; site.save()
        self.org.domain = 'demo.padacha.ru'; self.org.save()
        self.user.role = 'admin'; self.user.save()
        self.client.force_authenticate(None)
        self.headers = {'HTTP_X_CLOUD_VENUE': str(self.org.pk), 'HTTP_HOST': 'demo.padacha.ru', 'HTTP_X_CLOUD_BRIDGE': 'test-secret',
                        'HTTP_AUTHORIZATION': 'Bearer ' + str(AccessToken.for_user(self.user))}
        self.env = patch.dict(os.environ, EVOTOR_CLOUD_BRIDGE_SECRET='test-secret'); self.env.start(); self.addCleanup(self.env.stop)

    def call(self, action, body, **headers):
        return self.client.post(f"/api/internal/evotor-cloud/{action}/", body, format='json', **{**self.headers, **headers})

    def test_hall_waits_for_evotor_receipt(self):
        from core.models import SiteSettings
        from orders.models import Order

        site = SiteSettings.load()
        site.plan = site.service_mode = "hall"
        site.workplaces = ["orders"]
        site.save()
        self.order.table = "12"
        self.order.save(update_fields=["table"])
        close = self.client.post("/api/orders/close_table/", {"table": "12"}, format="json", **self.headers)
        self.assertEqual(close.status_code, 409, close.data)
        self.check_cloud_lifecycle()
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.PAID)

    def test_cloud_lifecycle(self):
        self.check_cloud_lifecycle()

    def check_cloud_lifecycle(self):
        b = {'order_id': self.order.pk, **self.body}
        r = self.call('prepare', b); self.assertEqual(r.status_code, 200, r.data)
        t = r.data
        self.assertEqual(self.call('prepare', b).data, t)
        receipt = str(uuid.uuid4())
        result = {'status': 'receipt_opened', 'receipt_uuid': receipt, 'message': 'Открыт'}
        payload = {'order_id': self.order.pk, 'id': t['id'], 'result': result}
        self.assertEqual(self.call('result', payload, HTTP_AUTHORIZATION='').status_code, 200)
        self.order.refresh_from_db(); self.assertIsNone(self.order.paid_at)
        result.update(status='receipt_paid', device_id=self.body['device_id'], amount='246.90', method='cash',
                      order_id=self.order.pk, session_number=2, receipt_number='17')
        for _ in range(2):
            r = self.call('result', payload, HTTP_AUTHORIZATION=''); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(Payment.objects.get().provider, 'evotor_cloud')

    def test_cloud_guards(self):
        b = {'order_id': self.order.pk, **self.body}
        for headers in ({'HTTP_HOST': 'other.example'}, {'HTTP_X_CLOUD_BRIDGE': ''}, {'HTTP_AUTHORIZATION': ''}):
            self.assertIn(self.call('prepare', b, **headers).status_code, (401, 403))
        self.assertEqual(self.call('prepare', b).status_code, 200)
        self.assertEqual(self.call('prepare', {**b, 'device_id': str(uuid.uuid4())}).status_code, 400)

    def test_waiter_can_prepare_and_read_order_but_other_roles_cannot(self):
        body = {'order_id': self.order.pk, **self.body}
        self.user.role = 'waiter'; self.user.save()
        self.assertEqual(self.call('prepare', body).status_code, 200)
        self.assertEqual(self.call('status', {'order_id': self.order.pk}).status_code, 200)
        for role in ('cook', 'bar', 'client'):
            self.user.role = role; self.user.save()
            self.assertEqual(self.call('prepare', body).status_code, 403)
            self.assertEqual(self.call('status', {'order_id': self.order.pk}).status_code, 403)

    def test_waiter_from_another_venue_is_rejected(self):
        from core.models import Organization
        other = Organization.objects.create(name='Other', slug='other-cloud', domain='other.example')
        self.user.role = 'waiter'; self.user.organization = other; self.user.save()
        self.assertEqual(self.call('prepare', {'order_id': self.order.pk, **self.body}).status_code, 403)
