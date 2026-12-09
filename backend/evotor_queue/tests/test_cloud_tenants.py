import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from evotor_queue.cloud_queue import Queue, QueueError

class TenantQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'queue.db'
        self.q = Queue(self.path)
        for venue, host in [('1','one.padacha.ru'),('2','two.padacha.ru')]:
            self.q.register_venue({'venue_id':venue,'venue_host':host,'venue_name':host})
        self.codes = {v:self.q.transact('admin/pair', {}, venue=v)['code'] for v in ('1','2')}
        self.secrets = {'1':'a'*64, '2':'b'*64}
        self.devices = {v:self.q.transact('pair', {'code':self.codes[v], 'secret':self.secrets[v]})['device_id'] for v in ('1','2')}

    def command(self, venue):
        body={'device_id':self.devices[venue], 'id':str(uuid.uuid4()), 'kind':'order_receipt',
              'payload':{'device_id':self.devices[venue],'order_id':10}}
        self.q.transact('internal/order', body, venue=venue)
        return body

    def test_codes_coexist_lost_ack_and_no_token_rebinding(self):
        for v in ('1','2'):
            self.assertEqual(len(self.codes[v]),8)
            result=self.q.transact('pair',{'code':self.codes[v],'secret':self.secrets[v]})
            self.assertEqual(result['device_id'],self.devices[v]); self.assertEqual(result['venue_id'],v)
        another=self.q.transact('admin/pair',{},venue='2')['code']
        with self.assertRaises(QueueError): self.q.transact('pair',{'code':another,'secret':self.secrets['1']})
        self.assertEqual(self.q.transact('admin/status',{},venue='1')['devices'][0]['id'],self.devices['1'])

    def test_terminal_unpair_is_scoped_and_retryable(self):
        for v in ('1', '2'):
            self.q.transact('admin/settings-save', {'revision':0, 'device_id':self.devices[v], 'tax':'NO_VAT'}, venue=v)
        body = {'token':self.secrets['1'], 'device_id':self.devices['2']}
        for _ in range(2):
            self.assertTrue(self.q.transact('unpair', body)['unpaired'])
        settings = self.q.transact('admin/settings', {}, venue='1')
        self.assertEqual((settings['device_id'], settings['revision']), ('', 2))
        self.assertEqual(self.q.transact('admin/settings', {}, venue='2')['device_id'], self.devices['2'])
        with self.assertRaises(QueueError):
            self.q.transact('next', {'token':self.secrets['1']})

    def test_unpair_uses_reconciled_receipt_state(self):
        did = self.devices['1']
        cid, receipt = str(uuid.uuid4()), str(uuid.uuid4())
        auth = {'token': self.secrets['1']}
        self.q.transact('internal/order', {'device_id':did, 'id':cid, 'kind':'order_receipt',
            'payload':{'device_id':did, 'order_id':42, 'total':'120', 'payment_tracking':True}}, venue='1')
        self.q.transact('next', auth)
        self.q.transact('result', {**auth, 'id':cid, 'result':{'status':'receipt_opened', 'receipt_uuid':receipt}})
        with self.assertRaises(QueueError) as caught:
            self.q.transact('unpair', auth)
        self.assertIn('№42', caught.exception.message)
        self.q.transact('result', {**auth, 'id':cid, 'result':{'status':'receipt_cleared', 'receipt_uuid':receipt,
            'clear_evidence':'owner_verified_deleted'}})
        self.assertTrue(self.q.transact('unpair', auth)['unpaired'])

    def test_unpair_waits_for_queued_and_received_commands(self):
        self.command('1')
        for _ in range(2):
            with self.assertRaises(QueueError) as caught:
                self.q.transact('unpair', {'token':self.secrets['1']})
            self.assertEqual(caught.exception.status, 409)
            self.q.transact('next', {'token':self.secrets['1']})

    def test_scope_required_and_untrusted_body_cannot_override(self):
        with self.assertRaises(QueueError): self.q.transact('admin/status', {'venue':'1'})
        data=self.q.transact('admin/status', {'venue':'2','organization_id':'2'},venue='1')
        self.assertEqual([d['id'] for d in data['devices']],[self.devices['1']])
        with self.assertRaises(QueueError): self.q.transact('admin/settings-save', {'revision':0,'device_id':self.devices['2'],'tax':'NO_VAT'},venue='1')
        self.q.transact('admin/revoke',{'device_id':self.devices['2']},venue='1')
        self.assertEqual(self.q.transact('admin/status',{},venue='2')['devices'][0]['active'],1)

    def test_orders_and_results_are_isolated_even_same_order_id(self):
        a,b=self.command('1'),self.command('2')
        for v,c in [('1',a),('2',b)]:
            self.assertEqual(self.q.transact('next',{'token':self.secrets[v],'venue':'other'})['command']['id'],c['id'])
            self.assertEqual([r['id'] for r in self.q.transact('admin/status',{},venue=v)['commands']],[c['id']])
        self.assertIsNone(self.q.command_status(b['id'],venue='1'))
        with self.assertRaises(QueueError): self.q.transact('result',{'token':self.secrets['1'],'id':b['id'],'result':{'status':'error'}})
        with self.assertRaises(QueueError): self.q.transact('internal/order',{**b,'id':str(uuid.uuid4())},venue='1')
        self.q.transact('result',{'token':self.secrets['1'],'id':a['id'],'result':{'status':'error'}})
        self.assertEqual(self.q.pending_results()[0]['venue'],'1')

    def test_refunds_use_credential_owner_and_history_is_private(self):
        receipt=str(uuid.uuid4())
        event={'status':'receipt_refunded','receipt_uuid':receipt,'device_id':self.devices['2'],'venue':'2'}
        self.q.transact('refund',{'token':self.secrets['1'],'result':event})
        self.assertEqual(self.q.transact('admin/status',{},venue='2')['refunds'],[])
        row=self.q.pending_refunds()[0]
        self.assertEqual(row['venue'],'1')
        self.assertEqual(json.loads(row['result'])['device_id'],self.devices['1'])
        self.q=Queue(self.path)
        self.assertEqual(self.q.pending_refunds()[0]['venue'],'1')
        self.assertEqual(self.q.venue_identity('1')['host'],'one.padacha.ru')

    def test_guess_limit_persists_but_does_not_invalidate_other_venues_code(self):
        p=self.q.transact('admin/pair',{},venue='2')
        for _ in range(5):
            with self.assertRaises(QueueError): self.q.transact('pair',{'code':'wrong','secret':'c'*64,'_client':'bad'})
        self.q=Queue(self.path)
        with self.assertRaises(QueueError) as caught: self.q.transact('pair',{'code':p['code'],'secret':'c'*64,'_client':'bad'})
        self.assertEqual(caught.exception.status,429)
        self.assertEqual(self.q.transact('pair',{'code':p['code'],'secret':'c'*64,'_client':'good'})['venue_id'],'2')

    def test_cannot_reassign_domain_to_new_organization(self):
        with self.assertRaises(QueueError): self.q.register_venue({'venue_id':'3','venue_host':'one.padacha.ru','venue_name':'Other'})
        self.assertEqual(self.q.venue_identity('1')['host'],'one.padacha.ru')

    def test_legacy_demo_migrates_without_repairing_or_losing_results(self):
        path=Path(self.tmp.name)/'legacy.db'
        with sqlite3.connect(path) as db:
            db.executescript("""
                CREATE TABLE devices(id TEXT PRIMARY KEY,token_hash TEXT UNIQUE,active INTEGER DEFAULT 1,seen REAL,created REAL);
                CREATE TABLE venue_settings(venue TEXT PRIMARY KEY,device_id TEXT,tax TEXT,revision INTEGER DEFAULT 0);
                INSERT INTO venue_settings VALUES('demo.padacha.ru','legacy-device','NO_VAT',7);
            """)
            from evotor_queue.cloud_queue import digest
            db.execute('INSERT INTO devices(id,token_hash) VALUES(?,?)',('legacy-device',digest('d'*64)))
        q=Queue(path)
        q.register_venue({'venue_id':'99','venue_host':'demo.padacha.ru','venue_name':'Demo'})
        self.assertEqual(q.transact('next',{'token':'d'*64}),{'command':None})
        self.assertEqual(q.transact('admin/settings',{},venue='99')['revision'],7)
        q=Queue(path)
        q.register_venue({'venue_id':'99','venue_host':'demo.padacha.ru','venue_name':'Demo'})
        self.assertEqual(q.transact('admin/status',{},venue='99')['devices'][0]['id'],'legacy-device')
