import time
import uuid
from decimal import Decimal

from django.test import override_settings
from rest_framework.test import APITestCase

from core.models import SiteSettings
from loyalty.models import BonusTransaction, LoyaltyMember
from loyalty.services import redeem
from orders.models import OrderItem
from . import tests_evotor_cloud
from .evotor_cloud_orders import reserve
from .models import Payment


@override_settings(ALLOWED_HOSTS=['demo.padacha.ru', 'other.example'])
class CloudBonusReceiptTests(APITestCase):
    call = tests_evotor_cloud.CloudBridgeTests.call

    def setUp(self):
        tests_evotor_cloud.CloudBridgeTests.setUp(self)
        site = SiteSettings.load()
        site.service_mode = SiteSettings.ServiceMode.COUNTER
        site.bonus_enabled = True
        site.bonus_earn_percent = 0
        site.prepay_required = True
        site.save()
        self.item.quantity = 3
        self.item.save(update_fields=['quantity'])
        self.order.total = Decimal('370.35')
        self.order.client = self.user
        self.order.save(update_fields=['total', 'client'])
        reserve(self.order, site)
        self.member = LoyaltyMember.objects.create(organization=self.org, user=self.user, balance=10)

    def prepare(self):
        return self.call('prepare', {'order_id': self.order.pk, **self.body})

    def test_exact_split_payment_and_cumulative_partial_refunds(self):
        redeem(self.member.pk, Decimal(1), self.order)
        transfer = self.prepare()
        self.assertEqual(transfer.status_code, 200, transfer.data)
        self.assertEqual(self.prepare().data, transfer.data)
        positions = transfer.data['payload']['positions']
        self.assertEqual([(p['price'], p['quantity']) for p in positions], [('123.11', 1), ('123.12', 2)])
        self.assertEqual({p['item_id'] for p in positions}, {self.item.pk})
        sale = str(uuid.uuid4())
        paid = dict(status='receipt_paid', receipt_uuid=sale, device_id=self.body['device_id'], amount='369.35',
                    method='cash', order_id=self.order.pk, session_number=2, receipt_number='17')
        for _ in range(2):
            res = self.call('result', dict(order_id=self.order.pk, id=transfer.data['id'], result=paid))
            self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(Payment.objects.filter(purpose='order').count(), 1)

        def event(price, qty, amount, number):
            return dict(status='receipt_refunded', receipt_uuid=str(uuid.uuid4()), base_receipt_uuid=sale,
                        device_id=self.body['device_id'], amount=amount, method='cash', session_number=2,
                        receipt_number=str(number), completed_at=int(time.time() * 1000), discount='0',
                        positions=[dict(name=positions[0]['name'], price=price, quantity=qty)])

        first = event('123.12', '2', '246.24', 18)
        for _ in range(2):
            res = self.call('refund', {'result': first})
            self.assertEqual(res.status_code, 200, res.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.balance, 9)
        # A fraction of the more expensive unit no longer exists, even though
        # both its quantity and its amount individually fit the remaining order.
        bad = event('123.12', '0.5', '61.56', 19)
        self.assertEqual(self.call('refund', {'result': bad}).status_code, 400)
        self.assertFalse(BonusTransaction.objects.filter(type='return').exists())
        final = event('123.11', '1', '123.11', 20)
        for _ in range(2):
            res = self.call('refund', {'result': final})
            self.assertEqual(res.status_code, 200, res.data)
        self.member.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.member.balance, 10)
        self.assertEqual(self.order.status, 'refunded')
        self.assertEqual(self.order.bonus_spent, 1)
        self.assertEqual(BonusTransaction.objects.filter(type='return', order=self.order).count(), 1)

    def test_cannot_redeem_if_fiscal_rows_would_be_ambiguous(self):
        from loyalty.services import LoyaltyError
        OrderItem.objects.create(order=self.order, organization=self.org, variant=self.variant,
                                 unit_price='123.45', quantity=3)
        self.order.total *= 2
        self.order.save(update_fields=['total'])
        with self.assertRaises(LoyaltyError):
            redeem(self.member.pk, Decimal(1), self.order)
        self.member.refresh_from_db()
        self.assertEqual(self.member.balance, 10)
        self.assertFalse(BonusTransaction.objects.filter(order=self.order).exists())

    def test_reserved_cents_keep_cheap_items_and_exact_total(self):
        extra = OrderItem.objects.create(order=self.order, organization=self.org, variant=self.variant,
                                         unit_price='0.01', quantity=100)
        self.order.total += Decimal(1)
        self.order.save(update_fields=['total'])
        self.member.balance = 370
        self.member.save(update_fields=['balance'])
        redeem(self.member.pk, Decimal(370), self.order)
        res = self.prepare()
        self.assertEqual(res.status_code, 200, res.data)
        rows = res.data['payload']['positions']
        self.assertEqual(sum(Decimal(r['price']) * r['quantity'] for r in rows), Decimal('1.35'))
        self.assertEqual([(r['price'], r['quantity']) for r in rows if r['item_id'] == extra.pk],
                         [('0.01', 100)])

    def test_result_rechecks_frozen_discount_and_rejects_changed_sale(self):
        redeem(self.member.pk, Decimal(1), self.order)
        transfer = self.prepare().data
        self.order.bonus_spent = 2
        self.order.save(update_fields=['bonus_spent'])
        self.assertEqual(self.prepare().status_code, 400)
        paid = dict(status='receipt_paid', receipt_uuid=str(uuid.uuid4()), device_id=self.body['device_id'],
                    amount=transfer['payload']['total'], method='cash', order_id=self.order.pk,
                    session_number=2, receipt_number='17')
        result = self.call('result', dict(order_id=self.order.pk, id=transfer['id'], result=paid))
        self.assertEqual(result.status_code, 400)
        self.assertFalse(Payment.objects.filter(order=self.order).exists())
