from celery import shared_task
from django.utils import timezone

from core.models import Organization
from core.tenancy import organization_context

from .expenses import generate, horizon
from .models import ExpenseRule


@shared_task
def schedule_expenses():
    through = horizon(timezone.localdate())
    count = 0
    for org in Organization.objects.filter(is_active=True):
        with organization_context(org):
            due = ExpenseRule.objects.filter(next_date__lte=through).values_list("pk", flat=True)
            for rule_id in due:
                count += generate(rule_id, through)
    return count
