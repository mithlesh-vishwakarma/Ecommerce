from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import Address
from apps.accounts.permissions import (
    CanManageOrders,
    IsOrderOwnerOrViewer,
    IsOwner,
)
from .models import Order
from .serializers import (
    CheckoutSerializer,
    OrderCancelSerializer,
    OrderSerializer,
    OrderStatusUpdateSerializer,
)
from .services import (
    cancel_order_by_customer,
    create_order_from_cart,
    update_order_status,
)


# ==========================================
# ORDER VIEWSET
# ==========================================
class OrderViewSet(viewsets.ReadOnlyModelViewSet):
    """
    ViewSet for viewing orders, customer cancellation, and authorized staff status updates.
    """
    serializer_class = OrderSerializer

    def get_queryset(self):
        """
        Filters orders by user role and prefetches related items and status logs.
        """
        user = self.request.user

        # Superusers and users with orders.view_order permission can see all orders
        if user.is_superuser or user.has_perm("orders.view_order"):
            return Order.objects.select_related(
                "user"
            ).prefetch_related(
                "items",
                "items__variant",
                "status_history",
                "status_history__changed_by",
            ).all()

        # Customers (and staff without orders.view_order) can only see their own orders
        return Order.objects.filter(
            user=user
        ).select_related(
            "user"
        ).prefetch_related(
            "items",
            "items__variant",
            "status_history",
            "status_history__changed_by",
        )

    def get_permissions(self):
        if self.action == "cancel":
            return [IsAuthenticated(), IsOwner()]
        if self.action == "update_status":
            return [IsAuthenticated(), CanManageOrders()]
        return [IsAuthenticated(), IsOrderOwnerOrViewer()]

    @extend_schema(
        request=OrderCancelSerializer,
        responses={200: OrderSerializer},
        description="Cancel an eligible order owned by the authenticated customer.",
    )
    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel(self, request, pk=None):
        order = self.get_object()
        serializer = OrderCancelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        order = cancel_order_by_customer(
            order=order,
            user=request.user,
            reason=serializer.validated_data.get("reason", ""),
        )
        return Response(
            {
                "message": "Order cancelled successfully.",
                "order": OrderSerializer(order).data,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=OrderStatusUpdateSerializer,
        responses={200: OrderSerializer},
        description="Update order status (Order Managers and Super Admins only).",
    )
    @action(detail=True, methods=["patch"], url_path="update-status")
    def update_status(self, request, pk=None):
        order = self.get_object()
        serializer = OrderStatusUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        order = update_order_status(
            order=order,
            new_status=serializer.validated_data["status"],
            user=request.user,
            note=serializer.validated_data.get("note", ""),
        )
        return Response(
            {
                "message": "Order status updated successfully.",
                "order": OrderSerializer(order).data,
            },
            status=status.HTTP_200_OK,
        )


# ==========================================
# CHECKOUT VIEW
# ==========================================
class CheckoutView(APIView):
    """
    API view to process cart checkout.
    Validates shipping/billing addresses and invokes service layer to create an Order and reserve inventory.
    """
    permission_classes = [IsAuthenticated]
    serializer_class = CheckoutSerializer

    def post(self, request):
        """
        Handles POST checkout request.
        """
        serializer = CheckoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        shipping_address_id = serializer.validated_data["shipping_address_id"]
        billing_address_id = serializer.validated_data.get("billing_address_id")
        notes = serializer.validated_data.get("notes", "")
        coupon_code = serializer.validated_data.get("coupon_code", "")

        try:
            shipping_address = Address.objects.get(
                id=shipping_address_id,
                user=request.user,
            )
        except Address.DoesNotExist:
            raise ValidationError(
                {"shipping_address_id": "Shipping address not found."}
            )

        billing_address = None
        if billing_address_id:
            try:
                billing_address = Address.objects.get(
                    id=billing_address_id,
                    user=request.user,
                )
            except Address.DoesNotExist:
                raise ValidationError(
                    {"billing_address_id": "Billing address not found."}
                )

        shipping_address_data = {
            "address_type": shipping_address.address_type,
            "full_name": shipping_address.full_name,
            "phone": shipping_address.phone,
            "address_line_1": shipping_address.address_line_1,
            "address_line_2": shipping_address.address_line_2,
            "landmark": shipping_address.landmark,
            "city": shipping_address.city,
            "state": shipping_address.state,
            "postal_code": shipping_address.postal_code,
            "country": shipping_address.country,
        }

        billing_address_data = None
        if billing_address:
            billing_address_data = {
                "address_type": billing_address.address_type,
                "full_name": billing_address.full_name,
                "phone": billing_address.phone,
                "address_line_1": billing_address.address_line_1,
                "address_line_2": billing_address.address_line_2,
                "landmark": billing_address.landmark,
                "city": billing_address.city,
                "state": billing_address.state,
                "postal_code": billing_address.postal_code,
                "country": billing_address.country,
            }

        order = create_order_from_cart(
            user=request.user,
            shipping_address=shipping_address_data,
            billing_address=billing_address_data,
            notes=notes,
            coupon_code=coupon_code,
        )

        return Response(
            {
                "message": "Order created successfully.",
                "order": OrderSerializer(order).data,
            },
            status=status.HTTP_201_CREATED,
        )
