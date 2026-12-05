from datetime import timedelta
from decimal import Decimal
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.cart.models import Cart
from apps.inventory.services import (
    release_stock_for_order,
    restock_settled_order,
    settle_stock_for_order,
    validate_and_reserve_stock,
)
from apps.marketing.services import (
    quantize_money,
    release_coupon_usage_for_order,
    reserve_coupon_usage_for_order,
    validate_coupon_for_subtotal,
)
from .models import Order, OrderItem, OrderStatusHistory
from .pricing import calculate_checkout_totals


ALLOWED_STATUS_TRANSITIONS = {
    Order.Status.PENDING: {
        Order.Status.CONFIRMED,
        Order.Status.CANCELLED,
    },
    Order.Status.CONFIRMED: {
        Order.Status.PROCESSING,
        Order.Status.CANCELLED,
    },
    Order.Status.PROCESSING: {
        Order.Status.PACKED,
        Order.Status.CANCELLED,
    },
    Order.Status.PACKED: {
        Order.Status.SHIPPED,
        Order.Status.CANCELLED,
    },
    Order.Status.SHIPPED: {
        Order.Status.OUT_FOR_DELIVERY,
    },
    Order.Status.OUT_FOR_DELIVERY: {
        Order.Status.DELIVERED,
    },
    Order.Status.DELIVERED: {
        Order.Status.RETURNED,
    },
    Order.Status.RETURNED: {
        Order.Status.REFUNDED,
    },
    Order.Status.CANCELLED: set(),
    Order.Status.REFUNDED: set(),
}

CANCELLABLE_STATUSES = {
    Order.Status.PENDING,
    Order.Status.CONFIRMED,
    Order.Status.PROCESSING,
    Order.Status.PACKED,
}


def generate_order_number():
    """
    Generates a unique order reference number using standard prefix and UUID prefix.
    Example: ORD-A1B2C3D4E5F6
    """
    return f"ORD-{uuid.uuid4().hex[:12].upper()}"


def _ensure_pending_refund_for_paid_order(order, reason):
    """
    Creates a pending Refund record if the order was paid via online gateway
    and does not already have an active or completed refund.
    """
    if order.payment_status != Order.PaymentStatus.PAID:
        return None

    payment = getattr(order, "payment", None)
    if payment is None:
        return None

    from apps.payments.models import Payment, Refund

    if payment.payment_method != Payment.Method.RAZORPAY:
        return None
    if payment.status != Payment.Status.SUCCESS:
        return None

    existing = payment.refunds.filter(
        status__in=[
            Refund.Status.PENDING,
            Refund.Status.PROCESSING,
            Refund.Status.COMPLETED,
        ]
    ).exists()
    if existing:
        return None

    return Refund.objects.create(
        payment=payment,
        amount=order.total_amount,
        reason=reason,
        status=Refund.Status.PENDING,
    )


@transaction.atomic
def create_order_from_cart(
    user,
    shipping_address,
    billing_address=None,
    notes="",
    coupon_code="",
):
    """
    Creates an Order from the user's active Cart in a single database transaction.
    Validates & reserves stock via centralized inventory service.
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
    validated_items = []
    items_with_qty = []

    for cart_item in cart_items:
        variant = cart_item.variant
        product = variant.product

        unit_price = (
            variant.price
            if variant.price is not None
            else product.selling_price
        )
        total_price = unit_price * cart_item.quantity
        subtotal += total_price

        validated_items.append({
            "cart_item": cart_item,
            "variant": variant,
            "product": product,
            "unit_price": unit_price,
            "total_price": total_price,
        })
        items_with_qty.append((variant, cart_item.quantity))

    subtotal = quantize_money(subtotal)

    coupon = None
    discount_amount = Decimal("0.00")
    if coupon_code and coupon_code.strip():
        coupon, discount_amount = validate_coupon_for_subtotal(
            code=coupon_code,
            subtotal=subtotal,
            lock=True,
        )

    totals = calculate_checkout_totals(
        validated_items=validated_items,
        subtotal=subtotal,
        discount_amount=discount_amount,
        shipping_address=shipping_address,
    )

    order = Order.objects.create(
        user=user,
        coupon=coupon,
        coupon_code=coupon.code if coupon else "",
        order_number=generate_order_number(),
        status=Order.Status.PENDING,
        payment_status=Order.PaymentStatus.PENDING,
        stock_status=Order.StockStatus.NONE,
        subtotal=totals["subtotal"],
        discount_amount=totals["discount_amount"],
        shipping_amount=totals["shipping_amount"],
        tax_amount=totals["tax_amount"],
        tax_details=totals["tax_details"],
        total_amount=totals["total_amount"],
        shipping_address=shipping_address,
        billing_address=billing_address,
        notes=notes,
    )

    for item in validated_items:
        OrderItem.objects.create(
            order=order,
            variant=item["variant"],
            product_name=item["product"].name,
            sku=item["variant"].sku,
            quantity=item["cart_item"].quantity,
            unit_price=item["unit_price"],
            total_price=item["total_price"],
        )

    # Validate & reserve stock atomically (rolls back order if insufficient)
    validate_and_reserve_stock(order, items_with_qty, user=user)

    if coupon is not None:
        reserve_coupon_usage_for_order(
            coupon=coupon,
            user=user,
            order=order,
            discount_amount=discount_amount,
        )

    OrderStatusHistory.objects.create(
        order=order,
        status=Order.Status.PENDING,
        changed_by=user,
        note="Order created from checkout.",
    )

    cart.items.all().delete()
    return order


@transaction.atomic
def cancel_order_by_customer(order, user, reason=""):
    """
    Cancels an order on behalf of the owning customer if it is in a cancellable state.
    Releases reserved stock or restocks settled stock + records pending refund.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)

    if order.user_id != user.id:
        raise ValidationError("You can only cancel your own orders.")

    if order.status not in CANCELLABLE_STATUSES:
        raise ValidationError(
            f"Order cannot be cancelled when status is '{order.status}'."
        )

    if order.stock_status == Order.StockStatus.RESERVED:
        release_stock_for_order(
            order,
            user=user,
            transaction_type="cancellation",
            note=f"Customer cancelled order: {reason}" if reason else "Customer cancelled order.",
        )
    elif order.stock_status == Order.StockStatus.SETTLED:
        restock_settled_order(
            order,
            user=user,
            transaction_type="return",
            note=f"Restocked after paid order cancellation: {reason}" if reason else "Restocked after paid order cancellation.",
        )

    refund = _ensure_pending_refund_for_paid_order(
        order,
        reason=reason or "Customer cancelled paid order.",
    )

    if order.payment_status != Order.PaymentStatus.PAID:
        release_coupon_usage_for_order(order)

    order.status = Order.Status.CANCELLED
    order.save(update_fields=["status", "updated_at"])

    note_parts = ["Order cancelled by customer."]
    if reason:
        note_parts.append(f"Reason: {reason}")
    if refund:
        note_parts.append(f"Pending refund #{refund.id} recorded for {refund.amount} INR.")

    OrderStatusHistory.objects.create(
        order=order,
        status=Order.Status.CANCELLED,
        changed_by=user,
        note=" ".join(note_parts),
    )

    return order


@transaction.atomic
def update_order_status(order, new_status, user, note=""):
    """
    Transitions an order to a new status following ALLOWED_STATUS_TRANSITIONS.
    Handles COD stock settlement on dispatch (SHIPPED), release on CANCELLED,
    and restocking on RETURNED.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)

    if new_status == order.status:
        raise ValidationError(f"Order is already in '{new_status}' status.")

    allowed = ALLOWED_STATUS_TRANSITIONS.get(order.status, set())
    if new_status not in allowed:
        raise ValidationError(
            f"Invalid status transition from '{order.status}' to '{new_status}'."
        )

    if new_status == Order.Status.SHIPPED and order.stock_status == Order.StockStatus.RESERVED:
        settle_stock_for_order(
            order,
            user=user,
            note=f"Stock settled upon dispatch of order {order.order_number}.",
        )
    elif new_status == Order.Status.CANCELLED:
        if order.stock_status == Order.StockStatus.RESERVED:
            release_stock_for_order(
                order,
                user=user,
                transaction_type="cancellation",
                note=note or f"Order {order.order_number} cancelled by staff.",
            )
        elif order.stock_status == Order.StockStatus.SETTLED:
            restock_settled_order(
                order,
                user=user,
                transaction_type="return",
                note=note or f"Restocked after staff cancellation of order {order.order_number}.",
            )
        _ensure_pending_refund_for_paid_order(
            order,
            reason=note or "Staff cancelled paid order.",
        )
        if order.payment_status != Order.PaymentStatus.PAID:
            release_coupon_usage_for_order(order)
    elif new_status == Order.Status.RETURNED:
        if order.stock_status == Order.StockStatus.SETTLED:
            restock_settled_order(
                order,
                user=user,
                transaction_type="return",
                note=note or f"Stock returned for order {order.order_number}.",
            )

    order.status = new_status
    order.save(update_fields=["status", "updated_at"])

    OrderStatusHistory.objects.create(
        order=order,
        status=new_status,
        changed_by=user,
        note=note or f"Order status updated to {new_status}.",
    )

    return order


def expire_abandoned_pending_orders(expiry_minutes=None):
    """
    Expires abandoned PENDING orders older than expiry_minutes.
    Idempotent: locks each candidate order and skips if already paid or non-pending.
    Returns count of expired orders.
    """
    minutes = (
        expiry_minutes
        if expiry_minutes is not None
        else getattr(settings, "PENDING_ORDER_EXPIRY_MINUTES", 30)
    )
    cutoff = timezone.now() - timedelta(minutes=minutes)

    candidate_ids = list(
        Order.objects.filter(
            status=Order.Status.PENDING,
            payment_status=Order.PaymentStatus.PENDING,
            created_at__lt=cutoff,
        ).values_list("id", flat=True)
    )

    expired_count = 0
    for order_id in candidate_ids:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order_id)
            if (
                order.status != Order.Status.PENDING
                or order.payment_status != Order.PaymentStatus.PENDING
            ):
                continue

            if order.stock_status == Order.StockStatus.RESERVED:
                release_stock_for_order(
                    order,
                    user=None,
                    transaction_type="cancellation",
                    note=f"Pending order {order.order_number} expired after {minutes} minutes.",
                )

            release_coupon_usage_for_order(order)

            payment = getattr(order, "payment", None)
            if payment is not None:
                from apps.payments.models import Payment

                if payment.status in {Payment.Status.CREATED, Payment.Status.PENDING}:
                    payment.status = Payment.Status.FAILED
                    payment.save(update_fields=["status", "updated_at"])

            order.status = Order.Status.CANCELLED
            order.payment_status = Order.PaymentStatus.FAILED
            order.save(update_fields=["status", "payment_status", "updated_at"])

            OrderStatusHistory.objects.create(
                order=order,
                status=Order.Status.CANCELLED,
                changed_by=None,
                note=f"Order automatically expired after {minutes} minutes without payment.",
            )
            expired_count += 1

    return expired_count
