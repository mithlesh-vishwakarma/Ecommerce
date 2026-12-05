from django.db.models import Avg, Count, Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import viewsets
from rest_framework.permissions import AllowAny
from .filters import apply_product_filters
from .models import *
from .serializers import *

from apps.accounts.permissions import HasModelPermission


# ==========================================
# CATEGORY VIEWSET
# ==========================================
class CategoryViewSet(viewsets.ModelViewSet):
    """
    ViewSet for listing, creating, updating, and deleting product categories.
    Allows public read access while restricting write permissions to staff/admins.
    """
    queryset = Category.objects.all()
    serializer_class = CategorySerializer

    def get_permissions(self):
        # Anyone can view categories (list and retrieve actions)
        if self.action in ["list", "retrieve"]:
            return [AllowAny()]

        # Creating, updating, or deleting requires appropriate Django permissions
        return [HasModelPermission()]


# ==========================================
# BRAND VIEWSET
# ==========================================
class BrandViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing product brands (e.g. Nike, Apple).
    Allows public access for viewing and permission-restricted access for modifications.
    """
    queryset = Brand.objects.order_by("name", "id")
    serializer_class = BrandSerializer

    def get_permissions(self):
        # Public access for viewing brands
        if self.action in ["list", "retrieve"]:
            return [AllowAny()]

        # Create/update/delete require appropriate Django model permissions
        return [HasModelPermission()]


# ==========================================
# ATTRIBUTE VIEWSET
# ==========================================
class AttributeViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing product attributes (e.g. Color, Size, Storage Capacity).
    """
    queryset = Attribute.objects.order_by("name", "id")
    serializer_class = AttributeSerializer

    def get_permissions(self):
        # Anyone can view attributes
        if self.action in ["list", "retrieve"]:
            return [AllowAny()]

        # Create / update / delete requires appropriate Django model permissions
        return [HasModelPermission()]


# ==========================================
# ATTRIBUTE VALUE VIEWSET
# ==========================================
class AttributeValueViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing specific attribute values (e.g. Red, Blue, XL).
    Optimizes queries by selecting related attribute.
    """
    queryset = AttributeValue.objects.select_related("attribute").order_by("attribute_id", "value", "id")
    serializer_class = AttributeValueSerializer

    def get_permissions(self):
        # Anyone can view attribute values
        if self.action in ["list", "retrieve"]:
            return [AllowAny()]

        # Create / update / delete requires appropriate Django model permissions
        return [HasModelPermission()]


# ==========================================
# PRODUCT VIEWSET
# ==========================================
class ProductViewSet(viewsets.ModelViewSet):
    """
    Main ViewSet for product catalog listing and management.
    Uses select_related and prefetch_related to optimize DB queries for category, brand, images, and variants.
    """
    queryset = Product.objects.select_related(
        "category",
        "brand",
    ).prefetch_related(
        "images",
        "variants",
    ).annotate(
        average_rating=Avg(
            "reviews__rating",
            filter=Q(
                reviews__is_approved=True,
                reviews__moderation_status="approved",
            ),
        ),
        review_count=Count(
            "reviews",
            filter=Q(
                reviews__is_approved=True,
                reviews__moderation_status="approved",
            ),
            distinct=True,
        ),
    ).all()

    serializer_class = ProductSerializer

    def _is_catalog_staff(self):
        user = getattr(self.request, "user", None)
        return bool(
            user
            and user.is_authenticated
            and (user.is_superuser or user.has_perm("catalog.change_product"))
        )

    def get_queryset(self):
        qs = self.queryset
        if self.action == "list":
            return apply_product_filters(
                qs,
                self.request.query_params,
                is_catalog_staff=self._is_catalog_staff(),
            )
        if not self._is_catalog_staff():
            qs = qs.filter(is_active=True)
        return qs

    @extend_schema(
        parameters=[
            OpenApiParameter("search", OpenApiTypes.STR, description="Search name, description, SKU, brand, category."),
            OpenApiParameter("category", OpenApiTypes.STR, description="Category ID or slug (comma-separated)."),
            OpenApiParameter("brand", OpenApiTypes.STR, description="Brand ID or slug (comma-separated)."),
            OpenApiParameter("min_price", OpenApiTypes.NUMBER, description="Minimum effective price."),
            OpenApiParameter("max_price", OpenApiTypes.NUMBER, description="Maximum effective price."),
            OpenApiParameter("color", OpenApiTypes.STR, description="Variant color attribute value/slug."),
            OpenApiParameter("size", OpenApiTypes.STR, description="Variant size attribute value/slug."),
            OpenApiParameter("in_stock", OpenApiTypes.BOOL, description="Filter by inventory availability."),
            OpenApiParameter(
                "ordering",
                OpenApiTypes.STR,
                description="Sort order: newest, oldest, price_asc, price_desc, rating.",
            ),
            OpenApiParameter("page_size", OpenApiTypes.INT, description="Results per page (max 100)."),
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def get_permissions(self):
        # Public access for viewing products
        if self.action in ["list", "retrieve"]:
            return [AllowAny()]

        return [HasModelPermission()]


# ==========================================
# PRODUCT IMAGE VIEWSET
# ==========================================
class ProductImageViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing product gallery images.
    """
    queryset = ProductImage.objects.select_related("product").order_by("sort_order", "id")
    serializer_class = ProductImageSerializer

    def get_permissions(self):
        if self.action in ["list", "retrieve"]:
            return [AllowAny()]

        return [HasModelPermission()]

    def perform_destroy(self, instance):
        if instance.image:
            instance.image.delete(save=False)
        instance.delete()


# ==========================================
# PRODUCT VARIANT VIEWSET
# ==========================================
class ProductVariantViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing product variants (SKUs, specific pricing, and options).
    """
    queryset = ProductVariant.objects.prefetch_related(
        "attributes"
    ).select_related(
        "product"
    ).order_by("id")

    serializer_class = ProductVariantSerializer

    def get_permissions(self):
        if self.action in ["list", "retrieve"]:
            return [AllowAny()]

        return [HasModelPermission()]
