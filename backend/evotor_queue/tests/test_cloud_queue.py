import tempfile
import unittest
import uuid
from pathlib import Path
from .queue_test_support import Queue
from evotor_queue.cloud_queue import QueueError


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.q = Queue(Path(self.tmp.name) / 'queue.db')
        self.secret = 'a' * 64
        self.p = self.q.transact('admin/pair', {})
        self.d = self.q.transact('pair', {'code': self.p['code'], 'secret': self.secret})['device_id']

    def tearDown(self):
        self.tmp.cleanup()

    def command(self, kind='echo'):
        b = {'id': str(uuid.uuid4()), 'device_id': self.d, 'kind': kind}
        self.q.transact('admin/command', b)
        return b

    def test_pair_response_loss_and_other_installation(self):
        self.assertEqual(self.q.transact('pair', {'code':self.p['code'], 'secret':self.secret})['device_id'], self.d)
        with self.assertRaises(QueueError):
            self.q.transact('pair', {'code':self.p['code'], 'secret':'b'*64})

    def test_delivery_and_ack_response_loss_survive_restart(self):
        c = self.command()
        self.assertEqual(self.q.transact('admin/command', c)['id'], c['id'])
        first = self.q.transact('next', {'token':self.secret})
        q = Queue(self.q.path)
        self.assertEqual(q.transact('next', {'token':self.secret})['command']['id'], first['command']['id'])
        b = {'token':self.secret, 'id':c['id'], 'result':{'status':'echo_ok', 'message':'ok'}}
        self.assertEqual(q.transact('result', b), q.transact('result', b))
        self.assertIsNone(q.transact('next', {'token':self.secret})['command'])
        b['result']['status'] = 'error'
        with self.assertRaises(QueueError): q.transact('result', b)

    def test_result_requires_issued_command_and_device_secret(self):
        c = self.command()
        b = {'token':self.secret, 'id':c['id'], 'result':{'status':'echo_ok'}}
        with self.assertRaises(QueueError): self.q.transact('result', b)
        for token in ('', 'b'*64):
            with self.assertRaises(QueueError): self.q.transact('next', {'token':token})
        self.q.transact('next', {'token':self.secret})
        b['result']['status']='receipt_paid'
        with self.assertRaises(QueueError): self.q.transact('result', b)

    def test_one_active_and_conflicting_id(self):
        c=self.command()
        with self.assertRaises(QueueError): self.command()
        c['kind']='open_receipt'
        with self.assertRaises(QueueError): self.q.transact('admin/command', c)

    def test_revoked_key_and_cross_device_result(self):
        c=self.command()
        self.q.transact('next', {'token':self.secret})
        p=self.q.transact('admin/pair', {})
        self.q.transact('pair', {'code':p['code'], 'secret':'b'*64})
        with self.assertRaises(QueueError):
            self.q.transact('result', {'token':'b'*64, 'id':c['id'], 'result':{'status':'echo_ok'}})
        self.q.transact('admin/revoke', {'device_id':self.d})
        with self.assertRaises(QueueError): self.q.transact('next', {'token':self.secret})

    def test_attempt_limit_committed(self):
        p=self.q.transact('admin/pair', {})
        wrong='000000' if p['code']!='000000' else '111111'
        for _ in range(5):
            with self.assertRaises(QueueError): self.q.transact('pair', {'code':wrong, 'secret':'b'*64})
        with self.assertRaises(QueueError): self.q.transact('pair', {'code':p['code'], 'secret':'b'*64})

    def test_expired_queued_not_executed_received_not_lost(self):
        c=self.command()
        with self.q.connect() as db: db.execute('UPDATE commands SET expires=0 WHERE id=?', (c['id'],))
        self.assertIsNone(self.q.transact('next', {'token':self.secret})['command'])
        c=self.command()
        self.q.transact('next', {'token':self.secret})
        with self.q.connect() as db: db.execute('UPDATE commands SET expires=0 WHERE id=?', (c['id'],))
        self.assertEqual(self.q.transact('next', {'token':self.secret})['command']['id'], c['id'])

    def test_receipt_requires_uuid_and_forbids_payment(self):
        c=self.command('open_receipt');self.q.transact('next', {'token':self.secret})
        for r in ({'status':'receipt_opened'}, {'status':'echo_ok'}, {'status':'receipt_paid'}):
            with self.assertRaises(QueueError): self.q.transact('result', {'token':self.secret, 'id':c['id'], 'result':r})

if __name__=='__main__': unittest.main()

class OrderQueueTests(QueueTests):
    def order_command(self):
        b = {'id': str(uuid.uuid4()), 'device_id': self.d, 'kind': 'order_receipt',
             'payload': {'order_id': 42, 'device_id': self.d, 'total': '123.45'}}
        self.q.transact('internal/order', b)
        return b

    def test_snapshot_immutable_and_public_injection_forbidden(self):
        c = self.order_command()
        with self.assertRaises(QueueError): self.q.transact('admin/command', c)
        c['payload']['total'] = '1.00'
        with self.assertRaises(QueueError): self.q.transact('internal/order', c)

    def test_open_then_paid_outbox_and_lost_ack(self):
        c = self.order_command()
        issued = self.q.transact('next', {'token': self.secret})['command']
        self.assertEqual(issued['payload'], c['payload'])
        self.assertFalse(issued['test_only'])
        receipt = str(uuid.uuid4())
        body = {'token': self.secret, 'id': c['id'], 'result': {'status': 'receipt_opened', 'receipt_uuid': receipt}}
        self.q.transact('result', body)
        opened = self.q.pending_results()[0]
        self.q.mark_synced(c['id'], opened['result'])
        self.assertEqual(self.q.pending_results(), [])
        body['result'] = {'status': 'receipt_paid', 'receipt_uuid': receipt, 'device_id': self.d,
                          'amount': '123.45', 'order_id': 42, 'method': 'cash', 'session_number': 2, 'receipt_number': '17'}
        self.assertEqual(self.q.transact('result', body), self.q.transact('result', body))
        self.q.mark_synced(c['id'], opened['result'])
        self.assertEqual(len(self.q.pending_results()), 1)
        body['result']['amount'] = '1.00'
        with self.assertRaises(QueueError): self.q.transact('result', body)

    def test_different_receipt_cannot_replace_opened(self):
        c = self.order_command(); self.q.transact('next', {'token': self.secret})
        body = {'token': self.secret, 'id': c['id'], 'result': {'status': 'receipt_opened', 'receipt_uuid': str(uuid.uuid4())}}
        self.q.transact('result', body)
        body['result'].update(status='receipt_paid', receipt_uuid=str(uuid.uuid4()), device_id=self.d)
        with self.assertRaises(QueueError): self.q.transact('result', body)

class VenueSettingsTests(QueueTests):
    def test_shared_settings_survive_restart_and_are_not_device_secrets(self):
        initial = self.q.transact('admin/settings', {})
        saved = self.q.transact('admin/settings-save', {'device_id': self.d, 'tax': 'VAT_10', 'revision': initial['revision']})
        other_tablet = Queue(self.q.path)
        self.assertEqual(other_tablet.transact('admin/settings', {}), saved)
        self.assertEqual(other_tablet.transact('internal/order-settings', {}), saved)
        self.assertEqual(set(saved), {'device_id', 'tax', 'revision', 'payment_timing'})
        self.assertNotIn(self.secret, str(saved))

    def test_stale_tablet_cannot_overwrite_settings(self):
        self.q.transact('admin/settings-save', {'device_id': self.d, 'tax': 'NO_VAT', 'revision': 0})
        with self.assertRaises(QueueError) as error:
            self.q.transact('admin/settings-save', {'device_id': self.d, 'tax': 'VAT_10', 'revision': 0})
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.q.transact('admin/settings', {})['tax'], 'NO_VAT')

    def test_validation_revocation_and_disable(self):
        for fields in ({'device_id': str(uuid.uuid4()), 'tax': 'NO_VAT'}, {'device_id': self.d, 'tax': 'guess'}):
            with self.assertRaises(QueueError):
                self.q.transact('admin/settings-save', {**fields, 'revision': 0})
        with self.assertRaises(QueueError): self.q.transact('internal/order-settings', {})
        self.q.transact('admin/settings-save', {'device_id': self.d, 'tax': 'NO_VAT', 'revision': 0})
        self.q.transact('admin/revoke', {'device_id': self.d})
        with self.assertRaises(QueueError): self.q.transact('internal/order-settings', {})
        cleared = self.q.transact('admin/settings-save', {'device_id': '', 'tax': '', 'revision': 1})
        self.assertEqual(cleared, {'device_id': '', 'tax': '', 'revision': 2, 'payment_timing': 'before'})


class PaymentTimingTests(QueueTests):
    def test_default_switch_validation_and_restart(self):
        self.assertEqual(self.q.transact('admin/settings', {})['payment_timing'], 'before')
        saved = self.q.transact('admin/settings-save', {'device_id': self.d, 'tax': 'NO_VAT', 'revision': 0, 'payment_timing': 'after'})
        self.assertEqual(Queue(self.q.path).transact('admin/settings', {})['payment_timing'], 'after')
        with self.assertRaises(QueueError):
            self.q.transact('admin/settings-save', {**saved, 'payment_timing': 'unknown'})
        self.assertEqual(self.q.transact('admin/settings', {}), saved)

class ClearedReceiptTests(OrderQueueTests):
    def test_clear_transition_and_ack_are_durable(self):
        c = self.order_command(); self.q.transact('next', {'token': self.secret})
        receipt = str(uuid.uuid4())
        body = {'token': self.secret, 'id': c['id'], 'result': {'status':'receipt_opened','receipt_uuid':receipt}}
        self.q.transact('result', body)
        body['result']={'status':'receipt_cleared','receipt_uuid':receipt,'clear_evidence':'deleted_event_and_absent'}
        self.assertEqual(self.q.transact('result',body),Queue(self.q.path).transact('result',body))
        self.assertEqual(self.q.pending_results()[0]['state'],'receipt_cleared')
        body['result']={'status':'receipt_paid','receipt_uuid':receipt,'device_id':self.d}
        with self.assertRaises(QueueError):self.q.transact('result',body)

    def test_clear_without_proof_or_for_other_receipt_rejected(self):
        c=self.order_command(); self.q.transact('next',{'token':self.secret})
        receipt=str(uuid.uuid4()); b={'token':self.secret,'id':c['id'],'result':{'status':'receipt_opened','receipt_uuid':receipt}}
        self.q.transact('result',b)
        for r in ({'status':'receipt_cleared','receipt_uuid':receipt}, {'status':'receipt_cleared','receipt_uuid':str(uuid.uuid4()),'clear_evidence':'empty_unpaid_draft'}):
            with self.assertRaises(QueueError):self.q.transact('result',{**b,'result':r})
