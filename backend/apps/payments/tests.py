from decimal import Decimal
import json
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import override_settings
from rest_framework import status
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
    verify_payment,
)

User = get_user_model()


class PaymentAndStockSettlementTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("create_roles")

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
            defaults={"quantity": 15, "reserved_quantity": 0},
        )
        self.inventory.quantity = 15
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

    @patch("apps.payments.services.get_razorpay_client")
    def test_razorpay_verify_and_duplicate_webhook_settle_stock_once(self, mock_client_fn):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_100"}
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=3)
        payment = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)

        # Verify payment
        verify_payment(
            payment=payment,
            razorpay_order_id="order_rzp_100",
            razorpay_payment_id="pay_rzp_100",
            razorpay_signature="sig_valid",
        )

        self.inventory.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 12)
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(order.stock_status, Order.StockStatus.SETTLED)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)

        # Duplicate webhook must not deduct stock twice
        webhook_payload = json.dumps({
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_rzp_100",
                        "order_id": "order_rzp_100",
                    }
                }
            },
        })
        with override_settings(RAZORPAY_WEBHOOK_SECRET="test_secret"):
            process_razorpay_webhook(webhook_payload, "sig_webhook")

        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 12)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                reference="pay_rzp_100", transaction_type="sale"
            ).count(),
            1,
        )

    @patch("apps.payments.services.get_razorpay_client")
    def test_failed_payment_releases_reservations_once(self, mock_client_fn):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_fail"}
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=4)
        payment = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)

        handle_payment_failure(payment, reason="User aborted", user=self.customer)
        self.inventory.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 15)
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(order.stock_status, Order.StockStatus.RELEASED)

        # Duplicate failure call must not release twice
        handle_payment_failure(payment, reason="Duplicate", user=self.customer)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                reference=order.order_number, transaction_type="cancellation"
            ).count(),
            1,
        )

    @patch("apps.payments.services.get_razorpay_client")
    def test_late_webhook_after_cancellation_marks_reconciliation_without_reactivating(
        self, mock_client_fn
    ):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_late"}
        mock_client_fn.return_value = mock_client

        order = self._checkout(qty=2)
        payment = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)

        # Customer cancels order before webhook arrives
        res = self.client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Cancelled before paying"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        # Late captured webhook arrives
        webhook_payload = json.dumps({
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_rzp_late_999",
                        "order_id": "order_rzp_late",
                    }
                }
            },
        })
        with override_settings(RAZORPAY_WEBHOOK_SECRET="test_secret"):
            result = process_razorpay_webhook(webhook_payload, "sig_webhook")

        self.assertEqual(result["status"], "reconciliation_required")

        order.refresh_from_db()
        payment.refresh_from_db()
        self.inventory.refresh_from_db()

        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(order.stock_status, Order.StockStatus.RELEASED)
        self.assertEqual(self.inventory.quantity, 15)
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(payment.status, Payment.Status.RECONCILIATION_REQUIRED)
        self.assertTrue(
            PaymentTransaction.objects.filter(transaction_id="pay_rzp_late_999").exists()
        )
        self.assertEqual(
            Refund.objects.filter(payment=payment, status=Refund.Status.PENDING).count(),
            1,
        )

    def test_cod_reserves_at_checkout_and_settles_at_dispatch(self):
        order = self._checkout(qty=5)
        create_payment_order(order, self.customer, Payment.Method.COD)

        self.inventory.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(order.stock_status, Order.StockStatus.RESERVED)
        self.assertEqual(self.inventory.quantity, 15)
        self.assertEqual(self.inventory.reserved_quantity, 5)

        # Order manager advances through processing -> packed -> shipped
        self.client.force_authenticate(user=self.order_manager)
        for st in [Order.Status.PROCESSING, Order.Status.PACKED]:
            res = self.client.patch(
                f"/api/orders/orders/{order.id}/update-status/",
                {"status": st},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_200_OK)

        # Still reserved before dispatch
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 15)
        self.assertEqual(self.inventory.reserved_quantity, 5)

        # Dispatch settles physical stock
        res = self.client.patch(
            f"/api/orders/orders/{order.id}/update-status/",
            {"status": Order.Status.SHIPPED},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        self.inventory.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(order.stock_status, Order.StockStatus.SETTLED)
        self.assertEqual(self.inventory.quantity, 10)
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                reference=order.order_number, transaction_type="sale"
            ).count(),
            1,
        )
