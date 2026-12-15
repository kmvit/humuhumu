from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.db.models.deletion import RestrictedError
from django.test import TestCase
from django.utils import timezone

from core.management.commands.import_instance import Command
from core.tenancy import current_organization, organization_context
from orders.models import Order
from shifts.models import Shift, ShiftMember
from shifts.services import payout_reports, shift_report
from users.models import User

from .models import ExpenseCategory


class ReleaseChecks(TestCase):
    def test_category_tree_protects_parent_but_allows_tenant_cleanup(self):
        org = current_organization()
        org.domain = "delete-test.invalid"
        org.save()
        cat = ExpenseCategory.objects.create(name="Родитель")
        ExpenseCategory.objects.create(name="Дочь", parent=cat)
        with self.assertRaises(RestrictedError):
            cat.delete()
        call_command("purge_tenant", domain=org.domain, yes=True, stdout=StringIO())
        self.assertFalse(ExpenseCategory.objects.exists())

    def test_import_moves_finance_identifiers_in_json(self):
        def moved(model, fields):
            return Command()._shift({"model":model, "fields":fields}, 100, current_organization())["fields"]

        history = moved("finance.expensechange", {"expense_id":1, "after":{"rule":2}})
        self.assertEqual((history["expense_id"], history["after"]["rule"]), (101,102))
        meta = moved("payments.payment", {"kassa_meta":{"item_quantities":{"42":"2"}}})
        self.assertEqual(meta["kassa_meta"]["item_quantities"], {"142":"2"})
        self.assertEqual(moved("orders.orderitem", {"stock_recipe":{"12":"50"}})["stock_recipe"], {"112":"50"})

    def test_batch_payouts_match_individual_shifts_without_daily_queries(self):
        user = User.objects.create_user("test-owner", role="admin")
        for i in range(10):
            at = timezone.now() - timedelta(days=i)
            shift = Shift.objects.create(date=timezone.localdate(at), daily_rate=1000,
                                         bonus_percent=10, penalty_table="gift" if i%2 else "")
            ShiftMember.objects.create(shift=shift,user=user)
            for table, amount in (("gift",100), ("hall",2000)):
                order = Order.objects.create(status="paid",table=table,total=amount,closed_at=at)
                Order.objects.filter(pk=order.pk).update(created_at=at)
        with organization_context(current_organization()):
            shifts = Shift.objects.prefetch_related("members__user")
            with self.assertNumQueries(6):
                rows = list(payout_reports(shifts))
            self.assertEqual(len(rows), 10)
            for shift, row in rows:
                self.assertEqual(row["payout_total"], shift_report(shift)["payout_total"])
