"""Legacy loopback URLs using the shared order handler."""
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from orders.views import OrderViewSet

router = DefaultRouter()
router.register("orders", OrderViewSet, basename="order")
urlpatterns = [path("api/", include(router.urls)), path("", include("payments.evotor_cloud_bridge"))]
