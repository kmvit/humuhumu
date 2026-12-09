import uuid
import time
from copy import deepcopy
from decimal import Decimal
from django.test import override_settings
from . import tests_evotor_cloud
from rest_framework.test import APITestCase
from .models import Payment, EvotorLanTransfer
from orders.models import Order
from inventory.models import StockItem, RecipeItem, StockMovement
from inventory.services import write_off_order_item


@override_settings(ALLOWED_HOSTS=["demo.padacha.ru", "other.example"])
class RefundTests(APITestCase):
    call = tests_evotor_cloud.CloudBridgeTests.call
    def setUp(self):
        tests_evotor_cloud.CloudBridgeTests.setUp(self)
        self.transfer = self.call('prepare', {'order_id': self.order.pk, **self.body}).data
        self.sale = str(uuid.uuid4())
        self.paid = {'order_id': self.order.pk, 'id': self.transfer['id'], 'result': dict(status='receipt_paid',
            receipt_uuid=self.sale, device_id=self.body['device_id'], amount='246.90', method='cash',
            order_id=self.order.pk, session_number=2, receipt_number='17')}
        self.assertEqual(self.call('result', self.paid).status_code, 200)
        self.original = Payment.objects.get(purpose='order')
        self.order.refresh_from_db()
        self.event = dict(status='receipt_refunded', receipt_uuid=str(uuid.uuid4()), base_receipt_uuid=self.sale,
            device_id=self.body['device_id'], amount='123.45', method='cash', session_number=2, receipt_number='18',
            completed_at=int(time.time() * 1000) - 1000, discount='0', positions=[dict(self.transfer['payload']['positions'][0], quantity='1')])
        self.event['positions'][0].pop('tax')

    def refund(self, **changes):
        return self.call('refund', {'result': {**self.event, **changes}}, HTTP_AUTHORIZATION='')

    def stock(self):
        from inventory.models import StockCategory
        category = StockCategory.objects.create(name='Сырьё', organization=self.org)
        self.ingredient = StockItem.objects.create(category=category, name='Зерно', unit='kg', quantity=Decimal('10'), organization=self.org)
        self.recipe = RecipeItem.objects.create(variant=self.variant, item=self.ingredient, quantity=Decimal('.018'), organization=self.org)
        write_off_order_item(self.item)
        self.ingredient.refresh_from_db()
        self.assertEqual(self.ingredient.quantity, Decimal('9.964'))

    def test_partial_full_and_duplicates_preserve_original_history(self):
        paid_at = self.order.paid_at
        self.stock()
        self.recipe.quantity = Decimal('.050'); self.recipe.save()
        r = self.refund(); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.refund().status_code, 200)
        self.ingredient.refresh_from_db(); self.assertEqual(self.ingredient.quantity, Decimal('9.982'))
        self.order.refresh_from_db(); self.assertEqual(self.order.paid_at, paid_at)
        self.assertNotEqual(self.order.status, Order.Status.REFUNDED)
        self.event['receipt_uuid'] = str(uuid.uuid4())
        r = self.refund(); self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.refund().status_code, 200)
        self.ingredient.refresh_from_db(); self.assertEqual(self.ingredient.quantity, Decimal('10'))
        self.order.refresh_from_db(); self.assertEqual(self.order.status, Order.Status.REFUNDED)
        self.assertEqual(self.order.paid_at, paid_at)
        self.original.refresh_from_db(); self.assertEqual(self.original.amount, Decimal('246.90'))
        self.assertEqual(Payment.objects.count(), 3)
        self.assertEqual(self.call('result', self.paid).status_code, 200)
        self.assertEqual(StockMovement.objects.filter(kind='return').count(), 2)

    def test_rejects_excess_conflicts_wrong_device_and_missing_base(self):
        for changes in ({'amount': '246.90'}, {'base_receipt_uuid': ''}, {'device_id': str(uuid.uuid4())},
                        {'amount': 'NaN'}, {'status': 'receipt_opened'}, {'method': 'unknown'}, {'discount': '1'}):
            self.assertEqual(self.refund(**changes).status_code, 400, changes)
        self.assertEqual(self.refund().status_code, 200)
        self.assertEqual(self.refund(receipt_number='99').status_code, 400)
        self.event['receipt_uuid'] = str(uuid.uuid4())
        self.event['positions'][0]['quantity'] = '2'
        self.assertEqual(self.refund(amount='246.90').status_code, 400)
        self.assertEqual(Payment.objects.filter(purpose='refund').count(), 1)

    def test_refund_before_cooking_then_restore_only_returned_portion(self):
        from .evotor_cloud_refunds import reconcile_stock
        self.assertEqual(self.refund().status_code, 200)
        self.stock()
        reconcile_stock(self.order, self.original)
        reconcile_stock(self.order, self.original)
        self.ingredient.refresh_from_db(); self.assertEqual(self.ingredient.quantity, Decimal('9.982'))
        self.assertEqual(StockMovement.objects.filter(kind='return').count(), 1)

    def test_no_other_tenant_or_unauthenticated_refund(self):
        for headers in ({'HTTP_X_CLOUD_BRIDGE': ''}, {'HTTP_HOST': 'other.example'}):
            self.assertEqual(self.call('refund', {'result':self.event}, **headers).status_code, 403)
        self.assertFalse(Payment.objects.filter(purpose='refund').exists())

    def test_failed_stock_update_rolls_back_and_can_retry(self):
        from unittest.mock import patch
        from rest_framework.exceptions import ValidationError
        self.stock()
        with patch('payments.evotor_cloud_refunds.reconcile_stock', side_effect=ValidationError('stock')):
            self.assertEqual(self.refund().status_code, 400)
        self.assertFalse(Payment.objects.filter(purpose='refund').exists())
        self.assertEqual(self.refund().status_code, 200)

    def test_bonus_reversal_proportional_and_only_once(self):
        from loyalty.models import LoyaltyMember, BonusTransaction
        from loyalty.services import _apply
        member = LoyaltyMember.objects.create(user=self.user, balance=0, organization=self.org)
        self.order.client = self.user; self.order.save(update_fields=['client'])
        _apply(member, type_='earn', amount=Decimal(24), order=self.order)
        self.assertEqual(self.refund().status_code, 200)
        self.assertEqual(self.refund().status_code, 200)
        member.refresh_from_db(); self.assertEqual(member.balance, Decimal(12))
        self.event['receipt_uuid'] = str(uuid.uuid4())
        self.assertEqual(self.refund().status_code, 200)
        member.refresh_from_db(); self.assertEqual(member.balance, 0)

    def test_demo_readiness_after_partial_refund_and_full_refund_guard(self):
        from core.models import SiteSettings

        site = SiteSettings.load()
        site.service_mode = SiteSettings.ServiceMode.COUNTER
        site.save(update_fields=["service_mode"])
        transfer = EvotorLanTransfer.objects.get(order=self.order)
        transfer.payload.update(lifecycle=True, payment_timing='before')
        transfer.save(update_fields=['payload'])
        self.order.status = Order.Status.OPEN; self.order.save(update_fields=['status'])
        from inventory.models import StockCategory
        category = StockCategory.objects.create(name='Сырьё', organization=self.org)
        ingredient = StockItem.objects.create(category=category, name='Молоко', unit='l', quantity=10, organization=self.org)
        RecipeItem.objects.create(variant=self.variant, item=ingredient, quantity=Decimal('.200'), organization=self.org)
        self.assertEqual(self.refund().status_code, 200)
        url = f'/api/orders/{self.order.pk}/work_status/'
        for _ in range(2):
            response = self.client.patch(url, {'status':'ready'}, format='json', **self.headers)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(Decimal(response.data['evotor_refunded_amount']), Decimal('123.45'))
        ingredient.refresh_from_db(); self.assertEqual(ingredient.quantity, Decimal('9.800'))
        self.event['receipt_uuid'] = str(uuid.uuid4())
        self.assertEqual(self.refund().status_code, 200)
        self.assertEqual(self.client.patch(url, {'status':'ready'}, format='json', **self.headers).status_code, 400)
        ingredient.refresh_from_db(); self.assertEqual(ingredient.quantity, Decimal('10'))
