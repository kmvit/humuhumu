from datetime import timedelta
from uuid import uuid4

from django.utils import timezone
from rest_framework.test import APITestCase

from core.models import SiteSettings
from payments.models import Payment
from shifts.models import Shift, ShiftMember
from users.models import User

from .cashflow import BANK, ledger
from .expenses import horizon, start_rule
from .models import (Expense, ExpenseCategory, ExpenseChange, ExpectedReceipt, MoneyMovement,
                     PayrollPayout, SupplierBill)


class CalendarTests(APITestCase):
    url = "/api/finance/calendar/"

    def setUp(self):
        site = SiteSettings.load()
        site.plan = SiteSettings.Plan.HALL
        site.save()
        self.owner = User.objects.create_user("planner", role=User.Role.ADMIN)
        self.client.force_authenticate(self.owner)
        self.today = timezone.localdate()
        self.cat = ExpenseCategory.objects.create(name="Обслуживание")
        MoneyMovement.objects.create(date=self.today, destination=BANK, amount=500, kind="deposit",
                                     request_id=uuid4(), actor="Тест")

    def plan(self, days=7):
        response = self.client.get(self.url, {"days": days})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def post(self, path="", **kwargs):
        return self.client.post(self.url + path, kwargs, format="json")

    def test_shortfall_then_recovery_and_switching_scenarios(self):
        tomorrow = self.today + timedelta(days=1)
        Expense.objects.create(date=tomorrow, amount="850.45", category=self.cat, planned=True)
        Payment.objects.create(amount=600, purpose="order", status="succeeded", method="card")
        receipt = self.post(title="Перевод", amount=400, date=tomorrow + timedelta(days=1))
        self.assertEqual(receipt.status_code, 201)
        data = self.plan()
        self.assertEqual(data["opening"], "500.00")
        self.assertEqual(data["pending"], "600.00")
        self.assertEqual(data["balance"]["first_gap"], tomorrow.isoformat())
        self.assertEqual(data["balance"]["shortfall"], "350.45")
        self.assertEqual(data["balance"]["closing"], "49.55")
        self.assertEqual(data["conservative"]["closing"], "-350.45")
        self.assertEqual(self.client.delete(self.url + str(receipt.data["id"]) + "/").status_code, 204)
        self.assertEqual(self.plan()["balance"]["closing"], "-350.45")
        self.assertEqual(ledger(self.today, self.today)["totals"]["available"], "500.00")

    def test_overdue_partial_and_undated_debts(self):
        yesterday = self.today - timedelta(days=1)
        bill = SupplierBill.objects.create(date=yesterday, due=yesterday, supplier="Ферма", amount=800)
        MoneyMovement.objects.create(date=yesterday, source=BANK, amount=200, kind="supplier",
                                     request_id=uuid4(), actor="Тест", bill=bill)
        other = SupplierBill.objects.create(date=yesterday, supplier="Сыр", amount=1000)
        ExpectedReceipt.objects.create(date=yesterday, amount=700, title="Задержано")
        data = self.plan()
        self.assertEqual(data["opening"], "300.00")
        self.assertEqual(data["days"][0]["outgoing"], "600.00")
        self.assertTrue(data["days"][0]["events"][0]["overdue"])
        self.assertEqual(data["late_income"][0]["title"], "Задержано")
        self.assertEqual(data["undated"][0]["id"], other.pk)
        self.assertEqual(data["undated_total"], "1000.00")
        self.assertEqual(data["overdue_total"], "600.00")
        self.assertEqual(data["balance"]["closing"], "-300.00")
        self.assertEqual(self.post("deadline/", kind="supplier", id=other.pk, date=self.today).status_code, 204)
        self.assertEqual(self.plan()["outgoing"], "1600.00")

    def test_repeats_beyond_generated_horizon_do_not_write_or_duplicate(self):
        item = Expense.objects.create(date=self.today, amount=100, category=self.cat, planned=True)
        start_rule(item, "week")
        count = Expense.objects.count()
        data = self.plan(90)
        self.assertEqual(data["outgoing"], "1300.00")
        self.assertEqual(Expense.objects.count(), count)
        self.assertFalse(Expense.objects.filter(date__gt=horizon(self.today)).exists())
        self.assertEqual(self.post("deadline/", kind="expense", id=item.pk,
                                   date=self.today+timedelta(days=2)).status_code, 204)
        self.assertEqual(self.plan()["days"][2]["outgoing"], "100.00")
        self.assertTrue(ExpenseChange.objects.filter(expense_id=item.pk, action="update").exists())
        self.client.patch(f"/api/finance/expenses/{item.pk}/", {"planned":False,"account":BANK}, format="json")
        self.assertEqual(self.plan()["opening"], "400.00")
        self.assertEqual(self.plan()["outgoing"], "0.00")
        self.assertEqual(self.post("deadline/", kind="expense", id=item.pk, date=self.today).status_code, 404)

    def test_payroll_considers_actual_payouts_and_estimate(self):
        shift = Shift.objects.create(date=self.today, daily_rate=1000, bonus_percent=0)
        ShiftMember.objects.create(shift=shift, user=self.owner, role="warehouse")
        period = self.today.replace(day=1)
        self.assertEqual(self.plan()["undated"][0]["amount"], "1000.00")
        self.assertEqual(self.post("deadline/", kind="payroll", period=period, date=self.today,
                                   estimate="1300").status_code, 204)
        PayrollPayout.objects.create(user=self.owner, amount=200, account=BANK, period=period, paid_on=self.today)
        data = self.plan()
        self.assertEqual(data["outgoing"], "1100.00")
        self.assertEqual(data["days"][0]["events"][0]["accrued_due"], "800.00")
        self.assertEqual(data["balance"]["closing"], "-800.00")

    def test_permissions_and_invalid_input(self):
        self.assertEqual(self.post(date=self.today, amount=-1, title="Test").status_code, 400)
        self.assertEqual(self.client.get(self.url+"?days=99999").status_code, 400)
        self.client.force_authenticate(User.objects.create_user("keeper", role=User.Role.WAREHOUSE))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.post(title="Test", date=self.today, amount=500).status_code, 403)

    def test_forecast_scopes_dates_and_cancellations(self):
        later = self.today + timedelta(days=7)
        bill = SupplierBill.objects.create(supplier="Кофе", date=self.today, due=later, amount=250)
        payment = MoneyMovement.objects.create(date=self.today, amount=250, source=BANK, kind="supplier",
                                               request_id=uuid4(), bill=bill, actor="Тест")
        self.assertEqual(self.plan(30)["outgoing"], "0.00")
        self.client.post(f"/api/finance/money/{payment.pk}/void/")
        self.assertEqual(self.plan()["outgoing"], "0.00")
        self.assertEqual(self.plan(30)["outgoing"], "250.00")
        self.assertEqual(self.post("deadline/", kind="supplier", id=bill.pk, date=None).status_code, 204)
        self.assertEqual(self.plan()["undated_total"], "250.00")
        self.assertEqual(self.plan(30)["outgoing"], "0.00")
