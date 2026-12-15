from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from unittest.mock import patch

from django.utils import timezone
from rest_framework.test import APITestCase

from catalog.models import Category, Modifier, ModifierGroup, Product, ProductVariant
from core.models import SiteSettings
from orders.models import Order
from users.models import User

from .models import Expense, ExpenseCategory, MonthlyTarget, PayrollPlan
from .outlook import outlook, weekday_rates


class OutlookTests(APITestCase):
    today = date(2026, 12, 15)
    month = today.replace(day=1)
    url = "/api/finance/outlook/?month=2026-12"

    def setUp(self):
        site = SiteSettings.load()
        site.plan = SiteSettings.Plan.HALL
        site.save()
        self.owner = User.objects.create_user("forecast", role=User.Role.ADMIN)
        self.client.force_authenticate(self.owner)
        product = Product.objects.create(name="Кофе", category=Category.objects.create(name="Бар"))
        self.variant = ProductVariant.objects.create(product=product, label="S", price=100)
        self.cat = ExpenseCategory.objects.create(name="Реклама", monthly_limit=150)

    def sale(self, day, cost=30, qty=1):
        order = Order.objects.create(table="1", status="paid", total=qty*100, pay_method="cash",
                                     closed_at=timezone.make_aware(datetime.combine(day, time(12))))
        return order.items.create(variant=self.variant, quantity=qty, unit_price=100, portion_cost=cost,
                                  cost_source="missing" if cost is None else "fixed")

    def test_income_projection_and_no_double_count(self):
        for i in range(1, 29):
            self.sale(self.today - timedelta(days=i))
        self.sale(self.today, qty=2)
        PayrollPlan.objects.create(period=self.month, due=self.today, estimate=400)
        Expense.objects.create(date=self.today, category=self.cat, amount=100, kind="fixed")
        Expense.objects.create(date=self.today + timedelta(days=1), category=self.cat, amount=70,
                               kind="variable", planned=True)
        data = outlook(self.month, self.today, None)
        estimate = data["projection"]
        self.assertEqual(estimate["revenue"], "3200.00")
        self.assertEqual(estimate["days"][0]["revenue"], "0.00")
        self.assertEqual(estimate["expenses"], "170.00")
        self.assertEqual(estimate["payroll"], "400.00")
        self.assertEqual(estimate["profit"], "1670.00")
        self.assertEqual(data["actual"]["profit"], "1020.00")
        self.assertEqual(data["recommendations"][0]["amount"], "20.00")

    def test_weekdays_keep_closed_days_and_ignore_preopening(self):
        days = [dict(date=(self.today-timedelta(days=i)).isoformat(), payroll="0",
                     sales="0" if i>=14 or i%7==2 else "100", revenue="0" if i%7==2 else "100")
                for i in reversed(range(28))]
        rates, n = weekday_rates(days)
        self.assertEqual(n, 14)
        self.assertEqual(rates[(self.today.weekday()-2)%7]["revenue"], D("0"))
        self.assertEqual(rates[self.today.weekday()]["revenue"], D("100"))

    def test_missing_data_does_not_invent_profit(self):
        self.sale(self.today)
        self.assertEqual(outlook(self.month, self.today, None)["projection"]["reason"], "history")
        for i in range(1, 9):
            self.sale(self.today-timedelta(days=i), cost=None)
        self.assertEqual(outlook(self.month, self.today, None)["projection"]["reason"], "payroll")
        PayrollPlan.objects.create(period=self.month, due=self.today, estimate=0)
        data = outlook(self.month, self.today, None)["projection"]
        self.assertIsNone(data["profit"])
        self.assertEqual(data["reason"], "cost")
        self.assertIsNotNone(data["revenue"])

    def test_portion_growth_ignores_different_options(self):
        self.sale(self.month-timedelta(days=1), cost=20)
        self.sale(self.today, cost=36, qty=3)
        option = Modifier.objects.create(group=ModifierGroup.objects.create(name="Добавки"), name="Шот")
        self.sale(self.today, cost=50).modifiers.create(modifier=option, name="Шот", price_delta=0)
        target = MonthlyTarget.objects.create(month=self.month, food=25)
        data = outlook(self.month, self.today, target)
        impacts = {r["kind"]: r["amount"] for r in data["recommendations"]}
        self.assertEqual(impacts, {"portion":"48.00", "food":"58.00"})

    def test_closed_month_has_no_projection_and_loss_has_amount(self):
        self.sale(self.today, cost=125)
        data = outlook(self.month, date(2027,1,1), None)
        self.assertIsNone(data["projection"])
        self.assertEqual(data["recommendations"][0]["amount"], "25.00")
        self.assertIsNone(outlook(date(2027,1,1),self.today,None)["actual"])

    def test_owner_plan_validation_and_access(self):
        self.assertEqual(self.client.post(self.url, {"food":105},format="json").status_code, 400)
        self.assertEqual(self.client.post(self.url, {"revenue":1000},format="json").status_code, 200)
        with patch("finance.outlook_views.timezone.localdate", return_value=self.today):
            response = self.client.get(self.url)
        self.assertEqual(response.data["target"]["revenue"], "1000.00")
        self.client.force_authenticate(User.objects.create_user("warehouse",role=User.Role.WAREHOUSE))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"revenue":500},format="json").status_code, 403)

    def test_missing_fixed_cost_is_a_reminder_not_a_second_expense(self):
        Expense.objects.create(category=self.cat, amount=2900, date=self.month-timedelta(days=1), kind="fixed")
        result = outlook(self.month, self.today, None)
        self.assertEqual(result["recommendations"][0]["kind"], "fixed")
        self.assertEqual(result["actual"]["expenses"], "0.00")
        Expense.objects.create(category=self.cat, amount=2900, planned=True, date=self.today)
        result = outlook(self.month, self.today, None)
        self.assertNotIn("fixed", [r["kind"] for r in result["recommendations"]])

    def test_repeated_payroll_excess_requires_two_matching_weekdays(self):
        from .outlook import weekday_gap
        rows = [dict(date="2026-12-07", revenue="1000", payroll="400")]
        self.assertIsNone(weekday_gap(rows, D("30")))
        rows.append(dict(date="2026-12-14", revenue="1000", payroll="500"))
        self.assertEqual(weekday_gap(rows, D("30")), (D("300"), "Понедельник", 2, D("45")))

    def test_price_alert_excludes_returned_portions(self):
        from payments.models import Payment
        self.sale(self.month-timedelta(days=1), cost=20)
        line = self.sale(timezone.localdate(), cost=35, qty=10)
        refund = Payment.objects.create(order=line.order, purpose="refund", status="succeeded",
                                        amount=900, provider="evotor_cloud",
                                        kassa_meta={"item_quantities": {str(line.pk): "9"}})
        Payment.objects.filter(pk=refund.pk).update(created_at=timezone.make_aware(datetime.combine(self.today, time(12))))
        Order.objects.filter(pk=line.order_id).update(closed_at=timezone.make_aware(datetime.combine(self.today, time(12))))
        result = outlook(self.month, self.today, None)
        self.assertEqual(next(r["amount"] for r in result["recommendations"] if r["kind"]=="portion"), "15.00")
