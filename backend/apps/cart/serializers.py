from decimal import Decimal

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .models import (
    Cart,
    CartItem,
    Wishlist,
    WishlistItem,
)


def _get_variant_primary_image_url(variant, request=None):
    product = variant.product
    images = list(product.images.all())
    if not images:
        return None
    primary = next((img for img in images if img.is_primary), images[0])
    if not primary.image:
        return None
    url = primary.image.url
    return request.build_absolute_uri(url) if request else url


def _get_variant_unit_price(variant):
    price = variant.price if variant.price is not None else variant.product.selling_price
    return Decimal(price).quantize(Decimal("0.01"))


def _get_variant_available_quantity(variant):
    inv = getattr(variant, "inventory", None)
    if inv is None:
        return 0
    return inv.available_quantity


# ==========================================
# CART ITEM SERIALIZER
# ==========================================
class CartItemSerializer(serializers.ModelSerializer):
    """
    Serializer for individual items inside a shopping cart.
    Includes read-only product/variant display details calculated server-side.
    """
    quantity = serializers.IntegerField(min_value=1, default=1)
    product_id = serializers.IntegerField(source="variant.product.id", read_only=True)
    product_name = serializers.CharField(source="variant.product.name", read_only=True)
    product_slug = serializers.CharField(source="variant.product.slug", read_only=True)
    sku = serializers.CharField(source="variant.sku", read_only=True)
    unit_price = serializers.SerializerMethodField()
    line_total = serializers.SerializerMethodField()
    available_quantity = serializers.SerializerMethodField()
    primary_image = serializers.SerializerMethodField()

    class Meta:
        model = CartItem
        fields = [
            "id",
            "variant",
            "product_id",
            "product_name",
            "product_slug",
            "sku",
            "quantity",
            "unit_price",
            "line_total",
            "available_quantity",
            "primary_image",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "product_id",
            "product_name",
            "product_slug",
            "sku",
            "unit_price",
            "line_total",
            "available_quantity",
            "primary_image",
            "created_at",
            "updated_at",
        ]

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_unit_price(self, obj):
        return str(_get_variant_unit_price(obj.variant))

    @extend_schema_field(serializers.DecimalField(max_digits=12, decimal_places=2))
    def get_line_total(self, obj):
        total = _get_variant_unit_price(obj.variant) * obj.quantity
        return str(total.quantize(Decimal("0.01")))

    @extend_schema_field(serializers.IntegerField())
    def get_available_quantity(self, obj):
        return _get_variant_available_quantity(obj.variant)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_primary_image(self, obj):
        return _get_variant_primary_image_url(
            obj.variant, request=self.context.get("request")
        )


# ==========================================
# CART SERIALIZER
# ==========================================
class CartSerializer(serializers.ModelSerializer):
    """
    Serializer for the main shopping cart object with server-calculated totals.
    """
    items = CartItemSerializer(many=True, read_only=True)
    subtotal = serializers.SerializerMethodField()
    total_items = serializers.SerializerMethodField()

    class Meta:
        model = Cart
        fields = [
            "id",
            "user",
            "items",
            "subtotal",
            "total_items",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "items",
            "subtotal",
            "total_items",
            "created_at",
            "updated_at",
        ]

    @extend_schema_field(serializers.DecimalField(max_digits=12, decimal_places=2))
    def get_subtotal(self, obj):
        total = Decimal("0.00")
        for item in obj.items.all():
            total += _get_variant_unit_price(item.variant) * item.quantity
        return str(total.quantize(Decimal("0.01")))

    @extend_schema_field(serializers.IntegerField())
    def get_total_items(self, obj):
        return sum(item.quantity for item in obj.items.all())


# ==========================================
# WISHLIST ITEM SERIALIZER
# ==========================================
class WishlistItemSerializer(serializers.ModelSerializer):
    """
    Serializer for individual items added to a user's wishlist.
    """
    product_id = serializers.IntegerField(source="product.product.id", read_only=True)
    product_name = serializers.CharField(source="product.product.name", read_only=True)
    product_slug = serializers.CharField(source="product.product.slug", read_only=True)
    sku = serializers.CharField(source="product.sku", read_only=True)
    unit_price = serializers.SerializerMethodField()
    available_quantity = serializers.SerializerMethodField()
    primary_image = serializers.SerializerMethodField()

    class Meta:
        model = WishlistItem
        fields = [
            "id",
            "product",
            "product_id",
            "product_name",
            "product_slug",
            "sku",
            "unit_price",
            "available_quantity",
            "primary_image",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "product_id",
            "product_name",
            "product_slug",
            "sku",
            "unit_price",
            "available_quantity",
            "primary_image",
            "created_at",
        ]

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_unit_price(self, obj):
        return str(_get_variant_unit_price(obj.product))

    @extend_schema_field(serializers.IntegerField())
    def get_available_quantity(self, obj):
        return _get_variant_available_quantity(obj.product)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_primary_image(self, obj):
        return _get_variant_primary_image_url(
            obj.product, request=self.context.get("request")
        )


# ==========================================
# WISHLIST SERIALIZER
# ==========================================
class WishlistSerializer(serializers.ModelSerializer):
    """
    Serializer for a user's full wishlist, containing nested wishlist items.
    """
    items = WishlistItemSerializer(many=True, read_only=True)

    class Meta:
        model = Wishlist
        fields = [
            "id",
            "user",
            "items",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "items",
            "created_at",
            "updated_at",
        ]
