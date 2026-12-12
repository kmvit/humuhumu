import sqlite3
import tempfile
import uuid
from pathlib import Path
from django.test import override_settings
from core.models import SiteSettings
from orders.models import Order
from .models import Payment
from .tests_evotor_cloud import CloudBridgeTests

class LifecycleTests(CloudBridgeTests):
    def setUp(self):
        super().setUp()
        site = SiteSettings.load(); site.service_mode = 'counter'; site.kassa = SiteSettings.Kassa.EVOTOR; site.save()
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'queue.db'
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE venue_settings(venue TEXT,device_id TEXT,payment_timing TEXT)')
            db.execute('INSERT INTO venue_settings VALUES(?,?,?)', (str(self.org.pk), self.body['device_id'], 'before'))
        config = override_settings(EVOTOR_CLOUD_QUEUE_DB=str(self.path)); config.enable(); self.addCleanup(config.disable)
    def timing(self, value):
        site = SiteSettings.load(); site.prepay_required = value == 'before'; site.save()
    def create(self, guest=False):
        r = self.client.post('/api/orders/place/' if guest else '/api/orders/', {'items': [{'variant': self.variant.pk, 'quantity': 1}]}, format='json', **self.headers)
        self.assertEqual(r.status_code, 201, r.data)
        return r.data
    def action(self, order, action, data=None, method='post'):
        return getattr(self.client, method)(f"/api/orders/{order['id']}/{action}/", data or {}, format='json', **self.headers)
    def send(self, order):
        return self.call('prepare', {'order_id': order['id'], **self.body})
    def pay(self, order, transfer):
        result = dict(status='receipt_paid', receipt_uuid=str(uuid.uuid4()), device_id=self.body['device_id'], amount='123.45', method='card', order_id=order['id'], session_number=1, receipt_number='8')
        body = {'order_id': order['id'], 'id': transfer['id'], 'result': result}
        for _ in range(2):
            r = self.call('result', body, HTTP_AUTHORIZATION=''); self.assertEqual(r.status_code, 200, r.data)
        return body
    def get_order(self, order):
        r = self.client.get(f"/api/orders/{order['id']}/", **self.headers)
        self.assertEqual(r.status_code, 200, r.data)
        return r.data
    def cook(self, order):
        for status in ('in_progress', 'ready'):
            r = self.action(order, 'work_status', {'status': status}, 'patch'); self.assertEqual(r.status_code, 200, r.data)
    def test_before_payment_then_cooking_then_handoff_once(self):
        order = self.create()
        self.assertEqual(order['status'], 'unpaid'); self.assertEqual(order['payment_timing'], 'before')
        self.assertEqual(self.action(order, 'work_status', {'status': 'in_progress'}, 'patch').status_code, 400)
        self.assertEqual(self.action(order, 'close').status_code, 400)
        self.timing('after'); self.assertEqual(self.get_order(order)['payment_timing'], 'before')
        transfer = self.send(order); self.assertEqual(transfer.status_code, 200, transfer.data)
        self.assertEqual(self.send(order).data['id'], transfer.data['id'])
        self.assertEqual(self.action(order, 'cancel', method='patch').status_code, 400)
        self.assertIsNone(self.get_order(order)['paid_at'])
        body = self.pay(order, transfer.data)
        paid = self.get_order(order); self.assertEqual(paid['status'], 'open'); self.assertTrue(paid['paid_at']); self.assertIsNone(paid['closed_at'])
        self.assertEqual(self.action(order, 'close').status_code, 400)
        self.cook(order)
        r = self.action(order, 'close'); self.assertEqual(r.status_code, 200, r.data); self.assertEqual(r.data['status'], 'paid')
        self.assertEqual(self.call('result', body, HTTP_AUTHORIZATION='').status_code, 200)
        self.assertEqual(Payment.objects.filter(order_id=order['id']).count(), 1)
    def test_after_cook_then_pay_then_handoff(self):
        self.timing('after'); order = self.create()
        self.assertEqual(order['status'], 'open'); self.assertEqual(order['payment_timing'], 'after')
        self.assertEqual(self.send(order).status_code, 400)
        self.cook(order)
        self.assertEqual(self.action(order, 'close').status_code, 400)
        transfer = self.send(order); self.assertEqual(transfer.status_code, 200, transfer.data)
        self.pay(order, transfer.data)
        paid = self.get_order(order); self.assertTrue(paid['is_ready']); self.assertEqual(paid['status'], 'open')
        self.assertEqual(self.action(order, 'close').status_code, 200)
        self.assertEqual(Payment.objects.filter(order_id=order['id']).count(), 1)

    def test_counter_receipt_keeps_original_provider_after_switch_to_aqsi(self):
        order = self.create()
        transfer = self.send(order)
        self.assertEqual(transfer.status_code, 200, transfer.data)
        site = SiteSettings.load()
        site.kassa = SiteSettings.Kassa.AQSI
        site.save(update_fields=["kassa"])

        self.assertEqual(self.action(order, "pay_terminal").status_code, 400)
        self.pay(order, transfer.data)
        payment = Payment.objects.get(order_id=order["id"])
        self.assertEqual(payment.provider, "evotor_cloud")
        self.assertEqual(payment.status, Payment.Status.SUCCEEDED)
        paid = self.get_order(order)
        self.assertEqual(paid["payment_timing"], "before")
        self.assertIsNotNone(paid["paid_at"])
        self.assertIsNone(paid["closed_at"])

    def test_items_can_change_until_receipt_is_sent(self):
        order = self.create()
        items = {'items': [{'variant': self.variant.pk, 'quantity': 2}]}
        added = self.action(order, 'add_items', items)
        self.assertEqual(added.status_code, 200, added.data)
        self.assertEqual(added.data['total'], '370.35')
        item_id = added.data['items'][-1]['id']
        cancelled = self.action(order, 'remove_item', {'item_id': item_id})
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        self.assertEqual(cancelled.data['total'], '123.45')
        self.assertEqual(self.send(order).status_code, 200)
        self.assertEqual(self.action(order, 'add_items', items).status_code, 400)
        self.assertEqual(self.action(order, 'remove_item', {'item_id': order['items'][0]['id']}).status_code, 400)
    def test_guest_manual_bypasses_and_expiry(self):
        order = self.create(guest=True); self.assertEqual(order['status'], 'unpaid')
        for action in ('prepaid', 'pay_terminal', 'kassa_paid', 'pay_result'):
            self.assertEqual(self.action(order, action).status_code, 400, action)
        from django.utils import timezone
        from datetime import timedelta
        from orders.tasks import cancel_stale_unpaid_orders_task
        Order.objects.filter(pk=order['id']).update(created_at=timezone.now()-timedelta(hours=1))
        cancel_stale_unpaid_orders_task()
        self.assertEqual(self.get_order(order)['status'], 'unpaid')
        self.assertFalse(Payment.objects.filter(order_id=order['id']).exists())
    def test_queue_unavailable_does_not_block_creation_or_change_timing(self):
        self.path.unlink()
        order = self.create()
        self.assertEqual(order['payment_timing'], 'before')
        self.assertEqual(order['status'], 'unpaid')
        self.assertFalse(Payment.objects.filter(order_id=order['id']).exists())

    def test_clear_retry_has_new_id_and_lost_response_does_not_duplicate(self):
        order = self.create(); first = self.send(order).data
        receipt = str(uuid.uuid4())
        opened = {'order_id': order['id'], 'id': first['id'], 'result': {'status':'receipt_opened', 'receipt_uuid':receipt, 'message':'Открыт'}}
        self.assertEqual(self.call('result', opened).status_code, 200)
        retry = {'order_id':order['id'], **self.body, 'retry_of':first['id']}
        self.assertEqual(self.call('prepare', retry).status_code, 400)
        cleared = {**opened, 'result': {'status':'receipt_cleared','receipt_uuid':receipt,'message':'Удалён','clear_evidence':'deleted_event_and_absent'}}
        self.assertEqual(self.call('result', cleared).status_code, 200)
        self.assertEqual(self.send(order).data['id'], first['id'])
        second = self.call('prepare', retry)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertNotEqual(second.data['id'], first['id'])
        self.assertEqual(self.call('prepare', retry).data['id'], second.data['id'])
        self.assertEqual(self.call('result', cleared).status_code, 200)  # lost ACK from previous attempt
        self.assertFalse(Payment.objects.filter(order_id=order['id']).exists())
        self.pay(order, second.data)
        self.assertEqual(self.call('prepare', retry).status_code, 200)  # same ID, never another receipt
        self.assertEqual(Payment.objects.filter(order_id=order['id']).count(), 1)

    def test_clear_requires_same_receipt_and_cannot_replace_payment(self):
        order = self.create(); first = self.send(order).data; receipt = str(uuid.uuid4())
        opened={'order_id':order['id'],'id':first['id'],'result':{'status':'receipt_opened','receipt_uuid':receipt}}
        self.assertEqual(self.call('result',opened).status_code,200)
        for result in ({'status':'receipt_cleared','receipt_uuid':receipt}, {'status':'receipt_cleared','receipt_uuid':str(uuid.uuid4()),'clear_evidence':'empty_unpaid_draft'}):
            self.assertEqual(self.call('result',{**opened,'result':result}).status_code,400)
