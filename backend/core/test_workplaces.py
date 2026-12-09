from datetime import timedelta

from cryptography.hazmat.primitives.asymmetric import ec
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Organization, SiteSettings, TabletBinding, Workplace
from core.tenancy import organization_context
from core.test_tablet import signed_proof
from users.models import User


@override_settings(ALLOWED_HOSTS=["*"], DEMO_STAND=False)
class WorkplaceTests(TestCase):
    path = "/api/pos/workplaces/"

    def setUp(self):
        self.org = Organization.objects.first()
        self.org.domain = "alpha.padacha.ru"
        self.org.save(update_fields=["domain"])
        self.other = Organization.objects.create(domain="beta.padacha.ru", slug="beta", name="Beta")
        for org in (self.org, self.other):
            with organization_context(org):
                site = SiteSettings.load()
                site.plan = "hall"
                site.service_mode = "hall"
                site.save()
        with organization_context(self.org):
            self.owner = User.objects.create_user(username="owner", role="admin")
            self.cook = User.objects.create_user(username="cook", role="cook")
            self.waiter = User.objects.create_user(username="waiter", role="waiter")
        with organization_context(self.other):
            self.other_owner = User.objects.create_user(username="other", role="admin")
        self.api = APIClient(HTTP_HOST=self.org.domain)
        self.api.force_authenticate(self.owner)
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.second = ec.generate_private_key(ec.SECP256R1())

    def create(self, purpose="kitchen"):
        response = self.api.post(self.path, {"name": "Планшет", "purpose": purpose})
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["qr"])
        return response.data

    def device(self, code=None, key=None, api=None):
        client = api or self.api
        action = "workplace-status" if code is None else f"workplace-pair:{code}"
        return client.post(self.path + "device/", signed_proof(client, key or self.key, action, 0), format="json")

    def test_registration_is_independent_from_cash_binding(self):
        data = self.create()
        self.api.force_authenticate(self.cook)
        self.assertEqual(self.api.get(self.path).status_code, 403)
        self.assertTrue(self.device(data["code"]).data["allowed"])
        self.assertTrue(self.device(data["code"]).data["allowed"])  # repeat by the same device
        self.assertEqual(self.device(data["code"], self.second).status_code, 400)
        self.assertEqual(self.device().data["workplace"]["purpose"], "kitchen")
        self.assertEqual(TabletBinding.all_objects.count(), 0)
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.get(self.path).data[0]["state"], "connected")
        self.api.post(f'{self.path}{data["workplace"]["id"]}/disconnect/')
        self.assertTrue(self.device().data["disconnected"])
        self.assertEqual(self.device(data["code"]).status_code, 400)

    def test_wrong_role_cannot_claim_code_and_loses_access_to_assignment(self):
        data = self.create("orders")
        self.api.force_authenticate(self.cook)
        self.assertEqual(self.device(data["code"]).status_code, 403)
        self.api.force_authenticate(self.waiter)
        self.assertTrue(self.device(data["code"]).data["allowed"])
        self.api.force_authenticate(self.cook)
        self.assertFalse(self.device().data["allowed"])

    def test_invite_is_tenant_bound_and_reissuing_invalidates_the_old_code(self):
        data = self.create("bar")
        pk = data["workplace"]["id"]
        second_api = APIClient(HTTP_HOST=self.other.domain)
        second_api.force_authenticate(self.other_owner)
        self.assertEqual(self.device(data["code"], api=second_api).status_code, 400)
        self.assertEqual(second_api.post(f"{self.path}{pk}/disconnect/").status_code, 404)
        replaced = self.api.post(f"{self.path}{pk}/invite/").data
        self.assertEqual(self.device(data["code"]).status_code, 400)
        Workplace.all_objects.filter(pk=pk).update(invite_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.device(replaced["code"]).status_code, 400)
