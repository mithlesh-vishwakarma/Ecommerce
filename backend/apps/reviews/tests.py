from decimal import Decimal
from io import BytesIO
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from PIL import Image
from rest_framework import status
from rest_framework.test import APITestCase

from apps.catalog.models import Category, Product, ProductVariant
from apps.orders.models import Order, OrderItem
from apps.reviews.models import Review, ReviewImage

User = get_user_model()
TEMP_MEDIA_ROOT = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=TEMP_MEDIA_ROOT)
class Phase5ReviewsAndRatingsTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("create_roles")

        cls.superadmin = User.objects.create_superuser(
            username="rev_super",
            email="rev_super@example.com",
            password="StrongPassword123!",
        )
        cls.support = User.objects.create_user(
            username="rev_support",
            email="rev_support@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        cls.support.groups.add(Group.objects.get(name="Customer Support"))

        cls.product_mgr = User.objects.create_user(
            username="rev_prodmgr",
            email="rev_prodmgr@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        cls.product_mgr.groups.add(Group.objects.get(name="Product Manager"))

        cls.cust_a = User.objects.create_user(
            username="rev_custa",
            email="rev_custa@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )
        cls.cust_b = User.objects.create_user(
            username="rev_custb",
            email="rev_custb@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )

        cls.category = Category.objects.create(name="Cameras")
        cls.product = Product.objects.create(
            name="Mirrorless Camera",
            sku="CAM-001",
            category=cls.category,
            mrp=Decimal("60000.00"),
            selling_price=Decimal("55000.00"),
            is_active=True,
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product,
            sku="CAM-001-KIT",
            price=Decimal("55000.00"),
        )
        cls.other_product = Product.objects.create(
            name="Tripod",
            sku="TRP-001",
            category=cls.category,
            mrp=Decimal("3000.00"),
            selling_price=Decimal("2500.00"),
            is_active=True,
        )
        cls.other_variant = ProductVariant.objects.create(
            product=cls.other_product,
            sku="TRP-001-STD",
            price=Decimal("2500.00"),
        )
        cls.inactive_product = Product.objects.create(
            name="Discontinued Lens",
            sku="LNS-000",
            category=cls.category,
            mrp=Decimal("10000.00"),
            selling_price=Decimal("8000.00"),
            is_active=False,
        )

        # Orders for verified purchase tests
        cls.delivered_order_a = Order.objects.create(
            user=cls.cust_a,
            order_number="ORD-REV-DEL-A",
            status=Order.Status.DELIVERED,
            subtotal=Decimal("55000.00"),
            total_amount=Decimal("55000.00"),
            shipping_address={"city": "Mumbai"},
        )
        cls.delivered_item_a = OrderItem.objects.create(
            order=cls.delivered_order_a,
            variant=cls.variant,
            product_name=cls.product.name,
            sku=cls.variant.sku,
            quantity=1,
            unit_price=Decimal("55000.00"),
            total_price=Decimal("55000.00"),
        )

        cls.pending_order_b = Order.objects.create(
            user=cls.cust_b,
            order_number="ORD-REV-PEN-B",
            status=Order.Status.PENDING,
            subtotal=Decimal("55000.00"),
            total_amount=Decimal("55000.00"),
            shipping_address={"city": "Pune"},
        )
        cls.pending_item_b = OrderItem.objects.create(
            order=cls.pending_order_b,
            variant=cls.variant,
            product_name=cls.product.name,
            sku=cls.variant.sku,
            quantity=1,
            unit_price=Decimal("55000.00"),
            total_price=Decimal("55000.00"),
        )

        cls.cancelled_order_b = Order.objects.create(
            user=cls.cust_b,
            order_number="ORD-REV-CAN-B",
            status=Order.Status.CANCELLED,
            subtotal=Decimal("55000.00"),
            total_amount=Decimal("55000.00"),
            shipping_address={"city": "Pune"},
        )
        cls.cancelled_item_b = OrderItem.objects.create(
            order=cls.cancelled_order_b,
            variant=cls.variant,
            product_name=cls.product.name,
            sku=cls.variant.sku,
            quantity=1,
            unit_price=Decimal("55000.00"),
            total_price=Decimal("55000.00"),
        )

        cls.other_delivered_a = Order.objects.create(
            user=cls.cust_a,
            order_number="ORD-REV-OTH-A",
            status=Order.Status.DELIVERED,
            subtotal=Decimal("2500.00"),
            total_amount=Decimal("2500.00"),
            shipping_address={"city": "Mumbai"},
        )
        cls.other_delivered_item_a = OrderItem.objects.create(
            order=cls.other_delivered_a,
            variant=cls.other_variant,
            product_name=cls.other_product.name,
            sku=cls.other_variant.sku,
            quantity=1,
            unit_price=Decimal("2500.00"),
            total_price=Decimal("2500.00"),
        )

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TEMP_MEDIA_ROOT, ignore_errors=True)
        super().tearDownClass()

    @staticmethod
    def _make_image_file(fmt="JPEG", size=(100, 100), name="photo.jpg"):
        buf = BytesIO()
        Image.new("RGB", size, color="blue").save(buf, format=fmt)
        buf.seek(0)
        return SimpleUploadedFile(name, buf.read(), content_type=f"image/{fmt.lower()}")

    # --------------------------------------------------
    # 1. CUSTOMER REVIEWS & VERIFIED PURCHASE
    # --------------------------------------------------
    def test_unauthenticated_and_invalid_review_creation(self):
        # Unauthenticated
        res = self.client.post(
            "/api/reviews/",
            {"product": self.product.id, "rating": 5},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

        self.client.force_authenticate(user=self.cust_a)
        # Invalid ratings
        for bad_rating in [0, 6]:
            res = self.client.post(
                "/api/reviews/",
                {"product": self.product.id, "rating": bad_rating},
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Inactive product
        res = self.client.post(
            "/api/reviews/",
            {"product": self.inactive_product.id, "rating": 5},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_verified_purchase_validation_and_fake_flag_ignored(self):
        # Pending / cancelled / another customer's / wrong product order_item_id rejected
        self.client.force_authenticate(user=self.cust_b)
        for bad_item_id in [
            self.pending_item_b.id,
            self.cancelled_item_b.id,
            self.delivered_item_a.id,
        ]:
            res = self.client.post(
                "/api/reviews/",
                {
                    "product": self.product.id,
                    "rating": 5,
                    "order_item_id": bad_item_id,
                    "is_verified_purchase": True,
                    "is_approved": True,
                },
                format="json",
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Without delivered order, cust_b cannot spoof is_verified_purchase or is_approved
        res = self.client.post(
            "/api/reviews/",
            {
                "product": self.product.id,
                "rating": 4,
                "title": "Nice",
                "is_verified_purchase": True,
                "is_approved": True,
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertFalse(res.data["is_verified_purchase"])
        self.assertFalse(res.data["is_approved"])
        self.assertEqual(res.data["moderation_status"], Review.ModerationStatus.PENDING)

        # Wrong product order_item_id for cust_a rejected
        self.client.force_authenticate(user=self.cust_a)
        res = self.client.post(
            "/api/reviews/",
            {
                "product": self.product.id,
                "rating": 5,
                "order_item_id": self.other_delivered_item_a.id,
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid delivered order for cust_a auto-verifies & prevents duplicate
        res = self.client.post(
            "/api/reviews/",
            {"product": self.product.id, "rating": 5, "title": "Great camera"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["is_verified_purchase"])
        self.assertEqual(res.data["order_item"], self.delivered_item_a.id)

        # Duplicate review for same product rejected
        res2 = self.client.post(
            "/api/reviews/",
            {"product": self.product.id, "rating": 3},
            format="json",
        )
        self.assertEqual(res2.status_code, status.HTTP_400_BAD_REQUEST)

    # --------------------------------------------------
    # 2. OWNERSHIP, RE-MODERATION & MODERATOR RBAC
    # --------------------------------------------------
    def test_moderation_visibility_rbac_and_edit_resets_approval(self):
        self.client.force_authenticate(user=self.cust_a)
        res = self.client.post(
            "/api/reviews/",
            {"product": self.product.id, "rating": 5, "title": "Awesome"},
            format="json",
        )
        review_id = res.data["id"]

        # Pending review hidden from public product listing & other users
        res = self.client.get(f"/api/reviews/products/{self.product.id}/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data["results"]), 0)
        self.assertEqual(res.data["rating_summary"]["total_reviews"], 0)

        self.client.force_authenticate(user=self.cust_b)
        self.assertEqual(
            self.client.get(f"/api/reviews/{review_id}/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        # Cust B cannot edit/delete Cust A's review
        self.assertEqual(
            self.client.patch(
                f"/api/reviews/{review_id}/", {"rating": 1}, format="json"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        ) if False else self.assertEqual(
            self.client.patch(
                f"/api/reviews/{review_id}/", {"rating": 1}, format="json"
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.delete(f"/api/reviews/{review_id}/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Customer & Product Manager cannot moderate
        self.assertEqual(
            self.client.post(f"/api/reviews/{review_id}/approve/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.client.force_authenticate(user=self.product_mgr)
        self.assertEqual(
            self.client.get("/api/reviews/moderation/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.post(f"/api/reviews/{review_id}/approve/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Customer Support can list moderation queue and approve
        self.client.force_authenticate(user=self.support)
        res = self.client.get("/api/reviews/moderation/?status=pending")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data["results"]), 1)

        res = self.client.post(
            f"/api/reviews/{review_id}/approve/",
            {"note": "Looks good"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data["review"]["is_approved"])
        self.assertEqual(res.data["review"]["moderated_by"], self.support.id)
        self.assertIsNotNone(res.data["review"]["moderated_at"])

        # Now visible in public listing & catalog product annotation
        res = self.client.get(f"/api/reviews/products/{self.product.id}/")
        self.assertEqual(len(res.data["results"]), 1)
        self.assertEqual(res.data["rating_summary"]["average_rating"], 5.0)
        self.assertEqual(res.data["rating_summary"]["verified_purchase_count"], 1)

        prod_res = self.client.get(f"/api/catalog/products/{self.product.id}/")
        self.assertEqual(prod_res.data["average_rating"], 5.0)
        self.assertEqual(prod_res.data["review_count"], 1)

        # Cust A edits review -> product immutable & moderation resets to pending!
        self.client.force_authenticate(user=self.cust_a)
        res = self.client.patch(
            f"/api/reviews/{review_id}/",
            {"rating": 3, "title": "Edited", "product": self.other_product.id},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["product"], self.product.id)
        self.assertFalse(res.data["is_approved"])
        self.assertEqual(res.data["moderation_status"], Review.ModerationStatus.PENDING)

        # Public listing drops back to 0 until re-approved
        res = self.client.get(f"/api/reviews/products/{self.product.id}/")
        self.assertEqual(res.data["rating_summary"]["total_reviews"], 0)

        # Support rejects review -> remains hidden
        self.client.force_authenticate(user=self.support)
        res = self.client.post(
            f"/api/reviews/{review_id}/reject/",
            {"note": "Spam"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            res.data["review"]["moderation_status"], Review.ModerationStatus.REJECTED
        )
        res = self.client.get(f"/api/reviews/products/{self.product.id}/")
        self.assertEqual(res.data["rating_summary"]["total_reviews"], 0)

    # --------------------------------------------------
    # 3. RATING DISTRIBUTION & DELETION
    # --------------------------------------------------
    def test_rating_distribution_and_deletion_updates_summary(self):
        self.client.force_authenticate(user=self.cust_a)
        r1 = self.client.post(
            "/api/reviews/", {"product": self.product.id, "rating": 5}, format="json"
        ).data["id"]

        self.client.force_authenticate(user=self.cust_b)
        r2 = self.client.post(
            "/api/reviews/", {"product": self.product.id, "rating": 3}, format="json"
        ).data["id"]

        self.client.force_authenticate(user=self.support)
        self.client.post(f"/api/reviews/{r1}/approve/")
        self.client.post(f"/api/reviews/{r2}/approve/")

        res = self.client.get(f"/api/reviews/products/{self.product.id}/")
        summary = res.data["rating_summary"]
        self.assertEqual(summary["average_rating"], 4.0)
        self.assertEqual(summary["total_reviews"], 2)
        self.assertEqual(summary["verified_purchase_count"], 1)
        self.assertEqual(summary["distribution"], {"1": 0, "2": 0, "3": 1, "4": 0, "5": 1})

        # Cust B deletes their review -> average becomes 5.0
        self.client.force_authenticate(user=self.cust_b)
        res = self.client.delete(f"/api/reviews/{r2}/")
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)

        res = self.client.get(f"/api/reviews/products/{self.product.id}/")
        self.assertEqual(res.data["rating_summary"]["average_rating"], 5.0)
        self.assertEqual(res.data["rating_summary"]["total_reviews"], 1)

    # --------------------------------------------------
    # 4. IMAGE SECURITY & OWNERSHIP
    # --------------------------------------------------
    def test_review_image_security_and_ownership(self):
        self.client.force_authenticate(user=self.cust_a)
        review_id = self.client.post(
            "/api/reviews/", {"product": self.product.id, "rating": 5}, format="json"
        ).data["id"]

        # Valid PNG upload succeeds
        valid_img = self._make_image_file(fmt="PNG", size=(200, 200), name="ok.png")
        res = self.client.post(
            f"/api/reviews/{review_id}/images/",
            {"image": valid_img},
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        image_id = res.data["id"]

        # Disguised SVG / non-image rejected
        svg_file = SimpleUploadedFile(
            "evil.jpg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            content_type="image/jpeg",
        )
        res = self.client.post(
            f"/api/reviews/{review_id}/images/",
            {"image": svg_file},
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Oversized file (>5 MB) rejected
        big_file = SimpleUploadedFile(
            "big.jpg", b"0" * (5 * 1024 * 1024 + 1), content_type="image/jpeg"
        )
        res = self.client.post(
            f"/api/reviews/{review_id}/images/",
            {"image": big_file},
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Cust B cannot upload to or delete Cust A's review image
        self.client.force_authenticate(user=self.cust_b)
        other_img = self._make_image_file(fmt="JPEG", size=(100, 100), name="b.jpg")
        self.assertEqual(
            self.client.post(
                f"/api/reviews/{review_id}/images/",
                {"image": other_img},
                format="multipart",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/reviews/{review_id}/images/{image_id}/"
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Cust A deletes their own image
        self.client.force_authenticate(user=self.cust_a)
        res = self.client.delete(f"/api/reviews/{review_id}/images/{image_id}/")
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(ReviewImage.objects.filter(id=image_id).exists())
