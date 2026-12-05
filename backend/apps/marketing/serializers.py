from decimal import Decimal

from rest_framework import serializers

from .models import Coupon, CouponUsage


# ==========================================
# COUPON SERIALIZER
# ==========================================
class CouponSerializer(serializers.ModelSerializer):
    """
    Serializer for managing discount coupons, validity dates, minimum order limits, and usage counts.
    """

    class Meta:
        model = Coupon
        fields = [
            "id",
            "code",
            "discount_type",
            "discount_value",
            "minimum_order_value",
            "maximum_discount",
            "usage_limit",
            "used_count",
            "starts_at",
            "expires_at",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "used_count",
            "created_at",
            "updated_at",
        ]
        extra_kwargs = {
            "code": {
                "validators": [],
            }
        }

    def validate_code(self, value):
        """
        Normalizes coupon codes to uppercase, strips whitespace, and enforces uniqueness.
        """
        normalized = value.strip().upper()
        if not normalized:
            raise serializers.ValidationError("Coupon code cannot be empty.")

        qs = Coupon.objects.filter(code=normalized)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A coupon with this code already exists.")

        return normalized

    def validate(self, attrs):
        discount_type = attrs.get(
            "discount_type",
            getattr(self.instance, "discount_type", None),
        )
        discount_value = attrs.get(
            "discount_value",
            getattr(self.instance, "discount_value", None),
        )
        minimum_order_value = attrs.get(
            "minimum_order_value",
            getattr(self.instance, "minimum_order_value", Decimal("0.00")),
        )
        maximum_discount = attrs.get(
            "maximum_discount",
            getattr(self.instance, "maximum_discount", None),
        )
        starts_at = attrs.get(
            "starts_at",
            getattr(self.instance, "starts_at", None),
        )
        expires_at = attrs.get(
            "expires_at",
            getattr(self.instance, "expires_at", None),
        )

        if discount_value is not None and discount_value <= Decimal("0.00"):
            raise serializers.ValidationError(
                {"discount_value": "Discount value must be greater than zero."}
            )

        if (
            discount_type == Coupon.DiscountType.PERCENTAGE
            and discount_value is not None
            and discount_value > Decimal("100.00")
        ):
            raise serializers.ValidationError(
                {"discount_value": "Percentage discount cannot exceed 100%."}
            )

        if minimum_order_value is not None and minimum_order_value < Decimal("0.00"):
            raise serializers.ValidationError(
                {"minimum_order_value": "Minimum order value cannot be negative."}
            )

        if maximum_discount is not None and maximum_discount <= Decimal("0.00"):
            raise serializers.ValidationError(
                {"maximum_discount": "Maximum discount must be greater than zero."}
            )

        if starts_at and expires_at and expires_at <= starts_at:
            raise serializers.ValidationError(
                {"expires_at": "Expiration date must be after start date."}
            )

        return attrs


# ==========================================
# COUPON USAGE SERIALIZER
# ==========================================
class CouponUsageSerializer(serializers.ModelSerializer):
    """
    Serializer for tracking coupon redemption records per user and order.
    """

    class Meta:
        model = CouponUsage
        fields = [
            "id",
            "coupon",
            "user",
            "order",
            "discount_amount",
            "status",
            "used_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "order",
            "discount_amount",
            "status",
            "used_at",
        ]


# ==========================================
# VALIDATE COUPON SERIALIZER
# ==========================================
class ValidateCouponSerializer(serializers.Serializer):
    """
    Accepts only a coupon code; subtotal is always computed server-side from the user's cart.
    """
    code = serializers.CharField(max_length=50)
