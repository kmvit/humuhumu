import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from unittest.mock import patch
from evotor_queue import cloud_probe_server as server
from .queue_test_support import Queue


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.env=patch.dict(server.os.environ, EVOTOR_CLOUD_BRIDGE_SECRET='test-only');cls.env.start()
        server.QUEUE=Queue(Path(cls.tmp.name)/'queue.db')
        cls.http=server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler)
        cls.thread=threading.Thread(target=cls.http.serve_forever,daemon=True);cls.thread.start()
        cls.base='http://127.0.0.1:'+str(cls.http.server_port)+'/api/evotor-cloud/'
    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown();cls.http.server_close();cls.thread.join();cls.tmp.cleanup();cls.env.stop()
    def post(self,path,body,headers=None):
        req=Request(self.base+path+'/',data=json.dumps(body).encode(),headers={'Host':'demo.padacha.ru','Content-Type':'application/json',**(headers or {})})
        try:
            with urlopen(req) as r:return r.status,json.load(r)
        except HTTPError as r:return r.code,json.load(r)
    def test_no_admin_access_without_login(self):
        self.assertEqual(self.post('admin/pair',{})[0],401)
    def test_evotor_headers_do_not_authenticate(self):
        self.assertEqual(self.post('next',{}, {'X-Evotor-Device-UUID':'fake','X-Evotor-User-Id':'fake'})[0],401)
    def test_wrong_body_and_route(self):
        self.assertEqual(self.post('next',[])[0],400)
        self.assertEqual(self.post('unknown',{})[0],404)
    def test_admin_is_checked_by_demo_backend(self):
        class Result:
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def read(self):return b'{"role":"waiter","venue_id":"demo.padacha.ru","venue_host":"demo.padacha.ru","venue_name":"Demo"}'
        with patch.object(server,'urlopen',return_value=Result()) as upstream:
            self.assertEqual(self.post('admin/pair',{}, {'Authorization':'Bearer test'})[0],403)
            req=upstream.call_args.args[0]
            self.assertEqual(req.full_url,'http://backend:8000/api/internal/evotor-cloud/identity/')
            self.assertEqual(req.get_header('Host'),'demo.padacha.ru')
    def test_admin_pair_and_authenticated_poll(self):
        class Result:
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def read(self):return b'{"role":"admin","venue_id":"demo.padacha.ru","venue_host":"demo.padacha.ru","venue_name":"Demo"}'
        with patch.object(server,'urlopen',return_value=Result()):
            status,p=self.post('admin/pair',{}, {'Authorization':'Bearer test'})
        self.assertEqual(status,200)
        self.assertEqual(self.post('pair',{'code':p['code'],'secret':'c'*64})[0],200)
        self.assertEqual(self.post('next',{'token':'c'*64}),(200,{'command':None}))
        self.assertNotIn('secret',str(self.post('admin/status',{})))

if __name__=='__main__':unittest.main()

class VenueSettingsHttpTests(HttpTests):
    def test_poll_reports_order_routing_independently_of_cloud_connection(self):
        venue = 'demo.padacha.ru'
        token = 'd' * 64
        code = server.QUEUE.transact('admin/pair', {}, venue=venue)['code']
        status, paired = self.post('pair', {'code': code, 'secret': token})
        self.assertEqual(status, 200)
        poll = {'token': token, 'include_order_status': True}
        with patch.object(server, 'bridge') as upstream:
            self.assertEqual(self.post('next', poll), (200, {'command': None, 'orders_enabled': False}))
            upstream.assert_not_called()
            settings = server.QUEUE.transact('admin/settings', {}, venue=venue)
            server.QUEUE.transact('admin/settings-save', {
                'device_id': paired['device_id'], 'tax': 'NO_VAT', 'revision': settings['revision'],
            }, venue=venue)
            for provider, enabled in [('evotor_cloud', True), ('none', False)]:
                upstream.return_value = {'other_kassa': provider}
                self.assertEqual(self.post('next', poll), (200, {'command': None, 'orders_enabled': enabled}))
            upstream.assert_called_with('venue', {}, host=venue)
            upstream.side_effect = server.QueueError(503, 'Недоступно')
            self.assertEqual(self.post('next', poll), (200, {'command': None, 'orders_enabled': None}))

    def test_settings_require_owner(self):
        for action in ('admin/settings', 'admin/settings-save'):
            self.assertEqual(self.post(action, {})[0], 401)

    def test_order_uses_venue_settings_ignoring_tablet_override(self):
        from uuid import uuid4
        from evotor_queue.cloud_queue import QueueError
        saved = {'device_id': str(uuid4()), 'tax': 'VAT_10', 'revision': 3}
        transfer = {'id': str(uuid4()), 'payload': {'order_id': 42, 'device_id': saved['device_id'], 'tax': saved['tax']}}
        def transact(action, body, **kwargs):
            if action == 'internal/order-settings': return saved
            if action == 'internal/order': return {'id': transfer['id'], 'state': 'queued'}
            raise AssertionError(action)
        with patch.object(server.Handler, 'require_admin', return_value={'venue_id':'demo.padacha.ru','venue_host':'demo.padacha.ru','venue_name':'Demo','role':'admin'}), patch.object(server, 'bridge', return_value=transfer) as bridge, patch.object(server.QUEUE, 'transact', side_effect=transact):
            status, result = self.post('admin/order', {'order_id': 42, 'device_id': str(uuid4()), 'tax': 'NO_VAT'})
            self.assertEqual(status, 200, result)
            self.assertEqual(bridge.call_args.args[1], {'order_id': 42, 'device_id': saved['device_id'], 'tax': 'VAT_10', 'retry_of': None})
        with patch.object(server.Handler, 'require_admin', return_value={'venue_id':'demo.padacha.ru','venue_host':'demo.padacha.ru','venue_name':'Demo','role':'admin'}), patch.object(server.QUEUE, 'transact', side_effect=QueueError(409, 'Настройте кассу')), patch.object(server, 'bridge') as bridge:
            self.assertEqual(self.post('admin/order', {'order_id': 42})[0], 409)
            bridge.assert_not_called()

class StaffPermissionsHttpTests(HttpTests):
    def test_demo_order_status_preserves_staff_token_supplied_alongside_proxy_token(self):
        identity = {'role': 'waiter', 'venue_id': 'demo.padacha.ru',
                    'venue_host': 'demo.padacha.ru', 'venue_name': 'Demo'}
        headers = {'Authorization': 'Bearer evotor-proxy', 'X-Padacha-Cashier-Token': 'staff.test.jwt'}
        with patch.object(server, 'bridge', side_effect=[identity, {'id': None}]) as upstream:
            self.assertEqual(self.post('admin/order-status', {'order_id': 42}, headers)[0], 200)
            self.assertEqual([call.args[2] for call in upstream.call_args_list], ['Bearer staff.test.jwt'] * 2)
        with patch.object(server, 'bridge', return_value=identity) as upstream, patch.object(
            server.QUEUE, 'transact', return_value={'connected': False, 'commands': [], 'refunds': []}
        ):
            status, panel = self.post('admin/status', {}, headers)
            self.assertEqual(status, 200)
            self.assertEqual(panel['devices'], [])
            self.assertEqual(upstream.call_args.args[2], 'Bearer staff.test.jwt')

    def test_waiter_can_send_and_view_but_cannot_manage_devices_or_tax(self):
        class Result:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return b'{"role":"waiter","venue_id":"demo.padacha.ru","venue_host":"demo.padacha.ru","venue_name":"Demo"}'
        headers = {'Authorization': 'Bearer test'}
        with patch.object(server, 'urlopen', return_value=Result()):
            for action in ('admin/pair', 'admin/revoke', 'admin/command', 'admin/settings', 'admin/settings-save'):
                self.assertEqual(self.post(action, {}, headers)[0], 403, action)
            with patch.object(server.QUEUE, 'transact', return_value={'devices': [{'id': 'secret-free'}], 'commands': [{'kind': 'echo'}, {'kind': 'order_receipt'}], 'refunds': [], 'connected':False}):
                self.assertEqual(self.post('admin/status', {}, headers), (200, {'devices': [], 'commands': [{'kind': 'order_receipt'}], 'refunds': [], 'connected':False}))
            with patch.object(server.Handler, 'require_admin', return_value={'venue_id':'demo.padacha.ru','venue_host':'demo.padacha.ru','venue_name':'Demo','role':'waiter'}), patch.object(server, 'bridge', return_value={'id': None}), patch.object(server.QUEUE, 'transact', return_value={'device_id': 'test', 'tax': 'NO_VAT'}):
                self.assertEqual(self.post('admin/order-status', {'order_id': 42}, headers)[0], 200)
                with patch.object(server, 'bridge', return_value={'id': 'test', 'payload': {'device_id': 'test'}}):
                    self.assertEqual(self.post('admin/order', {'order_id': 42}, headers)[0], 200)

class CommonPaymentPolicyHttpTests(HttpTests):
    identity = {'venue_id':'demo.padacha.ru','venue_host':'demo.padacha.ru','venue_name':'Demo',
                'role':'admin','other_kassa':'none','payment_timing':'after'}

    def test_legacy_evotor_switch_cannot_overwrite_common_timing(self):
        with patch.object(server.Handler, 'require_admin', return_value=self.identity), patch.object(server.QUEUE, 'transact') as transact:
            code, _ = self.post('admin/settings-save', {'device_id':'device','revision':0,'tax':'NO_VAT','payment_timing':'before'})
            self.assertEqual(code, 409)
            transact.assert_not_called()

    def test_connection_uses_common_timing_and_activates_main_settings_after_queue_commit(self):
        reply = {'device_id':'device','revision':2,'tax':'NO_VAT','payment_timing':'after'}
        events=[]
        def saved(action, body, **kwargs):
            events.append('queue')
            self.assertEqual(body['payment_timing'], 'after')
            return dict(reply)
        def configure(action, body, *args, **kwargs):
            events.append('main')
            self.assertEqual(action, 'configure'); self.assertEqual(body, reply)
            self.assertEqual(kwargs['venue'], self.identity['venue_id'])
            return {'configured':True}
        with patch.object(server.Handler, 'require_admin', return_value=self.identity), patch.object(server.QUEUE, 'transact', side_effect=saved), patch.object(server, 'bridge', side_effect=configure):
            code, data = self.post('admin/settings-save', {'device_id':'device','revision':1,'tax':'NO_VAT'})
            self.assertEqual(code, 200, data); self.assertEqual(events, ['queue','main'])

    def test_failed_activation_is_reported_and_stale_queue_does_not_select_evotor(self):
        from evotor_queue.cloud_queue import QueueError
        with patch.object(server.Handler, 'require_admin', return_value=self.identity), patch.object(server.QUEUE, 'transact', return_value={'device_id':'device'}), patch.object(server, 'bridge', side_effect=QueueError(503, 'unavailable')):
            self.assertEqual(self.post('admin/settings-save', {'device_id':'device'})[0], 503)
        with patch.object(server.Handler, 'require_admin', return_value=self.identity), patch.object(server.QUEUE, 'transact', return_value={'connected':True}):
            self.assertFalse(self.post('admin/status', {})[1]['connected'])
