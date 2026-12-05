from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Address
from apps.cart.models import CartItem, WishlistItem
from apps.catalog.models import Category, Product, ProductVariant
from apps.inventory.models import Inventory
from apps.orders.models import Order

User = get_user_model()


@override_settings(
    RAZORPAY_KEY_ID="rzp_test_key",
    RAZORPAY_KEY_SECRET="rzp_test_secret",
    SHIPPING_FLAT_FEE=Decimal("50.00"),
    FREE_SHIPPING_THRESHOLD=Decimal("1000.00"),
    DEFAULT_TAX_RATE=Decimal("18.00"),
    TAX_INCLUSIVE_PRICING=False,
)
class EndToEndIntegrationTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("create_roles")

        cls.superadmin = User.objects.create_superuser(
            username="e2e_super",
            email="e2e_super@example.com",
            password="StrongPassword123!",
        )
        cls.product_mgr = cls._staff("e2e_prod", "Product Manager")
        cls.inventory_mgr = cls._staff("e2e_inv", "Inventory Manager")
        cls.order_mgr = cls._staff("e2e_ord", "Order Manager")
        cls.marketing_mgr = cls._staff("e2e_mkt", "Marketing Manager")
        cls.support = cls._staff("e2e_sup", "Customer Support")

    @staticmethod
    def _staff(username, role_name):
        user = User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        user.groups.add(Group.objects.get(name=role_name))
        return user

    def setUp(self):
        cache.clear()

    @patch("apps.payments.services.get_razorpay_client")
    def test_full_customer_and_admin_e2e_journey(self, mock_client_fn):
        mock_client = MagicMock()
        mock_client.order.create.return_value = {"id": "order_e2e_1"}
        mock_client.payment.fetch.return_value = {
            "id": "pay_e2e_1",
            "order_id": "order_e2e_1",
            "amount": 188800,  # 2000 - 400 = 1600 + 0 shipping + 288 tax = 1888.00
            "currency": "INR",
        }
        mock_client.payment.refund.return_value = {
            "id": "rfnd_e2e_1",
            "status": "processed",
        }
        mock_client_fn.return_value = mock_client

        # 1. Product Manager sets up catalog
        self.client.force_authenticate(user=self.product_mgr)
        cat_res = self.client.post(
            "/api/catalog/categories/", {"name": "E2E Electronics"}, format="json"
        )
        self.assertEqual(cat_res.status_code, status.HTTP_201_CREATED)
        cat_id = cat_res.data["id"]

        prod_res = self.client.post(
            "/api/catalog/products/",
            {
                "name": "Wireless Earbuds",
                "sku": "E2E-EAR-1",
                "category_id": cat_id,
                "mrp": "1500.00",
                "selling_price": "1000.00",
                "is_active": True,
            },
            format="json",
        )
        self.assertEqual(prod_res.status_code, status.HTTP_201_CREATED)
        product_id = prod_res.data["id"]

        var_res = self.client.post(
            "/api/catalog/product-variants/",
            {
                "product": product_id,
                "sku": "E2E-EAR-1-BLK",
                "price": "1000.00",
                "is_active": True,
            },
            format="json",
        )
        self.assertEqual(var_res.status_code, status.HTTP_201_CREATED)
        variant_id = var_res.data["id"]

        # 2. Super Admin initializes inventory; Inventory Manager updates stock & logs transaction
        self.client.force_authenticate(user=self.superadmin)
        inv_res = self.client.post(
            "/api/inventory/inventory/",
            {"variant": variant_id, "quantity": 0},
            format="json",
        )
        self.assertEqual(inv_res.status_code, status.HTTP_201_CREATED)
        inv_id = inv_res.data["id"]

        self.client.force_authenticate(user=self.inventory_mgr)
        upd_inv = self.client.patch(
            f"/api/inventory/inventory/{inv_id}/",
            {"quantity": 10},
            format="json",
        )
        self.assertEqual(upd_inv.status_code, status.HTTP_200_OK)

        # 3. Marketing Manager creates coupon
        self.client.force_authenticate(user=self.marketing_mgr)
        now = timezone.now()
        cpn_res = self.client.post(
            "/api/marketing/coupons/",
            {
                "code": "E2ESAVE20",
                "discount_type": "percentage",
                "discount_value": "20.00",
                "minimum_order_value": "500.00",
                "starts_at": (now - timedelta(hours=1)).isoformat(),
                "expires_at": (now + timedelta(days=5)).isoformat(),
                "is_active": True,
            },
            format="json",
        )
        self.assertEqual(cpn_res.status_code, status.HTTP_201_CREATED)

        # 4. Customer Registers & Logs In
        self.client.force_authenticate(user=None)
        reg_res = self.client.post(
            "/api/auth/register/",
            {
                "username": "e2e_buyer",
                "email": "e2e_buyer@example.com",
                "password": "StrongPassword123!",
                "password2": "StrongPassword123!",
                "first_name": "E2E",
                "last_name": "Buyer",
            },
            format="json",
        )
        self.assertEqual(reg_res.status_code, status.HTTP_201_CREATED)

        login_res = self.client.post(
            "/api/auth/login/",
            {"username": "e2e_buyer", "password": "StrongPassword123!"},
            format="json",
        )
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        self.assertEqual(login_res.data["user"]["roles"], [])
        self.assertFalse(login_res.data["user"]["is_superuser"])
        access_token = login_res.data["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")

        # /api/auth/me/ matches login user & profile cannot escalate roles/is_superuser
        me_res = self.client.get("/api/auth/me/")
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertEqual(me_res.data["roles"], [])
        self.client.patch(
            "/api/auth/profile/",
            {"is_superuser": True, "roles": ["Product Manager"], "first_name": "Updated"},
            format="json",
        )
        me_after = self.client.get("/api/auth/me/")
        self.assertFalse(me_after.data["is_superuser"])
        self.assertEqual(me_after.data["roles"], [])

        # 5. Browse & Filter Products
        browse_res = self.client.get(
            "/api/catalog/products/?search=earbuds&in_stock=true&ordering=price_asc"
        )
        self.assertEqual(browse_res.status_code, status.HTTP_200_OK)
        self.assertEqual(browse_res.data["count"], 1)

        # 6. Cart duplicate increment & stock validation
        c1 = self.client.post(
            "/api/cart/items/",
            {"variant": variant_id, "quantity": 1},
            format="json",
        )
        self.assertEqual(c1.status_code, status.HTTP_201_CREATED)

        # Duplicate POST increments quantity 1 -> 2
        c2 = self.client.post(
            "/api/cart/items/",
            {"variant": variant_id, "quantity": 1},
            format="json",
        )
        self.assertEqual(c2.status_code, status.HTTP_200_OK)
        self.assertEqual(c2.data["quantity"], 2)
        self.assertEqual(c2.data["product_name"], "Wireless Earbuds")
        self.assertEqual(c2.data["unit_price"], "1000.00")
        self.assertEqual(c2.data["line_total"], "2000.00")

        # Exceeding stock (10) rejected
        c_over = self.client.post(
            "/api/cart/items/",
            {"variant": variant_id, "quantity": 9},
            format="json",
        )
        self.assertEqual(c_over.status_code, status.HTTP_400_BAD_REQUEST)

        cart_res = self.client.get("/api/cart/cart/")
        self.assertEqual(cart_res.status_code, status.HTTP_200_OK)
        self.assertEqual(cart_res.data["results"][0]["subtotal"], "2000.00")
        self.assertEqual(cart_res.data["results"][0]["total_items"], 2)

        # 7. Wishlist idempotent add
        w1 = self.client.post(
            "/api/cart/wishlist/items/", {"product": variant_id}, format="json"
        )
        self.assertEqual(w1.status_code, status.HTTP_201_CREATED)
        w2 = self.client.post(
            "/api/cart/wishlist/items/", {"product": variant_id}, format="json"
        )
        self.assertEqual(w2.status_code, status.HTTP_200_OK)
        self.assertEqual(WishlistItem.objects.filter(product_id=variant_id).count(), 1)

        # 8. Address management & single default exclusivity
        a1 = self.client.post(
            "/api/auth/addresses/",
            {
                "full_name": "E2E Buyer",
                "phone": "9876543210",
                "address_line_1": "Addr 1",
                "city": "Mumbai",
                "state": "MH",
                "postal_code": "400001",
                "is_default": True,
            },
            format="json",
        )
        self.assertEqual(a1.status_code, status.HTTP_201_CREATED)

        a2 = self.client.post(
            "/api/auth/addresses/",
            {
                "full_name": "E2E Buyer",
                "phone": "9876543210",
                "address_line_1": "Addr 2",
                "city": "Pune",
                "state": "MH",
                "postal_code": "411001",
                "is_default": True,
            },
            format="json",
        )
        self.assertEqual(a2.status_code, status.HTTP_201_CREATED)
        addr1_obj = Address.objects.get(id=a1.data["id"])
        addr2_obj = Address.objects.get(id=a2.data["id"])
        self.assertFalse(addr1_obj.is_default)
        self.assertTrue(addr2_obj.is_default)

        # 9. Coupon Validation & Checkout (subtotal=2000, disc=400, ship=0, tax=288, total=1888)
        val_res = self.client.post(
            "/api/marketing/validate/", {"code": "E2ESAVE20"}, format="json"
        )
        self.assertEqual(val_res.status_code, status.HTTP_200_OK)
        self.assertEqual(val_res.data["discount_amount"], "400.00")

        chk_res = self.client.post(
            "/api/orders/checkout/",
            {"shipping_address_id": addr2_obj.id, "coupon_code": "E2ESAVE20"},
            format="json",
        )
        self.assertEqual(chk_res.status_code, status.HTTP_201_CREATED)
        order_id = chk_res.data["order"]["id"]
        self.assertEqual(chk_res.data["order"]["total_amount"], "1888.00")

        # 10. Payment Create & Verify
        pay_res = self.client.post(
            "/api/payments/create/",
            {"order_id": order_id, "payment_method": "razorpay"},
            format="json",
        )
        self.assertEqual(pay_res.status_code, status.HTTP_201_CREATED)
        payment_id = pay_res.data["payment"]["id"]

        ver_res = self.client.post(
            "/api/payments/verify/",
            {
                "payment_id": payment_id,
                "razorpay_order_id": "order_e2e_1",
                "razorpay_payment_id": "pay_e2e_1",
                "razorpay_signature": "sig_e2e_1",
            },
            format="json",
        )
        self.assertEqual(ver_res.status_code, status.HTTP_200_OK)

        # 11. Order Tracking & Order Manager Lifecycle -> Delivered
        self.client.credentials()
        self.client.force_authenticate(user=self.order_mgr)
        for next_status in [
            Order.Status.PROCESSING,
            Order.Status.PACKED,
            Order.Status.SHIPPED,
            Order.Status.OUT_FOR_DELIVERY,
            Order.Status.DELIVERED,
        ]:
            st_res = self.client.patch(
                f"/api/orders/orders/{order_id}/update-status/",
                {"status": next_status},
                format="json",
            )
            self.assertEqual(st_res.status_code, status.HTTP_200_OK)

        # 12. Customer Review & Customer Support Moderation
        self.client.force_authenticate(
            user=User.objects.get(username="e2e_buyer")
        )
        rev_res = self.client.post(
            "/api/reviews/",
            {"product": product_id, "rating": 5, "title": "Loved it"},
            format="json",
        )
        self.assertEqual(rev_res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(rev_res.data["is_verified_purchase"])
        review_id = rev_res.data["id"]

        self.client.force_authenticate(user=self.support)
        app_res = self.client.post(f"/api/reviews/{review_id}/approve/")
        self.assertEqual(app_res.status_code, status.HTTP_200_OK)

        pub_rev = self.client.get(f"/api/reviews/products/{product_id}/")
        self.assertEqual(pub_rev.data["rating_summary"]["average_rating"], 5.0)

        # 13. Super Admin Refund
        self.client.force_authenticate(user=self.superadmin)
        ref_res = self.client.post(
            "/api/payments/refund/initiate/",
            {"payment_id": payment_id, "amount": "1888.00", "reason": "E2E refund"},
            format="json",
        )
        self.assertEqual(ref_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(ref_res.data["refund"]["status"], "completed")
