from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.exceptions import ValidationError

from apps.catalog.models import Category, Product, ProductVariant
from apps.inventory.models import Inventory, InventoryTransaction
from apps.inventory.services import (
    release_stock_for_order,
    restock_settled_order,
    settle_stock_for_order,
    validate_and_reserve_stock,
)
from apps.orders.models import Order, OrderItem

User = get_user_model()


class InventoryServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="invuser",
            email="invuser@example.com",
            password="StrongPassword123!",
        )
        cls.category = Category.objects.create(name="Electronics")
        cls.product = Product.objects.create(
            name="Headphones",
            sku="HP-001",
            category=cls.category,
            mrp=Decimal("2000.00"),
            selling_price=Decimal("1500.00"),
        )
        cls.variant = ProductVariant.objects.create(
            product=cls.product,
            sku="HP-001-BLK",
            price=Decimal("1500.00"),
        )

    def setUp(self):
        self.inventory = Inventory.objects.create(
            variant=self.variant,
            quantity=10,
            reserved_quantity=0,
        )

    def _create_order(self, qty=3, order_number="ORD-TEST-1"):
        order = Order.objects.create(
            user=self.user,
            order_number=order_number,
            subtotal=Decimal("1500.00") * qty,
            total_amount=Decimal("1500.00") * qty,
            shipping_address={"city": "Pune"},
        )
        OrderItem.objects.create(
            order=order,
            variant=self.variant,
            product_name=self.product.name,
            sku=self.variant.sku,
            quantity=qty,
            unit_price=Decimal("1500.00"),
            total_price=Decimal("1500.00") * qty,
        )
        return order

    def test_successful_reservation_and_insufficient_stock(self):
        order1 = self._create_order(qty=4, order_number="ORD-RES-1")
        validate_and_reserve_stock(order1, [(self.variant, 4)], user=self.user)

        self.inventory.refresh_from_db()
        order1.refresh_from_db()
        self.assertEqual(self.inventory.reserved_quantity, 4)
        self.assertEqual(self.inventory.available_quantity, 6)
        self.assertEqual(order1.stock_status, Order.StockStatus.RESERVED)

        order2 = self._create_order(qty=7, order_number="ORD-RES-2")
        with self.assertRaises(ValidationError):
            validate_and_reserve_stock(order2, [(self.variant, 7)], user=self.user)

        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_quantity, 4)

    def test_settlement_and_duplicate_settlement_protection(self):
        order = self._create_order(qty=3, order_number="ORD-SET-1")
        validate_and_reserve_stock(order, [(self.variant, 3)], user=self.user)

        settle_stock_for_order(order, user=self.user)
        self.inventory.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 7)
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(order.stock_status, Order.StockStatus.SETTLED)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                reference="ORD-SET-1", transaction_type="sale"
            ).count(),
            1,
        )

        # Calling settle twice must not deduct again
        settle_stock_for_order(order, user=self.user)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 7)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                reference="ORD-SET-1", transaction_type="sale"
            ).count(),
            1,
        )

    def test_release_and_duplicate_release_protection(self):
        order = self._create_order(qty=4, order_number="ORD-REL-1")
        validate_and_reserve_stock(order, [(self.variant, 4)], user=self.user)

        release_stock_for_order(order, user=self.user)
        self.inventory.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 10)
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(order.stock_status, Order.StockStatus.RELEASED)

        # Second release must be a no-op
        release_stock_for_order(order, user=self.user)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.reserved_quantity, 0)
        self.assertEqual(
            InventoryTransaction.objects.filter(
                reference="ORD-REL-1", transaction_type="cancellation"
            ).count(),
            1,
        )

    def test_no_negative_stock_on_settlement(self):
        order = self._create_order(qty=3, order_number="ORD-NEG-1")
        validate_and_reserve_stock(order, [(self.variant, 3)], user=self.user)

        # Simulate corrupted physical quantity below reserved
        self.inventory.quantity = 1
        self.inventory.save(update_fields=["quantity"])

        with self.assertRaises(ValidationError):
            settle_stock_for_order(order, user=self.user)

        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 1)

    def test_restock_settled_order_is_idempotent(self):
        order = self._create_order(qty=2, order_number="ORD-RST-1")
        validate_and_reserve_stock(order, [(self.variant, 2)], user=self.user)
        settle_stock_for_order(order, user=self.user)

        restock_settled_order(order, user=self.user)
        self.inventory.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 10)
        self.assertEqual(order.stock_status, Order.StockStatus.RESTOCKED)

        # Calling restock twice must not add stock twice
        restock_settled_order(order, user=self.user)
        self.inventory.refresh_from_db()
        self.assertEqual(self.inventory.quantity, 10)
