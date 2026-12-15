from django.contrib import admin

from .expenses import expenses, record, snapshot
from .models import Expense, ExpenseCategory, PayrollPayout


@admin.register(PayrollPayout)
class PayrollPayoutAdmin(admin.ModelAdmin):
    list_display = ("user", "period", "amount", "paid_on", "created_by")
    list_filter = ("period", "paid_on")
    search_fields = ("user__username", "user__first_name", "comment")
    date_hierarchy = "paid_on"


@admin.register(ExpenseCategory)
class ExpenseCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "sort_order", "is_active", "is_tax")
    list_editable = ("sort_order", "is_active", "is_tax")


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = ("date", "category", "amount", "planned", "comment", "created_by")
    list_filter = ("category", "date")
    date_hierarchy = "date"
    search_fields = ("comment",)

    def save_model(self, request, obj, form, change):
        before = snapshot(expenses().get(pk=obj.pk)) if change else None
        if obj.planned:
            obj.paid_on = None
        super().save_model(request, obj, form, change)
        record(expenses().get(pk=obj.pk), request.user, "update" if change else "create", before)

    def delete_model(self, request, obj):
        record(obj, request.user, "delete", snapshot(expenses().get(pk=obj.pk)))
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        for obj in expenses().filter(pk__in=queryset.values("pk")):
            record(obj, request.user, "delete", snapshot(obj))
        super().delete_queryset(request, queryset)
