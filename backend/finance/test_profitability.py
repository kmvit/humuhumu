from datetime import timedelta
from decimal import Decimal as D
from uuid import uuid4

from django.utils import timezone
from rest_framework.test import APITestCase

from catalog.models import Category, Product, ProductVariant
from core.models import SiteSettings
from orders.models import Order, OrderFulfillment
from payments.models import Payment
from shifts.models import Shift, ShiftMember
from users.models import User

from .models import Expense, ExpenseCategory
from .profitability import classify
from .services import range_report


class ProfitabilityTests(APITestCase):
    url = "/api/finance/payroll/overview/?period=today&analysis=1"

    def setUp(self):
        site = SiteSettings.load()
        site.plan = SiteSettings.Plan.HALL
        site.save()
        self.today = timezone.localdate()
        self.owner = User.objects.create_user("owner", role=User.Role.ADMIN)
        self.client.force_authenticate(self.owner)
        cat = Category.objects.create(name="Напитки", station="bar")
        self.coffee = Product.objects.create(category=cat, name="Кофе")
        self.tea = Product.objects.create(category=cat, name="Чай")
        self.small = ProductVariant.objects.create(product=self.coffee, label="S", price=200)
        self.big = ProductVariant.objects.create(product=self.coffee, label="L", price=300)
        self.green = ProductVariant.objects.create(product=self.tea, price=150)

    def sale(self, lines, bonus=0, delivery=0):
        order = Order.objects.create(table="1", status="paid", paid_at=timezone.now(),
                                     closed_at=timezone.now(), bonus_spent=bonus,
                                     total=sum(v.price * qty for v, qty, _ in lines) + delivery)
        for variant, qty, cost in lines:
            order.items.create(variant=variant, unit_price=variant.price, quantity=qty,
                               portion_cost=cost, cost_source="fixed" if cost is not None else "missing",
                               stock_written_off_at=timezone.now())
        if delivery:
            OrderFulfillment.objects.create(order=order, method="delivery", delivery_fee=delivery,
                                            contact_phone="100", delivery_address="Тестовая, 1", promised_at=timezone.now(), checkout_id=uuid4())
        return order

    def stats(self):
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["current"]

    def test_cost_ratios_bonus_rounding_and_profit(self):
        self.sale([(self.small, 2, 40), (self.big, 1, 80), (self.green, 2, 20)], bonus=100)
        shift = Shift.objects.create(date=self.today, daily_rate=90, bonus_percent=0)
        ShiftMember.objects.create(shift=shift, user=self.owner, role="warehouse")
        category = ExpenseCategory.objects.create(name="Офис")
        Expense.objects.create(category=category, kind="fixed", date=self.today, amount=260)
        Expense.objects.create(category=category, kind="variable", date=self.today, amount=70)
        r = self.stats()
        self.assertEqual(r["ratios"]["food"], 22.2)
        self.assertEqual(r["ratios"]["labor"], 10)
        self.assertEqual(r["ratios"]["prime"], 32.2)
        self.assertEqual(r["economics"]["break_even"], "500.00")
        menu = r["menu"]
        self.assertEqual(menu["categories"][0]["contribution"], "700.00")
        self.assertEqual(menu["dishes"][0]["qty"], 3)
        self.assertEqual(menu["dishes"][0]["contribution"], "470.00")
        self.assertEqual(len(menu["dishes"][0]["variants"]), 2)
        self.assertEqual(sum(D(d["revenue"]) for d in menu["dishes"]), D(r["revenue"]))

    def test_delivery_fee_separate_and_partial_refund_only_on_affected_line(self):
        order = self.sale([(self.small, 2, 50), (self.green, 1, 30)], delivery=99)
        line = order.items.get(variant=self.small)
        Payment.objects.create(order=order, purpose="refund", status="succeeded", provider="evotor_cloud",
                               amount=200, kassa_meta={"item_quantities": {str(line.pk): "1"}})
        r = self.stats()
        menu = r["menu"]
        self.assertEqual(menu["delivery_fees"], "99.00")
        self.assertEqual(menu["channels"][0]["contribution"], "369.00")
        self.assertEqual(menu["dishes"][0]["refunds"], "200.00")
        self.assertEqual(menu["dishes"][0]["cogs"], "50.00")
        self.assertEqual(menu["dishes"][1]["refunds"], "0.00")
        self.assertEqual(menu["unallocated"], "0.00")

    def test_later_refund_does_not_duplicate_cost(self):
        order = self.sale([(self.small, 1, 50)], bonus=25)
        earlier = timezone.now() - timedelta(days=1)
        Order.objects.filter(pk=order.pk).update(closed_at=earlier, status="refunded")
        Payment.objects.create(order=order, purpose="refund", status="succeeded", amount=175)
        r = self.stats()
        self.assertEqual(r["menu"]["dishes"][0]["contribution"], "-175.00")
        self.assertEqual(r["menu"]["dishes"][0]["qty"], 0)
        self.assertIsNone(r["ratios"]["food"])
        self.assertEqual(range_report(self.today,self.today)["cogs"], "0.00")

    def test_no_cost_does_not_create_fake_margin(self):
        self.sale([(self.small, 2, None), (self.green, 1, 20)])
        r = self.stats()
        self.assertIsNone(r["ratios"]["prime"])
        self.assertIsNone(r["menu"]["categories"][0]["contribution"])
        self.assertNotIn("contribution", r["menu"]["dishes"][0]["abc"])
        self.assertEqual(r["menu"]["dishes"][0]["abc"]["revenue"]["grade"], "A")

    def test_abc_ties_and_negative_values(self):
        rows = [{"qty": value} for value in [80, 15, 3, 2, 0, -1]]
        classify(rows, "qty")
        self.assertEqual([row["abc"]["qty"]["grade"] for row in rows[:4]], ["A","B","C","C"])
        self.assertNotIn("abc", rows[-1])
        tied = [{"qty": 1} for _ in range(10)]
        classify(tied, "qty")
        self.assertTrue(all(r["abc"]["qty"]["grade"] == "A" for r in tied))

    def test_empty_and_role(self):
        self.assertEqual(self.stats()["menu"]["dishes"], [])
        self.client.force_authenticate(User.objects.create_user("staff", role=User.Role.WAREHOUSE))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_variants_and_channels_reconcile_to_kopeck_after_discounts(self):
        self.sale([(self.small, 1, D("0.005")), (self.big, 1, D("0.005")),
                   (self.green, 1, D("0.005"))], bonus=D("0.01"))
        self.sale([(self.green, 1, D("0.006"))], delivery=99)
        r = self.stats()
        for key in ("dishes", "channels", "categories"):
            rows = r["menu"][key]
            self.assertEqual(sum(D(row["cogs"]) for row in rows), D(r["cogs"]))
            self.assertEqual(sum(D(row["bonuses"]) for row in rows), D("0.01"))
            self.assertEqual(sum(D(row["revenue"]) for row in rows),
                             D(r["revenue"]) - (0 if key == "channels" else 99))
        for dish in r["menu"]["dishes"]:
            self.assertEqual(sum(D(v["cogs"]) for v in dish["variants"]), D(dish["cogs"]))

    def test_return_without_stock_recovery_is_a_loss(self):
        order = self.sale([(self.small, 1, 70), (self.big, 1, 90)], bonus=20)
        Order.objects.filter(pk=order.pk).update(status=Order.Status.REFUNDED)
        Payment.objects.create(order=order, purpose="refund", status="succeeded", amount=480)
        r = self.stats()
        dish = r["menu"]["dishes"][0]
        self.assertEqual(dish["revenue"], "0.00")
        self.assertEqual(dish["contribution"], "-160.00")
        self.assertIsNone(dish["margin"])
        order.items.update(stock_written_off_at=None)
        self.assertEqual(self.stats()["menu"]["dishes"][0]["contribution"], "0.00")

    def test_unclassified_costs_block_break_even(self):
        self.sale([(self.small, 1, 40)])
        category = ExpenseCategory.objects.create(name="Разовое")
        Expense.objects.create(category=category, date=self.today, amount=30)
        self.assertIsNone(self.stats()["economics"]["break_even"])

    def test_refund_before_handoff_and_cost_reversal_by_day(self):
        from payments.services import refund_order
        order = self.sale([(self.small, 2, 50)])
        order.closed_at = None
        order.status = "open"
        order.payment_timing = "before"
        order.save()
        Payment.objects.create(order=order, purpose="order", provider="manual", method="cash",
                               status="succeeded", amount=400)
        refund_order(order, return_to_stock=True)
        self.assertEqual(self.stats()["revenue"], "0.00")
        earlier = timezone.now() - timedelta(days=1)
        Order.objects.filter(pk=order.pk).update(paid_at=earlier)
        prior = timezone.localdate(earlier)
        sale = range_report(prior, prior)
        self.assertEqual((sale["revenue"], sale["cogs"]), ("400.00", "100.00"))
        after = self.stats()
        self.assertEqual((after["refunds"], after["cogs"]), ("400.00", "-100.00"))
        self.assertEqual(after["menu"]["dishes"][0]["contribution"], "-300.00")
        period = range_report(prior, self.today, detailed=True)
        self.assertEqual(period["profit"], "0.00")
        self.assertEqual([r["profit"] for r in period["days"]], ["300.00", "-300.00"])

    def test_later_partial_refund_does_not_rewrite_sale(self):
        order = self.sale([(self.small, 2, 50)])
        earlier = timezone.now() - timedelta(days=1)
        Order.objects.filter(pk=order.pk).update(closed_at=earlier, paid_at=earlier)
        Payment.objects.create(order=order, purpose="refund", status="succeeded", provider="evotor_cloud",
                               amount=200, kassa_meta={"item_quantities": {str(order.items.get().pk): "1"}})
        prior = timezone.localdate(earlier)
        self.assertEqual(range_report(prior, prior)["cogs"], "100.00")
        self.assertEqual(self.stats()["cogs"], "-50.00")
        self.assertEqual(range_report(prior, self.today)["cogs"], "50.00")

    def test_pending_refund_uses_confirmation_day(self):
        from .cashflow import ledger
        order = self.sale([(self.small, 1, 50)])
        payment = Payment.objects.create(order=order, purpose="refund", status="succeeded", provider="aqsi",
                                         amount=200, method="cash", kassa_meta={"stage":"receipt"})
        Payment.objects.filter(pk=payment.pk).update(created_at=timezone.now()-timedelta(days=1))
        self.assertEqual(range_report(self.today, self.today, detailed=True)["refunds"], "200.00")
        self.assertEqual(ledger(self.today,self.today)["totals"]["outgoing"], "200.00")
