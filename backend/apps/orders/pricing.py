from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from rest_framework.exceptions import ValidationError


TWO_PLACES = Decimal("0.01")
REQUIRED_ADDRESS_FIELDS = (
    "full_name",
    "phone",
    "address_line_1",
    "city",
    "state",
    "postal_code",
    "country",
)


def quantize_money(amount):
    return Decimal(amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def validate_shipping_address(shipping_address):
    """
    Validates that the shipping address snapshot matches the Address structure
    and contains all required non-empty fields.
    """
    if not isinstance(shipping_address, dict):
        raise ValidationError({"shipping_address": "Invalid shipping address format."})

    missing = [
        field
        for field in REQUIRED_ADDRESS_FIELDS
        if not str(shipping_address.get(field) or "").strip()
    ]
    if missing:
        raise ValidationError(
            {
                "shipping_address": (
                    f"Missing required shipping address fields: {', '.join(missing)}."
                )
            }
        )


def calculate_shipping_amount(eligible_subtotal, shipping_address):
    """
    Calculates shipping fee from configured settings.
    Free shipping is disabled unless FREE_SHIPPING_THRESHOLD is explicitly configured.
    """
    validate_shipping_address(shipping_address)

    flat_fee = quantize_money(
        max(Decimal("0.00"), Decimal(getattr(settings, "SHIPPING_FLAT_FEE", "0.00")))
    )
    threshold = getattr(settings, "FREE_SHIPPING_THRESHOLD", None)
    if threshold is not None:
        threshold_val = quantize_money(Decimal(threshold))
        if quantize_money(eligible_subtotal) >= threshold_val:
            return Decimal("0.00")

    return flat_fee


def calculate_tax_amount(validated_items, subtotal, discount_amount):
    """
    Calculates item-level tax on discount-adjusted amounts using Decimal arithmetic.
    Supports both tax-exclusive and tax-inclusive modes and builds an immutable snapshot.
    """
    subtotal = quantize_money(subtotal)
    discount_amount = quantize_money(min(max(Decimal("0.00"), discount_amount), subtotal))

    default_rate = Decimal(getattr(settings, "DEFAULT_TAX_RATE", "0.00"))
    if default_rate < Decimal("0.00") or default_rate > Decimal("100.00"):
        raise ValidationError("DEFAULT_TAX_RATE must be between 0 and 100.")

    tax_inclusive = bool(getattr(settings, "TAX_INCLUSIVE_PRICING", False))

    # Allocate discount proportionally across items; remainder goes to last item
    allocated_discounts = []
    remaining_discount = discount_amount
    item_count = len(validated_items)

    for idx, item in enumerate(validated_items):
        line_total = quantize_money(item["total_price"])
        if discount_amount == Decimal("0.00") or subtotal == Decimal("0.00"):
            alloc = Decimal("0.00")
        elif idx == item_count - 1:
            alloc = min(remaining_discount, line_total)
        else:
            alloc = quantize_money((discount_amount * line_total) / subtotal)
            alloc = min(alloc, remaining_discount, line_total)
            remaining_discount -= alloc
        allocated_discounts.append(alloc)

    total_tax = Decimal("0.00")
    total_taxable = Decimal("0.00")
    item_snapshots = []

    for item, alloc_discount in zip(validated_items, allocated_discounts):
        product = item["product"]
        line_total = quantize_money(item["total_price"])
        discounted_line = max(Decimal("0.00"), quantize_money(line_total - alloc_discount))

        rate = (
            Decimal(product.tax_rate)
            if product.tax_rate is not None
            else default_rate
        )
        if rate < Decimal("0.00") or rate > Decimal("100.00"):
            raise ValidationError(
                f"Invalid tax rate ({rate}%) for product {product.sku}."
            )

        if tax_inclusive:
            divisor = Decimal("1.00") + (rate / Decimal("100.00"))
            net_taxable = quantize_money(discounted_line / divisor)
            item_tax = max(Decimal("0.00"), quantize_money(discounted_line - net_taxable))
        else:
            net_taxable = discounted_line
            item_tax = quantize_money((net_taxable * rate) / Decimal("100.00"))

        total_tax += item_tax
        total_taxable += net_taxable
        item_snapshots.append({
            "sku": item["variant"].sku,
            "tax_rate": str(quantize_money(rate)),
            "gross_amount": str(line_total),
            "allocated_discount": str(alloc_discount),
            "taxable_value": str(net_taxable),
            "tax_amount": str(item_tax),
        })

    total_tax = quantize_money(total_tax)
    total_taxable = quantize_money(total_taxable)

    tax_details = {
        "tax_inclusive": tax_inclusive,
        "default_tax_rate": str(quantize_money(default_rate)),
        "total_taxable_value": str(total_taxable),
        "total_tax_amount": str(total_tax),
        "items": item_snapshots,
    }
    return total_tax, tax_details


def calculate_checkout_totals(validated_items, subtotal, discount_amount, shipping_address):
    """
    Centralized checkout calculation:
    Subtotal - Discount + Shipping + Tax (when exclusive) = Final Order Total.
    """
    subtotal = quantize_money(subtotal)
    discount_amount = quantize_money(min(max(Decimal("0.00"), discount_amount), subtotal))
    eligible_subtotal = max(Decimal("0.00"), quantize_money(subtotal - discount_amount))

    shipping_amount = calculate_shipping_amount(eligible_subtotal, shipping_address)
    tax_amount, tax_details = calculate_tax_amount(
        validated_items=validated_items,
        subtotal=subtotal,
        discount_amount=discount_amount,
    )

    if tax_details["tax_inclusive"]:
        total_amount = max(
            Decimal("0.00"),
            quantize_money(eligible_subtotal + shipping_amount),
        )
    else:
        total_amount = max(
            Decimal("0.00"),
            quantize_money(eligible_subtotal + shipping_amount + tax_amount),
        )

    return {
        "subtotal": subtotal,
        "discount_amount": discount_amount,
        "shipping_amount": shipping_amount,
        "tax_amount": tax_amount,
        "tax_details": tax_details,
        "total_amount": total_amount,
    }
