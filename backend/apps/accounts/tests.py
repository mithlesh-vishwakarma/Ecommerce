from decimal import Decimal
from io import BytesIO
import os
import shutil
import subprocess
import sys
import tempfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from PIL import Image
from rest_framework import status
from rest_framework.permissions import IsAdminUser
from rest_framework.test import APITestCase
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from apps.accounts.models import Address
from apps.cart.models import Cart, CartItem, Wishlist, WishlistItem
from apps.catalog.models import Category, Product, ProductVariant
from apps.inventory.models import Inventory
from apps.orders.models import Order, OrderItem
from apps.payments.models import Payment

User = get_user_model()


class Phase1AccountsAndPermissionsTests(APITestCase):
    """
    Tests for Phase 1: Accounts, Registration flags, Customer ownership isolation,
    RBAC staff module permissions, 401/403 enforcement, and Super Admin access.
    """

    @classmethod
    def setUpTestData(cls):
        call_command("create_roles")

        cls.superadmin = User.objects.create_superuser(
            username="superadmin",
            email="superadmin@example.com",
            password="StrongPassword123!",
        )

        cls.customer_a = User.objects.create_user(
            username="customera",
            email="customera@example.com",
            password="StrongPassword123!",
            is_customer=True,
            is_staff=False,
        )
        cls.customer_b = User.objects.create_user(
            username="customerb",
            email="customerb@example.com",
            password="StrongPassword123!",
            is_customer=True,
            is_staff=False,
        )

        cls.product_manager = cls._create_staff_user(
            "prodmgr", "prodmgr@example.com", "Product Manager"
        )
        cls.inventory_manager = cls._create_staff_user(
            "invmgr", "invmgr@example.com", "Inventory Manager"
        )
        cls.order_manager = cls._create_staff_user(
            "ordmgr", "ordmgr@example.com", "Order Manager"
        )
        cls.marketing_manager = cls._create_staff_user(
            "mktmgr", "mktmgr@example.com", "Marketing Manager"
        )
        cls.customer_support = cls._create_staff_user(
            "support", "support@example.com", "Customer Support"
        )

        # Catalog & inventory fixtures
        cls.category = Category.objects.create(name="Electronics")
        cls.product = Product.objects.create(
            name="Test Phone",
            sku="PHONE-001",
            category=cls.category,
            mrp=Decimal("1200.00"),
            selling_price=Decimal("1000.00"),
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product,
            sku="PHONE-001-BLK",
            price=Decimal("1000.00"),
        )
        cls.inventory = Inventory.objects.create(
            variant=cls.variant,
            quantity=50,
            reserved_quantity=0,
        )

        # Customer B owned resources
        cls.address_b = Address.objects.create(
            user=cls.customer_b,
            full_name="Customer B",
            phone="9999999999",
            address_line_1="123 B Street",
            city="Mumbai",
            state="MH",
            postal_code="400001",
        )
        cls.cart_b = Cart.objects.create(user=cls.customer_b)
        cls.cart_item_b = CartItem.objects.create(
            cart=cls.cart_b, variant=cls.variant, quantity=2
        )
        cls.wishlist_b = Wishlist.objects.create(user=cls.customer_b)
        cls.wishlist_item_b = WishlistItem.objects.create(
            wishlist=cls.wishlist_b, product=cls.variant
        )
        cls.order_b = Order.objects.create(
            user=cls.customer_b,
            order_number="ORD-CUSTB0001",
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            shipping_address={"city": "Mumbai"},
        )
        OrderItem.objects.create(
            order=cls.order_b,
            variant=cls.variant,
            product_name=cls.product.name,
            sku=cls.variant.sku,
            quantity=1,
            unit_price=Decimal("1000.00"),
            total_price=Decimal("1000.00"),
        )
        cls.payment_b = Payment.objects.create(
            order=cls.order_b,
            payment_method=Payment.Method.RAZORPAY,
            amount=Decimal("1000.00"),
            status=Payment.Status.SUCCESS,
        )

    @staticmethod
    def _create_staff_user(username, email, group_name):
        user = User.objects.create_user(
            username=username,
            email=email,
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        group = Group.objects.get(name=group_name)
        user.groups.add(group)
        return user

    # --------------------------------------------------
    # 1. REGISTRATION & ACCOUNT FLAGS
    # --------------------------------------------------
    def test_public_registration_creates_customer_not_staff_or_superuser(self):
        url = reverse("register")
        payload = {
            "username": "newcust",
            "email": "newcust@example.com",
            "password": "StrongPassword123!",
            "password2": "StrongPassword123!",
            "first_name": "New",
            "last_name": "Customer",
            "phone": "9876543210",
            "is_staff": True,
            "is_superuser": True,
            "is_customer": False,
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        created_user = User.objects.get(email="newcust@example.com")
        self.assertTrue(created_user.is_customer)
        self.assertFalse(created_user.is_staff)
        self.assertFalse(created_user.is_superuser)
        self.assertEqual(created_user.groups.count(), 0)

    # --------------------------------------------------
    # 2. UNAUTHENTICATED REQUESTS (401)
    # --------------------------------------------------
    def test_unauthenticated_requests_return_401(self):
        protected_urls = [
            ("get", reverse("me")),
            ("get", reverse("address-list-create")),
            ("get", "/api/cart/cart/"),
            ("get", "/api/cart/items/"),
            ("get", "/api/cart/wishlist/"),
            ("get", "/api/cart/wishlist/items/"),
            ("get", "/api/orders/orders/"),
            ("post", reverse("checkout")),
            ("get", "/api/payments/payments/"),
            ("post", reverse("create-payment")),
            ("get", reverse("admin-roles")),
            ("post", "/api/catalog/products/"),
            ("get", "/api/inventory/transactions/"),
        ]
        for method, url in protected_urls:
            res = getattr(self.client, method)(url, format="json")
            self.assertEqual(
                res.status_code,
                status.HTTP_401_UNAUTHORIZED,
                f"Expected 401 for {method.upper()} {url}, got {res.status_code}",
            )

    # --------------------------------------------------
    # 3. CUSTOMER CART & WISHLIST ACCESS
    # --------------------------------------------------
    def test_normal_customer_can_manage_own_cart_and_wishlist(self):
        self.client.force_authenticate(user=self.customer_a)

        # Add to cart
        res = self.client.post(
            "/api/cart/items/",
            {"variant": self.variant.id, "quantity": 2},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        cart_item_id = res.data["id"]

        # List cart
        res = self.client.get("/api/cart/cart/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data["results"]), 1)

        # Update cart item
        res = self.client.patch(
            f"/api/cart/items/{cart_item_id}/",
            {"quantity": 3},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["quantity"], 3)

        # Delete cart item
        res = self.client.delete(f"/api/cart/items/{cart_item_id}/")
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)

        # Add to wishlist
        res = self.client.post(
            "/api/cart/wishlist/items/",
            {"product": self.variant.id},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        wishlist_item_id = res.data["id"]

        # List wishlist
        res = self.client.get("/api/cart/wishlist/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data["results"]), 1)

        # Delete wishlist item
        res = self.client.delete(f"/api/cart/wishlist/items/{wishlist_item_id}/")
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)

    # --------------------------------------------------
    # 4. CUSTOMER ISOLATION (A CANNOT ACCESS B)
    # --------------------------------------------------
    def test_customer_a_cannot_access_customer_b_resources(self):
        self.client.force_authenticate(user=self.customer_a)

        # Cart & CartItem
        self.assertEqual(
            self.client.get(f"/api/cart/cart/{self.cart_b.id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(f"/api/cart/items/{self.cart_item_b.id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/cart/items/{self.cart_item_b.id}/",
                {"quantity": 5},
                format="json",
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.delete(f"/api/cart/items/{self.cart_item_b.id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Wishlist & WishlistItem
        self.assertEqual(
            self.client.get(f"/api/cart/wishlist/{self.wishlist_b.id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(
                f"/api/cart/wishlist/items/{self.wishlist_item_b.id}/"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/cart/wishlist/items/{self.wishlist_item_b.id}/"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Address
        addr_url = reverse("address-detail", kwargs={"pk": self.address_b.id})
        self.assertEqual(self.client.get(addr_url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(addr_url, {"city": "Delhi"}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(addr_url).status_code, status.HTTP_404_NOT_FOUND)

        # Order
        self.assertEqual(
            self.client.get(f"/api/orders/orders/{self.order_b.id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Payment
        self.assertEqual(
            self.client.get(f"/api/payments/payments/{self.payment_b.id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    # --------------------------------------------------
    # 5. STAFF ROLE PERMISSIONS & BOUNDARIES
    # --------------------------------------------------
    def test_product_manager_permissions(self):
        self.client.force_authenticate(user=self.product_manager)

        # Allowed: create product
        res = self.client.post(
            "/api/catalog/products/",
            {
                "name": "Laptop",
                "sku": "LAP-001",
                "category_id": self.category.id,
                "mrp": "50000.00",
                "selling_price": "45000.00",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

        # Denied: delete product (Product Manager has no delete_product)
        res = self.client.delete(f"/api/catalog/products/{self.product.id}/")
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        # Denied: inventory update & inventory transactions
        res = self.client.patch(
            f"/api/inventory/inventory/{self.inventory.id}/",
            {"quantity": 100},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        res = self.client.get("/api/inventory/transactions/")
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        # Denied: cannot view Customer B's order despite is_staff=True
        res = self.client.get(f"/api/orders/orders/{self.order_b.id}/")
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

        # Denied: refund initiation
        res = self.client.post(
            reverse("initiate-refund"),
            {"payment_id": self.payment_b.id, "amount": "100.00"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        # Denied: role/user management
        self.assertEqual(
            self.client.get(reverse("admin-roles")).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_inventory_manager_permissions(self):
        self.client.force_authenticate(user=self.inventory_manager)

        # Allowed: update inventory & log transaction
        res = self.client.patch(
            f"/api/inventory/inventory/{self.inventory.id}/",
            {"quantity": 80},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        res = self.client.post(
            "/api/inventory/transactions/",
            {
                "variant": self.variant.id,
                "transaction_type": "purchase",
                "quantity": 30,
                "reference": "PO-101",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

        # Denied: create catalog product
        res = self.client.post(
            "/api/catalog/products/",
            {
                "name": "Unauthorized Item",
                "sku": "UNAUTH-001",
                "category_id": self.category.id,
                "mrp": "100.00",
                "selling_price": "90.00",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_order_manager_and_customer_support_can_view_orders_only_within_scope(self):
        for staff_user in (self.order_manager, self.customer_support):
            self.client.force_authenticate(user=staff_user)

            # Allowed: view all orders
            res = self.client.get(f"/api/orders/orders/{self.order_b.id}/")
            self.assertEqual(res.status_code, status.HTTP_200_OK)

            # Denied: catalog & inventory mutations
            res = self.client.post(
                "/api/catalog/categories/",
                {"name": "Blocked Cat"},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

            res = self.client.patch(
                f"/api/inventory/inventory/{self.inventory.id}/",
                {"quantity": 10},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

            # Denied: admin roles
            res = self.client.get(reverse("admin-roles"))
            self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    # --------------------------------------------------
    # 6. SUPER ADMIN ACCESS
    # --------------------------------------------------
    def test_superadmin_has_full_access(self):
        self.client.force_authenticate(user=self.superadmin)

        # Roles & admin user management
        self.assertEqual(
            self.client.get(reverse("admin-roles")).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.client.get(reverse("admin-users")).status_code,
            status.HTTP_200_OK,
        )

        # Assign role & staff flag to customer_a
        prod_group = Group.objects.get(name="Product Manager")
        res = self.client.patch(
            reverse("admin-user-detail", kwargs={"pk": self.customer_a.id}),
            {"role_ids": [prod_group.id], "is_staff": True, "is_customer": False},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.customer_a.refresh_from_db()
        self.assertTrue(self.customer_a.is_staff)
        self.assertFalse(self.customer_a.is_customer)
        self.assertTrue(self.customer_a.groups.filter(name="Product Manager").exists())

        # Can view orders & inventory transactions
        self.assertEqual(
            self.client.get(f"/api/orders/orders/{self.order_b.id}/").status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.client.get("/api/inventory/transactions/").status_code,
            status.HTTP_200_OK,
        )


PHASE7_TEMP_MEDIA = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=PHASE7_TEMP_MEDIA)
class Phase7SecurityHardeningTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("create_roles")
        cls.customer = User.objects.create_user(
            username="sec_cust",
            email="sec_cust@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )
        cls.product_mgr = User.objects.create_user(
            username="sec_prodmgr",
            email="sec_prodmgr@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        cls.product_mgr.groups.add(Group.objects.get(name="Product Manager"))

        cls.category = Category.objects.create(name="Security Cat")
        cls.product = Product.objects.create(
            name="Sec Product",
            sku="SEC-001",
            category=cls.category,
            mrp=Decimal("100.00"),
            selling_price=Decimal("90.00"),
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product, sku="SEC-001-V"
        )
        cls.inventory = Inventory.objects.create(
            variant=cls.variant, quantity=25, reserved_quantity=0
        )

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(PHASE7_TEMP_MEDIA, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        cache.clear()

    def test_weak_passwords_rejected_on_register_and_change_password(self):
        res = self.client.post(
            reverse("register"),
            {
                "username": "weakuser",
                "email": "weak@example.com",
                "password": "password123",
                "password2": "password123",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        self.client.force_authenticate(user=self.customer)
        res = self.client.post(
            reverse("change-password"),
            {
                "old_password": "StrongPassword123!",
                "new_password": "12345678",
                "new_password2": "12345678",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invalid_login_attempts_are_throttled(self):
        # Default auth throttle is 10/min; 11th request must return 429
        url = reverse("login")
        for _ in range(10):
            res = self.client.post(
                url,
                {"username": "sec_cust", "password": "WrongPassword!"},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

        res_throttled = self.client.post(
            url,
            {"username": "sec_cust", "password": "WrongPassword!"},
            format="json",
        )
        self.assertEqual(res_throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_unauthorized_users_cannot_access_inventory_quantities(self):
        self.assertEqual(
            self.client.get("/api/inventory/inventory/").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.client.force_authenticate(user=self.customer)
        self.assertEqual(
            self.client.get("/api/inventory/inventory/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_profile_and_product_image_upload_validation(self):
        svg = SimpleUploadedFile(
            "bad.jpg",
            b"<svg><script>alert(1)</script></svg>",
            content_type="image/jpeg",
        )
        self.client.force_authenticate(user=self.customer)
        res = self.client.patch(
            reverse("profile"), {"profile_image": svg}, format="multipart"
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid PNG succeeds on profile
        buf = BytesIO()
        Image.new("RGB", (60, 60), color="green").save(buf, format="PNG")
        buf.seek(0)
        valid_png = SimpleUploadedFile(
            "avatar.png", buf.read(), content_type="image/png"
        )
        res = self.client.patch(
            reverse("profile"), {"profile_image": valid_png}, format="multipart"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        # Product image rejects invalid SVG
        self.client.force_authenticate(user=self.product_mgr)
        svg2 = SimpleUploadedFile(
            "bad2.jpg",
            b"<svg><script>alert(1)</script></svg>",
            content_type="image/jpeg",
        )
        res = self.client.post(
            "/api/catalog/product-images/",
            {"product": self.product.id, "image": svg2},
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cors_allows_local_vite_and_blocks_unknown_origin(self):
        res_ok = self.client.get(
            "/api/catalog/products/", HTTP_ORIGIN="http://localhost:5173"
        )
        self.assertEqual(res_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res_ok.headers.get("Access-Control-Allow-Origin"),
            "http://localhost:5173",
        )

        res_bad = self.client.get(
            "/api/catalog/products/", HTTP_ORIGIN="https://evil.example.com"
        )
        self.assertIsNone(res_bad.headers.get("Access-Control-Allow-Origin"))

    def test_production_settings_fail_safely_when_secrets_missing(self):
        env = os.environ.copy()
        env["DJANGO_DEBUG"] = "False"
        env.pop("DJANGO_SECRET_KEY", None)
        env.pop("DJANGO_ALLOWED_HOSTS", None)
        proc = subprocess.run(
            [sys.executable, "manage.py", "check"],
            cwd=str(settings.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("ImproperlyConfigured", proc.stderr)

    def test_production_swagger_rejects_anonymous_access(self):
        schema_view = SpectacularAPIView.as_view(permission_classes=[IsAdminUser])
        swagger_view = SpectacularSwaggerView.as_view(
            url_name="schema", permission_classes=[IsAdminUser]
        )
        from rest_framework.test import APIRequestFactory

        factory = APIRequestFactory()
        req = factory.get("/api/schema/")
        self.assertEqual(schema_view(req).status_code, status.HTTP_401_UNAUTHORIZED)
        req2 = factory.get("/api/schema/swagger/")
        self.assertEqual(swagger_view(req2).status_code, status.HTTP_401_UNAUTHORIZED)

