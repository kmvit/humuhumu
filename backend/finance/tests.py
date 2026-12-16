from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from core.models import SiteSettings
from orders.models import Order, Table
from shifts.models import ShiftSettings
from users.models import User

from .models import Expense, ExpenseCategory, PayrollPayout


class PayrollStatementTests(APITestCase):
    """Ведомость: начисления берутся из смен, выплаты копятся отдельно."""

    def setUp(self):
        # тесты писались до тарифов и проверяют функционал «Максимума»
        site = SiteSettings.load()
        site.plan = SiteSettings.Plan.HALL
        site.save()
        self.cook = User.objects.create_user(
            username="cook", password="demo12345", role=User.Role.COOK, first_name="Повар"
        )
        self.waiter = User.objects.create_user(
            username="waiter", password="demo12345", role=User.Role.WAITER
        )
        self.manager = User.objects.create_user(
            username="manager", password="demo12345", role=User.Role.WAREHOUSE
        )
        penalty, _ = Table.objects.get_or_create(name="Штраф")
        cfg = ShiftSettings.load()
        cfg.daily_rate = Decimal("2000")
        cfg.bonus_percent = Decimal("10")
        cfg.penalty_table = penalty
        cfg.save()
        self.today = timezone.localdate()
        self.month = self.today.strftime("%Y-%m")

    def auth(self, user):
        # Выбираем участника теста без автоматического изменения состава для расчёта выплат.
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def sale(self, total, table="1"):
        Order.objects.create(
            table=table, status=Order.Status.PAID,
            closed_at=timezone.now(), total=Decimal(total),
        )

    def put_in_shift(self, *users):
        self.auth(self.manager)
        for u in users:
            self.client.post("/api/shifts/add_member/", {"user": u.id}, format="json")

    def statement(self):
        return self.client.get(f"/api/finance/payroll/?month={self.month}").data

    # ——— начисления ———

    def test_accrued_matches_shift_formula(self):
        """Двое в смене, выручка 10 000, бонус 10% → по 2 000 + 500 каждому."""
        self.sale("10000")
        self.put_in_shift(self.cook, self.waiter)
        data = self.statement()

        self.assertEqual(len(data["rows"]), 2)
        for row in data["rows"]:
            self.assertEqual(row["accrued"], "2500.00")
            self.assertEqual(row["paid"], "0.00")
            self.assertEqual(row["left"], "2500.00")
            self.assertFalse(row["settled"])
        # ФОТ за месяц — то, чего не видно в «Сменах»
        self.assertEqual(data["totals"]["accrued"], "5000.00")
        self.assertEqual(data["totals"]["left"], "5000.00")
        self.assertEqual(data["totals"]["people"], 2)

    def test_empty_month_is_zero_not_error(self):
        self.auth(self.manager)
        data = self.statement()
        self.assertEqual(data["rows"], [])
        self.assertEqual(data["totals"]["accrued"], "0.00")

    # ——— выплаты ———

    def test_partial_payment_leaves_remainder(self):
        """Аванс и окончательный расчёт — две записи, остаток считается."""
        self.sale("10000")
        self.put_in_shift(self.cook)
        self.client.post(
            "/api/finance/payroll/pay/",
            {"user": self.cook.id, "amount": "1000", "month": self.month},
            format="json",
        )
        row = self.statement()["rows"][0]
        self.assertEqual(row["accrued"], "3000.00")
        self.assertEqual(row["paid"], "1000.00")
        self.assertEqual(row["left"], "2000.00")
        self.assertFalse(row["settled"])

        self.client.post(
            "/api/finance/payroll/pay/",
            {"user": self.cook.id, "amount": "2000", "month": self.month},
            format="json",
        )
        row = self.statement()["rows"][0]
        self.assertEqual(row["paid"], "3000.00")
        self.assertEqual(row["left"], "0.00")
        self.assertTrue(row["settled"])
        self.assertEqual(PayrollPayout.objects.count(), 2)

    def test_unpay_rolls_back_last_payment(self):
        self.sale("10000")
        self.put_in_shift(self.cook)
        for amount in ("1000", "500"):
            self.client.post(
                "/api/finance/payroll/pay/",
                {"user": self.cook.id, "amount": amount, "month": self.month},
                format="json",
            )
        self.client.post(
            "/api/finance/payroll/unpay/",
            {"user": self.cook.id, "month": self.month},
            format="json",
        )
        self.assertEqual(PayrollPayout.objects.count(), 1)
        self.assertEqual(self.statement()["rows"][0]["paid"], "1000.00")

    def test_zero_amount_rejected(self):
        self.auth(self.manager)
        res = self.client.post(
            "/api/finance/payroll/pay/",
            {"user": self.cook.id, "amount": "0", "month": self.month},
            format="json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(PayrollPayout.objects.count(), 0)

    # ——— права ———

    def test_worker_has_no_access_to_section(self):
        """«Финансы» — управленческий раздел: работника не пускаем вовсе."""
        self.sale("10000")
        self.put_in_shift(self.cook, self.waiter)
        self.auth(self.cook)
        self.assertEqual(
            self.client.get(f"/api/finance/payroll/?month={self.month}").status_code, 403
        )

    def test_worker_cannot_mark_payment(self):
        self.put_in_shift(self.cook)
        self.auth(self.cook)
        res = self.client.post(
            "/api/finance/payroll/pay/",
            {"user": self.cook.id, "amount": "100", "month": self.month},
            format="json",
        )
        self.assertEqual(res.status_code, 403)

    def test_worker_cannot_read_days(self):
        self.put_in_shift(self.cook, self.waiter)
        self.auth(self.cook)
        res = self.client.get(
            f"/api/finance/payroll/days/?user={self.waiter.id}&month={self.month}"
        )
        self.assertEqual(res.status_code, 403)

    # ——— расшифровка ———

    def test_days_breakdown_explains_the_sum(self):
        self.sale("10000")
        self.put_in_shift(self.cook)
        res = self.client.get(
            f"/api/finance/payroll/days/?user={self.cook.id}&month={self.month}"
        )
        days = res.data["days"]
        self.assertEqual(len(days), 1)
        self.assertEqual(days[0]["daily_rate"], "2000.00")
        self.assertEqual(days[0]["bonus_share"], "1000.00")
        self.assertEqual(days[0]["payout"], "3000.00")


class ExpenseTests(APITestCase):
    """Прочие расходы: аренда и всё, что не зарплата и не закуп."""

    def setUp(self):
        # тесты писались до тарифов и проверяют функционал «Максимума»
        site = SiteSettings.load()
        site.plan = SiteSettings.Plan.HALL
        site.save()
        self.manager = User.objects.create_user(
            username="manager", password="demo12345", role=User.Role.WAREHOUSE
        )
        self.cook = User.objects.create_user(
            username="cook", password="demo12345", role=User.Role.COOK
        )
        self.today = timezone.localdate()
        self.month = self.today.strftime("%Y-%m")
        # «Аренда» уже засеяна миграцией стартовых статей — берём её
        self.rent, _ = ExpenseCategory.objects.get_or_create(
            name="Аренда", defaults={"sort_order": 10}
        )
        self.utils, _ = ExpenseCategory.objects.get_or_create(
            name="Коммуналка", defaults={"sort_order": 20}
        )

    def auth(self, user):
        res = self.client.post(
            "/api/auth/token/",
            {"username": user.username, "password": "demo12345"},
            format="json",
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}")

    def add(self, category, amount, comment=""):
        return self.client.post(
            "/api/finance/expenses/",
            {
                "date": self.today.isoformat(),
                "category": category.id,
                "amount": amount,
                "comment": comment,
            },
            format="json",
        )

    def test_month_total_and_breakdown_by_category(self):
        self.auth(self.manager)
        self.add(self.rent, "80000", "август")
        self.add(self.utils, "12000")
        self.add(self.utils, "3000")

        data = self.client.get(f"/api/finance/expenses/?month={self.month}").data
        self.assertEqual(data["total"], "95000.00")
        self.assertEqual(len(data["rows"]), 3)
        by_cat = {c["name"]: c["total"] for c in data["by_category"]}
        self.assertEqual(by_cat["Аренда"], "80000.00")
        self.assertEqual(by_cat["Коммуналка"], "15000.00")

    def test_other_month_is_not_counted(self):
        self.auth(self.manager)
        self.add(self.rent, "80000")
        other = (self.today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        data = self.client.get(f"/api/finance/expenses/?month={other}").data
        self.assertEqual(data["total"], "0.00")
        self.assertEqual(data["rows"], [])

    def test_zero_amount_rejected(self):
        self.auth(self.manager)
        res = self.add(self.rent, "0")
        self.assertEqual(res.status_code, 400)

    def test_expense_can_be_deleted(self):
        self.auth(self.manager)
        created = self.add(self.rent, "5000").data
        res = self.client.delete(f"/api/finance/expenses/{created['id']}/")
        self.assertEqual(res.status_code, 204)
        self.assertEqual(Expense.objects.count(), 0)

    def test_worker_has_no_access(self):
        self.auth(self.cook)
        self.assertEqual(
            self.client.get(f"/api/finance/expenses/?month={self.month}").status_code, 403
        )
        self.assertEqual(self.add(self.rent, "1000").status_code, 403)


    def test_planned_is_excluded_until_payment_and_audit_survives_delete(self):
        from .services import report

        self.auth(self.manager)
        url = "/api/finance/expenses/"
        response = self.client.post(url, dict(date=self.today, category=self.rent.pk, amount="950.75",
                                               planned=True, kind="fixed", account="Банк",
                                               counterparty="Арендодатель"), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(report(self.today)["expenses"], "0.00")
        data = self.client.get(url).data
        self.assertEqual(data["planned_total"], "950.75")
        self.assertEqual(data["upcoming"][0]["id"], response.data["id"])
        detail = f"{url}{response.data['id']}/"
        self.assertEqual(self.client.patch(detail, {"planned": False}, format="json").status_code, 200)
        self.assertEqual(report(self.today)["expenses"], "950.75")
        self.client.patch(detail, {"amount": "1200"}, format="json")
        self.assertEqual(report(self.today)["expenses"], "1200.00")
        self.client.delete(detail)
        history = self.client.get(url + "history/").data["rows"]
        self.assertEqual([row["action"] for row in history], ["delete", "update", "update", "create"])
        self.assertEqual(history[1]["before"]["amount"], "950.75")
        self.assertEqual(history[0]["before"]["counterparty"], "Арендодатель")

    def test_recurrence_is_idempotent_and_stop_preserves_existing(self):
        from .tasks import schedule_expenses
        from .models import ExpenseRule
        from .expenses import generate

        self.auth(self.manager)
        url = "/api/finance/expenses/"
        data = self.client.post(url, dict(date=self.today, category=self.rent.pk, amount="900",
                                          repeat="month", kind="fixed"), format="json").data
        self.assertEqual(Expense.objects.count(), 2)
        generated = Expense.objects.get(planned=True)
        self.assertEqual(generated.kind, "fixed")
        self.assertEqual(schedule_expenses(), 0)
        self.client.delete(f"{url}{generated.pk}/")
        self.assertEqual(schedule_expenses(), 0)
        rule = ExpenseRule.objects.get()
        self.assertEqual(generate(rule.pk, rule.next_date), 1)
        self.assertEqual(self.client.post(f"{url}rules/{data['rule']}/stop/").status_code, 204)
        self.assertEqual(generate(rule.pk, self.today + timedelta(days=500)), 0)
        self.assertEqual(Expense.objects.count(), 2)

    def test_short_month_does_not_move_original_day(self):
        from datetime import date
        from .expenses import following
        jan = date(2024, 1, 31)
        feb = following(jan, jan, "month")
        self.assertEqual(feb, date(2024, 2, 29))
        self.assertEqual(following(jan, feb, "month"), date(2024, 3, 31))
        self.assertEqual(following(feb, feb, "year"), date(2025, 2, 28))
        self.assertEqual(following(jan, jan, "week"), date(2024, 2, 7))

    def test_document_is_private_and_validated(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.auth(self.manager)
        url = "/api/finance/expenses/"
        body = dict(date=self.today, category=self.rent.pk, amount=100)
        bad = self.client.post(url, dict(body, document=SimpleUploadedFile("x.pdf", b"invalid")))
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(Expense.objects.exists())
        incomplete = self.client.post(url, dict(body, planned="true", has_upload="true"))
        self.assertEqual(incomplete.status_code, 400)
        self.assertFalse(Expense.objects.exists())
        content = b"%PDF-1.4\n%%EOF"
        created = self.client.post(url, dict(body, planned="true", has_upload="true",
                                             document=SimpleUploadedFile("bill.pdf", content)))
        self.assertEqual(created.status_code, 201, created.data)
        self.assertTrue(created.data["planned"])
        detail = f"{url}{created.data['id']}/"
        self.assertEqual(self.client.get(url).data["rows"][0]["document_name"], "bill.pdf")
        self.assertEqual(self.client.get(detail + "document/").content, content)
        self.auth(self.cook)
        self.assertEqual(self.client.get(detail + "document/").status_code, 403)
        self.assertEqual(self.client.get(url + "history/").status_code, 403)
        self.auth(self.manager)
        self.client.patch(detail, {"remove_document": True}, format="json")
        self.assertEqual(self.client.get(detail + "document/").status_code, 404)

    def test_category_tree_budget_and_archive(self):
        self.auth(self.manager)
        url = "/api/finance/expense-categories/"
        sub = self.client.post(url, dict(name="Отопление", parent=self.utils.pk, monthly_limit="4500"), format="json")
        self.assertEqual(sub.status_code, 201, sub.data)
        self.assertEqual(sub.data["monthly_limit"], "4500.00")
        self.assertEqual(self.client.post(url, dict(name="Дубль", parent=sub.data["id"])).status_code, 400)
        self.assertEqual(self.client.post(url, dict(name="Отопление")).status_code, 400)
        self.assertEqual(self.client.patch(f"{url}{self.utils.pk}/", dict(parent=sub.data["id"])).status_code, 400)
        self.assertEqual(self.client.patch(f"{url}{sub.data['id']}/", {"is_active": False}, format="json").status_code, 200)
        self.assertEqual(self.client.post("/api/finance/expenses/", dict(
            date=self.today, category=sub.data["id"], amount=100)).status_code, 400)


class ProfitReportTests(APITestCase):
    """Отчёт о прибыли: выручка − себестоимость − ФОТ − прочие расходы."""

    def setUp(self):
        # тесты писались до тарифов и проверяют функционал «Максимума»
        site = SiteSettings.load()
        site.plan = SiteSettings.Plan.HALL
        site.save()
        from catalog.models import Category, Product, ProductVariant
        from inventory.models import (
            Receipt,
            ReceiptItem,
            RecipeItem,
            StockCategory,
            StockItem,
        )

        self.manager = User.objects.create_user(
            username="manager", password="demo12345", role=User.Role.WAREHOUSE
        )
        self.today = timezone.localdate()
        self.month = self.today.strftime("%Y-%m")

        cat = Category.objects.create(name="Кухня", station="kitchen")
        burger = Product.objects.create(category=cat, name="Бургер")
        salad = Product.objects.create(category=cat, name="Салат")
        self.burger = ProductVariant.objects.create(
            product=burger, price=Decimal("500")
        )
        self.salad = ProductVariant.objects.create(
            product=salad, price=Decimal("300")
        )

        # у бургера тех. карта и известная цена закупа, у салата — ничего
        stock_cat = StockCategory.objects.create(name="Продукты")
        self.meat = StockItem.objects.create(
            name="Мясо", unit="g", category=stock_cat
        )
        RecipeItem.objects.create(
            variant=self.burger, item=self.meat, quantity=Decimal("100")
        )
        receipt = Receipt.objects.create()
        ReceiptItem.objects.create(
            receipt=receipt, item=self.meat,
            quantity=Decimal("1000"), unit_cost=Decimal("1.50"),
        )

    def auth(self, user):
        # Просмотр отчёта в уже действующем сеансе не должен менять тестовый ФОТ.
        token = RefreshToken.for_user(user).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_explicit_login_accrues_one_shift_even_after_second_login(self):
        cfg = ShiftSettings.load()
        cfg.daily_rate = Decimal("1250")
        cfg.save()
        for _ in range(2):
            res = self.client.post("/api/auth/token/", {
                "username": self.manager.username, "password": "demo12345",
            }, format="json")
            self.assertEqual(res.status_code, 200)
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}")
            self.assertEqual(self.report()["payroll"], "1250.00")

    def sell(self, variant, qty, method="cash"):
        from orders.models import Order, OrderItem

        order = Order.objects.create(
            table="1", status=Order.Status.PAID,
            closed_at=timezone.now(), pay_method=method,
        )
        OrderItem.objects.create(
            order=order, variant=variant, quantity=qty, unit_price=variant.price
        )
        from inventory.services import freeze_order_costs
        freeze_order_costs(order)
        order.total = variant.price * qty
        order.save(update_fields=["total"])
        return order

    def report(self):
        return self.client.get(f"/api/finance/payroll/report/?month={self.month}").data

    def test_payment_freezes_cost_before_recipe_and_price_change(self):
        from inventory.models import Receipt, ReceiptItem, RecipeItem
        from inventory.services import write_off_order_item
        from payments.services import record_manual_payment

        self.auth(self.manager)
        order = Order.objects.create(table="1", status=Order.Status.OPEN, total=1000)
        item = order.items.create(variant=self.burger, quantity=2, unit_price=500)
        record_manual_payment(order, "cash")
        ReceiptItem.objects.create(receipt=Receipt.objects.create(), item=self.meat,
                                   quantity=1000, unit_cost=4)
        RecipeItem.objects.update(quantity=200)
        item.refresh_from_db()
        write_off_order_item(item)
        self.assertEqual(self.report()["cogs"], "300.00")

    def test_ready_before_payment_includes_modifier_and_price_delta(self):
        from catalog.models import Modifier, ModifierEffect, ModifierGroup
        from inventory.models import RecipeItem
        from inventory.services import write_off_order_item
        from payments.services import record_manual_payment

        self.auth(self.manager)
        order = Order.objects.create(table="1", status=Order.Status.OPEN, total=1100)
        item = order.items.create(variant=self.burger, quantity=2, unit_price=500)
        mod = Modifier.objects.create(group=ModifierGroup.objects.create(name="Добавки"),
                                      name="Ещё мясо")
        ModifierEffect.objects.create(modifier=mod, kind="add", item=self.meat, quantity=25)
        item.modifiers.create(modifier=mod, name=mod.name, price_delta=50)
        write_off_order_item(item)
        RecipeItem.objects.all().delete()
        record_manual_payment(order, "cash")
        self.sell(self.salad, 1)
        result = self.report()
        self.assertEqual(result["cogs"], "375.00")
        self.assertEqual(result["cost_coverage"], 78.6)  # 1100 / 1400
        self.assertEqual(result["cost_missing_lines"], 1)

    def test_migration_uses_only_prices_known_at_sale(self):
        from importlib import import_module
        from django.db import connection
        from django.db.migrations.loader import MigrationLoader
        from inventory.models import Receipt, ReceiptItem, RecipeItem

        self.auth(self.manager)
        order = self.sell(self.burger, 2)
        order.items.update(portion_cost=None, cost_source=None)
        ReceiptItem.objects.create(receipt=Receipt.objects.create(), item=self.meat,
                                   quantity=1000, unit_cost=4)
        migration = import_module("orders.migrations.0052_restore_costs")
        apps = MigrationLoader(connection).project_state(migration.Migration.dependencies).apps
        restore = migration.restore_costs
        restore(apps, connection.schema_editor())
        RecipeItem.objects.update(quantity=300)
        restore(apps, connection.schema_editor())
        result = self.report()
        self.assertEqual(result["cogs"], "300.00")
        self.assertEqual(result["cost_estimated_lines"], 1)
        self.assertTrue(result["is_estimate"])

    def test_future_receipt_cannot_fill_missing_cost(self):
        from inventory.models import Receipt, ReceiptItem
        from inventory.services import freeze_order_costs

        self.auth(self.manager)
        ReceiptItem.objects.all().delete()
        order = self.sell(self.burger, 1)
        ReceiptItem.objects.create(receipt=Receipt.objects.create(), item=self.meat,
                                   quantity=1000, unit_cost=4)
        freeze_order_costs(order)
        result = self.report()
        self.assertEqual(result["cogs"], "0.00")
        self.assertTrue(result["is_estimate"])
        self.assertEqual(result["cost_missing_lines"], 1)

    def test_payment_prices_multiple_lines_with_modifiers_in_one_batch(self):
        from catalog.models import Modifier, ModifierEffect, ModifierGroup
        from inventory.services import freeze_order_costs

        order = Order.objects.create(table="1", status=Order.Status.OPEN)
        mod = Modifier.objects.create(group=ModifierGroup.objects.create(name="Добавки"),
                                      name="Ещё мясо")
        ModifierEffect.objects.create(modifier=mod, kind="add", item=self.meat, quantity=25)
        for _ in range(3):
            item = order.items.create(variant=self.burger, quantity=1, unit_price=500)
            item.modifiers.create(modifier=mod, name=mod.name, price_delta=50)
        order.items.create(variant=self.burger, quantity=1, unit_price=500)
        from core.tenancy import organization_context
        with organization_context(order.organization), self.assertNumQueries(5):
            freeze_order_costs(order)
        self.assertEqual(list(order.items.values_list("portion_cost", flat=True)),
                         [Decimal("187.50")] * 3 + [Decimal("150")])

    def test_partial_cloud_return_removes_only_returned_portion(self):
        from payments.models import Payment

        self.auth(self.manager)
        order = self.sell(self.burger, 3)
        item = order.items.get()
        item.stock_written_off_at = timezone.now()
        item.save(update_fields=["stock_written_off_at"])
        Payment.objects.create(
            order=order, purpose=Payment.Purpose.REFUND, status=Payment.Status.SUCCEEDED,
            provider="evotor_cloud", amount=500,
            kassa_meta={"item_quantities": {str(item.pk): "1"}},
        )
        result = self.report()
        self.assertEqual(result["cogs"], "300.00")
        self.assertEqual(result["revenue"], "1000.00")
        self.assertEqual(result["cost_coverage"], 100.0)

    def test_online_is_not_card_at_counter(self):
        from payments.models import Payment

        self.auth(self.manager)
        order = self.sell(self.burger, 1, "card")
        Payment.objects.create(order=order, purpose=Payment.Purpose.ORDER,
                               status=Payment.Status.SUCCEEDED, provider="tbank", amount=500)
        self.sell(self.burger, 2, "card")
        result = self.report()
        self.assertEqual(result["card"], "1000.00")
        self.assertEqual(result["online"], "500.00")
        self.assertEqual(result["revenue"], "1500.00")

    def test_revenue_checks_and_payment_split(self):
        self.auth(self.manager)
        self.sell(self.burger, 2, "cash")   # 1000
        self.sell(self.salad, 1, "card")    # 300
        r = self.report()
        self.assertEqual(r["revenue"], "1300.00")
        self.assertEqual(r["checks"], 2)
        self.assertEqual(r["avg_check"], "650.00")
        self.assertEqual(r["cash"], "1000.00")
        self.assertEqual(r["card"], "300.00")

    def test_cogs_counts_only_dishes_with_full_recipe(self):
        """Салат без тех. карты в себестоимость не попадает — и это видно."""
        self.auth(self.manager)
        self.sell(self.burger, 2)   # 100 г × 1.50 = 150 ₽ за порцию → 300
        self.sell(self.salad, 1)
        r = self.report()
        self.assertEqual(r["cogs"], "300.00")
        self.assertEqual(r["gross"], "1000.00")
        # себестоимость известна только по выручке бургера: 1000 из 1300
        self.assertAlmostEqual(r["cost_coverage"], 76.9, places=1)
        self.assertTrue(r["is_estimate"])

    def test_full_coverage_marks_report_as_fact(self):
        self.auth(self.manager)
        self.sell(self.burger, 1)
        r = self.report()
        self.assertEqual(r["cost_coverage"], 100.0)
        self.assertFalse(r["is_estimate"])

    def test_profit_subtracts_payroll_and_expenses(self):
        from shifts.models import Shift, ShiftMember

        self.auth(self.manager)
        self.sell(self.burger, 10)  # выручка 5000, себестоимость 1500

        cfg = ShiftSettings.load()
        cfg.daily_rate = Decimal("2000")
        cfg.bonus_percent = Decimal("0")
        cfg.save()
        shift = Shift.objects.create(
            date=self.today, daily_rate=Decimal("2000"), bonus_percent=Decimal("0")
        )
        ShiftMember.objects.create(shift=shift, user=self.manager, role="warehouse")

        cat, _ = ExpenseCategory.objects.get_or_create(name="Аренда")
        Expense.objects.create(date=self.today, category=cat, amount=Decimal("500"))

        r = self.report()
        self.assertEqual(r["revenue"], "5000.00")
        self.assertEqual(r["cogs"], "1500.00")
        self.assertEqual(r["gross"], "3500.00")
        self.assertEqual(r["payroll"], "2000.00")
        self.assertEqual(r["expenses"], "500.00")
        self.assertEqual(r["profit"], "1000.00")

    def test_purchases_are_informational_not_subtracted(self):
        """Закуп показывается справочно и не участвует в прибыли."""
        self.auth(self.manager)
        self.sell(self.burger, 1)
        r = self.report()
        self.assertEqual(r["purchases"], "1500.00")   # 1000 г × 1.50
        # прибыль = 500 − 150 − 0 − 0, закуп не вычитается
        self.assertEqual(r["profit"], "350.00")

    def refund(self, order, return_to_stock):
        """Оплатить заказ по-настоящему, отдать на кухню и вернуть деньги."""
        from payments.models import Payment
        from payments.services import refund_order

        order.paid_at = timezone.now()
        order.save(update_fields=["paid_at"])
        Payment.objects.create(
            purpose=Payment.Purpose.ORDER, status=Payment.Status.SUCCEEDED,
            amount=order.total, order=order, method=order.pay_method,
            provider="manual",
        )
        order.items.update(stock_written_off_at=timezone.now())
        refund_order(order, return_to_stock=return_to_stock)

    def test_refund_restocked_leaves_no_cost(self):
        """Вернули деньги и продукты — ни выручки, ни расхода, прибыль ноль."""
        self.auth(self.manager)
        self.refund(self.sell(self.burger, 2), return_to_stock=True)
        r = self.report()
        self.assertEqual(r["sales"], "1000.00")
        self.assertEqual(r["refunds"], "1000.00")
        self.assertEqual(r["revenue"], "0.00")
        self.assertEqual(r["cogs"], "0.00")
        self.assertEqual(r["profit"], "0.00")
        # средний чек — по продажам, возврат его не обнуляет
        self.assertEqual(r["avg_check"], "1000.00")

    def test_refund_without_restock_is_a_loss(self):
        """Готовое вылили, деньги вернули — продукты потрачены, это убыток."""
        self.auth(self.manager)
        self.refund(self.sell(self.burger, 2), return_to_stock=False)
        r = self.report()
        self.assertEqual(r["revenue"], "0.00")
        self.assertEqual(r["cogs"], "300.00")
        self.assertEqual(r["profit"], "-300.00")

    def test_empty_month_does_not_divide_by_zero(self):
        self.auth(self.manager)
        r = self.report()
        self.assertEqual(r["revenue"], "0.00")
        self.assertEqual(r["avg_check"], "0.00")
        self.assertEqual(r["margin"], 0.0)
        self.assertEqual(r["profit"], "0.00")
        self.assertEqual(r["write_offs"], "0.00")
        self.assertEqual(r["write_offs_by_reason"], [])
        self.assertEqual(r["write_offs_unpriced"], 0)

    # ——— списания ———

    def write_off(self, lines, reason="Не продали", title="Заготовка"):
        res = self.client.post(
            "/api/inventory/write-offs/",
            {"title": title, "reason": reason, "items": lines},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def test_write_offs_reduce_gross_and_profit(self):
        """Списанное мясо — продуктовый расход: минус до валовой прибыли."""
        self.auth(self.manager)
        self.sell(self.burger, 10)  # выручка 5000, себестоимость 1500
        self.write_off([{"item": self.meat.id, "quantity": "200"}])  # 300 ₽
        r = self.report()
        self.assertEqual(r["cogs"], "1500.00")
        self.assertEqual(r["write_offs"], "300.00")
        self.assertEqual(r["gross"], "3200.00")
        self.assertEqual(r["margin"], 64.0)  # 3200 / 5000
        self.assertEqual(r["profit"], "3200.00")

    def test_write_offs_grouped_by_reason_biggest_first(self):
        self.auth(self.manager)
        self.write_off([{"item": self.meat.id, "quantity": "10"}], reason="Персоналу")
        self.write_off([{"item": self.meat.id, "quantity": "100"}], reason="Не продали")
        self.write_off([{"item": self.meat.id, "quantity": "20"}], reason="Персоналу")
        r = self.report()
        self.assertEqual(
            r["write_offs_by_reason"],
            [
                {"reason": "Не продали", "amount": "150.00"},
                {"reason": "Персоналу", "amount": "45.00"},
            ],
        )
        self.assertEqual(r["write_offs"], "195.00")
        # без продаж валовая прибыль — чистый минус на списания
        self.assertEqual(r["gross"], "-195.00")
        self.assertEqual(r["profit"], "-195.00")

    def test_write_off_of_other_month_is_not_counted(self):
        from inventory.models import WriteOff

        self.auth(self.manager)
        self.write_off([{"item": self.meat.id, "quantity": "100"}])
        WriteOff.objects.update(created_at=timezone.now() - timedelta(days=40))
        r = self.report()
        self.assertEqual(r["write_offs"], "0.00")
        self.assertEqual(r["write_offs_by_reason"], [])

    def test_unpriced_lines_are_counted_separately(self):
        """Товар без цены закупа в сумму не входит, но его видно."""
        from inventory.models import StockCategory, StockItem

        self.auth(self.manager)
        salt = StockItem.objects.create(
            name="Соль", unit="g", category=StockCategory.objects.get()
        )
        self.write_off([
            {"item": self.meat.id, "quantity": "100"},
            {"item": salt.id, "quantity": "50"},
        ])
        r = self.report()
        self.assertEqual(r["write_offs"], "150.00")
        self.assertEqual(r["write_offs_unpriced"], 1)
        self.assertTrue(r["is_estimate"])

    def test_price_is_the_one_at_write_off_time(self):
        """Новый приход по другой цене не переписывает прошлые списания."""
        from inventory.models import Receipt, ReceiptItem

        self.auth(self.manager)
        self.write_off([{"item": self.meat.id, "quantity": "100"}])  # по 1.50
        ReceiptItem.objects.create(
            receipt=Receipt.objects.create(), item=self.meat,
            quantity=Decimal("1000"), unit_cost=Decimal("3"),
        )
        self.assertEqual(self.report()["write_offs"], "150.00")

    def test_kopecks_match_the_warehouse_tab(self):
        """Строки округляются до копейки до сложения — суммы склада и
        финансов совпадают до копейки."""
        from inventory.models import Receipt, ReceiptItem

        self.auth(self.manager)
        ReceiptItem.objects.create(
            receipt=Receipt.objects.create(), item=self.meat,
            quantity=Decimal("1000"), unit_cost=Decimal("0.75"),
        )
        # по 15,5 г × 0,75 = 11,625 → 11,63 трижды; общий округлённый
        # итог был бы 34,875 → 34,88, а сумма строк — 34,89
        totals = [
            self.write_off([{"item": self.meat.id, "quantity": "15.5"}])["total_cost"]
            for _ in range(3)
        ]
        self.assertEqual(totals, ["11.63"] * 3)
        listed = self.client.get(
            f"/api/inventory/write-offs/?month={self.month}"
        ).data
        warehouse_total = sum(Decimal(w["total_cost"]) for w in listed)
        self.assertEqual(warehouse_total, Decimal("34.89"))
        self.assertEqual(self.report()["write_offs"], "34.89")

    def test_deleted_write_off_leaves_the_report(self):
        self.auth(self.manager)
        wo = self.write_off([{"item": self.meat.id, "quantity": "100"}])
        self.client.delete(f"/api/inventory/write-offs/{wo['id']}/")
        r = self.report()
        self.assertEqual(r["write_offs"], "0.00")
        self.assertEqual(r["profit"], "0.00")

    def test_write_offs_do_not_touch_cogs_or_purchases(self):
        """Списание — отдельная строка: себестоимость продаж и справка о
        закупе от него не меняются (иначе мясо посчиталось бы дважды)."""
        self.auth(self.manager)
        self.sell(self.burger, 1)
        before = self.report()
        self.write_off([{"item": self.meat.id, "quantity": "100"}])
        after = self.report()
        self.assertEqual(after["cogs"], before["cogs"])
        self.assertEqual(after["purchases"], before["purchases"])
        self.assertEqual(after["cost_coverage"], before["cost_coverage"])
        self.assertEqual(
            Decimal(before["profit"]) - Decimal(after["profit"]), Decimal("150")
        )

    def test_worker_has_no_access_to_report(self):
        cook = User.objects.create_user(
            username="cook2", password="demo12345", role=User.Role.COOK
        )
        self.auth(cook)
        res = self.client.get(f"/api/finance/payroll/report/?month={self.month}")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.client.get("/api/finance/payroll/overview/").status_code, 403)

    def test_overview_reconciles_with_payroll_and_taxes(self):
        from shifts.models import Shift, ShiftMember

        self.auth(self.manager)
        self.sell(self.burger, 10)
        shift = Shift.objects.create(date=self.today, daily_rate=2000, bonus_percent=0)
        ShiftMember.objects.create(shift=shift, user=self.manager, role="warehouse")
        for name, amount, tax in [("Помещение", 500, False), ("Взнос", 150, True)]:
            cat = ExpenseCategory.objects.create(name=name, is_tax=tax)
            Expense.objects.create(date=self.today, category=cat, amount=amount)
        self.write_off([{"item": self.meat.id, "quantity": "10"}])
        result = self.client.get("/api/finance/payroll/overview/?period=week").data
        current = result["current"]
        self.assertEqual(current["profit"], self.report()["profit"])
        self.assertEqual(current["operating_profit"], "985.00")
        self.assertEqual(current["profit"], "835.00")
        self.assertEqual(current["profit_margin"], 16.7)
        tax = current["groups"]["taxes"][0]
        self.assertEqual((tax["label"], tax["amount"]), ("Взнос", "150.00"))
        self.assertEqual(tax["entries"][0]["amount"], "150.00")
        self.assertEqual(current["groups"]["cogs"][0]["amount"], "1500.00")
        self.assertEqual(current["groups"]["sales"][0]["label"], "В заведении")
        self.assertEqual(len(current["days"]), 7)
        for key in ("revenue", "profit", "costs"):
            self.assertEqual(sum(Decimal(d[key]) for d in current["days"]), Decimal(current[key]))
        self.assertEqual(result["previous"]["revenue"], "0.00")
        self.assertIsNone(result["previous"]["profit_margin"])

    def test_overview_custom_and_previous_period(self):
        self.auth(self.manager)
        previous = self.sell(self.burger, 1)
        Order.objects.filter(pk=previous.pk).update(closed_at=timezone.now() - timedelta(days=1))
        self.sell(self.burger, 3)
        url = "/api/finance/payroll/overview/?period=custom"
        result = self.client.get(f"{url}&from={self.today}&to={self.today}").data
        self.assertEqual(result["current"]["profit"], "1050.00")
        for key in ["sales", "cogs"]:
            group = result["current"]["groups"][key][0]
            self.assertIn("Заказ №", group["entries"][0]["title"])
            self.assertEqual(group["entries"][0]["amount"], group["amount"])
        self.assertEqual(result["previous"]["profit"], "350.00")
        for args in ("", "&from=bad", "&from=2024-02-02&to=2024-01-01"):
            self.assertEqual(self.client.get(url + args).status_code, 400)

    def test_previous_month_handles_leap_year_and_partial_month(self):
        from datetime import date
        from .overview import periods

        self.assertEqual(periods(date(2024, 3, 14), "month")[1],
                         (date(2024, 2, 1), date(2024, 2, 14)))
        self.assertEqual(periods(date(2024, 3, 31), "month")[1],
                         (date(2024, 2, 1), date(2024, 2, 29)))
