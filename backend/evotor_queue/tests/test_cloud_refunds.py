import json
import uuid
from .test_cloud_queue import QueueTests
from .queue_test_support import Queue
from evotor_queue.cloud_queue import QueueError

class RefundQueueTests(QueueTests):
    def event(self):
        return {'status': 'receipt_refunded', 'receipt_uuid': str(uuid.uuid4()), 'base_receipt_uuid': str(uuid.uuid4()),
            'amount': '123.45', 'positions': [{'name':'Coffee', 'price':'123.45', 'quantity':'1'}]}

    def test_refund_ack_loss_restart_and_sync_retry(self):
        event = self.event()
        body = {'token': self.secret, 'result': event}
        first = self.q.transact('refund', body)
        self.q = Queue(self.q.path)
        self.assertEqual(self.q.transact('refund', body), first)
        rows = self.q.pending_refunds(); self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]['result'])['device_id'], self.d)
        self.q.mark_refund_synced(rows[0], 'network')
        self.assertEqual(len(self.q.pending_refunds()), 1)
        self.q.mark_refund_synced(rows[0])
        self.assertFalse(self.q.pending_refunds())
        self.assertEqual(self.q.transact('refund', body), first)
        self.assertFalse(self.q.pending_refunds())
        body['result']['amount'] = '10'
        with self.assertRaises(QueueError): self.q.transact('refund', body)

    def test_refund_authentication_revocation_and_draft(self):
        event = self.event()
        for token in ('', 'x'*64):
            with self.assertRaises(QueueError): self.q.transact('refund', {'token':token, 'result':event})
        with self.assertRaises(QueueError): self.q.transact('refund', {'token':self.secret, 'result':{**event, 'status':'receipt_opened'}})
        self.q.transact('admin/revoke', {'device_id':self.d})
        with self.assertRaises(QueueError): self.q.transact('refund', {'token':self.secret, 'result':event})
