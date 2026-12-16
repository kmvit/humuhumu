import base64
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from rest_framework.test import APIClient

from core.models import Organization, TabletBinding
from core.tenancy import organization_context
from payments.models import Payment
from users.models import User


def signed_proof(api, key, action, gen, token=None):
    token = token or api.post("/api/pos/tablet/challenge/").data["challenge"]
    raw = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    message = f"padacha.pos.v1\n{token}\n{action}\n{gen}".encode()
    sig = key.sign(message, ec.ECDSA(hashes.SHA256()))
    return dict(public_key=base64.b64encode(raw).decode(), challenge=token, action=action,
                generation=gen, signature=base64.b64encode(sig).decode())


@override_settings(ALLOWED_HOSTS=["*"], DEMO_STAND=False)
class TabletTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.first()
        self.org.domain = "alpha.padacha.ru"
        self.org.save()
        self.b = Organization.objects.create(name="B", slug="beta", domain="beta.padacha.ru")
        self.api = APIClient(HTTP_HOST=self.org.domain)
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.second = ec.generate_private_key(ec.SECP256R1())
        with organization_context(self.org):
            self.admin = User.objects.create_user(username="owner", password="test-pass", role="admin")
            self.waiter = User.objects.create_user(username="staff", role="waiter")
        self.api.force_authenticate(self.admin)

    def proof(self, action="status", gen=0, key=None):
        return signed_proof(self.api, key or self.key, action, gen)

    def send(self, data):
        return self.api.post("/api/pos/tablet/binding/", data, format="json")

    def test_competing_devices_and_replay(self):
        a, b = self.proof("bind"), self.proof("bind", key=self.second)
        self.assertEqual(self.send(a).data["state"], "mine")
        self.assertEqual(self.send(b).status_code, 409)
        self.assertEqual(self.send(a).status_code, 409)
        self.assertEqual(self.send(self.proof("replace", 1, self.second)).data["generation"], 2)
        self.assertEqual(self.send(self.proof()).data["state"], "other")
        self.assertEqual(self.send(self.proof("revoke", 2)).data["state"], "free")
        self.assertEqual(self.send(a).status_code, 409)
        self.assertEqual(TabletBinding.all_objects.count(), 3)

    def test_access(self):
        proof = self.proof("bind")
        self.api.force_authenticate(self.waiter)
        self.assertEqual(self.send(proof).status_code, 403)
        self.assertEqual(self.send(self.proof("bind")).status_code, 403)
        self.assertEqual(self.send(self.proof()).data["state"], "free")
        self.waiter.role = "client"
        self.assertEqual(self.api.post("/api/pos/tablet/challenge/").status_code, 403)

    def test_bad_signature_or_expired(self):
        proof = self.proof()
        self.assertEqual(self.send(dict(proof, action="bind")).status_code, 403)
        self.assertEqual(self.send(dict(proof, public_key="!!!")).status_code, 403)
        with patch("django.core.signing.time.time", return_value=9999999999):
            self.assertEqual(self.send(proof).status_code, 403)

    def test_jwt_scope(self):
        self.api.force_authenticate(None)
        pair = self.api.post("/api/auth/token/", {"username":"owner", "password":"test-pass"}).data
        self.api.credentials(HTTP_AUTHORIZATION="Bearer " + pair["access"])
        self.assertEqual(self.send(self.proof("bind")).status_code, 200)
        self.assertEqual(self.api.post("/api/pos/tablet/challenge/", HTTP_HOST=self.b.domain).status_code, 401)
        self.admin.is_active = False
        self.admin.save()
        self.assertEqual(self.api.post("/api/pos/tablet/challenge/").status_code, 401)

    def test_pending_payment(self):
        self.send(self.proof("bind"))
        with organization_context(self.org):
            Payment.objects.create(status="pending", amount=10, method="card")
        for action in ["revoke", "replace"]:
            self.assertEqual(self.send(self.proof(action, 1, self.second)).data["code"], "pending_payment")

    @override_settings(DEMO_STAND=True)
    def test_demo_flag_blocks_registration(self):
        self.assertEqual(self.send(self.proof("bind")).status_code, 403)

    def test_demo_read_only(self):
        self.org.domain = "demo.padacha.ru"
        self.org.save()
        self.api = APIClient(HTTP_HOST=self.org.domain)
        self.api.force_authenticate(self.admin)
        self.assertTrue(self.send(self.proof()).data["demo"])
        self.assertEqual(self.send(self.proof("bind")).status_code, 403)


@override_settings(ALLOWED_HOSTS=["*"], DEMO_STAND=False)
class ConcurrentBindingTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_only_one_initial_binding(self):
        org, _ = Organization.objects.get_or_create(slug="concurrent", defaults={
            "domain": "concurrent.padacha.ru", "name": "Concurrent",
        })
        user = User.objects.create_user(username="owner", organization=org, role="admin")
        barrier = Barrier(2)

        def register():
            try:
                client = APIClient(HTTP_HOST=org.domain)
                client.force_authenticate(user)
                data = signed_proof(client, ec.generate_private_key(ec.SECP256R1()), "bind", 0)
                barrier.wait(timeout=10)
                return client.post("/api/pos/tablet/binding/", data, format="json").status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(register) for _ in range(2)]
            self.assertEqual(sorted(job.result() for job in attempts), [200, 409])
        self.assertEqual(TabletBinding.all_objects.filter(organization=org).count(), 1)
