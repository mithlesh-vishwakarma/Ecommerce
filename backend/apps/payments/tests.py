from decimal import Decimal
import json
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import override_settings
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.accounts.models import Address
from apps.cart.models import Cart, CartItem
from apps.catalog.models import Category, Product, ProductVariant
from apps.inventory.models import Inventory, InventoryTransaction
from apps.orders.models import Order
from apps.payments.models import Payment, PaymentTransaction, Refund
from apps.payments.services import (
    create_payment_order,
    handle_payment_failure,
    process_razorpay_webhook,
    process_refund,
    verify_payment,
)

User = get_user_model()


@override_settings(
    RAZORPAY_KEY_ID="rzp_test_key",
    RAZORPAY_KEY_SECRET="rzp_test_secret",
    RAZORPAY_WEBHOOK_SECRET="test_webhook_secret",
)
class PaymentAndStockSettlementTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("create_roles")

        cls.superadmin = User.objects.create_superuser(
            username="pay_super",
            email="pay_super@example.com",
            password="StrongPassword123!",
        )
        cls.customer = User.objects.create_user(
            username="pay_cust",
            email="pay_cust@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )
        cls.order_manager = User.objects.create_user(
            username="pay_ordmgr",
            email="pay_ordmgr@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        cls.order_manager.groups.add(Group.objects.get(name="Order Manager"))

        cls.product_manager = User.objects.create_user(
            username="pay_prodmgr",
            email="pay_prodmgr@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        cls.product_manager.groups.add(Group.objects.get(name="Product Manager"))

        cls.category = Category.objects.create(name="Gadgets")
        cls.product = Product.objects.create(
            name="Smartwatch",
            sku="SW-001",
            category=cls.category,
            mrp=Decimal("5000.00"),
            selling_price=Decimal("4000.00"),
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product,
            sku="SW-001-BLK",
            price=Decimal("4000.00"),
        )
        cls.address = Address.objects.create(
            user=cls.customer,
            full_name="Pay Customer",
            phone="9876543210",
            address_line_1="42 Tech Park",
            city="Bengaluru",
            state="KA",
            postal_code="560001",
        )

    def setUp(self):
        self.inventory, _ = Inventory.objects.get_or_create(
            variant=self.variant,
            defaults={"quantity": 20, "reserved_quantity": 0},
        )
        self.inventory.quantity = 20
        self.inventory.reserved_quantity = 0
        self.inventory.save()

    def _checkout(self, qty=2):
        cart, _ = Cart.objects.get_or_create(user=self.customer)
        CartItem.objects.create(cart=cart, variant=self.variant, quantity=qty)
        self.client.force_authenticate(user=self.customer)
        res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": self.address.id},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        return Order.objects.get(id=res.data["order"]["id"])

    # --------------------------------------------------
    # RAZORPAY ORDER CREATION & VERIFICATION
    # --------------------------------------------------
    @patch("apps.payments.services.get_razorpay_client")
    def test_razorpay_order_creation_uses_db_amount_and_prevents_duplicates(
        self, mock_client_fn
    ):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_create_1"}
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=2)  # 8000.00
        p1 = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)
        p2 = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)

        self.assertEqual(p1.id, p2.id)
        self.assertEqual(p1.amount, Decimal("8000.00"))
        mock_client.order.create.assert_called_once_with({
            "amount": 800000,
            "currency": "INR",
            "receipt": order.order_number,
        })
        self.assertTrue(
            PaymentTransaction.objects.filter(
                payment=p1, gateway_order_id="order_rzp_create_1", status="created"
            ).exists()
        )

    @patch("apps.payments.services.get_razorpay_client")
    def test_payment_creation_rejected_for_zero_amount_and_cancelled_order(
        self, mock_client_fn
    ):
        order = self._checkout(qty=1)
        order.status = Order.Status.CANCELLED
        order.save(update_fields=["status"])

        with self.assertRaises(ValidationError):
            create_payment_order(order, self.customer, Payment.Method.RAZORPAY)

        order2 = self._checkout(qty=1)
        order2.total_amount = Decimal("0.00")
        order2.save(update_fields=["total_amount"])
        with self.assertRaises(ValidationError):
            create_payment_order(order2, self.customer, Payment.Method.RAZORPAY)

    @patch("apps.payments.services.get_razorpay_client")
    def test_verify_rejects_invalid_signature_wrong_order_id_and_wrong_payment_id(
        self, mock_client_fn
    ):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_val_1"}
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=2)
        payment = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)

        # Wrong gateway order ID
        with self.assertRaises(ValidationError):
            verify_payment(payment, "wrong_order_id", "pay_1", "sig_1")

        # Invalid signature
        mock_client.utility.verify_payment_signature.side_effect = Exception("Bad sig")
        with self.assertRaises(ValidationError):
            verify_payment(payment, "order_rzp_val_1", "pay_1", "bad_sig")

        payment.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertEqual(order.status, Order.Status.PENDING)

        # New order: valid verify then duplicate verify with wrong payment_id
        order2 = self._checkout(qty=1)
        mock_client.order.create.return_value = {"id": "order_rzp_val_2"}
        mock_client.utility.verify_payment_signature.side_effect = None
        mock_client.payment.fetch.return_value = {
            "id": "pay_val_2",
            "order_id": "order_rzp_val_2",
            "amount": 400000,
            "currency": "INR",
        }
        payment2 = create_payment_order(order2, self.customer, Payment.Method.RAZORPAY)
        verify_payment(payment2, "order_rzp_val_2", "pay_val_2", "good_sig")

        # Duplicate with same payment ID succeeds idempotently
        verify_payment(payment2, "order_rzp_val_2", "pay_val_2", "good_sig")
        # Duplicate with DIFFERENT payment ID fails
        with self.assertRaises(ValidationError):
            verify_payment(payment2, "order_rzp_val_2", "pay_OTHER", "good_sig")

    @patch("apps.payments.services.get_razorpay_client")
    def test_verify_rejects_gateway_amount_mismatch(self, mock_client_fn):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_amt"}
        mock_client.payment.fetch.return_value = {
            "id": "pay_amt_1",
            "order_id": "order_rzp_amt",
            "amount": 100,  # mismatch
            "currency": "INR",
        }
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=1)
        payment = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)

        with self.assertRaises(ValidationError):
            verify_payment(payment, "order_rzp_amt", "pay_amt_1", "sig")

    # --------------------------------------------------
    # WEBHOOKS & IDEMPOTENCY
    # --------------------------------------------------
    @patch("apps.payments.services.get_razorpay_client")
    def test_invalid_webhook_signature_and_unknown_event(self, mock_client_fn):
        mock_client = MagicMock()
        mock_client.utility.verify_webhook_signature.side_effect = Exception("Invalid")
        mock_client_fn.return_value = mock_client

        with self.assertRaises(ValidationError):
            process_razorpay_webhook(b'{"event": "payment.captured"}', "bad_sig")

        mock_client.utility.verify_webhook_signature.side_effect = None
        res = process_razorpay_webhook(
            json.dumps({"event": "subscription.charged"}).encode(),
            "good_sig",
            event_id="evt_unknown_1",
        )
        self.assertEqual(res["status"], "ignored")

    @patch("apps.payments.services.get_razorpay_client")
    def test_webhook_event_id_idempotency_and_failed_retry(self, mock_client_fn):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_wh1"}
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=2)
        create_payment_order(order, self.customer, Payment.Method.RAZORPAY)

        payload = json.dumps({
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_wh1",
                        "order_id": "order_rzp_wh1",
                        "amount": 800000,
                        "currency": "INR",
                    }
                }
            },
        }).encode()

        # Simulate processing failure on first delivery -> rollback, event_id NOT saved
        with patch(
            "apps.payments.services.settle_stock_for_order",
            side_effect=RuntimeError("Transient DB error"),
        ):
            with self.assertRaises(RuntimeError):
                process_razorpay_webhook(payload, "sig", event_id="evt_wh_retry_1")

        self.assertFalse(
            PaymentTransaction.objects.filter(event_id="evt_wh_retry_1").exists()
        )

        # Retry with SAME event_id now succeeds
        res1 = process_razorpay_webhook(payload, "sig", event_id="evt_wh_retry_1")
        self.assertEqual(res1["status"], "success")
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 18)

        # Duplicate delivery with same event_id is skipped cleanly
        res2 = process_razorpay_webhook(payload, "sig", event_id="evt_wh_retry_1")
        self.assertEqual(res2["status"], "duplicate")
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 18)

    @patch("apps.payments.services.get_razorpay_client")
    def test_late_webhook_after_expiry_or_cancellation(self, mock_client_fn):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_late2"}
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=2)
        payment = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)

        self.client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Cancelled"},
            format="json",
        )

        payload = json.dumps({
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_late2",
                        "order_id": "order_rzp_late2",
                        "amount": 800000,
                        "currency": "INR",
                    }
                }
            },
        }).encode()

        res = process_razorpay_webhook(payload, "sig", event_id="evt_late_2")
        self.assertEqual(res["status"], "reconciliation_required")

        order.refresh_from_db()
        payment.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(self.inventory.quantity, 20)
        self.assertEqual(payment.status, Payment.Status.RECONCILIATION_REQUIRED)
        self.assertEqual(
            Refund.objects.filter(payment=payment, status=Refund.Status.REQUESTED).count(),
            1,
        )

    # --------------------------------------------------
    # REFUNDS (PARTIAL, OVER-REFUND, RETRY, WEBHOOK SYNC)
    # --------------------------------------------------
    @patch("apps.payments.services.get_razorpay_client")
    def test_partial_refunds_over_refund_prevention_and_webhook_sync(
        self, mock_client_fn
    ):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_ref1"}
        mock_client.payment.fetch.return_value = {
            "id": "pay_ref1",
            "order_id": "order_rzp_ref1",
            "amount": 800000,
            "currency": "INR",
        }
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=2)  # 8000.00
        payment = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)
        verify_payment(payment, "order_rzp_ref1", "pay_ref1", "sig")

        # 1st partial refund (3000.00) -> gateway returns 'pending' -> INITIATED (not completed yet)
        mock_client.payment.refund.return_value = {"id": "rfnd_1", "status": "pending"}
        r1 = process_refund(payment, Decimal("3000.00"), "Partial 1", user=self.superadmin)
        self.assertEqual(r1.status, Refund.Status.INITIATED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)

        # Attempt refund exceeding remaining balance (8000 - 3000 = 5000 left; ask for 6000)
        with self.assertRaises(ValidationError):
            process_refund(payment, Decimal("6000.00"), "Too much", user=self.superadmin)

        # Webhook refund.processed completes r1 -> order becomes PARTIALLY_REFUNDED
        wh_rfnd = json.dumps({
            "event": "refund.processed",
            "payload": {"refund": {"entity": {"id": "rfnd_1", "status": "processed"}}},
        }).encode()
        process_razorpay_webhook(wh_rfnd, "sig", event_id="evt_rfnd_1")
        r1.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(r1.status, Refund.Status.COMPLETED)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PARTIALLY_REFUNDED)

        # Duplicate refund webhook is ignored via event_id
        dup = process_razorpay_webhook(wh_rfnd, "sig", event_id="evt_rfnd_1")
        self.assertEqual(dup["status"], "duplicate")

        # 2nd partial refund for remaining 5000.00 -> gateway returns 'processed'
        mock_client.payment.refund.return_value = {"id": "rfnd_2", "status": "processed"}
        r2 = process_refund(payment, Decimal("5000.00"), "Partial 2", user=self.superadmin)
        self.assertEqual(r2.status, Refund.Status.COMPLETED)

        order.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.REFUNDED)
        self.assertEqual(payment.status, Payment.Status.REFUNDED)
        # Inventory must NOT be restocked by refunds (remained 18)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 18)

    @patch("apps.payments.services.get_razorpay_client")
    def test_failed_refund_can_be_retried_without_duplicate_rows_and_unauthorized_blocked(
        self, mock_client_fn
    ):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_ref2"}
        mock_client.payment.fetch.return_value = {
            "id": "pay_ref2",
            "order_id": "order_rzp_ref2",
            "amount": 400000,
            "currency": "INR",
        }
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=1)  # 4000.00
        payment = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)
        verify_payment(payment, "order_rzp_ref2", "pay_ref2", "sig")

        # Unauthorized refund by customer or Product Manager -> 403
        self.client.force_authenticate(user=self.customer)
        res = self.client.post(
            "/api/payments/refund/initiate/",
            {"payment_id": payment.id, "amount": "1000.00"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.product_manager)
        res = self.client.post(
            "/api/payments/refund/initiate/",
            {"payment_id": payment.id, "amount": "1000.00"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        # Gateway failure saves Refund as FAILED (502)
        self.client.force_authenticate(user=self.superadmin)
        mock_client.payment.refund.side_effect = Exception("Gateway timeout")
        res = self.client.post(
            "/api/payments/refund/initiate/",
            {"payment_id": payment.id, "amount": "4000.00", "reason": "Full refund"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_502_BAD_GATEWAY)
        refund_id = res.data["refund"]["id"]
        self.assertEqual(Refund.objects.filter(payment=payment).count(), 1)

        # Retry same refund_id succeeds without creating a second Refund row
        mock_client.payment.refund.side_effect = None
        mock_client.payment.refund.return_value = {"id": "rfnd_retry_1", "status": "processed"}
        res = self.client.post(
            "/api/payments/refund/initiate/",
            {
                "payment_id": payment.id,
                "amount": "4000.00",
                "reason": "Retry full refund",
                "refund_id": refund_id,
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Refund.objects.filter(payment=payment).count(), 1)
        self.assertEqual(res.data["refund"]["status"], Refund.Status.COMPLETED)

        # Retrying an already completed refund is rejected
        res2 = self.client.post(
            "/api/payments/refund/initiate/",
            {
                "payment_id": payment.id,
                "amount": "4000.00",
                "refund_id": refund_id,
            },
            format="json",
        )
        self.assertEqual(res2.status_code, status.HTTP_400_BAD_REQUEST)

    # --------------------------------------------------
    # COD HARDENING & MANUAL COD REFUNDS
    # --------------------------------------------------
    @patch("apps.payments.services.get_razorpay_client")
    def test_cod_cannot_be_verified_via_razorpay_and_uses_manual_refund(
        self, mock_client_fn
    ):
        order = self._checkout(qty=2)  # 8000.00
        payment = create_payment_order(order, self.customer, Payment.Method.COD)

        # Cannot verify COD via Razorpay
        with self.assertRaises(ValidationError):
            verify_payment(payment, "any_ord", "any_pay", "any_sig")

        # Dispatch COD order -> settles stock, remains payment_status=PENDING until collected
        self.client.force_authenticate(user=self.order_manager)
        for st in [Order.Status.PROCESSING, Order.Status.PACKED, Order.Status.SHIPPED]:
            res = self.client.patch(
                f"/api/orders/orders/{order.id}/update-status/",
                {"status": st},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_200_OK)

        order.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(order.stock_status, Order.StockStatus.SETTLED)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(self.inventory.quantity, 18)

        # Cannot refund uncollected COD order
        with self.assertRaises(ValidationError):
            process_refund(payment, Decimal("8000.00"), "Uncollected", user=self.superadmin)

        # Once COD cash is collected (PAID), manual COD refund works without calling Razorpay
        order.payment_status = Order.PaymentStatus.PAID
        order.save(update_fields=["payment_status"])
        refund = process_refund(
            payment, Decimal("8000.00"), "COD returned after delivery", user=self.superadmin
        )
        mock_client_fn.assert_not_called()
        self.assertEqual(refund.refund_method, Refund.Method.MANUAL)
        self.assertEqual(refund.status, Refund.Status.COMPLETED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.REFUNDED)
