from rest_framework import serializers

from .models import Review, ReviewImage


# ==========================================
# REVIEW IMAGE SERIALIZER
# ==========================================
class ReviewImageSerializer(serializers.ModelSerializer):
    """
    Serializer for photos uploaded by users attached to product reviews.
    """

    class Meta:
        model = ReviewImage
        fields = [
            "id",
            "image",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "created_at",
        ]


class ReviewImageUploadSerializer(serializers.Serializer):
    """
    Serializer for validating uploaded review image files.
    """
    image = serializers.FileField()


# ==========================================
# REVIEW SERIALIZER
# ==========================================
class ReviewSerializer(serializers.ModelSerializer):
    """
    Serializer for customer product reviews and ratings (1 to 5 stars).
    Includes verified purchase tags and moderation fields (all read-only for customers).
    """
    images = ReviewImageSerializer(
        many=True,
        read_only=True,
    )
    order_item_id = serializers.IntegerField(
        write_only=True,
        required=False,
        allow_null=True,
    )
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = Review
        fields = [
            "id",
            "product",
            "user",
            "user_name",
            "order_item",
            "order_item_id",
            "rating",
            "title",
            "comment",
            "is_verified_purchase",
            "is_approved",
            "moderation_status",
            "moderation_note",
            "moderated_by",
            "moderated_at",
            "images",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "user_name",
            "order_item",
            "is_verified_purchase",
            "is_approved",
            "moderation_status",
            "moderation_note",
            "moderated_by",
            "moderated_at",
            "images",
            "created_at",
            "updated_at",
        ]

    def get_user_name(self, obj):
        return obj.user.get_full_name() or obj.user.username


class ReviewUpdateSerializer(serializers.Serializer):
    """
    Serializer for updating a customer's own review.
    Product and user fields are immutable and excluded.
    """
    rating = serializers.IntegerField(min_value=1, max_value=5, required=False)
    title = serializers.CharField(max_length=200, required=False, allow_blank=True)
    comment = serializers.CharField(required=False, allow_blank=True)


class ReviewModerationSerializer(serializers.Serializer):
    """
    Serializer for staff review approval/rejection notes.
    """
    note = serializers.CharField(required=False, allow_blank=True, default="")
