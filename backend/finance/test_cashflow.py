from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.utils import timezone
from rest_framework.test import APITestCase

from core.models import SiteSettings
from inventory.models import Receipt
from payments.models import Payment
from users.models import User

from .cashflow import BANK, CARD, CASH, ONLINE, SAFE, UNKNOWN, ledger
from .models import Expense, ExpenseCategory, MoneyMovement, PayrollPayout
from .services import report


class MoneyTests(APITestCase):
    url = "/api/finance/money/"

    def setUp(self):
        site = SiteSettings.load()
        site.plan = SiteSettings.Plan.HALL
        site.save()
        self.owner = User.objects.create_user("cashbook-owner", role=User.Role.ADMIN)
        self.client.force_authenticate(self.owner)
        self.today = timezone.localdate()

    def move(self, kind, amount, src="", dst="", expected=201, **kwargs):
        data = dict(kind=kind, amount=amount, source=src, destination=dst, date=self.today,
                    request_id=str(uuid4()))
        res = self.client.post(self.url, {**data, **kwargs}, format="json")
        self.assertEqual(res.status_code, expected, res.data)
        return res.data

    def book(self):
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200, res.data)
        totals = res.data["totals"]
        self.assertEqual(Decimal(totals["opening"]) + Decimal(totals["incoming"])
                         - Decimal(totals["outgoing"]) + Decimal(totals["adjustment"]),
                         Decimal(totals["closing"]))
        return res.data

    def balances(self):
        return {a["name"]: a["balance"] for a in self.book()["accounts"]}

    def test_automatic_sources_and_pending_settlement(self):
        for amount, method, provider, purpose, status in [
            (400, "cash", "manual", "order", "refunded"), (400, "cash", "manual", "refund", "succeeded"),
            (500, "card", "manual", "order", "succeeded"), (350, "card", "tbank", "order", "succeeded"),
            (80, "card", "manual", "order", "pending"), (200, "cash", "manual", "topup", "succeeded"),
        ]:
            Payment.objects.create(amount=amount, method=method, provider=provider, purpose=purpose, status=status)
        self.assertEqual(self.book()["totals"]["pending"], "850.00")
        self.move("settlement", 501, CARD, BANK, expected=400)
        self.move("settlement", 300, CARD, BANK)
        balances = self.balances()
        self.assertEqual(balances[CASH], "0.00")
        self.assertEqual(balances[BANK], "300.00")
        self.assertEqual(balances[CARD], "200.00")
        self.assertEqual(balances[ONLINE], "350.00")
        self.assertEqual(self.book()["totals"]["closing"], "850.00")

    def test_transfers_idempotency_reconciliation_and_cancellation(self):
        token = str(uuid4())
        self.move("deposit", 900, dst=CASH, request_id=token)
        self.move("deposit", 900, dst=CASH, request_id=token, expected=200)
        self.move("collection", 500, CASH, BANK)
        self.move("transfer", 200, CASH, SAFE)
        self.move("withdrawal", 50, SAFE)
        self.move("transfer", 30, SAFE, SAFE, expected=400)
        self.move("deposit", -100, dst=CASH, expected=400)
        self.move("transfer", 10, CASH, "Чужой", expected=400)
        item = self.move("adjustment", 130, dst=SAFE, comment="Сверка сейфа")
        data = self.book()
        self.assertEqual(data["totals"]["closing"], "830.00")
        self.assertEqual(data["totals"]["internal"], "700.00")
        self.assertEqual(data["totals"]["adjustment"], "-20.00")
        self.assertEqual(report(self.today)["profit"], "0.00")
        self.assertEqual(self.client.post(f"{self.url}{item['id']}/void/").status_code, 204)
        self.assertEqual(self.balances()[SAFE], "150.00")
        self.assertTrue(MoneyMovement.objects.get(pk=item["id"]).voided_by)

    def test_actual_payment_date_and_prior_month(self):
        prior = self.today.replace(day=1) - timedelta(days=1)
        cat = ExpenseCategory.objects.create(name="Сервис")
        Expense.objects.create(category=cat, date=prior, paid_on=self.today, amount=150, account=BANK)
        Expense.objects.create(category=cat, date=self.today, amount=100, planned=True)
        Expense.objects.create(category=cat, date=prior, amount=10)
        self.move("deposit", 500, dst=BANK, date=prior)
        payout = PayrollPayout.objects.create(user=self.owner, period=prior.replace(day=1),
                                             paid_on=self.today, amount=100, account=BANK)
        self.assertEqual(self.book()["totals"]["opening"], "490.00")
        self.assertEqual(self.balances()[UNKNOWN], "-10.00")
        self.assertEqual(self.balances()[BANK], "250.00")
        payout.delete()
        self.assertEqual(self.balances()[BANK], "350.00")
        self.assertEqual(ledger(prior, prior)["totals"]["closing"], "490.00")

    def test_supplier_payment_only_once_and_no_duplicate_cost(self):
        receipt = Receipt.objects.create(supplier="Пекарня")
        self.assertEqual(self.client.get(self.url+"suppliers/").data["bills"], [])
        data = dict(supplier="Пекарня", amount=1500, date=self.today, receipt=receipt.pk)
        bill = self.client.post(self.url+"bill/", data, format="json").data["id"]
        self.assertEqual(self.client.post(self.url+"bill/", data, format="json").status_code, 400)
        row = self.move("supplier", 1000, BANK, bill=bill)
        self.move("supplier", 501, BANK, bill=bill, expected=400)
        self.assertEqual(self.client.get(self.url+"suppliers/").data["bills"][0]["left"], "500.00")
        self.assertEqual(self.client.post(f"{self.url}bills/{bill}/cancel/").status_code, 400)
        self.assertEqual(self.book()["totals"]["outgoing"], "1000.00")
        self.assertEqual(report(self.today)["profit"], "0.00")
        self.client.post(f"{self.url}{row['id']}/void/")
        self.assertEqual(self.client.post(f"{self.url}bills/{bill}/cancel/").status_code, 204)
        self.assertEqual(self.book()["totals"]["closing"], "0.00")

    def test_owner_only_and_custom_account(self):
        self.assertEqual(self.client.post(self.url+"account/", {"name":"Банк 2"}).status_code, 201)
        self.move("deposit", 150, dst="Банк 2")
        self.assertEqual(self.balances()["Банк 2"], "150.00")
        self.client.force_authenticate(User.objects.create_user("keeper", role=User.Role.WAREHOUSE))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.get(self.url+"suppliers/").status_code, 403)
        self.assertIn("Банк 2", self.client.get(self.url+"names/").data)

    def test_payment_date_filter_and_idempotency_conflict(self):
        from orders.models import Order
        prior = self.today.replace(day=1) - timedelta(days=1)
        order = Order.objects.create(table="1", paid_at=timezone.now())
        p = Payment.objects.create(order=order, amount=600, purpose="order", method="cash", status="succeeded")
        Payment.objects.filter(pk=p.pk).update(created_at=timezone.now()-timedelta(days=self.today.day))
        self.assertEqual(ledger(prior, prior)["totals"]["incoming"], "0.00")
        self.assertEqual(self.book()["totals"]["incoming"], "600.00")
        token = str(uuid4())
        self.move("transfer", 200, CASH, BANK, request_id=token)
        self.move("transfer", 201, CASH, BANK, request_id=token, expected=400)
        result = self.client.get(self.url, {"account": BANK, "kind": "transfer"}).data
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["rows"][0]["amount"], "200.00")

    def test_payroll_uses_selected_account_and_unpay_reverses_it(self):
        body = {"account": SAFE, "user": self.owner.pk, "amount": 100}
        self.assertEqual(self.client.post("/api/finance/payroll/pay/", body, format="json").status_code, 200)
        self.assertEqual(self.balances()[SAFE], "-100.00")
        self.client.post("/api/finance/payroll/unpay/", body, format="json")
        self.assertEqual(self.balances()[SAFE], "0.00")

    def test_backdated_settlement_cannot_reuse_already_settled_receipts(self):
        old = timezone.now() - timedelta(days=2)
        p = Payment.objects.create(amount=500, method="card", purpose="order", status="succeeded")
        Payment.objects.filter(pk=p.pk).update(created_at=old)
        self.move("settlement", 500, CARD, BANK, date=self.today - timedelta(days=1))
        Payment.objects.create(amount=700, method="card", purpose="order", status="succeeded")
        self.move("settlement", 500, CARD, BANK, date=timezone.localdate(old), expected=400)
        self.assertEqual(self.balances()[BANK], "500.00")
