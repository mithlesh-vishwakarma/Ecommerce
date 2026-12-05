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
from apps.inventory.models import Inventory
from apps.inventory.services import settle_stock_for_order
from apps.marketing.models import Coupon, CouponUsage
from apps.marketing.services import reserve_coupon_usage_for_order
from apps.orders.models import Order
from apps.payments.models import Payment
from apps.payments.services import (
    create_payment_order,
    handle_payment_failure,
    verify_payment,
)

User = get_user_model()


@override_settings(
    RAZORPAY_KEY_ID="rzp_test_key",
    RAZORPAY_KEY_SECRET="rzp_test_secret",
)
class Phase4CouponsAndMarketingTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("create_roles")

        cls.superadmin = User.objects.create_superuser(
            username="mkt_super",
            email="mkt_super@example.com",
            password="StrongPassword123!",
        )
        cls.marketing_mgr = User.objects.create_user(
            username="mkt_mgr",
            email="mkt_mgr@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        cls.marketing_mgr.groups.add(Group.objects.get(name="Marketing Manager"))

        cls.customer_a = User.objects.create_user(
            username="mkt_custa",
            email="mkt_custa@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )
        cls.customer_b = User.objects.create_user(
            username="mkt_custb",
            email="mkt_custb@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )

        cls.category = Category.objects.create(name="Audio")
        cls.product = Product.objects.create(
            name="Speaker",
            sku="SPK-001",
            category=cls.category,
            mrp=Decimal("2500.00"),
            selling_price=Decimal("2000.00"),
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product,
            sku="SPK-001-BLK",
            price=Decimal("2000.00"),
        )
        cls.address_a = Address.objects.create(
            user=cls.customer_a,
            full_name="Cust A",
            phone="9876543210",
            address_line_1="12 Main St",
            city="Mumbai",
            state="MH",
            postal_code="400001",
        )
        cls.address_b = Address.objects.create(
            user=cls.customer_b,
            full_name="Cust B",
            phone="9876543211",
            address_line_1="34 Side St",
            city="Pune",
            state="MH",
            postal_code="411001",
        )

    def setUp(self):
        self.inventory, _ = Inventory.objects.get_or_create(
            variant=self.variant,
            defaults={"quantity": 50, "reserved_quantity": 0},
        )
        self.inventory.quantity = 50
        self.inventory.reserved_quantity = 0
        self.inventory.save()

        self.now = timezone.now()
        self.active_pct_coupon = Coupon.objects.create(
            code="SAVE20",
            discount_type=Coupon.DiscountType.PERCENTAGE,
            discount_value=Decimal("20.00"),
            minimum_order_value=Decimal("1000.00"),
            maximum_discount=Decimal("500.00"),
            usage_limit=5,
            starts_at=self.now - timedelta(days=1),
            expires_at=self.now + timedelta(days=5),
            is_active=True,
        )

    def _add_to_cart(self, user, qty=1):
        cart, _ = Cart.objects.get_or_create(user=user)
        cart.items.all().delete()
        CartItem.objects.create(cart=cart, variant=self.variant, quantity=qty)

    # --------------------------------------------------
    # 1. COUPON MANAGEMENT & RBAC
    # --------------------------------------------------
    def test_marketing_manager_can_crud_activate_deactivate_and_customer_blocked(self):
        self.client.force_authenticate(user=self.customer_a)
        res = self.client.post(
            "/api/marketing/coupons/",
            {
                "code": "HACK50",
                "discount_type": "fixed",
                "discount_value": "500.00",
                "starts_at": (self.now - timedelta(hours=1)).isoformat(),
                "expires_at": (self.now + timedelta(days=2)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.marketing_mgr)
        res = self.client.post(
            "/api/marketing/coupons/",
            {
                "code": "flat300",
                "discount_type": "fixed",
                "discount_value": "300.00",
                "minimum_order_value": "500.00",
                "starts_at": (self.now - timedelta(hours=1)).isoformat(),
                "expires_at": (self.now + timedelta(days=2)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["code"], "FLAT300")
        coupon_id = res.data["id"]

        # Update
        res = self.client.patch(
            f"/api/marketing/coupons/{coupon_id}/",
            {"discount_value": "350.00"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["discount_value"], "350.00")

        # Deactivate & Activate
        res = self.client.post(f"/api/marketing/coupons/{coupon_id}/deactivate/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data["coupon"]["is_active"])

        res = self.client.post(f"/api/marketing/coupons/{coupon_id}/activate/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data["coupon"]["is_active"])

        # Marketing Manager cannot delete coupons (no delete_coupon permission)
        res = self.client.delete(f"/api/marketing/coupons/{coupon_id}/")
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        # Super Admin can delete an unreferenced coupon
        self.client.force_authenticate(user=self.superadmin)
        res = self.client.delete(f"/api/marketing/coupons/{coupon_id}/")
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)

    # --------------------------------------------------
    # 2. VALIDATION & DISCOUNT CALCULATION
    # --------------------------------------------------
    def test_validate_coupon_uses_server_cart_and_enforces_rules(self):
        self._add_to_cart(self.customer_a, qty=2)  # subtotal = 4000.00
        self.client.force_authenticate(user=self.customer_a)

        # Even if client passes fake subtotal/discount_amount, server uses cart subtotal (4000.00)
        # 20% of 4000 = 800, capped by maximum_discount = 500.00
        res = self.client.post(
            "/api/marketing/validate/",
            {"code": "save20", "subtotal": "99999.00", "discount_amount": "99999.00"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["subtotal"], "4000.00")
        self.assertEqual(res.data["discount_amount"], "500.00")
        self.assertEqual(res.data["total_amount"], "3500.00")

        # Invalid code
        res = self.client.post(
            "/api/marketing/validate/", {"code": "NOPE"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Inactive coupon
        self.active_pct_coupon.is_active = False
        self.active_pct_coupon.save()
        res = self.client.post(
            "/api/marketing/validate/", {"code": "SAVE20"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Expired coupon
        Coupon.objects.create(
            code="EXPIRED10",
            discount_type=Coupon.DiscountType.FIXED,
            discount_value=Decimal("100.00"),
            starts_at=self.now - timedelta(days=5),
            expires_at=self.now - timedelta(days=1),
            is_active=True,
        )
        res = self.client.post(
            "/api/marketing/validate/", {"code": "EXPIRED10"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Not-yet-active coupon
        Coupon.objects.create(
            code="FUTURE10",
            discount_type=Coupon.DiscountType.FIXED,
            discount_value=Decimal("100.00"),
            starts_at=self.now + timedelta(days=1),
            expires_at=self.now + timedelta(days=5),
            is_active=True,
        )
        res = self.client.post(
            "/api/marketing/validate/", {"code": "FUTURE10"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Minimum order value failure
        Coupon.objects.create(
            code="MIN5000",
            discount_type=Coupon.DiscountType.FIXED,
            discount_value=Decimal("500.00"),
            minimum_order_value=Decimal("5000.00"),
            starts_at=self.now - timedelta(days=1),
            expires_at=self.now + timedelta(days=5),
            is_active=True,
        )
        res = self.client.post(
            "/api/marketing/validate/", {"code": "MIN5000"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Fixed discount cannot exceed subtotal
        Coupon.objects.create(
            code="BIGFIXED",
            discount_type=Coupon.DiscountType.FIXED,
            discount_value=Decimal("10000.00"),
            starts_at=self.now - timedelta(days=1),
            expires_at=self.now + timedelta(days=5),
            is_active=True,
        )
        res = self.client.post(
            "/api/marketing/validate/", {"code": "BIGFIXED"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["discount_amount"], "4000.00")
        self.assertEqual(res.data["total_amount"], "0.00")

    # --------------------------------------------------
    # 3. CHECKOUT, PAYMENTS, HISTORICAL SNAPSHOTS
    # --------------------------------------------------
    @patch("apps.payments.services.get_razorpay_client")
    def test_checkout_with_coupon_razorpay_and_historical_immutability(
        self, mock_client_fn
    ):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_rzp_cpn1"}
        mock_client.payment.fetch.return_value = {
            "id": "pay_cpn1",
            "order_id": "order_rzp_cpn1",
            "amount": 160000,
            "currency": "INR",
        }
        mock_client_fn.return_value = mock_client

        # Checkout with 1 unit (2000.00), SAVE20 -> 20% = 400.00, total = 1600.00
        self._add_to_cart(self.customer_a, qty=1)
        self.client.force_authenticate(user=self.customer_a)
        res = self.client.post(
            "/api/orders/checkout/",
            {
                "shipping_address_id": self.address_a.id,
                "coupon_code": "SAVE20",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(id=res.data["order"]["id"])
        self.assertEqual(order.subtotal, Decimal("2000.00"))
        self.assertEqual(order.discount_amount, Decimal("400.00"))
        self.assertEqual(order.total_amount, Decimal("1600.00"))
        self.assertEqual(order.coupon_code, "SAVE20")

        self.active_pct_coupon.refresh_from_db()
        self.assertEqual(self.active_pct_coupon.used_count, 1)

        # Razorpay uses discounted total (1600.00 -> 160000 paise)
        payment = create_payment_order(order, self.customer_a, Payment.Method.RAZORPAY)
        self.assertEqual(payment.amount, Decimal("1600.00"))
        verify_payment(payment, "order_rzp_cpn1", "pay_cpn1", "sig")

        # Duplicate CouponUsage prevented
        with self.assertRaises(ValidationError):
            reserve_coupon_usage_for_order(
                self.active_pct_coupon, self.customer_a, order, Decimal("400.00")
            )

        # Referenced coupon cannot be deleted even by Super Admin
        self.client.force_authenticate(user=self.superadmin)
        res = self.client.delete(
            f"/api/marketing/coupons/{self.active_pct_coupon.id}/"
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Editing or deactivating coupon does not alter historical order snapshot
        self.active_pct_coupon.discount_value = Decimal("5.00")
        self.active_pct_coupon.is_active = False
        self.active_pct_coupon.save()
        order.refresh_from_db()
        self.assertEqual(order.discount_amount, Decimal("400.00"))
        self.assertEqual(order.total_amount, Decimal("1600.00"))
        self.assertEqual(order.coupon_code, "SAVE20")

        # Paid cancellation does NOT restore coupon usage
        self.client.force_authenticate(user=self.customer_a)
        res = self.client.post(
            f"/api/orders/orders/{order.id}/cancel/",
            {"reason": "Cancelled after paying"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.active_pct_coupon.refresh_from_db()
        self.assertEqual(self.active_pct_coupon.used_count, 1)
        usage = CouponUsage.objects.get(order=order)
        self.assertEqual(usage.status, CouponUsage.Status.APPLIED)

    def test_checkout_without_coupon_and_cod_coupon_usage(self):
        # Without coupon
        self._add_to_cart(self.customer_a, qty=1)
        self.client.force_authenticate(user=self.customer_a)
        res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": self.address_a.id},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["order"]["discount_amount"], "0.00")
        self.assertEqual(res.data["order"]["total_amount"], "2000.00")

        # COD with coupon
        self._add_to_cart(self.customer_a, qty=1)
        res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": self.address_a.id, "coupon_code": "SAVE20"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(id=res.data["order"]["id"])
        payment = create_payment_order(order, self.customer_a, Payment.Method.COD)
        self.assertEqual(payment.amount, Decimal("1600.00"))
        self.active_pct_coupon.refresh_from_db()
        self.assertEqual(self.active_pct_coupon.used_count, 1)

    # --------------------------------------------------
    # 4. USAGE LIMIT & LIFECYCLE RELEASE (FAILURE, CANCEL, EXPIRY)
    # --------------------------------------------------
    def test_usage_limit_and_release_on_cancel_failure_and_expiry(self):
        limited = Coupon.objects.create(
            code="ONLYONE",
            discount_type=Coupon.DiscountType.FIXED,
            discount_value=Decimal("200.00"),
            usage_limit=1,
            starts_at=self.now - timedelta(days=1),
            expires_at=self.now + timedelta(days=5),
            is_active=True,
        )

        # Customer A reserves the 1 available slot
        self._add_to_cart(self.customer_a, qty=1)
        self.client.force_authenticate(user=self.customer_a)
        res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": self.address_a.id, "coupon_code": "ONLYONE"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order_a = Order.objects.get(id=res.data["order"]["id"])

        # Customer B is blocked because usage_limit=1 is exhausted
        self._add_to_cart(self.customer_b, qty=1)
        self.client.force_authenticate(user=self.customer_b)
        res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": self.address_b.id, "coupon_code": "ONLYONE"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Customer A cancels unpaid order -> usage released once, Customer B can now apply it
        self.client.force_authenticate(user=self.customer_a)
        res = self.client.post(
            f"/api/orders/orders/{order_a.id}/cancel/",
            {"reason": "Changed mind"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        limited.refresh_from_db()
        self.assertEqual(limited.used_count, 0)
        self.assertEqual(
            CouponUsage.objects.get(order=order_a).status,
            CouponUsage.Status.RELEASED,
        )

        # Customer B checks out -> payment fails -> usage released once
        self.client.force_authenticate(user=self.customer_b)
        res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": self.address_b.id, "coupon_code": "ONLYONE"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order_b = Order.objects.get(id=res.data["order"]["id"])
        payment_b = Payment.objects.create(
            order=order_b,
            payment_method=Payment.Method.RAZORPAY,
            amount=order_b.total_amount,
            status=Payment.Status.PENDING,
        )
        handle_payment_failure(payment_b, reason="Failed", user=self.customer_b)
        limited.refresh_from_db()
        self.assertEqual(limited.used_count, 0)

        # Customer A checks out -> order expires -> usage released once (idempotent on 2nd run)
        self._add_to_cart(self.customer_a, qty=1)
        self.client.force_authenticate(user=self.customer_a)
        res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": self.address_a.id, "coupon_code": "ONLYONE"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        order_exp = Order.objects.get(id=res.data["order"]["id"])
        Order.objects.filter(id=order_exp.id).update(
            created_at=timezone.now() - timedelta(minutes=60)
        )

        call_command("expire_pending_orders", minutes=30)
        call_command("expire_pending_orders", minutes=30)
        limited.refresh_from_db()
        self.assertEqual(limited.used_count, 0)
        self.assertEqual(
            CouponUsage.objects.get(order=order_exp).status,
            CouponUsage.Status.RELEASED,
        )
