from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.inventory.models import Inventory, InventoryTransaction
from apps.orders.models import Order


def _lock_inventories(variant_ids):
    """
    Locks Inventory rows in deterministic variant_id order to prevent deadlocks.
    """
    sorted_ids = sorted(set(variant_ids))
    return {
        inv.variant_id: inv
        for inv in Inventory.objects.select_for_update()
        .filter(variant_id__in=sorted_ids)
        .order_by("variant_id")
    }


@transaction.atomic
def validate_and_reserve_stock(order, items_with_qty, user=None):
    """
    Validates product/variant activity and available stock, then reserves stock
    for the given order inside a single transaction.

    items_with_qty: iterable of (variant, quantity) tuples.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.stock_status != Order.StockStatus.NONE:
        return order

    variant_ids = [variant.id for variant, _ in items_with_qty]
    inventories = _lock_inventories(variant_ids)

    for variant, qty in items_with_qty:
        if qty <= 0:
            raise ValidationError("Quantity must be greater than zero.")
        if not variant.product.is_active or not variant.is_active:
            raise ValidationError(
                f"Variant {variant.sku} is no longer available."
            )

        inventory = inventories.get(variant.id)
        if inventory is None:
            raise ValidationError(
                f"No inventory found for {variant.sku}."
            )

        available = inventory.quantity - inventory.reserved_quantity
        if qty > available:
            raise ValidationError(
                f"Only {max(available, 0)} units available for {variant.sku}."
            )

    for variant, qty in items_with_qty:
        inventory = inventories[variant.id]
        inventory.reserved_quantity += qty
        inventory.save(update_fields=["reserved_quantity", "updated_at"])

    order.stock_status = Order.StockStatus.RESERVED
    order.save(update_fields=["stock_status", "updated_at"])
    return order


@transaction.atomic
def settle_stock_for_order(order, user=None, reference="", note=""):
    """
    Deducts physical stock and releases reserved stock for an order.
    Idempotent: if stock is already settled, does nothing.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)

    if order.stock_status == Order.StockStatus.SETTLED:
        return order

    if order.stock_status != Order.StockStatus.RESERVED:
        raise ValidationError(
            f"Cannot settle stock for order {order.order_number} "
            f"with stock_status '{order.stock_status}'."
        )

    order_items = list(order.items.select_related("variant").all())
    inventories = _lock_inventories([item.variant_id for item in order_items])

    for item in order_items:
        inventory = inventories.get(item.variant_id)
        if inventory is None:
            raise ValidationError(
                f"No inventory found for {item.sku}."
            )
        if inventory.quantity < item.quantity:
            raise ValidationError(
                f"Insufficient physical stock to settle {item.sku}."
            )
        if inventory.reserved_quantity < item.quantity:
            raise ValidationError(
                f"Insufficient reserved stock to settle {item.sku}."
            )

    for item in order_items:
        inventory = inventories[item.variant_id]
        inventory.quantity -= item.quantity
        inventory.reserved_quantity -= item.quantity
        inventory.save(
            update_fields=["quantity", "reserved_quantity", "updated_at"]
        )

        InventoryTransaction.objects.create(
            variant=item.variant,
            transaction_type="sale",
            quantity=-item.quantity,
            reference=reference or order.order_number,
            note=note or f"Stock settled for order {order.order_number}.",
            created_by=user,
        )

    order.stock_status = Order.StockStatus.SETTLED
    order.save(update_fields=["stock_status", "updated_at"])
    return order


@transaction.atomic
def release_stock_for_order(
    order,
    user=None,
    transaction_type="cancellation",
    reference="",
    note="",
):
    """
    Releases reserved stock back to available inventory for an un-settled order.
    Idempotent: only acts when order.stock_status == RESERVED.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)

    if order.stock_status != Order.StockStatus.RESERVED:
        return order

    order_items = list(order.items.select_related("variant").all())
    inventories = _lock_inventories([item.variant_id for item in order_items])

    for item in order_items:
        inventory = inventories.get(item.variant_id)
        if inventory is None:
            continue

        release_qty = min(inventory.reserved_quantity, item.quantity)
        if release_qty > 0:
            inventory.reserved_quantity -= release_qty
            inventory.save(update_fields=["reserved_quantity", "updated_at"])

            InventoryTransaction.objects.create(
                variant=item.variant,
                transaction_type=transaction_type,
                quantity=release_qty,
                reference=reference or order.order_number,
                note=note or f"Reserved stock released for order {order.order_number}.",
                created_by=user,
            )

    order.stock_status = Order.StockStatus.RELEASED
    order.save(update_fields=["stock_status", "updated_at"])
    return order


@transaction.atomic
def restock_settled_order(
    order,
    user=None,
    transaction_type="return",
    reference="",
    note="",
):
    """
    Restores physical stock for an order whose stock was already settled
    (e.g. paid order cancellation or returned order).
    Idempotent: only acts when order.stock_status == SETTLED.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)

    if order.stock_status != Order.StockStatus.SETTLED:
        return order

    order_items = list(order.items.select_related("variant").all())
    inventories = _lock_inventories([item.variant_id for item in order_items])

    for item in order_items:
        inventory = inventories.get(item.variant_id)
        if inventory is None:
            continue

        inventory.quantity += item.quantity
        inventory.save(update_fields=["quantity", "updated_at"])

        InventoryTransaction.objects.create(
            variant=item.variant,
            transaction_type=transaction_type,
            quantity=item.quantity,
            reference=reference or order.order_number,
            note=note or f"Stock restored for order {order.order_number}.",
            created_by=user,
        )

    order.stock_status = Order.StockStatus.RESTOCKED
    order.save(update_fields=["stock_status", "updated_at"])
    return order
