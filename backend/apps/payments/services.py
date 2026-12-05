from decimal import Decimal
import json
import logging
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone
import razorpay
from rest_framework.exceptions import ValidationError

from apps.inventory.services import (
    release_stock_for_order,
    settle_stock_for_order,
)
from apps.marketing.services import release_coupon_usage_for_order
from apps.orders.models import Order, OrderStatusHistory
from .models import Payment, PaymentTransaction, Refund

logger = logging.getLogger(__name__)


def get_razorpay_client():
    """
    Initializes and returns the Razorpay API Client instance using configured Key ID and Secret.
    """
    key_id = getattr(settings, "RAZORPAY_KEY_ID", None)
    key_secret = getattr(settings, "RAZORPAY_KEY_SECRET", None)
    if not key_id or not key_secret:
        raise ValidationError("Razorpay credentials are not configured.")
    return razorpay.Client(auth=(key_id, key_secret))


def _sanitize_gateway_payload(payload):
    """
    Extracts only non-sensitive gateway metadata for audit storage.
    Never stores card numbers, CVV, bank credentials, or secrets.
    """
    if not isinstance(payload, dict):
        return {}

    safe = {}
    if "event" in payload:
        safe["event"] = payload.get("event")

    payment_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
    refund_entity = payload.get("payload", {}).get("refund", {}).get("entity", {})

    if payment_entity:
        safe["payment"] = {
            "id": payment_entity.get("id"),
            "order_id": payment_entity.get("order_id"),
            "amount": payment_entity.get("amount"),
            "currency": payment_entity.get("currency"),
            "status": payment_entity.get("status"),
            "method": payment_entity.get("method"),
            "error_description": payment_entity.get("error_description"),
        }
    if refund_entity:
        safe["refund"] = {
            "id": refund_entity.get("id"),
            "payment_id": refund_entity.get("payment_id"),
            "amount": refund_entity.get("amount"),
            "currency": refund_entity.get("currency"),
            "status": refund_entity.get("status"),
        }

    for key in (
        "razorpay_order_id",
        "razorpay_payment_id",
        "id",
        "order_id",
        "payment_id",
        "amount",
        "currency",
        "status",
    ):
        if key in payload and key not in safe:
            safe[key] = payload[key]

    return safe


def _validate_gateway_amount_and_currency(entity, expected_amount, expected_currency="INR"):
    """
    Validates gateway amount (in paise) and currency against internal Payment values
    when gateway entity fields are provided.
    """
    if not isinstance(entity, dict):
        return

    gw_amount = entity.get("amount")
    if isinstance(gw_amount, (int, float, Decimal)):
        expected_paise = int(Decimal(expected_amount) * 100)
        if int(gw_amount) != expected_paise:
            raise ValidationError(
                f"Gateway amount mismatch: expected {expected_paise} paise, got {gw_amount}."
            )

    gw_currency = entity.get("currency")
    if isinstance(gw_currency, str) and gw_currency.upper() != expected_currency.upper():
        raise ValidationError(
            f"Gateway currency mismatch: expected {expected_currency}, got {gw_currency}."
        )


def _sync_payment_and_order_refund_state(payment, order, user=None, note=""):
    """
    Updates Payment and Order payment_status/status based on total COMPLETED refunds.
    Does not touch inventory.
    """
    total_refunded = sum(
        (r.amount for r in payment.refunds.filter(status=Refund.Status.COMPLETED)),
        Decimal("0.00"),
    )

    if total_refunded <= Decimal("0.00"):
        return

    if total_refunded >= Decimal(payment.amount):
        payment.status = Payment.Status.REFUNDED
        order.payment_status = Order.PaymentStatus.REFUNDED
        if order.status not in {Order.Status.CANCELLED, Order.Status.REFUNDED}:
            order.status = Order.Status.REFUNDED
    else:
        order.payment_status = Order.PaymentStatus.PARTIALLY_REFUNDED

    payment.save(update_fields=["status", "updated_at"])
    order.save(update_fields=["payment_status", "status", "updated_at"])

    if note:
        OrderStatusHistory.objects.create(
            order=order,
            status=order.status,
            changed_by=user,
            note=note,
        )


def _record_late_payment_for_reconciliation(
    payment,
    order,
    razorpay_order_id,
    razorpay_payment_id,
    raw_payload=None,
    event_id=None,
    source="webhook",
):
    """
    Records a captured payment that arrived after the order was already cancelled/expired.
    Never reactivates the order or deducts stock; marks payment for reconciliation
    and creates a requested Refund record.
    """
    payment.transaction_id = razorpay_payment_id or payment.transaction_id
    payment.paid_at = payment.paid_at or timezone.now()
    payment.status = Payment.Status.RECONCILIATION_REQUIRED
    payment.save(update_fields=["transaction_id", "paid_at", "status", "updated_at"])

    tx_id = razorpay_payment_id or f"late_{payment.id}_{uuid.uuid4().hex[:8]}"
    PaymentTransaction.objects.get_or_create(
        transaction_id=tx_id,
        defaults={
            "payment": payment,
            "gateway_transaction_id": razorpay_payment_id or "",
            "gateway_order_id": razorpay_order_id or "",
            "event_id": event_id or None,
            "amount": payment.amount,
            "currency": "INR",
            "status": "reconciliation_required",
            "gateway_response": _sanitize_gateway_payload(
                raw_payload
                or {
                    "razorpay_order_id": razorpay_order_id,
                    "razorpay_payment_id": razorpay_payment_id,
                }
            ),
        },
    )

    existing_refund = payment.refunds.filter(
        status__in=[
            Refund.Status.REQUESTED,
            Refund.Status.PENDING,
            Refund.Status.INITIATED,
            Refund.Status.PROCESSING,
            Refund.Status.COMPLETED,
        ]
    ).exists()
    if not existing_refund:
        Refund.objects.create(
            payment=payment,
            refund_method=Refund.Method.GATEWAY,
            amount=payment.amount,
            reason=f"Late payment captured via {source} for cancelled/expired order {order.order_number}.",
            status=Refund.Status.REQUESTED,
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
def handle_payment_failure(
    payment,
    reason="Payment failed or cancelled.",
    user=None,
    event_id=None,
    gateway_payment_id="",
    raw_payload=None,
):
    """
    Handles payment failure or cancellation idempotently:
    1. Locks Payment and Order.
    2. Prevents cancelling an already paid or reconciliation-flagged payment.
    3. Releases reserved inventory stock via centralized inventory service.
    4. Marks Order as CANCELLED / FAILED and logs PaymentTransaction + OrderStatusHistory.
    """
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    order = Order.objects.select_for_update().get(pk=payment.order_id)

    if (
        payment.status in {Payment.Status.SUCCESS, Payment.Status.RECONCILIATION_REQUIRED}
        or order.payment_status == Order.PaymentStatus.PAID
    ):
        raise ValidationError("Cannot mark an already captured payment as failed.")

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

    if event_id or gateway_payment_id:
        tx_id = (
            f"fail_{gateway_payment_id}"
            if gateway_payment_id
            else f"fail_evt_{event_id}"
        )
        PaymentTransaction.objects.get_or_create(
            transaction_id=tx_id,
            defaults={
                "payment": payment,
                "gateway_transaction_id": gateway_payment_id,
                "gateway_order_id": payment.gateway_order_id,
                "event_id": event_id or None,
                "amount": payment.amount,
                "currency": "INR",
                "status": "failed",
                "gateway_response": _sanitize_gateway_payload(raw_payload or {}),
            },
        )

    release_stock_for_order(
        order,
        user=user or order.user,
        transaction_type="cancellation",
        note=f"Payment failure/cancellation: {reason}",
    )

    release_coupon_usage_for_order(order)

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
    Amount is always sourced from the database order, never from frontend input.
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

    if Decimal(order.total_amount) <= Decimal("0.00"):
        raise ValidationError("Order amount must be greater than zero.")

    # Cash on Delivery (COD)
    if payment_method == Payment.Method.COD:
        existing_payment = Payment.objects.select_for_update().filter(order=order).first()
        if existing_payment:
            if (
                existing_payment.payment_method == Payment.Method.RAZORPAY
                and existing_payment.gateway_order_id
            ):
                raise ValidationError(
                    "Razorpay payment has already been initiated for this order."
                )
            payment = existing_payment
        else:
            payment = Payment.objects.create(
                order=order,
                payment_method=Payment.Method.COD,
                amount=order.total_amount,
                status=Payment.Status.PENDING,
            )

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

    # Razorpay Gateway
    existing_payment = Payment.objects.select_for_update().filter(order=order).first()
    if existing_payment:
        if existing_payment.payment_method == Payment.Method.COD:
            raise ValidationError(
                "COD payment has already been selected for this order."
            )
        payment = existing_payment
    else:
        payment = Payment.objects.create(
            order=order,
            payment_method=Payment.Method.RAZORPAY,
            amount=order.total_amount,
            status=Payment.Status.CREATED,
        )

    if payment.gateway_order_id:
        return payment

    if payment.amount != order.total_amount:
        raise ValidationError("Payment amount does not match order total.")

    client = get_razorpay_client()
    try:
        razorpay_order = client.order.create(
            {
                "amount": int(Decimal(order.total_amount) * 100),
                "currency": "INR",
                "receipt": order.order_number,
            }
        )
    except Exception as exc:
        logger.error("Razorpay order creation failed for order_id=%s: %s", order.id, exc)
        raise ValidationError("Failed to initialize Razorpay payment order.")

    gateway_order_id = razorpay_order["id"]
    payment.gateway_order_id = gateway_order_id
    payment.status = Payment.Status.PENDING
    payment.save(update_fields=["gateway_order_id", "status", "updated_at"])

    PaymentTransaction.objects.get_or_create(
        transaction_id=f"rzp_order_{gateway_order_id}",
        defaults={
            "payment": payment,
            "gateway_order_id": gateway_order_id,
            "amount": payment.amount,
            "currency": "INR",
            "status": "created",
            "gateway_response": _sanitize_gateway_payload(razorpay_order),
        },
    )

    return payment


@transaction.atomic
def verify_payment(
    payment,
    razorpay_order_id,
    razorpay_payment_id,
    razorpay_signature,
):
    """
    Verifies Razorpay payment signature after frontend completion.
    Rejects COD payments, validates gateway order/payment IDs & amounts,
    settles stock idempotently, and handles late payments safely.
    """
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    order = Order.objects.select_for_update().get(pk=payment.order_id)

    if payment.payment_method != Payment.Method.RAZORPAY:
        raise ValidationError("COD payments cannot be verified via Razorpay.")

    if payment.amount != order.total_amount or Decimal(payment.amount) <= Decimal("0.00"):
        raise ValidationError("Payment amount mismatch with order total.")

    if payment.status == Payment.Status.SUCCESS:
        if payment.transaction_id and payment.transaction_id != razorpay_payment_id:
            raise ValidationError("Payment ID does not match recorded transaction.")
        if order.stock_status == Order.StockStatus.RESERVED:
            settle_stock_for_order(
                order,
                user=order.user,
                reference=payment.transaction_id or razorpay_payment_id,
                note="Stock settled during idempotent payment verification.",
            )
        return payment

    if not payment.gateway_order_id or payment.gateway_order_id != razorpay_order_id:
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
    except Exception:
        logger.warning(
            "Razorpay signature verification failed for payment_id=%s, order_id=%s",
            payment.id,
            order.id,
        )
        raise ValidationError("Payment verification failed.")

    # Optional gateway fetch check when Razorpay returns structured payment details
    try:
        fetched = client.payment.fetch(razorpay_payment_id)
        if isinstance(fetched, dict):
            if fetched.get("order_id") and fetched.get("order_id") != razorpay_order_id:
                raise ValidationError("Gateway payment order_id mismatch.")
            _validate_gateway_amount_and_currency(fetched, payment.amount, "INR")
    except ValidationError:
        raise
    except Exception:
        pass

    # Late payment guard: if order was already cancelled/expired, do not reactivate or deduct stock
    if order.status == Order.Status.CANCELLED:
        _record_late_payment_for_reconciliation(
            payment=payment,
            order=order,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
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
            "gateway_order_id": razorpay_order_id,
            "amount": payment.amount,
            "currency": "INR",
            "status": "success",
            "gateway_response": {
                "razorpay_order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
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
def process_cod_refund(payment, amount, reason, user=None, refund_id=None):
    """
    Records a manual/offline refund for a collected COD payment.
    Never calls Razorpay API and never restocks inventory.
    """
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    order = Order.objects.select_for_update().get(pk=payment.order_id)

    if payment.payment_method != Payment.Method.COD:
        raise ValidationError("Manual COD refund is only valid for COD payments.")

    if order.payment_status not in {
        Order.PaymentStatus.PAID,
        Order.PaymentStatus.PARTIALLY_REFUNDED,
    } and payment.status != Payment.Status.SUCCESS:
        raise ValidationError(
            "Cannot refund an uncollected COD order."
        )

    amount = Decimal(amount)
    if amount <= Decimal("0.00"):
        raise ValidationError("Invalid refund amount.")

    committed_amount = sum(
        (
            r.amount
            for r in payment.refunds.select_for_update().filter(
                status__in=[
                    Refund.Status.COMPLETED,
                    Refund.Status.INITIATED,
                    Refund.Status.PROCESSING,
                ]
            )
        ),
        Decimal("0.00"),
    )
    remaining_refundable = Decimal(payment.amount) - committed_amount
    if amount > remaining_refundable:
        raise ValidationError(
            f"Refund amount exceeds remaining refundable balance ({remaining_refundable} INR)."
        )

    refund_record = None
    if refund_id:
        refund_record = Refund.objects.select_for_update().filter(
            id=refund_id, payment=payment
        ).first()
        if not refund_record:
            raise ValidationError("Refund record not found for this payment.")
        if refund_record.status not in {
            Refund.Status.REQUESTED,
            Refund.Status.PENDING,
            Refund.Status.FAILED,
        }:
            raise ValidationError(
                f"Refund cannot be processed when status is '{refund_record.status}'."
            )
        refund_record.refund_method = Refund.Method.MANUAL
        refund_record.amount = amount
        refund_record.reason = reason
        refund_record.status = Refund.Status.COMPLETED
        refund_record.gateway_refund_id = f"MANUAL-COD-{uuid.uuid4().hex[:10].upper()}"
        refund_record.save(
            update_fields=[
                "refund_method",
                "amount",
                "reason",
                "status",
                "gateway_refund_id",
                "updated_at",
            ]
        )
    else:
        refund_record = Refund.objects.create(
            payment=payment,
            refund_method=Refund.Method.MANUAL,
            amount=amount,
            reason=reason,
            gateway_refund_id=f"MANUAL-COD-{uuid.uuid4().hex[:10].upper()}",
            status=Refund.Status.COMPLETED,
        )

    PaymentTransaction.objects.create(
        payment=payment,
        transaction_id=refund_record.gateway_refund_id,
        gateway_transaction_id=refund_record.gateway_refund_id,
        amount=amount,
        currency="INR",
        status="manual_refund",
        gateway_response={"method": "manual_cod", "reason": reason},
    )

    _sync_payment_and_order_refund_state(
        payment,
        order,
        user=user,
        note=f"Manual COD refund of {amount} INR recorded. Reason: {reason}",
    )
    return refund_record


@transaction.atomic
def process_refund(payment, amount, reason, user=None, refund_id=None):
    """
    Initiates a refund for a captured payment (or routes COD to manual COD refund).
    Calculates remaining refundable balance under lock, prevents duplicate/over-refunds,
    supports retrying failed refunds, and reflects actual gateway status.
    """
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    order = Order.objects.select_for_update().get(pk=payment.order_id)

    if payment.payment_method == Payment.Method.COD:
        return process_cod_refund(
            payment=payment,
            amount=amount,
            reason=reason,
            user=user,
            refund_id=refund_id,
        )

    if payment.status not in {
        Payment.Status.SUCCESS,
        Payment.Status.RECONCILIATION_REQUIRED,
    }:
        raise ValidationError("Only captured payments can be refunded.")

    amount = Decimal(amount)
    if amount <= Decimal("0.00"):
        raise ValidationError("Invalid refund amount.")

    committed_amount = sum(
        (
            r.amount
            for r in payment.refunds.select_for_update().filter(
                status__in=[
                    Refund.Status.COMPLETED,
                    Refund.Status.INITIATED,
                    Refund.Status.PROCESSING,
                ]
            )
        ),
        Decimal("0.00"),
    )
    remaining_refundable = Decimal(payment.amount) - committed_amount
    if amount > remaining_refundable:
        raise ValidationError(
            f"Refund amount exceeds remaining refundable balance ({remaining_refundable} INR)."
        )

    if not payment.transaction_id:
        raise ValidationError("Gateway payment transaction_id is missing.")

    refund_record = None
    if refund_id:
        refund_record = Refund.objects.select_for_update().filter(
            id=refund_id, payment=payment
        ).first()
        if not refund_record:
            raise ValidationError("Refund record not found for this payment.")
        if refund_record.status not in {
            Refund.Status.REQUESTED,
            Refund.Status.PENDING,
            Refund.Status.FAILED,
        }:
            raise ValidationError(
                f"Refund cannot be retried/initiated when status is '{refund_record.status}'."
            )
        refund_record.amount = amount
        refund_record.reason = reason
    else:
        refund_record = Refund.objects.create(
            payment=payment,
            refund_method=Refund.Method.GATEWAY,
            amount=amount,
            reason=reason,
            status=Refund.Status.REQUESTED,
        )

    client = get_razorpay_client()
    try:
        razorpay_refund = client.payment.refund(
            payment.transaction_id,
            {"amount": int(amount * 100)},
        )
    except Exception as exc:
        logger.error("Razorpay refund call failed for payment_id=%s: %s", payment.id, exc)
        refund_record.status = Refund.Status.FAILED
        refund_record.save(update_fields=["amount", "reason", "status", "updated_at"])
        return refund_record

    gw_refund_id = razorpay_refund.get("id", "") if isinstance(razorpay_refund, dict) else ""
    gw_status = razorpay_refund.get("status", "pending") if isinstance(razorpay_refund, dict) else "pending"

    if gw_status == "processed":
        new_status = Refund.Status.COMPLETED
    elif gw_status == "failed":
        new_status = Refund.Status.FAILED
    elif gw_status == "processing":
        new_status = Refund.Status.PROCESSING
    else:
        new_status = Refund.Status.INITIATED

    refund_record.gateway_refund_id = gw_refund_id
    refund_record.status = new_status
    refund_record.save(
        update_fields=["amount", "reason", "gateway_refund_id", "status", "updated_at"]
    )

    if gw_refund_id:
        PaymentTransaction.objects.get_or_create(
            transaction_id=f"refund_init_{gw_refund_id}",
            defaults={
                "payment": payment,
                "gateway_transaction_id": gw_refund_id,
                "gateway_order_id": payment.gateway_order_id,
                "amount": amount,
                "currency": "INR",
                "status": f"refund_{new_status}",
                "gateway_response": _sanitize_gateway_payload(razorpay_refund),
            },
        )

    if new_status == Refund.Status.COMPLETED:
        _sync_payment_and_order_refund_state(
            payment,
            order,
            user=user,
            note=f"Refund of {amount} INR completed. Reason: {reason}",
        )
    else:
        OrderStatusHistory.objects.create(
            order=order,
            status=order.status,
            changed_by=user,
            note=f"Refund of {amount} INR {new_status} at Razorpay. Reason: {reason}",
        )

    return refund_record


@transaction.atomic
def process_razorpay_webhook(payload_body, signature_header, event_id=None):
    """
    Verifies and processes asynchronous Razorpay Webhook notifications.
    Enforces raw-body signature validation, event_id idempotency, amount/currency
    validation, late-payment reconciliation, and refund status synchronization.
    """
    webhook_secret = getattr(settings, "RAZORPAY_WEBHOOK_SECRET", None)
    if not webhook_secret:
        raise ValidationError("RAZORPAY_WEBHOOK_SECRET is not configured.")

    client = get_razorpay_client()
    raw_str = payload_body.decode("utf-8") if isinstance(payload_body, bytes) else payload_body
    try:
        client.utility.verify_webhook_signature(
            raw_str,
            signature_header,
            webhook_secret,
        )
    except Exception:
        logger.warning("Invalid Razorpay webhook signature received.")
        raise ValidationError("Invalid webhook signature.")

    try:
        data = json.loads(raw_str)
    except ValueError:
        raise ValidationError("Invalid webhook JSON payload.")

    event = data.get("event")
    resolved_event_id = event_id or data.get("event_id")

    # Idempotency check: only previously committed (successful) events exist in DB
    if resolved_event_id and PaymentTransaction.objects.filter(
        event_id=resolved_event_id
    ).exists():
        return {"status": "duplicate", "event": event, "event_id": resolved_event_id}

    payload = data.get("payload", {})

    if event in {"payment.captured", "order.paid"}:
        payment_entity = payload.get("payment", {}).get("entity", {})
        razorpay_order_id = payment_entity.get("order_id")
        razorpay_payment_id = payment_entity.get("id")

        if not razorpay_order_id:
            return {"status": "ignored", "event": event}

        payment = Payment.objects.select_for_update().filter(
            gateway_order_id=razorpay_order_id
        ).first()
        if not payment:
            return {"status": "ignored", "event": event}

        order = Order.objects.select_for_update().get(pk=payment.order_id)
        _validate_gateway_amount_and_currency(payment_entity, payment.amount, "INR")

        if order.status == Order.Status.CANCELLED:
            _record_late_payment_for_reconciliation(
                payment=payment,
                order=order,
                razorpay_order_id=razorpay_order_id,
                razorpay_payment_id=razorpay_payment_id,
                raw_payload=data,
                event_id=resolved_event_id,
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

            tx_id = razorpay_payment_id or f"evt_{resolved_event_id or uuid.uuid4().hex}"
            PaymentTransaction.objects.get_or_create(
                transaction_id=tx_id,
                defaults={
                    "payment": payment,
                    "gateway_transaction_id": razorpay_payment_id or "",
                    "gateway_order_id": razorpay_order_id,
                    "event_id": resolved_event_id or None,
                    "amount": payment.amount,
                    "currency": "INR",
                    "status": "success",
                    "gateway_response": _sanitize_gateway_payload(data),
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

        return {"status": "success", "event": event}

    if event == "payment.failed":
        payment_entity = payload.get("payment", {}).get("entity", {})
        razorpay_order_id = payment_entity.get("order_id")
        razorpay_payment_id = payment_entity.get("id", "")
        error_description = payment_entity.get(
            "error_description",
            "Payment failed via webhook notification.",
        )

        if not razorpay_order_id:
            return {"status": "ignored", "event": event}

        payment = Payment.objects.select_for_update().filter(
            gateway_order_id=razorpay_order_id
        ).first()
        if not payment:
            return {"status": "ignored", "event": event}

        if payment.status not in {
            Payment.Status.SUCCESS,
            Payment.Status.FAILED,
            Payment.Status.RECONCILIATION_REQUIRED,
        }:
            handle_payment_failure(
                payment,
                reason=error_description,
                user=None,
                event_id=resolved_event_id,
                gateway_payment_id=razorpay_payment_id,
                raw_payload=data,
            )

        return {"status": "success", "event": event}

    if event in {"refund.created", "refund.processed", "refund.failed"}:
        refund_entity = payload.get("refund", {}).get("entity", {})
        gw_refund_id = refund_entity.get("id")
        if not gw_refund_id:
            return {"status": "ignored", "event": event}

        refund_record = Refund.objects.select_for_update().filter(
            gateway_refund_id=gw_refund_id
        ).first()
        if not refund_record:
            return {"status": "ignored", "event": event}

        payment = Payment.objects.select_for_update().get(pk=refund_record.payment_id)
        order = Order.objects.select_for_update().get(pk=payment.order_id)

        if event == "refund.processed":
            if refund_record.status != Refund.Status.COMPLETED:
                refund_record.status = Refund.Status.COMPLETED
                refund_record.save(update_fields=["status", "updated_at"])
                _sync_payment_and_order_refund_state(
                    payment,
                    order,
                    user=None,
                    note=f"Refund {gw_refund_id} ({refund_record.amount} INR) processed via webhook.",
                )
        elif event == "refund.failed":
            if refund_record.status != Refund.Status.COMPLETED:
                refund_record.status = Refund.Status.FAILED
                refund_record.save(update_fields=["status", "updated_at"])
                OrderStatusHistory.objects.create(
                    order=order,
                    status=order.status,
                    changed_by=None,
                    note=f"Refund {gw_refund_id} failed at Razorpay.",
                )
        elif event == "refund.created":
            if refund_record.status in {Refund.Status.REQUESTED, Refund.Status.PENDING}:
                refund_record.status = Refund.Status.PROCESSING
                refund_record.save(update_fields=["status", "updated_at"])

        tx_id = f"refund_evt_{gw_refund_id}_{event}"
        PaymentTransaction.objects.get_or_create(
            transaction_id=tx_id,
            defaults={
                "payment": payment,
                "gateway_transaction_id": gw_refund_id,
                "gateway_order_id": payment.gateway_order_id,
                "event_id": resolved_event_id or None,
                "amount": refund_record.amount,
                "currency": "INR",
                "status": event,
                "gateway_response": _sanitize_gateway_payload(data),
            },
        )
        return {"status": "success", "event": event}

    logger.info("Ignoring unknown Razorpay webhook event: %s", event)
    return {"status": "ignored", "event": event}
