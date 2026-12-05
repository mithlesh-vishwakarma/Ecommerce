from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.accounts.models import Address
from apps.cart.models import Cart, CartItem
from apps.catalog.models import Category, Product, ProductVariant
from apps.inventory.models import Inventory, InventoryTransaction
from apps.inventory.services import settle_stock_for_order, validate_and_reserve_stock
from apps.marketing.models import Coupon
from apps.orders.models import Order, OrderItem, OrderStatusHistory
from apps.orders.pricing import calculate_shipping_amount
from apps.payments.models import Payment, Refund
from apps.payments.services import create_payment_order

User = get_user_model()


class OrderLifecycleTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("create_roles")

        cls.customer_a = User.objects.create_user(
            username="ord_custa",
            email="ord_custa@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )
        cls.customer_b = User.objects.create_user(
            username="ord_custb",
            email="ord_custb@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )

        cls.order_manager = User.objects.create_user(
            username="ord_mgr",
            email="ord_mgr@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        cls.order_manager.groups.add(Group.objects.get(name="Order Manager"))

        cls.product_manager = User.objects.create_user(
            username="ord_prodmgr",
            email="ord_prodmgr@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        cls.product_manager.groups.add(Group.objects.get(name="Product Manager"))

        cls.category = Category.objects.create(name="Apparel")
        cls.product = Product.objects.create(
            name="Jacket",
            sku="JKT-001",
            category=cls.category,
            mrp=Decimal("3000.00"),
            selling_price=Decimal("2500.00"),
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product,
            sku="JKT-001-M",
            price=Decimal("2500.00"),
        )
        cls.address_a = Address.objects.create(
            user=cls.customer_a,
            full_name="Customer A",
            phone="9876543210",
            address_line_1="10 A Road",
            city="Delhi",
            state="DL",
            postal_code="110001",
        )

    def setUp(self):
        self.inventory, _ = Inventory.objects.get_or_create(
            variant=self.variant,
            defaults={"quantity": 20, "reserved_quantity": 0},
        )
        self.inventory.quantity = 20
        self.inventory.reserved_quantity = 0
        self.inventory.save()

    def _checkout_for_a(self, qty=2):
        cart, _ = Cart.objects.get_or_create(user=self.customer_a)
        CartItem.objects.create(cart=cart, variant=self.variant, quantity=qty)
        self.client.force_authenticate(user=self.customer_a)
        res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": self.address_a.id},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        return Order.objects.get(id=res.data["order"]["id"])

    def test_customer_can_view_own_orders_and_not_others(self):
        order_a = self._checkout_for_a(qty=1)
        self.client.force_authenticate(user=self.customer_b)
        res = self.client.get(f"/api/orders/orders/{order_a.id}/")
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_customer_can_cancel_eligible_order_and_release_stock(self):
        order = self._checkout_for_a(qty=3)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_quantity, 3)

        res = self.client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Changed mind"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        order.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(order.stock_status, Order.StockStatus.RELEASED)
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(self.inventory.quantity, 20)
        self.assertTrue(
            OrderStatusHistory.objects.filter(
                order=order, status=Order.Status.CANCELLED
            ).exists()
        )

    def test_customer_cannot_cancel_shipped_or_delivered_order(self):
        order = self._checkout_for_a(qty=2)
        order.status = Order.Status.SHIPPED
        order.save(update_fields=["status"])

        res = self.client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Too late"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_paid_order_cancellation_restocks_and_records_refund_once(self):
        order = self._checkout_for_a(qty=2)
        Payment.objects.create(
            order=order,
            payment_method=Payment.Method.RAZORPAY,
            transaction_id="pay_test_123",
            gateway_order_id="order_test_123",
            amount=order.total_amount,
            status=Payment.Status.SUCCESS,
        )
        order.status = Order.Status.CONFIRMED
        order.payment_status = Order.PaymentStatus.PAID
        order.save(update_fields=["status", "payment_status"])
        settle_stock_for_order(order, user=self.customer_a)

        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 18)

        res = self.client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Ordered wrong size"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        order.refresh_from_db()
        self.inventory.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(order.stock_status, Order.StockStatus.RESTOCKED)
        self.assertEqual(self.inventory.quantity, 20)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                reference=order.order_number, transaction_type="return"
            ).count(),
            1,
        )
        self.assertEqual(
            Refund.objects.filter(payment=order.payment, status=Refund.Status.PENDING).count(),
            1,
        )

        # Second cancel attempt must be rejected
        res2 = self.client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Duplicate"},
            format="json",
        )
        self.assertEqual(res2.status_code, status.HTTP_400_BAD_REQUEST)

    def test_customer_and_product_manager_cannot_update_order_status(self):
        order = self._checkout_for_a(qty=1)

        self.client.force_authenticate(user=self.customer_a)
        res = self.client.patch(
            f"/api/orders/orders/{order.id}/update-status/",
            {"status": Order.Status.SHIPPED},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.product_manager)
        res = self.client.patch(
            f"/api/orders/orders/{order.id}/update-status/",
            {"status": Order.Status.CONFIRMED},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_order_manager_can_transition_valid_statuses_and_reject_invalid(self):
        order = self._checkout_for_a(qty=2)
        self.client.force_authenticate(user=self.order_manager)

        # Invalid jump: pending -> delivered
        res = self.client.patch(
            f"/api/orders/orders/{order.id}/update-status/",
            {"status": Order.Status.DELIVERED},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid chain
        for next_status in [
            Order.Status.CONFIRMED,
            Order.Status.PROCESSING,
            Order.Status.PACKED,
            Order.Status.SHIPPED,
            Order.Status.OUT_FOR_DELIVERY,
            Order.Status.DELIVERED,
        ]:
            res = self.client.patch(
                f"/api/orders/orders/{order.id}/update-status/",
                {"status": next_status},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_200_OK)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.DELIVERED)
        self.assertEqual(order.status_history.count(), 7)

    def test_pending_order_expiry_is_idempotent_and_skips_paid_orders(self):
        pending_order = self._checkout_for_a(qty=3)
        paid_order = self._checkout_for_a(qty=2)
        paid_order.status = Order.Status.CONFIRMED
        paid_order.payment_status = Order.PaymentStatus.PAID
        paid_order.save(update_fields=["status", "payment_status"])
        settle_stock_for_order(paid_order, user=self.customer_a)

        # Backdate both orders past expiry cutoff
        old_time = timezone.now() - timedelta(minutes=60)
        Order.objects.filter(id__in=[pending_order.id, paid_order.id]).update(
            created_at=old_time
        )

        call_command("expire_pending_orders", minutes=30)

        pending_order.refresh_from_db()
        paid_order.refresh_from_db()
        self.inventory.refresh_from_db()

        self.assertEqual(pending_order.status, Order.Status.CANCELLED)
        self.assertEqual(pending_order.stock_status, Order.StockStatus.RELEASED)
        self.assertEqual(paid_order.status, Order.Status.CONFIRMED)
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(self.inventory.quantity, 18)

        # Running expiry twice must not release stock again
        call_command("expire_pending_orders", minutes=30)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                reference=pending_order.order_number, transaction_type="cancellation"
            ).count(),
            1,
        )


class Phase6ShippingTaxCheckoutTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = User.objects.create_user(
            username="p6_cust",
            email="p6_cust@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )
        cls.address = Address.objects.create(
            user=cls.customer,
            full_name="Phase 6 User",
            phone="9876543210",
            address_line_1="99 Commerce St",
            city="Mumbai",
            state="MH",
            postal_code="400001",
            country="India",
        )
        cls.category = Category.objects.create(name="P6 Category")
        cls.product_std = Product.objects.create(
            name="Standard Tax Item",
            sku="P6-STD-1",
            category=cls.category,
            mrp=Decimal("1200.00"),
            selling_price=Decimal("1000.00"),
            tax_rate=None,  # uses DEFAULT_TAX_RATE
        )
        cls.variant_std = ProductVariant.objects.create(
            product=cls.product_std, sku="P6-STD-1-V", price=Decimal("1000.00")
        )
        cls.product_low = Product.objects.create(
            name="Reduced Tax Item",
            sku="P6-LOW-1",
            category=cls.category,
            mrp=Decimal("600.00"),
            selling_price=Decimal("500.00"),
            tax_rate=Decimal("5.00"),
        )
        cls.variant_low = ProductVariant.objects.create(
            product=cls.product_low, sku="P6-LOW-1-V", price=Decimal("500.00")
        )

    def setUp(self):
        for v in (self.variant_std, self.variant_low):
            inv, _ = Inventory.objects.get_or_create(
                variant=v, defaults={"quantity": 50, "reserved_quantity": 0}
            )
            inv.quantity = 50
            inv.reserved_quantity = 0
            inv.save()

    def _set_cart(self, items):
        cart, _ = Cart.objects.get_or_create(user=self.customer)
        cart.items.all().delete()
        for variant, qty in items:
            CartItem.objects.create(cart=cart, variant=variant, quantity=qty)

    def test_shipping_flat_fee_free_threshold_and_invalid_address(self):
        valid_addr = {
            "full_name": "A",
            "phone": "9999999999",
            "address_line_1": "Line 1",
            "city": "Mumbai",
            "state": "MH",
            "postal_code": "400001",
            "country": "India",
        }

        # Free shipping disabled by default when FREE_SHIPPING_THRESHOLD is None
        with override_settings(
            SHIPPING_FLAT_FEE=Decimal("50.00"),
            FREE_SHIPPING_THRESHOLD=None,
        ):
            self.assertEqual(
                calculate_shipping_amount(Decimal("5000.00"), valid_addr),
                Decimal("50.00"),
            )

        # Free shipping enabled when threshold is explicitly configured
        with override_settings(
            SHIPPING_FLAT_FEE=Decimal("50.00"),
            FREE_SHIPPING_THRESHOLD=Decimal("500.00"),
        ):
            self.assertEqual(
                calculate_shipping_amount(Decimal("499.99"), valid_addr),
                Decimal("50.00"),
            )
            self.assertEqual(
                calculate_shipping_amount(Decimal("500.00"), valid_addr),
                Decimal("0.00"),
            )

        # Invalid address rejected
        with self.assertRaises(ValidationError):
            calculate_shipping_amount(Decimal("100.00"), {"city": "Mumbai"})

    @override_settings(
        SHIPPING_FLAT_FEE=Decimal("50.00"),
        FREE_SHIPPING_THRESHOLD=Decimal("1200.00"),
        DEFAULT_TAX_RATE=Decimal("18.00"),
        TAX_INCLUSIVE_PRICING=False,
        RAZORPAY_KEY_ID="rzp_test_key",
        RAZORPAY_KEY_SECRET="rzp_test_secret",
    )
    @patch("apps.payments.services.get_razorpay_client")
    def test_checkout_exclusive_tax_proportional_discount_shipping_and_immutability(
        self, mock_client_fn
    ):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_p6"}
        mock_client_fn.return_value = mock_client

        # Coupon: 300.00 fixed off on 1500.00 subtotal (1000.00 @ 18% + 500.00 @ 5%)
        # Proportional discount: 200.00 on 1000.00 (taxable=800.00, tax=144.00)
        #                        100.00 on 500.00  (taxable=400.00, tax=20.00)
        # Eligible subtotal = 1200.00 -> meets FREE_SHIPPING_THRESHOLD (1200.00) -> shipping = 0.00
        # Total = 1200.00 + 0.00 + 164.00 = 1364.00
        now = timezone.now()
        Coupon.objects.create(
            code="P6SAVE300",
            discount_type=Coupon.DiscountType.FIXED,
            discount_value=Decimal("300.00"),
            starts_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=2),
            is_active=True,
        )

        self._set_cart([(self.variant_std, 1), (self.variant_low, 1)])
        self.client.force_authenticate(user=self.customer)

        # Client attempts to spoof shipping_amount/tax_amount/total_amount -> ignored
        res = self.client.post(
            "/api/orders/checkout/",
            {
                "shipping_address_id": self.address.id,
                "coupon_code": "P6SAVE300",
                "shipping_amount": "0.00",
                "tax_amount": "0.00",
                "total_amount": "1.00",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(id=res.data["order"]["id"])
        self.assertEqual(order.subtotal, Decimal("1500.00"))
        self.assertEqual(order.discount_amount, Decimal("300.00"))
        self.assertEqual(order.shipping_amount, Decimal("0.00"))
        self.assertEqual(order.tax_amount, Decimal("164.00"))
        self.assertEqual(order.total_amount, Decimal("1364.00"))
        self.assertEqual(order.tax_details["total_taxable_value"], "1200.00")
        self.assertFalse(order.tax_details["tax_inclusive"])

        # Razorpay receives exact final total (136400 paise)
        payment = create_payment_order(order, self.customer, Payment.Method.RAZORPAY)
        self.assertEqual(payment.amount, Decimal("1364.00"))
        mock_client.order.create.assert_called_once_with({
            "amount": 136400,
            "currency": "INR",
            "receipt": order.order_number,
        })

        # Changing product price / tax_rate later must NOT mutate historical order
        self.product_std.tax_rate = Decimal("28.00")
        self.product_std.save(update_fields=["tax_rate"])
        order.refresh_from_db()
        self.assertEqual(order.total_amount, Decimal("1364.00"))
        self.assertEqual(order.tax_amount, Decimal("164.00"))

    @override_settings(
        SHIPPING_FLAT_FEE=Decimal("50.00"),
        FREE_SHIPPING_THRESHOLD=None,
        DEFAULT_TAX_RATE=Decimal("18.00"),
        TAX_INCLUSIVE_PRICING=True,
    )
    def test_checkout_tax_inclusive_and_cod_total(self):
        # Product std price = 1000.00 inclusive of 18% tax:
        # net_taxable = 1000 / 1.18 = 847.46, tax = 152.54
        # shipping = 50.00, total = 1000.00 + 50.00 = 1050.00 (no double tax!)
        self.product_std.tax_rate = None
        self.product_std.save(update_fields=["tax_rate"])

        self._set_cart([(self.variant_std, 1)])
        self.client.force_authenticate(user=self.customer)
        res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": self.address.id},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(id=res.data["order"]["id"])
        self.assertEqual(order.shipping_amount, Decimal("50.00"))
        self.assertEqual(order.tax_amount, Decimal("152.54"))
        self.assertEqual(order.total_amount, Decimal("1050.00"))
        self.assertTrue(order.tax_details["tax_inclusive"])

        cod_payment = create_payment_order(order, self.customer, Payment.Method.COD)
        self.assertEqual(cod_payment.amount, Decimal("1050.00"))

