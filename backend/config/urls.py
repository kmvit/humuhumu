"""Корневая маршрутизация URL."""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from orders.training_delivery import CounterTrainingDetail, TrainingCheckout, TrainingDetail
from django.urls import include, path
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView

from catalog.views import (
    CategoryViewSet,
    DishwareSampleViewSet,
    ImageBatchViewSet,
    ImageGenerationViewSet,
    MenuImageSettingsView,
    ModifierGroupViewSet,
    ProductViewSet,
)
from core import tablet
from core.branding import app_icon, manifest
from finance.calendar_views import CalendarViewSet
from finance.outlook_views import OutlookViewSet
from finance.money_views import MoneyViewSet
from finance.views import ExpenseCategoryViewSet, ExpenseViewSet, PayrollViewSet
from core.views import SiteSettingsView, item_removal_code, license_refresh, license_status
from loyalty import views as loyalty_views
from inventory.views import (
    PurchaseLineViewSet,
    PurchaseViewSet,
    ReceiptScanViewSet,
    ReceiptViewSet,
    RecipeViewSet,
    StockCategoryViewSet,
    StockItemAliasViewSet,
    StockItemViewSet,
    WriteOffViewSet,
)
from orders.fulfillment import FulfillmentQuoteView, FulfillmentSettingsView
from orders.live_delivery import LiveCheckoutView, LiveDeliveryQueueView, YandexCredentialsView, YandexDispatchView
from orders.courier_demo import (
    CourierDemoActionView, CourierDemoOrdersView, CourierDemoShiftActionView, CourierDemoShiftView,
    CourierDemoView, GuestDeliveryCheckoutView, GuestDeliveryPaymentView, GuestDeliveryTrackingView,
)
from orders.hall import hall_plan
from orders.views import OrderViewSet, TableViewSet, dashboard
from billing.views import license_view
from payments.views import (
    AcquiringSettingsView, KassaResyncView, KassaSettingsView, PaymentJournalView,
)
from payments.views import callback as payment_callback
from payments.evotor_probe import page as evotor_probe_page
from payments.evotor_api import tablet_admin as evotor_tablet_admin
from shifts.views import ShiftViewSet
from users import pin
from users.staff import StaffViewSet
from users.views import LoginView, MeView, RegisterView
from wallet.views import (
    MyTransactionsView,
    MyWalletView,
    TokenPackageViewSet,
    TopupView,
)

router = DefaultRouter()
router.register("categories", CategoryViewSet, basename="category")
router.register("products", ProductViewSet, basename="product")
router.register("modifier-groups", ModifierGroupViewSet, basename="modifiergroup")
# фото блюд нейросетью: образцы посуды, пачки генераций и сами картинки
router.register("dishware", DishwareSampleViewSet, basename="dishware")
router.register("image-batches", ImageBatchViewSet, basename="image-batch")
router.register(
    "image-generations", ImageGenerationViewSet, basename="image-generation"
)
router.register("token-packages", TokenPackageViewSet, basename="token-package")
router.register("orders", OrderViewSet, basename="order")
router.register("tables", TableViewSet, basename="table")
router.register("shifts", ShiftViewSet, basename="shift")
router.register("staff", StaffViewSet, basename="staff")
router.register("finance/calendar", CalendarViewSet, basename="finance-calendar")
router.register("finance/outlook", OutlookViewSet, basename="finance-outlook")
router.register("finance/money", MoneyViewSet, basename="finance-money")
router.register("finance/payroll", PayrollViewSet, basename="finance-payroll")
router.register("finance/expenses", ExpenseViewSet, basename="finance-expense")
router.register(
    "finance/expense-categories",
    ExpenseCategoryViewSet,
    basename="finance-expense-category",
)
router.register("inventory/categories", StockCategoryViewSet, basename="stock-category")
router.register("inventory/items", StockItemViewSet, basename="stock-item")
router.register("inventory/aliases", StockItemAliasViewSet, basename="stock-alias")
router.register("inventory/receipts", ReceiptViewSet, basename="receipt")
router.register("inventory/write-offs", WriteOffViewSet, basename="write-off")
router.register("inventory/receipt-scans", ReceiptScanViewSet, basename="receipt-scan")
router.register("inventory/recipes", RecipeViewSet, basename="recipe")
router.register("inventory/purchases", PurchaseViewSet, basename="purchase")
router.register(
    "inventory/purchase-lines", PurchaseLineViewSet, basename="purchase-line"
)

api_patterns = [
    *([path("evotor-probe/", include("payments.evotor_probe_urls"))] if getattr(settings, "EVOTOR_PROBE_ENABLED", False) else []),
    path("internal/evotor-cloud/", include("payments.evotor_cloud_bridge")),
    path("evotor/", include("payments.evotor_api")),
    path("evotor-cloud/admin/<str:action>/", evotor_tablet_admin),
    # авторизация
    path("pos/tablet/challenge/", tablet.challenge),
    path("pos/tablet/binding/", tablet.binding),
    path("auth/pin/challenge/", pin.challenge),
    path("auth/pin/", pin.login),
    path("auth/pin/shared/", pin.login, {"shared": True}),
    path("auth/token/", LoginView.as_view(), name="token_obtain_pair"),
    path("auth/token/refresh/", TokenRefreshView.as_view(), name="token_refresh"),
    path("auth/register/", RegisterView.as_view(), name="register"),
    # сайт (публичные настройки)
    path("site/", SiteSettingsView.as_view(), name="site"),
    path("site/item-removal-code/", item_removal_code, name="item-removal-code"),
    path("fulfillment/settings/", FulfillmentSettingsView.as_view(), name="fulfillment-settings"),
    path("fulfillment/quote/", FulfillmentQuoteView.as_view(), name="fulfillment-quote"),
    path("fulfillment/checkout/", LiveCheckoutView.as_view(), name="fulfillment-checkout"),
    path("fulfillment/live/", LiveDeliveryQueueView.as_view(), name="fulfillment-live"),
    path("orders/0/", CounterTrainingDetail.as_view(http_method_names=["get", "options"])),
    path("orders/0/work_status/", CounterTrainingDetail.as_view(http_method_names=["patch", "options"])),
    path("fulfillment/training/", TrainingCheckout.as_view()),
    path("fulfillment/training/<int:pk>/", TrainingDetail.as_view()),
    path("fulfillment/yandex/", YandexCredentialsView.as_view(), name="fulfillment-yandex"),
    path("fulfillment/yandex/<int:order_id>/", YandexDispatchView.as_view(), name="fulfillment-yandex-dispatch"),
    path("fulfillment/courier-demo/", CourierDemoView.as_view(), name="courier-demo"),
    path("fulfillment/courier-demo/orders/", CourierDemoOrdersView.as_view(), name="courier-demo-orders"),
    path("fulfillment/courier-demo/shift/", CourierDemoShiftView.as_view(), name="courier-demo-shift"),
    path("fulfillment/courier-demo/shift/<uuid:claim_id>/accept/", CourierDemoShiftActionView.as_view(), name="courier-demo-shift-accept"),
    path("fulfillment/courier-demo/shift/<uuid:claim_id>/cancel/", CourierDemoShiftActionView.as_view(), {"action": "cancel"}, name="courier-demo-shift-cancel"),
    path("fulfillment/courier-demo/shift/<uuid:claim_id>/refund/", CourierDemoShiftActionView.as_view(), {"action": "refund"}, name="courier-demo-shift-refund"),
    path("fulfillment/courier-demo/checkout/", GuestDeliveryCheckoutView.as_view(), name="courier-demo-checkout"),
    path("fulfillment/courier-demo/track/", GuestDeliveryTrackingView.as_view(), name="courier-demo-track"),
    path("fulfillment/courier-demo/payment/", GuestDeliveryPaymentView.as_view(), name="courier-demo-payment"),
    path("fulfillment/courier-demo/<uuid:claim_id>/", CourierDemoActionView.as_view(), name="courier-demo-action"),
    path("dashboard/", dashboard, name="dashboard"),
    # стиль сгенерированных фото меню (только владелец)
    path(
        "menu-images/settings/",
        MenuImageSettingsView.as_view(),
        name="menu-images-settings",
    ),
    # пользователь
    path("users/me/", MeView.as_view(), name="me"),
    # кошелёк
    path("wallet/", MyWalletView.as_view(), name="my-wallet"),
    path("wallet/transactions/", MyTransactionsView.as_view(), name="my-transactions"),
    path("wallet/topup/", TopupView.as_view(), name="wallet-topup"),
    # бонусная программа
    path("loyalty/program/", loyalty_views.program, name="loyalty-program"),
    path("loyalty/enroll/", loyalty_views.EnrollView.as_view(), name="loyalty-enroll"),
    path("loyalty/lookup/", loyalty_views.lookup, name="loyalty-lookup"),
    path("loyalty/me/", loyalty_views.me, name="loyalty-me"),
    path("loyalty/members/", loyalty_views.members, name="loyalty-members"),
    path("loyalty/members/import/", loyalty_views.import_members, name="loyalty-members-import"),
    path("loyalty/members/<int:pk>/", loyalty_views.member_detail, name="loyalty-member"),
    path("loyalty/members/<int:pk>/adjust/", loyalty_views.member_adjust, name="loyalty-member-adjust"),
    # выдача лицензии внешним установкам (кафе на своём сервере, демо)
    path("license/", license_view, name="license-issue"),
    # лицензия «Падачи»: статус подписки и ручная сверка с пультом
    path("license/status/", license_status, name="license-status"),
    path("license/refresh/", license_refresh, name="license-refresh"),
    # эквайринг: банк заведения и доступы к нему (только владелец)
    path("acquiring/", AcquiringSettingsView.as_view(), name="acquiring"),
    path("kassa/", KassaSettingsView.as_view(), name="kassa"),
    path("kassa/resync/", KassaResyncView.as_view(), name="kassa-resync"),
    path("payments/journal/", PaymentJournalView.as_view(), name="payment-journal"),
    # уведомления банка об оплате (без авторизации, подлинность — в провайдере)
    path(
        "payments/callback/<str:provider>/",
        payment_callback,
        name="payment-callback",
    ),
    # роутер (categories, products, token-packages, orders)
    *router.urls,
]

urlpatterns = [
    *([path("evotor-probe/", evotor_probe_page)] if getattr(settings, "EVOTOR_PROBE_ENABLED", False) else []),
    path("admin/", admin.site.urls),
    path("api/hall-plan/", hall_plan),
    path("api/", include(api_patterns)),
    # PWA: имя и иконка приложения — из настроек заведения, а не из сборки фронта.
    path("manifest.webmanifest", manifest, name="manifest"),
    path("app-icon-<int:size>.png", app_icon, name="app-icon"),
    path(
        "app-icon-<int:size>-maskable.png",
        app_icon,
        {"maskable": True},
        name="app-icon-maskable",
    ),
]

if settings.DEBUG:
    # Mirror the production media restriction after normalizing the path.
    from pathlib import PurePosixPath
    import posixpath
    from django.http import Http404
    from django.views.static import serve

    def public_media(request, path, document_root):
        parts = PurePosixPath(posixpath.normpath(path)).parts
        if any(part.lower() == "receipt_scans" for part in parts):
            raise Http404
        return serve(request, path, document_root=document_root)

    urlpatterns += static(settings.MEDIA_URL, view=public_media, document_root=settings.MEDIA_ROOT)
