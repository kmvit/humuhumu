"""Provider-neutral policy regression tests. All provider traffic is simulated."""
import io
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch
from django.core.management import call_command, CommandError
from django.test import override_settings
from core.models import Organization, SiteSettings
from core.tenancy import organization_context
from orders.models import Order
from users.models import User
from . import tests_kassa, tests_evotor_cloud
from .models import Payment
from .services import apply_payment_result, settle_order


class PaymentPolicyTests(tests_kassa.KassaBase):
    def setUp(self):
        self.org = Organization.objects.first() or Organization.objects.create(name='Test', slug='test', domain='testserver')
        super().setUp()
        self.user = User.objects.create_user(username='policy-owner', role='admin', organization=self.org)
        self.client.force_authenticate(self.user)

    def timing(self, before):
        site = SiteSettings.load(); site.prepay_required = before; site.save()

    def staff_order(self):
        r = self.client.post('/api/orders/', {'items':[{'variant': self.variant.pk}]}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        return Order.objects.get(pk=r.data['id'])

    def test_aqsi_before_waits_for_payment_and_snapshot_survives_setting_change(self):
        order = self.staff_order()
        self.assertEqual(order.payment_timing, 'before')
        self.timing(False)
        r = self.client.patch(f'/api/orders/{order.pk}/work_status/', {'status':'in_progress'}, format='json')
        self.assertEqual(r.status_code, 400)
        payment = Payment.objects.get(order=order)
        self.aqsi.paid(payment.external_id); self.age(order); settle_order(order)
        order.refresh_from_db()
        self.assertTrue(order.paid_at); self.assertEqual(order.status, 'open')
        self.assertEqual(order.payment_timing, 'before'); self.assertIsNone(order.closed_at)
        self.assertEqual(self.client.post(f'/api/orders/{order.pk}/close/').status_code, 409)
        order.items.update(status='ready')
        self.assertEqual(self.client.post(f'/api/orders/{order.pk}/close/').status_code, 200)
        self.assertEqual(Payment.objects.filter(order=order).count(), 1)

    def test_aqsi_after_cooks_then_pays_and_handoff_never_charges_again(self):
        self.timing(False); order = self.staff_order()
        self.assertEqual(order.status, 'open'); self.assertEqual(order.payment_timing, 'after')
        self.assertFalse(Payment.objects.filter(order=order).exists())
        self.timing(True)
        self.assertEqual(self.client.post(f'/api/orders/{order.pk}/pay_terminal/').status_code, 400)
        self.assertEqual(self.client.patch(f'/api/orders/{order.pk}/serve/', {'station':'bar'}).status_code, 400)
        for stage in ('in_progress', 'ready'):
            r = self.client.patch(f'/api/orders/{order.pk}/work_status/', {'status':stage}, format='json')
            self.assertEqual(r.status_code, 200, r.data)
        for _ in range(2):
            self.assertEqual(self.client.post(f'/api/orders/{order.pk}/pay_terminal/').status_code, 200)
        payment = Payment.objects.get(order=order)
        self.aqsi.paid(payment.external_id); self.age(order); settle_order(order)
        order.refresh_from_db(); paid_at = order.paid_at
        self.assertEqual(order.status, 'open'); self.assertTrue(paid_at); self.assertIsNone(order.closed_at)
        self.age(order); settle_order(order)
        self.assertEqual(self.client.post(f'/api/orders/{order.pk}/close/').status_code, 200)
        order.refresh_from_db(); self.assertEqual(order.paid_at, paid_at)
        self.assertEqual(Payment.objects.filter(order=order).count(), 1)

    def test_pending_attempt_blocks_manual_and_other_cashier_calculation(self):
        self.timing(False)
        order = self.staff_order()
        order.items.update(status="ready")
        Payment.objects.create(order=order, provider="yookassa", purpose=Payment.Purpose.ORDER,
                               status=Payment.Status.PENDING, amount=order.payable, method=Payment.Method.CARD)
        path = f"/api/orders/{order.pk}"
        self.assertTrue(self.client.get(f"{path}/").data["payment_pending"])
        self.assertEqual(self.client.post(f"{path}/close/", {"expected_payable": str(order.payable)}).status_code, 409)
        self.assertEqual(self.client.post(f"{path}/pay_terminal/").status_code, 400)
        self.assertEqual(Payment.objects.filter(order=order).count(), 1)

    def test_repeat_confirmation_reads_already_paid_prepayment(self):
        order = self.staff_order()
        payment = Payment.objects.get(order=order)
        self.aqsi.paid(payment.external_id)
        self.age(order)
        for _ in range(2):
            confirmed = self.client.post(f"/api/orders/{order.pk}/kassa_paid/")
            self.assertEqual(confirmed.status_code, 200, confirmed.data)
            self.assertFalse(confirmed.data["order"]["payment_pending"])
            self.assertEqual(confirmed.data["order"]["status"], "open")
        self.assertEqual(Payment.objects.filter(order=order).count(), 1)

    def test_guest_and_staff_use_same_setting(self):
        self.timing(False)
        guest = self.place(); staff = self.staff_order()
        self.assertEqual((guest.payment_timing, staff.payment_timing), ('after', 'after'))
        self.assertFalse(Payment.objects.exists())
        self.assertEqual(self.to_kassa(guest).status_code, 400)

    @override_settings(EVOTOR_CLOUD_QUEUE_DB='/missing/queue.sqlite3')
    def test_queue_failure_does_not_block_aqsi_or_unconnected_venue(self):
        self.org.domain = "testserver"
        self.org.save(update_fields=["domain"])
        with patch('sqlite3.connect', side_effect=AssertionError('queue must not be read')):
            for provider in ('aqsi', 'none'):
                site = SiteSettings.load(); site.kassa = provider; site.save()
                order = self.staff_order()
                self.assertNotEqual(order.status, 'cancelled')

    def test_future_registered_provider_uses_common_policy(self):
        from . import providers
        from .models import AcquiringCredentials
        class FutureProvider(providers.AqsiProvider):
            name = 'future_test'
        credentials = AcquiringCredentials(provider=FutureProvider.name)
        credentials.set_values({'api_key':tests_kassa.KEY}); credentials.save()
        with patch.dict(providers._PROVIDERS, {FutureProvider.name:FutureProvider}):
            site = SiteSettings.load(); site.kassa = FutureProvider.name; site.save()
            for before, timing, status in ((True, 'before', 'unpaid'), (False, 'after', 'open')):
                self.timing(before)
                order = self.staff_order()
                self.assertEqual((order.payment_timing, order.status), (timing, status))
                self.assertEqual(Payment.objects.filter(order=order).count(), int(before))

    def test_legacy_payment_retains_existing_closure_behavior(self):
        order = Order.objects.create(total='240', status='awaiting')
        payment = Payment.objects.create(order=order, provider='aqsi', amount='240', purpose='order', method='card')
        apply_payment_result(payment, success=True)
        order.refresh_from_db()
        self.assertEqual(order.payment_timing, ''); self.assertEqual(order.status, 'paid')
        self.assertTrue(order.closed_at)

    def test_api_cannot_rewrite_order_payment_timing(self):
        order = self.staff_order()
        self.client.patch(f'/api/orders/{order.pk}/', {'payment_timing':'after'}, format='json')
        order.refresh_from_db(); self.assertEqual(order.payment_timing, 'before')


class EvotorSelectionTests(tests_evotor_cloud.CloudBridgeTests):
    def test_selection_requires_owner_and_preserves_common_timing(self):
        site = SiteSettings.load(); site.prepay_required = False; site.save()
        body = {'device_id':self.body['device_id'], 'payment_timing':'after'}
        self.user.role='waiter'; self.user.save()
        self.assertEqual(self.call('configure', body).status_code, 403)
        self.user.role='admin'; self.user.save()
        self.assertEqual(self.call('configure', {**body,'payment_timing':'before'}).status_code, 400)
        self.assertEqual(self.call('configure', body).status_code, 200)
        site.refresh_from_db(); self.assertEqual(site.kassa, 'evotor_cloud'); self.assertFalse(site.prepay_required)
        site.kassa='aqsi'; site.save()
        self.assertEqual(self.call('configure', body).status_code, 400)
        site.refresh_from_db(); self.assertEqual(site.kassa, 'aqsi')

    def test_stale_connection_cannot_send_new_orders_after_switching_provider(self):
        site = SiteSettings.load(); site.kassa = 'none'; site.save()
        self.assertEqual(self.call('prepare', {'order_id':self.order.pk, **self.body}).status_code, 400)
        self.assertFalse(Payment.objects.exists())

    def test_import_preserves_legacy_evotor_timing_and_is_idempotent(self):
        site = SiteSettings.load(); site.kassa='none'; site.save()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'queue.sqlite3'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE venue_settings(venue TEXT,device_id TEXT,payment_timing TEXT)')
                db.execute('INSERT INTO venue_settings VALUES(?,?,?)', (str(self.org.pk),'device','after'))
            call_command('import_evotor_venue_settings', queue=str(path), stdout=io.StringIO())
            site.refresh_from_db(); self.assertEqual(site.kassa, 'none'); self.assertTrue(site.prepay_required)
            call_command('import_evotor_venue_settings', queue=str(path), apply=True, stdout=io.StringIO())
            site.refresh_from_db(); self.assertEqual(site.kassa, 'evotor_cloud'); self.assertFalse(site.prepay_required)
            site.prepay_required=True; site.save()
            call_command('import_evotor_venue_settings', queue=str(path), apply=True, stdout=io.StringIO())
            site.refresh_from_db(); self.assertTrue(site.prepay_required)
            site.kassa='aqsi'; site.save()
            with self.assertRaises(CommandError):
                call_command('import_evotor_venue_settings', queue=str(path), apply=True, stdout=io.StringIO())
            site.refresh_from_db(); self.assertEqual(site.kassa, 'aqsi')
