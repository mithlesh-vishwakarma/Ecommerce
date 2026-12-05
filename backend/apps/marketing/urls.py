from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    CouponUsageViewSet,
    CouponViewSet,
    ValidateCouponView,
)

router = DefaultRouter()
router.register("coupons", CouponViewSet, basename="coupon")
router.register("usages", CouponUsageViewSet, basename="coupon-usage")

urlpatterns = router.urls + [
    path(
        "validate/",
        ValidateCouponView.as_view(),
        name="validate-coupon",
    ),
]
