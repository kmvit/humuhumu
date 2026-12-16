from cryptography.hazmat.primitives.asymmetric import ec
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from shifts.models import ShiftMember
from core.models import Organization
from core.tenancy import organization_context
from core.test_tablet import signed_proof
from .models import User
from .pin import set_pin


@override_settings(ALLOWED_HOSTS=["*"], DEMO_STAND=False)
class PinTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.first()
        self.org.domain = "alpha.padacha.ru"
        self.org.save()
        self.api = APIClient(HTTP_HOST=self.org.domain)
        self.pos = APIClient(HTTP_HOST=self.org.domain)
        self.key = ec.generate_private_key(ec.SECP256R1())
        with organization_context(self.org):
            self.owner = User.objects.create_user("owner", password="old-pass", role="admin")
        self.api.force_authenticate(self.owner)
        self.url = f"/api/staff/{self.owner.pk}/"
        self.assertEqual(self.api.patch(self.url, {"pin": "012345"}).status_code, 200)

    def bind(self, action, generation):
        proof = signed_proof(self.api, self.key, action, generation)
        self.assertEqual(self.api.post("/api/pos/tablet/binding/", proof, format="json").status_code, 200)

    def proof(self, pin="012345", key=None):
        data = self.pos.post("/api/auth/pin/challenge/").data
        proof = signed_proof(self.pos, key or self.key, "staff-login", 0, data["challenge"])
        return dict(proof, pin=pin)

    def login(self, proof):
        return self.pos.post("/api/auth/pin/", proof, format="json")

    def test_password_and_switch(self):
        self.assertEqual(self.pos.post("/api/auth/token/", {"username":"owner", "password":"old-pass"}).status_code, 200)
        row = self.api.post("/api/staff/", {"role":"cook", "username":"cook", "pin":"000002"}, format="json")
        self.assertEqual(row.status_code, 201, row.data)
        self.assertFalse(User.objects.get(pk=row.data["id"]).has_usable_password())
        for pin, name in [("012345", "owner"), ("000002", "cook")]:
            proof = self.proof(pin)
            token = self.login(proof).data["access"]
            self.assertEqual(self.login(proof).status_code, 403)
            me = self.pos.get("/api/users/me/", HTTP_AUTHORIZATION="Bearer " + token)
            self.assertEqual(me.data["username"], name)
        self.api.post(f'/api/staff/{row.data["id"]}/dismiss/')
        self.assertEqual(self.login(self.proof("000002")).status_code, 401)

    def test_management(self):
        for pin in ["1234", "１２３４５６", "012345"]:
            result = self.api.post("/api/staff/", {"role":"bar", "username":"second", "pin":pin})
            self.assertEqual(result.status_code, 400, result.data)
        self.assertFalse(User.objects.filter(username="second").exists())
        other = Organization.objects.create(name="B", slug="beta", domain="beta.padacha.ru")
        with organization_context(other):
            set_pin(User.objects.create_user("other", role="bar"), "012345")
        self.api.patch(self.url, {"pin":"654321"})
        self.assertEqual(self.login(self.proof()).status_code, 401)
        self.assertEqual(self.login(self.proof("654321")).status_code, 200)
        row = self.api.get(self.url).data
        self.assertTrue(row["has_pin"])
        self.assertNotIn("pin", row)
        self.assertNotIn("digest", row)
        self.api.patch(self.url, {"pin":None}, format="json")
        self.assertEqual(self.login(self.proof("654321")).status_code, 401)

    def test_revoke_pin_sessions_only(self):
        def profile(pair):
            return self.pos.get("/api/users/me/", HTTP_AUTHORIZATION="Bearer " + pair["access"]).status_code

        self.assertTrue(self.pos.get("/api/site/").data["staff_pin_enabled"])
        password = self.pos.post("/api/auth/token/", {"username":"owner", "password":"old-pass"}).data
        old = self.login(self.proof()).data
        self.api.patch(self.url, {"pin":"654321"})
        self.assertEqual(profile(old), 401)
        self.assertEqual(profile(password), 200)
        current = self.login(self.proof("654321")).data
        self.assertEqual(profile(current), 200)
        self.bind("bind", 0)
        self.bind("revoke", 1)
        self.assertEqual(profile(current), 200)
        self.api.patch(self.url, {"pin":None}, format="json")
        self.assertEqual(profile(current), 401)
        self.assertEqual(profile(password), 200)
        self.assertFalse(self.pos.get("/api/site/").data["staff_pin_enabled"])

    def test_device_and_limit(self):
        self.bind("bind", 0)
        kitchen = ec.generate_private_key(ec.SECP256R1())
        bar = ec.generate_private_key(ec.SECP256R1())
        self.assertEqual(self.login(self.proof(key=kitchen)).status_code, 200)
        self.assertEqual(self.login(self.proof(key=bar)).status_code, 200)
        self.assertEqual(self.login(dict(self.proof(), signature="bad")).status_code, 403)
        for status in [401, 401, 401, 401, 429]:
            self.assertEqual(self.login(self.proof("999999")).status_code, status)
        self.assertEqual(self.login(self.proof()).status_code, 429)
        self.assertEqual(self.pos.post("/api/auth/token/", {"username":"owner", "password":"old-pass"}).status_code, 200)
        self.assertEqual(self.login(self.proof(key=kitchen)).status_code, 200)
        self.bind("revoke", 1)
        self.assertEqual(self.login(self.proof(key=bar)).status_code, 200)

    def test_staff_roles_on_three_unregistered_tablets(self):
        tablets = [ec.generate_private_key(ec.SECP256R1()) for _ in range(3)]
        for index, role in enumerate(["waiter", "cook", "bar", "warehouse", "admin"]):
            pin = f"00001{index}"
            result = self.api.post("/api/staff/", {"role": role, "username": role, "pin": pin}, format="json")
            self.assertEqual(result.status_code, 201, result.data)
            for key in tablets:
                access = self.login(self.proof(pin, key)).data["access"]
                me = self.pos.get("/api/users/me/", HTTP_AUTHORIZATION="Bearer " + access)
                self.assertEqual((me.data["id"], me.data["role"]), (result.data["id"], role))
            members = ShiftMember.all_objects.filter(user_id=result.data["id"])
            self.assertEqual(members.count(), 1)
            self.assertIsNotNone(members.get().work_started_at)
        self.assertEqual(self.api.patch(self.url, {"pin": "000010"}).status_code, 400)
        self.assertEqual(self.login(self.proof()).status_code, 200)

    def test_limit_across_keys_and_expiry(self):
        from datetime import timedelta
        from django.utils import timezone
        from .models import PinAttempt

        for i in range(20):
            proof = self.proof("999999", ec.generate_private_key(ec.SECP256R1()))
            self.assertEqual(self.login(proof).status_code, 429 if i == 19 else 401)
        self.assertEqual(self.login(self.proof()).status_code, 429)
        PinAttempt.all_objects.filter(organization=self.org).update(created_at=timezone.now() - timedelta(minutes=6))
        self.assertEqual(self.login(self.proof()).status_code, 200)

    def shared(self, pin, action="shared-join", member_id=0, **extra):
        token = self.pos.post("/api/auth/pin/challenge/").data["challenge"]
        proof = signed_proof(self.pos, self.key, action, member_id, token)
        return self.pos.post("/api/auth/pin/shared/", dict(proof, pin=pin, **extra), format="json")

    def shared_team(self, role="waiter"):
        from core.models import SiteSettings

        with organization_context(self.org):
            site = SiteSettings.load()
            site.plan = "hall"
            site.service_mode = "hall"
            site.workplaces = ["orders", "kitchen", "bar"]
            site.save()
            for i in range(4):
                user = User.objects.create_user(f"team{i}", role=role, first_name=f"Работник {i}")
                set_pin(user, f"54321{i}")

    def test_shared_login_close_and_admin_time(self):
        self.shared_team()
        first = self.shared("543210").data
        team = [first] + [self.shared(f"54321{i}", "shared-join-waiter").data for i in range(1, 4)]
        self.assertEqual(len({m["member_id"] for m in team}), 4)
        self.assertEqual(self.shared("543210").data["started_at"], first["started_at"])
        self.assertEqual(self.shared("012345", "shared-join-waiter").status_code, 401)
        self.assertEqual(self.shared("012345").status_code, 403)
        self.assertEqual(self.shared("543211", "shared-close", first["member_id"]).status_code, 401)
        headers = {"HTTP_AUTHORIZATION": "Bearer " + first["access"]}
        self.assertEqual(self.pos.post("/api/shifts/work/", {
            "action": "close", "member_id": first["member_id"],
        }, **headers).status_code, 403)
        report = self.api.get("/api/shifts/day/").data
        self.assertEqual(report["members_count"], 4)
        self.assertTrue(all(m["work_started_at"] and not m["work_ended_at"] for m in report["members"]))
        result = self.shared("543210", "shared-close", first["member_id"])
        self.assertEqual(result.data["state"], "closed")
        self.assertEqual(self.pos.get("/api/users/me/", **headers).status_code, 401)
        self.assertEqual(self.shared("543210").status_code, 409)
        report = self.api.get("/api/shifts/day/").data
        closed = [m for m in report["members"] if m["work_ended_at"]]
        self.assertEqual([m["id"] for m in closed], [first["member_id"]])
        self.assertEqual(closed[0]["worked_minutes"], 0)
        for peer in team[1:]:
            me = self.pos.get("/api/users/me/", HTTP_AUTHORIZATION="Bearer " + peer["access"])
            self.assertEqual(me.data["id"], peer["id"])
        self.assertEqual(self.api.post("/api/shifts/close_day/", {
            "shift_id": report["id"], "member_ids": [p["member_id"] for p in team[1:]],
        }, format="json").status_code, 200)
        for peer in team[1:]:
            self.assertEqual(self.pos.get("/api/users/me/", HTTP_AUTHORIZATION="Bearer " + peer["access"]).status_code, 401)

    def test_shared_kitchen_roles_and_transfer(self):
        from orders.models import Order
        self.shared_team("cook")
        self.assertEqual(self.shared("543210", "shared-join-bar").status_code, 401)
        self.assertFalse(ShiftMember.all_objects.filter(organization=self.org).exists())
        first = self.shared("543210").data
        self.assertEqual(self.shared("543211", "shared-join-cook").data["role"], "cook")
        with organization_context(self.org):
            order = Order.objects.create(status="open", waiter_id=first["id"])
        warning = self.shared("543210", "shared-close", first["member_id"])
        self.assertEqual(warning.status_code, 409)
        snapshot = warning.data["work_shift"]["order_snapshot"]
        self.assertEqual(self.shared("543210", "shared-close", first["member_id"],
                                     order_snapshot=snapshot).data["state"], "closed")
        order.refresh_from_db()
        self.assertEqual(order.status, "open")
