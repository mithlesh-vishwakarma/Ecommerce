from decimal import Decimal, InvalidOperation

from django.db.models import Case, DecimalField, F, Min, Q, When
from django.db.models.functions import Coalesce
from rest_framework.exceptions import ValidationError


ALLOWED_PRODUCT_ORDERING = {
    "newest": ("-created_at", "-id"),
    "oldest": ("created_at", "id"),
    "price_asc": ("effective_price", "id"),
    "price_desc": ("-effective_price", "-id"),
    "rating": ("-average_rating", "-review_count", "-id"),
}


def _parse_decimal(value, param_name):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({param_name: f"Invalid decimal value for '{param_name}'."})


def _parse_bool(value):
    val = str(value).strip().lower()
    if val in {"true", "1", "yes"}:
        return True
    if val in {"false", "0", "no"}:
        return False
    return None


def apply_product_filters(queryset, params, is_catalog_staff=False):
    """
    Applies public/staff visibility, search, category, brand, price, color,
    size, availability filters, and whitelisted sorting to a Product queryset.
    """
    # 1. Visibility
    if not is_catalog_staff:
        queryset = queryset.filter(is_active=True)
    elif "is_active" in params:
        is_active = _parse_bool(params.get("is_active"))
        if is_active is not None:
            queryset = queryset.filter(is_active=is_active)

    # 2. Consistent effective price across product + active variants
    queryset = queryset.annotate(
        effective_price=Coalesce(
            Min(
                Case(
                    When(
                        variants__is_active=True,
                        then=Coalesce("variants__price", "selling_price"),
                    ),
                    output_field=DecimalField(max_digits=10, decimal_places=2),
                )
            ),
            F("selling_price"),
            output_field=DecimalField(max_digits=10, decimal_places=2),
        )
    )

    # 3. Search
    search = (params.get("search") or "").strip()
    if search:
        queryset = queryset.filter(
            Q(name__icontains=search)
            | Q(short_description__icontains=search)
            | Q(description__icontains=search)
            | Q(sku__icontains=search)
            | Q(brand__name__icontains=search)
            | Q(category__name__icontains=search)
            | Q(variants__sku__icontains=search, variants__is_active=True)
        )

    # 4. Category filter (ID or slug, comma-separated)
    category_param = (params.get("category") or "").strip()
    if category_param:
        tokens = [t.strip() for t in category_param.split(",") if t.strip()]
        cat_q = Q()
        for tok in tokens:
            if tok.isdigit():
                cat_q |= Q(category_id=int(tok))
            else:
                cat_q |= Q(category__slug__iexact=tok)
        queryset = queryset.filter(cat_q)

    # 5. Brand filter (ID or slug, comma-separated)
    brand_param = (params.get("brand") or "").strip()
    if brand_param:
        tokens = [t.strip() for t in brand_param.split(",") if t.strip()]
        brand_q = Q()
        for tok in tokens:
            if tok.isdigit():
                brand_q |= Q(brand_id=int(tok))
            else:
                brand_q |= Q(brand__slug__iexact=tok)
        queryset = queryset.filter(brand_q)

    # 6. Price range filter (using effective_price)
    min_price = params.get("min_price")
    if min_price not in (None, ""):
        queryset = queryset.filter(
            effective_price__gte=_parse_decimal(min_price, "min_price")
        )

    max_price = params.get("max_price")
    if max_price not in (None, ""):
        queryset = queryset.filter(
            effective_price__lte=_parse_decimal(max_price, "max_price")
        )

    # 7. Attribute filters (color, size) on active variants
    color = (params.get("color") or "").strip()
    if color:
        queryset = queryset.filter(
            variants__is_active=True,
            variants__attributes__attribute__slug__iexact="color",
        ).filter(
            Q(variants__attributes__value__iexact=color)
            | Q(variants__attributes__slug__iexact=color)
        )

    size = (params.get("size") or "").strip()
    if size:
        queryset = queryset.filter(
            variants__is_active=True,
            variants__attributes__attribute__slug__iexact="size",
        ).filter(
            Q(variants__attributes__value__iexact=size)
            | Q(variants__attributes__slug__iexact=size)
        )

    # 8. Inventory-derived availability filter
    in_stock_param = params.get("in_stock")
    if in_stock_param is None:
        in_stock_param = params.get("available")
    if in_stock_param not in (None, ""):
        in_stock = _parse_bool(in_stock_param)
        in_stock_q = Q(
            variants__is_active=True,
            variants__inventory__quantity__gt=F("variants__inventory__reserved_quantity"),
        )
        if in_stock is True:
            queryset = queryset.filter(in_stock_q)
        elif in_stock is False:
            queryset = queryset.exclude(in_stock_q)

    # 9. Whitelisted sorting with stable secondary ordering
    ordering_param = (params.get("ordering") or "newest").strip()
    if ordering_param not in ALLOWED_PRODUCT_ORDERING:
        raise ValidationError(
            {
                "ordering": (
                    f"Invalid ordering '{ordering_param}'. "
                    f"Allowed values: {', '.join(ALLOWED_PRODUCT_ORDERING.keys())}."
                )
            }
        )

    order_fields = ALLOWED_PRODUCT_ORDERING[ordering_param]
    return queryset.distinct().order_by(*order_fields)
