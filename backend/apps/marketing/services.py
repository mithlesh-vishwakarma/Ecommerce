from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.cart.models import Cart
from apps.orders.models import Order
from .models import Coupon, CouponUsage


TWO_PLACES = Decimal("0.01")


def quantize_money(amount):
    """
    Quantizes a numeric/Decimal value to 2 decimal places using ROUND_HALF_UP.
    """
    return Decimal(amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def calculate_cart_subtotal(user):
    """
    Calculates the authenticated user's cart subtotal strictly from current
    database product/variant prices and validates product/variant availability.
    """
    try:
        cart = Cart.objects.prefetch_related(
            "items",
            "items__variant",
            "items__variant__product",
        ).get(user=user)
    except Cart.DoesNotExist:
        raise ValidationError("Cart does not exist.")

    cart_items = list(cart.items.all())
    if not cart_items:
        raise ValidationError("Your cart is empty.")

    subtotal = Decimal("0.00")
    for item in cart_items:
        variant = item.variant
        product = variant.product
        if not product.is_active or not variant.is_active:
            raise ValidationError(
                f"Variant {variant.sku} is no longer available."
            )
        unit_price = (
            variant.price if variant.price is not None else product.selling_price
        )
        subtotal += Decimal(unit_price) * item.quantity

    return quantize_money(subtotal)


def calculate_coupon_discount(coupon, subtotal):
    """
    Calculates discount amount using Decimal arithmetic.
    Respects percentage/fixed types, maximum_discount, and eligible subtotal.
    Never returns a negative discount or a discount greater than subtotal.
    """
    subtotal = quantize_money(subtotal)
    if subtotal <= Decimal("0.00"):
        return Decimal("0.00")

    if coupon.discount_type == Coupon.DiscountType.PERCENTAGE:
        if coupon.discount_value <= Decimal("0.00") or coupon.discount_value > Decimal("100.00"):
            raise ValidationError("Invalid percentage discount configuration.")
        discount = quantize_money(
            (subtotal * Decimal(coupon.discount_value)) / Decimal("100.00")
        )
    elif coupon.discount_type == Coupon.DiscountType.FIXED:
        if coupon.discount_value <= Decimal("0.00"):
            raise ValidationError("Invalid fixed discount configuration.")
        discount = quantize_money(coupon.discount_value)
    else:
        raise ValidationError("Unsupported coupon discount type.")

    if coupon.maximum_discount is not None:
        discount = min(discount, quantize_money(coupon.maximum_discount))

    discount = max(Decimal("0.00"), min(discount, subtotal))
    return quantize_money(discount)


def validate_coupon_for_subtotal(code, subtotal, lock=False):
    """
    Validates a coupon code against active status, schedule, minimum order value,
    and usage_limit. Optionally locks the Coupon row with select_for_update().
    Returns (coupon, discount_amount).
    """
    normalized_code = (code or "").strip().upper()
    if not normalized_code:
        raise ValidationError({"coupon_code": "Coupon code cannot be empty."})

    qs = Coupon.objects.select_for_update() if lock else Coupon.objects
    try:
        coupon = qs.get(code=normalized_code)
    except Coupon.DoesNotExist:
        raise ValidationError({"coupon_code": "Invalid coupon code."})

    if not coupon.is_active:
        raise ValidationError({"coupon_code": "This coupon is inactive."})

    now = timezone.now()
    if now < coupon.starts_at:
        raise ValidationError({"coupon_code": "This coupon is not active yet."})

    if now > coupon.expires_at:
        raise ValidationError({"coupon_code": "This coupon has expired."})

    subtotal = quantize_money(subtotal)
    if subtotal < quantize_money(coupon.minimum_order_value):
        raise ValidationError(
            {
                "coupon_code": (
                    f"Minimum order value of {coupon.minimum_order_value} INR "
                    f"is required to apply this coupon."
                )
            }
        )

    if coupon.usage_limit is not None and coupon.used_count >= coupon.usage_limit:
        raise ValidationError({"coupon_code": "This coupon usage limit has been reached."})

    discount_amount = calculate_coupon_discount(coupon, subtotal)
    return coupon, discount_amount


@transaction.atomic
def reserve_coupon_usage_for_order(coupon, user, order, discount_amount):
    """
    Reserves one usage slot on the locked Coupon and records an APPLIED CouponUsage
    for the given Order. Prevents duplicate CouponUsage for the same order.
    """
    coupon = Coupon.objects.select_for_update().get(pk=coupon.pk)

    if coupon.usage_limit is not None and coupon.used_count >= coupon.usage_limit:
        raise ValidationError({"coupon_code": "This coupon usage limit has been reached."})

    if CouponUsage.objects.filter(coupon=coupon, user=user, order=order).exists():
        raise ValidationError({"coupon_code": "Coupon has already been applied to this order."})

    usage = CouponUsage.objects.create(
        coupon=coupon,
        user=user,
        order=order,
        discount_amount=quantize_money(discount_amount),
        status=CouponUsage.Status.APPLIED,
    )

    coupon.used_count += 1
    coupon.save(update_fields=["used_count", "updated_at"])
    return usage


@transaction.atomic
def release_coupon_usage_for_order(order):
    """
    Releases reserved coupon usage for an unpaid cancelled, failed, or expired order.
    Paid orders never restore coupon usage automatically.
    Idempotent: preserves CouponUsage history by transitioning APPLIED -> RELEASED.
    """
    if order.payment_status == Order.PaymentStatus.PAID:
        return 0

    usages = list(
        CouponUsage.objects.select_for_update()
        .filter(order=order, status=CouponUsage.Status.APPLIED)
        .order_by("coupon_id")
    )
    if not usages:
        return 0

    coupon_ids = sorted({u.coupon_id for u in usages})
    coupons = {
        c.id: c
        for c in Coupon.objects.select_for_update()
        .filter(id__in=coupon_ids)
        .order_by("id")
    }

    released_count = 0
    for usage in usages:
        coupon = coupons.get(usage.coupon_id)
        if coupon and coupon.used_count > 0:
            coupon.used_count -= 1
            coupon.save(update_fields=["used_count", "updated_at"])
        usage.status = CouponUsage.Status.RELEASED
        usage.save(update_fields=["status"])
        released_count += 1

    return released_count
