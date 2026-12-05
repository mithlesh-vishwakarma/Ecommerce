from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from apps.accounts.permissions import CanModerateReviews, IsOwner
from apps.catalog.models import Product
from .models import Review
from .serializers import (
    ReviewImageSerializer,
    ReviewImageUploadSerializer,
    ReviewModerationSerializer,
    ReviewSerializer,
    ReviewUpdateSerializer,
)
from .services import (
    add_review_image,
    create_review,
    delete_review,
    delete_review_image,
    get_product_rating_summary,
    moderate_review,
    update_review,
)


class ReviewViewSet(viewsets.ModelViewSet):
    """
    ViewSet for customer product reviews, verified purchase checks,
    image uploads, rating summaries, and staff moderation.
    """
    serializer_class = ReviewSerializer

    def get_queryset(self):
        return (
            Review.objects.select_related("product", "user", "order_item", "moderated_by")
            .prefetch_related("images")
            .all()
        )

    def get_permissions(self):
        if self.action in ["product_reviews", "retrieve"]:
            return [AllowAny()]
        if self.action in ["moderation_list", "approve", "reject"]:
            return [IsAuthenticated(), CanModerateReviews()]
        if self.action in [
            "update",
            "partial_update",
            "destroy",
            "upload_image",
            "delete_image",
        ]:
            return [IsAuthenticated(), IsOwner()]
        return [IsAuthenticated()]

    def list(self, request, *args, **kwargs):
        queryset = (
            self.get_queryset()
            .filter(user=request.user)
            .order_by("-created_at")
        )
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def retrieve(self, request, *args, **kwargs):
        review = self.get_object()
        is_public = (
            review.is_approved
            and review.moderation_status == Review.ModerationStatus.APPROVED
        )
        if not is_public:
            user = request.user
            is_owner = user.is_authenticated and review.user_id == user.id
            is_mod = user.is_authenticated and (
                user.is_superuser or user.has_perm("reviews.change_review")
            )
            if not (is_owner or is_mod):
                raise PermissionDenied("This review is not publicly available.")
        return Response(self.get_serializer(review).data)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        review = create_review(
            user=request.user,
            product=serializer.validated_data["product"],
            rating=serializer.validated_data["rating"],
            title=serializer.validated_data.get("title", ""),
            comment=serializer.validated_data.get("comment", ""),
            order_item_id=serializer.validated_data.get("order_item_id"),
        )
        return Response(
            self.get_serializer(review).data,
            status=status.HTTP_201_CREATED,
        )

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        review = self.get_object()
        serializer = ReviewUpdateSerializer(data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)

        updated = update_review(
            review=review,
            user=request.user,
            **serializer.validated_data,
        )
        return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        review = self.get_object()
        delete_review(review)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        description="List approved reviews and rating summary for an active product.",
    )
    @action(detail=False, methods=["get"], url_path=r"products/(?P<product_id>\d+)")
    def product_reviews(self, request, product_id=None):
        product = get_object_or_404(Product, id=product_id, is_active=True)
        queryset = (
            self.get_queryset()
            .filter(
                product=product,
                is_approved=True,
                moderation_status=Review.ModerationStatus.APPROVED,
            )
            .order_by("-created_at")
        )
        rating_summary = get_product_rating_summary(product)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            response.data["rating_summary"] = rating_summary
            return response

        serializer = self.get_serializer(queryset, many=True)
        return Response(
            {
                "rating_summary": rating_summary,
                "results": serializer.data,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=ReviewImageUploadSerializer,
        responses={201: ReviewImageSerializer},
        description="Upload a validated image (JPEG/PNG/WEBP, <=5MB) to your own review.",
    )
    @action(detail=True, methods=["post"], url_path="images")
    def upload_image(self, request, pk=None):
        review = self.get_object()
        serializer = ReviewImageUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        review_image = add_review_image(
            review=review,
            user=request.user,
            uploaded_file=serializer.validated_data["image"],
        )
        return Response(
            ReviewImageSerializer(review_image).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        responses={204: None},
        description="Delete an image from your own review.",
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path=r"images/(?P<image_id>\d+)",
    )
    def delete_image(self, request, pk=None, image_id=None):
        review = self.get_object()
        delete_review_image(review=review, image_id=image_id, user=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        description="List reviews for staff moderation (filterable by ?status=pending|approved|rejected).",
    )
    @action(detail=False, methods=["get"], url_path="moderation")
    def moderation_list(self, request):
        queryset = self.get_queryset().order_by("-created_at")
        status_filter = request.query_params.get("status")
        if status_filter in {
            Review.ModerationStatus.PENDING,
            Review.ModerationStatus.APPROVED,
            Review.ModerationStatus.REJECTED,
        }:
            queryset = queryset.filter(moderation_status=status_filter)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(self.get_serializer(queryset, many=True).data)

    @extend_schema(
        request=ReviewModerationSerializer,
        responses={200: ReviewSerializer},
        description="Approve a product review (Customer Support / Super Admin only).",
    )
    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        review = self.get_object()
        serializer = ReviewModerationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        updated = moderate_review(
            review=review,
            moderator=request.user,
            approve=True,
            note=serializer.validated_data.get("note", ""),
        )
        return Response(
            {
                "message": "Review approved.",
                "review": self.get_serializer(updated).data,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=ReviewModerationSerializer,
        responses={200: ReviewSerializer},
        description="Reject a product review (Customer Support / Super Admin only).",
    )
    @action(detail=True, methods=["post"], url_path="reject")
    def reject(self, request, pk=None):
        review = self.get_object()
        serializer = ReviewModerationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        updated = moderate_review(
            review=review,
            moderator=request.user,
            approve=False,
            note=serializer.validated_data.get("note", ""),
        )
        return Response(
            {
                "message": "Review rejected.",
                "review": self.get_serializer(updated).data,
            },
            status=status.HTTP_200_OK,
        )
