from django.db import transaction
from rest_framework import status, viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.accounts.permissions import IsOwner
from apps.inventory.models import Inventory
from .models import Cart, CartItem, Wishlist, WishlistItem
from .serializers import (
    CartItemSerializer,
    CartSerializer,
    WishlistItemSerializer,
    WishlistSerializer,
)


def _validate_variant_and_stock(variant, target_quantity):
    if not variant.is_active or not variant.product.is_active:
        raise PermissionDenied("This product variant is not available.")

    inventory = Inventory.objects.select_for_update().filter(variant=variant).first()
    available = inventory.available_quantity if inventory is not None else 0
    if target_quantity > available:
        raise ValidationError(
            {
                "quantity": (
                    f"Only {available} unit(s) available for {variant.sku}."
                )
            }
        )


# ==========================================
# CART VIEWSET
# ==========================================
class CartViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Read-only viewset for displaying the authenticated user's shopping cart and cart items.
    """
    serializer_class = CartSerializer

    def get_queryset(self):
        return (
            Cart.objects.filter(user=self.request.user)
            .prefetch_related(
                "items",
                "items__variant",
                "items__variant__product",
                "items__variant__inventory",
                "items__variant__product__images",
            )
            .order_by("id")
        )

    def get_permissions(self):
        return [IsAuthenticated(), IsOwner()]


# ==========================================
# CART ITEM VIEWSET
# ==========================================
class CartItemViewSet(viewsets.ModelViewSet):
    """
    ViewSet for adding, updating, and removing items in the shopping cart.
    Duplicate variant additions increment quantity and validate inventory atomically.
    """
    serializer_class = CartItemSerializer

    def get_queryset(self):
        return (
            CartItem.objects.filter(cart__user=self.request.user)
            .select_related(
                "cart",
                "variant",
                "variant__product",
                "variant__inventory",
            )
            .prefetch_related("variant__product__images")
            .order_by("id")
        )

    def get_permissions(self):
        return [IsAuthenticated(), IsOwner()]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        cart, _ = Cart.objects.get_or_create(user=request.user)
        variant = serializer.validated_data["variant"]
        add_qty = serializer.validated_data.get("quantity", 1)

        existing = (
            CartItem.objects.select_for_update()
            .filter(cart=cart, variant=variant)
            .first()
        )
        if existing is not None:
            new_qty = existing.quantity + add_qty
            _validate_variant_and_stock(variant, new_qty)
            existing.quantity = new_qty
            existing.save(update_fields=["quantity", "updated_at"])
            out = self.get_serializer(existing)
            return Response(out.data, status=status.HTTP_200_OK)

        _validate_variant_and_stock(variant, add_qty)
        item = CartItem.objects.create(cart=cart, variant=variant, quantity=add_qty)
        out = self.get_serializer(item)
        return Response(out.data, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)

        variant = serializer.validated_data.get("variant", instance.variant)
        new_qty = serializer.validated_data.get("quantity", instance.quantity)
        _validate_variant_and_stock(variant, new_qty)

        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


# ==========================================
# WISHLIST VIEWSET
# ==========================================
class WishlistViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Read-only viewset for retrieving the user's wishlist and wishlist items.
    """
    serializer_class = WishlistSerializer

    def get_queryset(self):
        return (
            Wishlist.objects.filter(user=self.request.user)
            .prefetch_related(
                "items",
                "items__product",
                "items__product__product",
                "items__product__inventory",
                "items__product__product__images",
            )
            .order_by("id")
        )

    def get_permissions(self):
        return [IsAuthenticated(), IsOwner()]


# ==========================================
# WISHLIST ITEM VIEWSET
# ==========================================
class WishlistItemViewSet(viewsets.ModelViewSet):
    """
    ViewSet for adding, listing, and removing items from a wishlist idempotently.
    """
    serializer_class = WishlistItemSerializer

    def get_queryset(self):
        return (
            WishlistItem.objects.filter(wishlist__user=self.request.user)
            .select_related(
                "wishlist",
                "product",
                "product__product",
                "product__inventory",
            )
            .prefetch_related("product__product__images")
            .order_by("id")
        )

    def get_permissions(self):
        return [IsAuthenticated(), IsOwner()]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        wishlist, _ = Wishlist.objects.get_or_create(user=request.user)
        product_variant = serializer.validated_data["product"]

        if not product_variant.is_active or not product_variant.product.is_active:
            raise PermissionDenied("This product variant is not available.")

        existing = WishlistItem.objects.filter(
            wishlist=wishlist, product=product_variant
        ).first()
        if existing is not None:
            out = self.get_serializer(existing)
            return Response(out.data, status=status.HTTP_200_OK)

        item = WishlistItem.objects.create(wishlist=wishlist, product=product_variant)
        out = self.get_serializer(item)
        return Response(out.data, status=status.HTTP_201_CREATED)
