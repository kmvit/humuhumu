from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from core.models import Organization

from orders.models import Order
from users.models import User
from .models import Shift, ShiftMember
from .services import add_member


class ShiftLoginTests(APITestCase):
    def setUp(self):
        self.boss = User.objects.create_user("boss", password="demo12345", role="admin")
        self.staff = User.objects.create_user("bar", password="demo12345", role="bar")

    def login(self, user):
        response = self.client.post("/api/auth/token/", {"username": user.username, "password": "demo12345"})
        self.assertEqual(response.status_code, 200, response.data)
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + response.data["access"])
        return response.data

    def test_password_start_personal_close_and_refresh(self):
        now = timezone.now()
        with patch("shifts.work.timezone.now", return_value=now):
            tokens = self.login(self.staff)
        member = ShiftMember.objects.get()
        self.assertEqual(member.work_started_at, now)
        self.login(self.staff)
        self.assertEqual(ShiftMember.objects.get().work_started_at, now)
        result = self.client.post("/api/shifts/work/", {"action": "close", "member_id": member.pk})
        self.assertEqual(result.data["state"], "closed")
        self.login(self.staff)
        self.assertEqual(self.client.get("/api/shifts/work/").data["state"], "closed")
        with patch("shifts.work.timezone.now", return_value=now + timedelta(days=1)):
            self.assertEqual(self.client.post("/api/auth/token/refresh/", {"refresh": tokens["refresh"]}).status_code, 200)
            self.assertEqual(ShiftMember.objects.count(), 1)
            self.login(self.staff)
            self.assertEqual(ShiftMember.objects.count(), 2)

    def test_group_close(self):
        self.login(self.staff)
        first = ShiftMember.objects.get()
        order = Order.objects.create(status="open", waiter=self.staff)
        url = "/api/shifts/close_day/"
        data = {"shift_id": first.shift_id, "member_ids": [first.pk]}
        self.assertEqual(self.client.post(url, data, format="json").status_code, 403)
        self.login(self.boss)
        self.assertEqual(self.client.post(url, data, format="json").status_code, 409)
        data["member_ids"].append(ShiftMember.objects.get(user=self.boss).pk)
        self.assertEqual(self.client.post(url, data, format="json").status_code, 200)
        closed = Shift.objects.get().closed_at
        self.assertIsNotNone(closed)
        self.assertEqual(ShiftMember.objects.filter(work_ended_at=closed).count(), 2)
        self.assertEqual(self.client.post(url, data, format="json").status_code, 200)
        self.assertEqual(Shift.objects.get().closed_at, closed)
        self.assertEqual(Order.objects.get(pk=order.pk).status, "open")
        other = User.objects.create_user("extra", password="demo12345", role="cook")
        self.login(other)
        self.assertEqual(ShiftMember.objects.count(), 2)

    def test_scheduled_overnight(self):
        _, member = add_member(self.staff, timezone.localdate(), by=self.boss, role="waiter", is_senior=True)
        self.login(self.staff)
        with patch("shifts.work.timezone.now", return_value=timezone.now() + timedelta(days=1)):
            self.login(self.staff)
        saved = ShiftMember.objects.get()
        self.assertEqual(saved.pk, member.pk)
        self.assertEqual(saved.role, "waiter")
        self.assertTrue(saved.is_senior)
        self.assertIsNotNone(saved.work_started_at)

    def test_duration_across_midnight_and_early_departure(self):
        self.login(self.staff)
        self.login(self.boss)
        first = ShiftMember.objects.get(user=self.staff)
        start = timezone.localtime().replace(hour=22, minute=0, second=0, microsecond=0)
        first.work_started_at = start
        first.save(update_fields=["work_started_at"])
        self.login(self.staff)
        with patch("shifts.work.timezone.now", return_value=start + timedelta(minutes=301)):
            result = self.client.post("/api/shifts/work/", {"action": "close", "member_id": first.pk})
            self.assertEqual(result.data["worked_minutes"], 301)
        self.login(self.boss)
        remaining = ShiftMember.objects.get(user=self.boss)
        with patch("shifts.work.timezone.now", return_value=start + timedelta(hours=8)):
            result = self.client.post("/api/shifts/close_day/", {
                "shift_id": first.shift_id, "member_ids": [remaining.pk],
            }, format="json")
        self.assertEqual(result.status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.worked_minutes, 301)
        self.assertEqual(next(row for row in result.data["members"] if row["id"] == first.pk)["worked_minutes"], 301)

    def test_guest_and_failed_login(self):
        guest = User.objects.create_user("guest", password="demo12345", role="client")
        self.login(guest)
        self.assertEqual(self.client.post("/api/auth/token/", {"username":"bar", "password":"wrong"}).status_code, 401)
        self.assertFalse(Shift.objects.exists())

@override_settings(ALLOWED_HOSTS=["*"])
class SimultaneousLoginTests(TransactionTestCase):
    def test_two_terminals_start_one_shift(self):
        org = Organization.objects.create(name="Cafe", slug="parallel", domain="parallel.padacha.ru")
        user = User.objects.create_user("worker", password="demo12345", role="waiter", organization=org)
        barrier = Barrier(2)

        def login():
            try:
                api = APIClient(HTTP_HOST=org.domain)
                barrier.wait(timeout=10)
                return api.post("/api/auth/token/", {"username":"worker", "password":"demo12345"}).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(login) for _ in range(2)]
            self.assertEqual([job.result() for job in jobs], [200, 200])
        member = ShiftMember.all_objects.get(organization=org, user=user)
        self.assertIsNotNone(member.work_started_at)
