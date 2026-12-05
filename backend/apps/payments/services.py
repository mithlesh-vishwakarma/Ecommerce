from decimal import Decimal
import json

from django.conf import settings
from django.db import transaction
from django.utils import timezone
import razorpay
from rest_framework.exceptions import ValidationError

from apps.inventory.services import (
    release_stock_for_order,
    settle_stock_for_order,
)
from apps.orders.models import Order, OrderStatusHistory
from .models import Payment, PaymentTransaction, Refund


def get_razorpay_client():
    """
    Initializes and returns the Razorpay API Client instance using configured Key ID and Secret.
    """
    return razorpay.Client(
        auth=(
            settings.RAZORPAY_KEY_ID,
            settings.RAZORPAY_KEY_SECRET,
        )
    )


def _record_late_payment_for_reconciliation(
    payment,
    order,
    razorpay_order_id,
    razorpay_payment_id,
    razorpay_signature="",
    raw_payload=None,
    source="webhook",
):
    """
    Records a captured payment that arrived after the order was already cancelled/expired.
    Never reactivates the order or deducts stock; marks payment for reconciliation
    and creates a pending Refund record.
    """
    payment.transaction_id = razorpay_payment_id or payment.transaction_id
    payment.paid_at = payment.paid_at or timezone.now()
    payment.status = Payment.Status.RECONCILIATION_REQUIRED
    payment.save(update_fields=["transaction_id", "paid_at", "status", "updated_at"])

    if razorpay_payment_id:
        PaymentTransaction.objects.get_or_create(
            transaction_id=razorpay_payment_id,
            defaults={
                "payment": payment,
                "gateway_transaction_id": razorpay_payment_id,
                "amount": payment.amount,
                "status": "reconciliation_required",
                "gateway_response": raw_payload
                or {
                    "razorpay_order_id": razorpay_order_id,
                    "razorpay_payment_id": razorpay_payment_id,
                    "razorpay_signature": razorpay_signature,
                },
            },
        )

    existing_refund = payment.refunds.filter(
        status__in=[
            Refund.Status.PENDING,
            Refund.Status.PROCESSING,
            Refund.Status.COMPLETED,
        ]
    ).exists()
    if not existing_refund:
        Refund.objects.create(
            payment=payment,
            amount=payment.amount,
            reason=f"Late payment captured via {source} for cancelled/expired order {order.order_number}.",
            status=Refund.Status.PENDING,
        )

    OrderStatusHistory.objects.create(
        order=order,
        status=order.status,
        changed_by=None,
        note=(
            f"Late Razorpay payment ({razorpay_payment_id}) captured via {source} "
            f"after order was cancelled/expired. Marked for reconciliation and refund."
        ),
    )


@transaction.atomic
def handle_payment_failure(payment, reason="Payment failed or cancelled.", user=None):
    """
    Handles payment failure or cancellation idempotently:
    1. Locks Payment and Order.
    2. Prevents cancelling an already paid payment.
    3. Releases reserved inventory stock via centralized inventory service.
    4. Marks Order as CANCELLED / FAILED and logs OrderStatusHistory.
    """
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    order = Order.objects.select_for_update().get(pk=payment.order_id)

    if (
        payment.status == Payment.Status.SUCCESS
        or order.payment_status == Order.PaymentStatus.PAID
    ):
        raise ValidationError("Cannot mark an already paid payment as failed.")

    if (
        payment.status == Payment.Status.FAILED
        and order.status == Order.Status.CANCELLED
    ):
        return payment

    payment.status = Payment.Status.FAILED
    payment.save(update_fields=["status", "updated_at"])

    order.status = Order.Status.CANCELLED
    order.payment_status = Order.PaymentStatus.FAILED
    order.save(update_fields=["status", "payment_status", "updated_at"])

    release_stock_for_order(
        order,
        user=user or order.user,
        transaction_type="cancellation",
        note=f"Payment failure/cancellation: {reason}",
    )

    OrderStatusHistory.objects.create(
        order=order,
        status=Order.Status.CANCELLED,
        changed_by=user or order.user,
        note=f"Order cancelled due to payment failure: {reason}",
    )

    return payment


@transaction.atomic
def create_payment_order(order, user, payment_method=Payment.Method.RAZORPAY):
    """
    Creates a payment session for the given Order.
    Supports both Razorpay and Cash on Delivery (COD).
    """
    order = Order.objects.select_for_update().get(pk=order.pk)

    if order.user_id != user.id:
        raise ValidationError("You are not allowed to pay for this order.")

    if order.payment_status == Order.PaymentStatus.PAID:
        raise ValidationError("This order has already been paid.")

    if order.status in {
        Order.Status.CANCELLED,
        Order.Status.RETURNED,
        Order.Status.REFUNDED,
    }:
        raise ValidationError(
            f"Cannot initiate payment for an order with status '{order.status}'."
        )

    # Handle Cash on Delivery (COD): reserve remains until dispatch (SHIPPED)
    if payment_method == Payment.Method.COD:
        payment, created = Payment.objects.get_or_create(
            order=order,
            defaults={
                "payment_method": Payment.Method.COD,
                "amount": order.total_amount,
                "status": Payment.Status.PENDING,
            },
        )
        if not created and payment.payment_method != Payment.Method.COD:
            payment.payment_method = Payment.Method.COD
            payment.save(update_fields=["payment_method", "updated_at"])

        order.status = Order.Status.CONFIRMED
        order.payment_status = Order.PaymentStatus.PENDING
        order.save(update_fields=["status", "payment_status", "updated_at"])

        OrderStatusHistory.objects.create(
            order=order,
            status=Order.Status.CONFIRMED,
            changed_by=user,
            note="Order confirmed with Cash on Delivery (COD). Stock remains reserved until dispatch.",
        )
        return payment

    # Handle Razorpay Gateway payment creation
    payment, created = Payment.objects.get_or_create(
        order=order,
        defaults={
            "payment_method": Payment.Method.RAZORPAY,
            "amount": order.total_amount,
            "status": Payment.Status.CREATED,
        },
    )

    if payment.gateway_order_id:
        return payment

    client = get_razorpay_client()
    razorpay_order = client.order.create(
        {
            "amount": int(Decimal(order.total_amount) * 100),
            "currency": "INR",
            "receipt": order.order_number,
        }
    )

    payment.gateway_order_id = razorpay_order["id"]
    payment.status = Payment.Status.PENDING
    payment.save(update_fields=["gateway_order_id", "status", "updated_at"])

    return payment


@transaction.atomic
def verify_payment(
    payment,
    razorpay_order_id,
    razorpay_payment_id,
    razorpay_signature,
):
    """
    Verifies Razorpay payment signature after successful completion on the frontend.
    Includes idempotency guards, transaction logging, stock settlement, and late-payment safety.
    """
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    order = Order.objects.select_for_update().get(pk=payment.order_id)

    if payment.status == Payment.Status.SUCCESS:
        if order.stock_status == Order.StockStatus.RESERVED:
            settle_stock_for_order(
                order,
                user=order.user,
                reference=payment.transaction_id or razorpay_payment_id,
                note="Stock settled during idempotent payment verification.",
            )
        return payment

    if payment.gateway_order_id != razorpay_order_id:
        raise ValidationError("Razorpay order ID does not match.")

    client = get_razorpay_client()

    try:
        client.utility.verify_payment_signature(
            {
                "razorpay_order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
                "razorpay_signature": razorpay_signature,
            }
        )
    except Exception as exc:
        if order.status != Order.Status.CANCELLED:
            handle_payment_failure(
                payment,
                reason=f"Signature verification failed: {str(exc)}",
                user=order.user,
            )
        raise ValidationError("Payment verification failed.")

    # Late payment guard: if order was already cancelled/expired, do not reactivate or deduct stock
    if order.status == Order.Status.CANCELLED:
        _record_late_payment_for_reconciliation(
            payment=payment,
            order=order,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
            source="verify",
        )
        return payment

    payment.transaction_id = razorpay_payment_id
    payment.status = Payment.Status.SUCCESS
    payment.paid_at = timezone.now()
    payment.save(update_fields=["transaction_id", "status", "paid_at", "updated_at"])

    PaymentTransaction.objects.get_or_create(
        transaction_id=razorpay_payment_id,
        defaults={
            "payment": payment,
            "gateway_transaction_id": razorpay_payment_id,
            "amount": payment.amount,
            "status": "success",
            "gateway_response": {
                "razorpay_order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
                "razorpay_signature": razorpay_signature,
            },
        },
    )

    order.payment_status = Order.PaymentStatus.PAID
    order.status = Order.Status.CONFIRMED
    order.save(update_fields=["payment_status", "status", "updated_at"])

    settle_stock_for_order(
        order,
        user=order.user,
        reference=razorpay_payment_id,
        note="Stock settled after Razorpay payment verification.",
    )

    OrderStatusHistory.objects.create(
        order=order,
        status=Order.Status.CONFIRMED,
        changed_by=order.user,
        note="Payment verified successfully via Razorpay.",
    )

    return payment


@transaction.atomic
def process_refund(payment, amount, reason, user=None):
    """
    Initiates a refund with Razorpay API and updates Refund, Payment, and Order states.
    """
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    order = Order.objects.select_for_update().get(pk=payment.order_id)

    if payment.status not in {
        Payment.Status.SUCCESS,
        Payment.Status.RECONCILIATION_REQUIRED,
    }:
        raise ValidationError("Only captured payments can be refunded.")

    if Decimal(amount) <= 0 or Decimal(amount) > Decimal(payment.amount):
        raise ValidationError("Invalid refund amount.")

    client = get_razorpay_client()

    try:
        razorpay_refund = client.payment.refund(
            payment.transaction_id,
            {"amount": int(Decimal(amount) * 100)},
        )
    except Exception as exc:
        raise ValidationError(f"Razorpay refund failed: {str(exc)}")

    refund_record = Refund.objects.create(
        payment=payment,
        amount=amount,
        reason=reason,
        gateway_refund_id=razorpay_refund.get("id", ""),
        status=Refund.Status.COMPLETED,
    )

    total_refunded = sum(
        r.amount for r in payment.refunds.filter(status=Refund.Status.COMPLETED)
    )

    if total_refunded >= payment.amount:
        payment.status = Payment.Status.REFUNDED
        order.payment_status = Order.PaymentStatus.REFUNDED
        if order.status != Order.Status.CANCELLED:
            order.status = Order.Status.REFUNDED
    else:
        order.payment_status = Order.PaymentStatus.PARTIALLY_REFUNDED

    payment.save(update_fields=["status", "updated_at"])
    order.save(update_fields=["payment_status", "status", "updated_at"])

    OrderStatusHistory.objects.create(
        order=order,
        status=order.status,
        changed_by=user,
        note=f"Refund of {amount} INR processed successfully. Reason: {reason}",
    )

    return refund_record


@transaction.atomic
def process_razorpay_webhook(payload_body, signature_header):
    """
    Verifies and processes asynchronous Razorpay Webhook notifications.
    Supports events: payment.captured, payment.failed, order.paid.
    Guards against duplicate webhooks and late payments on cancelled/expired orders.
    """
    webhook_secret = getattr(settings, "RAZORPAY_WEBHOOK_SECRET", None)
    if not webhook_secret:
        raise ValidationError("RAZORPAY_WEBHOOK_SECRET is not configured.")

    client = get_razorpay_client()
    try:
        client.utility.verify_webhook_signature(
            payload_body.decode("utf-8") if isinstance(payload_body, bytes) else payload_body,
            signature_header,
            webhook_secret,
        )
    except Exception:
        raise ValidationError("Invalid webhook signature.")

    data = json.loads(payload_body)
    event = data.get("event")
    payload = data.get("payload", {})

    if event in ["payment.captured", "order.paid"]:
        payment_entity = payload.get("payment", {}).get("entity", {})
        razorpay_order_id = payment_entity.get("order_id")
        razorpay_payment_id = payment_entity.get("id")

        if razorpay_order_id:
            try:
                payment = Payment.objects.select_for_update().get(
                    gateway_order_id=razorpay_order_id
                )
            except Payment.DoesNotExist:
                return {"status": "ignored", "event": event}

            order = Order.objects.select_for_update().get(pk=payment.order_id)

            # Late payment on cancelled/expired order: reconcile & queue refund, do not reactivate
            if order.status == Order.Status.CANCELLED:
                _record_late_payment_for_reconciliation(
                    payment=payment,
                    order=order,
                    razorpay_order_id=razorpay_order_id,
                    razorpay_payment_id=razorpay_payment_id,
                    raw_payload=data,
                    source="webhook",
                )
                return {"status": "reconciliation_required", "event": event}

            if payment.status != Payment.Status.SUCCESS:
                payment.transaction_id = razorpay_payment_id or payment.transaction_id
                payment.status = Payment.Status.SUCCESS
                payment.paid_at = timezone.now()
                payment.save(
                    update_fields=["transaction_id", "status", "paid_at", "updated_at"]
                )

                if razorpay_payment_id:
                    PaymentTransaction.objects.get_or_create(
                        transaction_id=razorpay_payment_id,
                        defaults={
                            "payment": payment,
                            "gateway_transaction_id": razorpay_payment_id,
                            "amount": payment.amount,
                            "status": "success",
                            "gateway_response": data,
                        },
                    )

                order.payment_status = Order.PaymentStatus.PAID
                order.status = Order.Status.CONFIRMED
                order.save(update_fields=["payment_status", "status", "updated_at"])

                settle_stock_for_order(
                    order,
                    user=None,
                    reference=razorpay_payment_id or order.order_number,
                    note="Stock settled via Razorpay webhook.",
                )

                OrderStatusHistory.objects.create(
                    order=order,
                    status=Order.Status.CONFIRMED,
                    changed_by=None,
                    note="Payment captured via Razorpay Webhook.",
                )

    elif event == "payment.failed":
        payment_entity = payload.get("payment", {}).get("entity", {})
        razorpay_order_id = payment_entity.get("order_id")
        error_description = payment_entity.get(
            "error_description",
            "Payment failed via webhook notification.",
        )

        if razorpay_order_id:
            try:
                payment = Payment.objects.select_for_update().get(
                    gateway_order_id=razorpay_order_id
                )
            except Payment.DoesNotExist:
                return {"status": "ignored", "event": event}

            if payment.status not in {
                Payment.Status.SUCCESS,
                Payment.Status.FAILED,
                Payment.Status.RECONCILIATION_REQUIRED,
            }:
                handle_payment_failure(payment, reason=error_description, user=None)

    return {"status": "success", "event": event}
