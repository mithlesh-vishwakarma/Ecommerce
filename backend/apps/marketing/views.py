from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasModelPermission
from .models import Coupon, CouponUsage
from .serializers import (
    CouponSerializer,
    CouponUsageSerializer,
    ValidateCouponSerializer,
)
from .services import (
    calculate_cart_subtotal,
    quantize_money,
    validate_coupon_for_subtotal,
)


class CouponViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing discount coupons (Marketing Managers & Super Admins only).
    """
    queryset = Coupon.objects.all()
    serializer_class = CouponSerializer
    permission_classes = [HasModelPermission]

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.usages.exists() or instance.orders.exists():
            raise ValidationError(
                "Cannot delete a coupon referenced by historical orders; deactivate it instead."
            )
        return super().destroy(request, *args, **kwargs)

    @extend_schema(request=None, responses={200: CouponSerializer})
    @action(detail=True, methods=["post"], url_path="activate")
    def activate(self, request, pk=None):
        coupon = self.get_object()
        coupon.is_active = True
        coupon.save(update_fields=["is_active", "updated_at"])
        return Response(
            {
                "message": "Coupon activated successfully.",
                "coupon": CouponSerializer(coupon).data,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(request=None, responses={200: CouponSerializer})
    @action(detail=True, methods=["post"], url_path="deactivate")
    def deactivate(self, request, pk=None):
        coupon = self.get_object()
        coupon.is_active = False
        coupon.save(update_fields=["is_active", "updated_at"])
        return Response(
            {
                "message": "Coupon deactivated successfully.",
                "coupon": CouponSerializer(coupon).data,
            },
            status=status.HTTP_200_OK,
        )


class CouponUsageViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Read-only ViewSet for viewing coupon usage history (Marketing Managers & Super Admins).
    """
    queryset = CouponUsage.objects.select_related(
        "coupon", "user", "order"
    ).order_by("-used_at")
    serializer_class = CouponUsageSerializer
    permission_classes = [HasModelPermission]


class ValidateCouponView(APIView):
    """
    Validates a coupon code against the authenticated customer's current cart
    using server-side product/variant prices.
    """
    permission_classes = [IsAuthenticated]
    throttle_scope = "coupon_validate"
    serializer_class = ValidateCouponSerializer

    @extend_schema(
        request=ValidateCouponSerializer,
        description="Validate a coupon code against the authenticated user's cart.",
    )
    def post(self, request):
        serializer = ValidateCouponSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        subtotal = calculate_cart_subtotal(request.user)
        coupon, discount_amount = validate_coupon_for_subtotal(
            code=serializer.validated_data["code"],
            subtotal=subtotal,
            lock=False,
        )
        total_amount = max(
            quantize_money("0.00"),
            quantize_money(subtotal - discount_amount),
        )

        return Response(
            {
                "valid": True,
                "code": coupon.code,
                "discount_type": coupon.discount_type,
                "discount_value": str(coupon.discount_value),
                "subtotal": str(subtotal),
                "discount_amount": str(discount_amount),
                "total_amount": str(total_amount),
            },
            status=status.HTTP_200_OK,
        )
