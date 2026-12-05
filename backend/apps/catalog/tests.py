from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from rest_framework import status
from rest_framework.test import APITestCase

from apps.catalog.models import (
    Attribute,
    AttributeValue,
    Brand,
    Category,
    Product,
    ProductVariant,
)
from apps.inventory.models import Inventory
from apps.reviews.models import Review

User = get_user_model()


class Phase6CatalogSearchFilterSortTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("create_roles")

        cls.customer = User.objects.create_user(
            username="cat_cust",
            email="cat_cust@example.com",
            password="StrongPassword123!",
            is_customer=True,
        )
        cls.product_mgr = User.objects.create_user(
            username="cat_mgr",
            email="cat_mgr@example.com",
            password="StrongPassword123!",
            is_customer=False,
            is_staff=True,
        )
        cls.product_mgr.groups.add(Group.objects.get(name="Product Manager"))

        cls.cat_shirts = Category.objects.create(name="Shirts", slug="shirts")
        cls.cat_shoes = Category.objects.create(name="Shoes", slug="shoes")
        cls.brand_nike = Brand.objects.create(name="Nike", slug="nike")
        cls.brand_puma = Brand.objects.create(name="Puma", slug="puma")

        cls.attr_color = Attribute.objects.create(name="Color", slug="color")
        cls.attr_size = Attribute.objects.create(name="Size", slug="size")
        cls.val_black = AttributeValue.objects.create(
            attribute=cls.attr_color, value="Black", slug="black"
        )
        cls.val_white = AttributeValue.objects.create(
            attribute=cls.attr_color, value="White", slug="white"
        )
        cls.val_m = AttributeValue.objects.create(
            attribute=cls.attr_size, value="M", slug="m"
        )
        cls.val_l = AttributeValue.objects.create(
            attribute=cls.attr_size, value="L", slug="l"
        )

        # Product 1: Multi-variant Shirt (effective price 450.00 via variant, in stock, rated 5.0)
        cls.p1 = Product.objects.create(
            name="Classic Cotton Shirt",
            sku="SHIRT-001",
            category=cls.cat_shirts,
            brand=cls.brand_nike,
            description="Breathable summer shirt",
            mrp=Decimal("800.00"),
            selling_price=Decimal("600.00"),
            is_active=True,
        )
        cls.p1_v1 = ProductVariant.objects.create(
            product=cls.p1, sku="SHIRT-001-BLK-M", price=Decimal("450.00")
        )
        cls.p1_v1.attributes.set([cls.val_black, cls.val_m])
        Inventory.objects.create(variant=cls.p1_v1, quantity=10, reserved_quantity=2)

        cls.p1_v2 = ProductVariant.objects.create(
            product=cls.p1, sku="SHIRT-001-WHT-L", price=Decimal("550.00")
        )
        cls.p1_v2.attributes.set([cls.val_white, cls.val_l])
        Inventory.objects.create(variant=cls.p1_v2, quantity=5, reserved_quantity=0)

        Review.objects.create(
            product=cls.p1,
            user=cls.customer,
            rating=5,
            is_approved=True,
            moderation_status=Review.ModerationStatus.APPROVED,
        )

        # Product 2: Running Shoes (selling_price 1200.00, no inventory record -> out of stock)
        cls.p2 = Product.objects.create(
            name="Velocity Running Shoes",
            sku="SHOE-002",
            category=cls.cat_shoes,
            brand=cls.brand_puma,
            description="Lightweight marathon footwear",
            mrp=Decimal("1500.00"),
            selling_price=Decimal("1200.00"),
            is_active=True,
        )
        cls.p2_v1 = ProductVariant.objects.create(
            product=cls.p2, sku="SHOE-002-WHT-L", price=None
        )
        cls.p2_v1.attributes.set([cls.val_white, cls.val_l])

        # Product 3: Inactive product (hidden from public)
        cls.p3_inactive = Product.objects.create(
            name="Hidden Draft Shirt",
            sku="SHIRT-999",
            category=cls.cat_shirts,
            brand=cls.brand_nike,
            mrp=Decimal("500.00"),
            selling_price=Decimal("300.00"),
            is_active=False,
        )

    def test_public_vs_staff_visibility(self):
        # Public only sees active products (2)
        res = self.client.get("/api/catalog/products/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 2)

        # Public cannot retrieve inactive product directly
        res = self.client.get(f"/api/catalog/products/{self.p3_inactive.id}/")
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

        # Product Manager sees all 3 and can filter ?is_active=false
        self.client.force_authenticate(user=self.product_mgr)
        res = self.client.get("/api/catalog/products/?is_active=false")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["id"], self.p3_inactive.id)

    def test_search_across_fields_and_no_duplicates(self):
        # Name, description, brand, category, variant SKU (case-insensitive)
        for query in ["cotton", "BREATHABLE", "nike", "shirts", "shirt-001-wht-l"]:
            res = self.client.get(f"/api/catalog/products/?search={query}")
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            self.assertEqual(res.data["count"], 1, f"Failed for search={query}")
            self.assertEqual(res.data["results"][0]["id"], self.p1.id)

        # Inactive product excluded from search
        res = self.client.get("/api/catalog/products/?search=Hidden")
        self.assertEqual(res.data["count"], 0)

    def test_filters_category_brand_price_color_size_availability(self):
        # Category + Brand
        res = self.client.get("/api/catalog/products/?category=shirts&brand=nike")
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["id"], self.p1.id)

        # Price range using effective_price (p1=450.00, p2=1200.00)
        res = self.client.get("/api/catalog/products/?min_price=400&max_price=500")
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["id"], self.p1.id)

        # Color & Size
        res = self.client.get("/api/catalog/products/?color=black&size=M")
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["id"], self.p1.id)

        # Availability (p1 in stock, p2 missing inventory -> out of stock)
        res = self.client.get("/api/catalog/products/?in_stock=true")
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["id"], self.p1.id)

        res = self.client.get("/api/catalog/products/?in_stock=false")
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(res.data["results"][0]["id"], self.p2.id)

    def test_sorting_and_pagination(self):
        # Price ascending (450 then 1200)
        res = self.client.get("/api/catalog/products/?ordering=price_asc")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual([r["id"] for r in res.data["results"]], [self.p1.id, self.p2.id])

        # Price descending (1200 then 450)
        res = self.client.get("/api/catalog/products/?ordering=price_desc")
        self.assertEqual([r["id"] for r in res.data["results"]], [self.p2.id, self.p1.id])

        # Rating descending (p1 has 5.0, p2 has no reviews -> Nulls last/0)
        res = self.client.get("/api/catalog/products/?ordering=rating")
        self.assertEqual(res.data["results"][0]["id"], self.p1.id)

        # Invalid ordering rejected
        res = self.client.get("/api/catalog/products/?ordering=user__password")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Stable pagination with page_size=1
        p1_page = self.client.get("/api/catalog/products/?ordering=price_asc&page=1&page_size=1")
        p2_page = self.client.get("/api/catalog/products/?ordering=price_asc&page=2&page_size=1")
        self.assertEqual(len(p1_page.data["results"]), 1)
        self.assertEqual(len(p2_page.data["results"]), 1)
        self.assertNotEqual(
            p1_page.data["results"][0]["id"],
            p2_page.data["results"][0]["id"],
        )
