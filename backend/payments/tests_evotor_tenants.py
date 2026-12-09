import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken
from core.models import Organization
from core.tenancy import organization_context
from users.models import User
from orders.models import Order
from . import tests_evotor_cloud

@override_settings(ALLOWED_HOSTS=['demo.padacha.ru','second.padacha.ru','unknown.padacha.ru'])
class TenantBridgeTests(APITestCase):
    call = tests_evotor_cloud.CloudBridgeTests.call
    def setUp(self):
        tests_evotor_cloud.CloudBridgeTests.setUp(self)
        self.other=Organization.objects.create(name='Second',slug='second',domain='second.padacha.ru')
        self.other_user=User.objects.create_user(username='second-owner',role='admin',organization=self.other)
        with organization_context(self.other):
            self.other_order=Order.objects.create(total=0)
        self.other_headers={'HTTP_HOST':self.other.domain,'HTTP_X_CLOUD_VENUE':str(self.other.pk),
            'HTTP_AUTHORIZATION':'Bearer '+str(AccessToken.for_user(self.other_user))}

    def test_identity_matches_token_and_exact_host(self):
        r=self.call('identity',{}); self.assertEqual(r.status_code,200,r.data)
        self.assertEqual(r.data['venue_id'],str(self.org.pk))
        self.assertEqual(r.data['venue_host'],self.org.domain)
        r=self.call('identity',{},**self.other_headers); self.assertEqual(r.status_code,200,r.data)
        self.assertEqual(r.data['venue_id'],str(self.other.pk))
        for changes in ({'HTTP_HOST':self.other.domain}, {'HTTP_HOST':'unknown.padacha.ru'}, {'HTTP_X_CLOUD_BRIDGE':''}):
            self.assertIn(self.call('identity',{},**changes).status_code,(403,404))

    def test_foreign_order_device_context_and_background_results_rejected(self):
        body={'order_id':self.order.pk,**self.body}
        self.assertEqual(self.call('prepare',body).status_code,200)
        self.assertEqual(self.call('status',{'order_id':self.other_order.pk}).status_code,404)
        self.assertEqual(self.call('status',{'order_id':self.order.pk},**self.other_headers).status_code,404)
        self.assertEqual(self.call('status',{'order_id':self.order.pk},HTTP_X_CLOUD_VENUE=str(self.other.pk)).status_code,403)
        self.assertEqual(self.call('result',{'order_id':self.order.pk},HTTP_X_CLOUD_VENUE='').status_code,403)
        self.assertEqual(self.call('refund',{'result':{}},HTTP_HOST=self.other.domain).status_code,403)

    def test_disabled_venue_cannot_register(self):
        with override_settings(EVOTOR_CLOUD_EXCLUDED_HOSTS=[self.other.domain]):
            self.assertEqual(self.call('identity',{},**self.other_headers).status_code,403)

    def test_payment_policy_is_permanent_organization_id_not_demo_domain(self):
        from core.models import SiteSettings
        from .evotor_cloud_orders import venue_policy
        for org, prepay in ((self.org, True), (self.other, False)):
            with organization_context(org):
                site = SiteSettings.load(); site.kassa = SiteSettings.Kassa.EVOTOR
                site.prepay_required = prepay; site.save()
        with override_settings(EVOTOR_CLOUD_QUEUE_DB='/does/not/exist'):
            with organization_context(self.org): self.assertEqual(venue_policy(), 'before')
            with organization_context(self.other): self.assertEqual(venue_policy(), 'after')
