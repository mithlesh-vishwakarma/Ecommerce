from io import BytesIO
import uuid

from django.core.files.uploadedfile import InMemoryUploadedFile
from django.db import transaction
from django.db.models import Avg, Count, Q
from django.utils import timezone
from PIL import Image, UnidentifiedImageError
from rest_framework.exceptions import ValidationError

from apps.orders.models import Order, OrderItem
from .models import Review, ReviewImage

MAX_IMAGE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_IMAGE_WIDTH = 4096
MAX_IMAGE_HEIGHT = 4096
MAX_IMAGES_PER_REVIEW = 5
ALLOWED_IMAGE_FORMATS = {
    "JPEG": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "WEBP": ("webp", "image/webp"),
}


def resolve_verified_order_item(user, product, order_item_id=None):
    """
    Derives verified purchase strictly from delivered orders belonging to `user`
    for `product`. Rejects explicitly supplied order_item_id values that do not
    belong to `user`, are not for `product`, or are not in DELIVERED status.
    """
    if order_item_id is not None:
        try:
            order_item = OrderItem.objects.select_related("order", "variant").get(
                id=order_item_id
            )
        except OrderItem.DoesNotExist:
            raise ValidationError({"order_item_id": "Order item not found."})

        if order_item.order.user_id != user.id:
            raise ValidationError(
                {"order_item_id": "This order item does not belong to you."}
            )
        if order_item.variant.product_id != product.id:
            raise ValidationError(
                {"order_item_id": "Order item does not match the reviewed product."}
            )
        if order_item.order.status != Order.Status.DELIVERED:
            raise ValidationError(
                {
                    "order_item_id": (
                        "Verified purchase requires a delivered order."
                    )
                }
            )
        return order_item, True

    delivered_item = (
        OrderItem.objects.filter(
            order__user=user,
            order__status=Order.Status.DELIVERED,
            variant__product=product,
        )
        .order_by("-created_at")
        .first()
    )
    if delivered_item is not None:
        return delivered_item, True
    return None, False


@transaction.atomic
def create_review(user, product, rating, title="", comment="", order_item_id=None):
    """
    Creates a new product review (1 per user per product) in pending moderation state.
    """
    if not product.is_active:
        raise ValidationError({"product": "Cannot review an inactive product."})

    if rating < 1 or rating > 5:
        raise ValidationError({"rating": "Rating must be between 1 and 5."})

    if Review.objects.filter(product=product, user=user).exists():
        raise ValidationError(
            {"detail": "You have already submitted a review for this product."}
        )

    order_item, is_verified = resolve_verified_order_item(
        user=user,
        product=product,
        order_item_id=order_item_id,
    )

    return Review.objects.create(
        product=product,
        user=user,
        order_item=order_item,
        rating=rating,
        title=title,
        comment=comment,
        is_verified_purchase=is_verified,
        is_approved=False,
        moderation_status=Review.ModerationStatus.PENDING,
    )


@transaction.atomic
def update_review(review, user, **fields):
    """
    Updates a customer's own review and resets moderation status to pending.
    """
    review = Review.objects.select_for_update().get(pk=review.pk)
    if review.user_id != user.id:
        raise ValidationError("You can only edit your own reviews.")

    if "rating" in fields and fields["rating"] is not None:
        if fields["rating"] < 1 or fields["rating"] > 5:
            raise ValidationError({"rating": "Rating must be between 1 and 5."})
        review.rating = fields["rating"]

    if "title" in fields and fields["title"] is not None:
        review.title = fields["title"]

    if "comment" in fields and fields["comment"] is not None:
        review.comment = fields["comment"]

    # Editing resets moderation state so modified content is reviewed again
    review.is_approved = False
    review.moderation_status = Review.ModerationStatus.PENDING
    review.moderation_note = ""
    review.moderated_by = None
    review.moderated_at = None
    review.save(
        update_fields=[
            "rating",
            "title",
            "comment",
            "is_approved",
            "moderation_status",
            "moderation_note",
            "moderated_by",
            "moderated_at",
            "updated_at",
        ]
    )
    return review


@transaction.atomic
def delete_review(review):
    """
    Deletes a review and safely removes associated stored image files.
    """
    for img in review.images.all():
        if img.image:
            img.image.delete(save=False)
    review.delete()


@transaction.atomic
def moderate_review(review, moderator, approve=True, note=""):
    """
    Approves or rejects a review, recording moderator identity and timestamp.
    """
    review = Review.objects.select_for_update().get(pk=review.pk)
    review.is_approved = bool(approve)
    review.moderation_status = (
        Review.ModerationStatus.APPROVED
        if approve
        else Review.ModerationStatus.REJECTED
    )
    review.moderation_note = note
    review.moderated_by = moderator
    review.moderated_at = timezone.now()
    review.save(
        update_fields=[
            "is_approved",
            "moderation_status",
            "moderation_note",
            "moderated_by",
            "moderated_at",
            "updated_at",
        ]
    )
    return review


def get_product_rating_summary(product):
    """
    Computes rating summary from approved reviews in a single SQL aggregation query.
    """
    agg = Review.objects.filter(
        product=product,
        is_approved=True,
        moderation_status=Review.ModerationStatus.APPROVED,
    ).aggregate(
        average_rating=Avg("rating"),
        total_reviews=Count("id"),
        verified_purchase_count=Count("id", filter=Q(is_verified_purchase=True)),
        star_1=Count("id", filter=Q(rating=1)),
        star_2=Count("id", filter=Q(rating=2)),
        star_3=Count("id", filter=Q(rating=3)),
        star_4=Count("id", filter=Q(rating=4)),
        star_5=Count("id", filter=Q(rating=5)),
    )

    avg = agg["average_rating"]
    return {
        "average_rating": round(float(avg), 2) if avg is not None else 0.0,
        "total_reviews": agg["total_reviews"] or 0,
        "verified_purchase_count": agg["verified_purchase_count"] or 0,
        "distribution": {
            "1": agg["star_1"] or 0,
            "2": agg["star_2"] or 0,
            "3": agg["star_3"] or 0,
            "4": agg["star_4"] or 0,
            "5": agg["star_5"] or 0,
        },
    }


def validate_and_sanitize_review_image(uploaded_file):
    """
    Validates actual image bytes using Pillow (JPEG, PNG, WEBP only),
    enforces size (<= 5 MB) and dimension (<= 4096x4096) limits,
    and re-encodes the image to strip unnecessary metadata/EXIF.
    """
    if uploaded_file is None:
        raise ValidationError({"image": "Image file is required."})

    if uploaded_file.size > MAX_IMAGE_SIZE_BYTES:
        raise ValidationError(
            {"image": "Image size must not exceed 5 MB."}
        )

    try:
        uploaded_file.seek(0)
        with Image.open(uploaded_file) as img:
            img.verify()

        uploaded_file.seek(0)
        with Image.open(uploaded_file) as img:
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_IMAGE_FORMATS:
                raise ValidationError(
                    {
                        "image": (
                            "Unsupported image format. Only JPEG, PNG, and WEBP are allowed."
                        )
                    }
                )

            width, height = img.size
            if width > MAX_IMAGE_WIDTH or height > MAX_IMAGE_HEIGHT:
                raise ValidationError(
                    {
                        "image": (
                            f"Image dimensions must not exceed {MAX_IMAGE_WIDTH}x{MAX_IMAGE_HEIGHT} pixels."
                        )
                    }
                )

            ext, content_type = ALLOWED_IMAGE_FORMATS[fmt]
            output = BytesIO()
            if fmt == "JPEG" and img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            img.save(output, format=fmt)
            output.seek(0)
    except ValidationError:
        raise
    except (UnidentifiedImageError, OSError, ValueError):
        raise ValidationError({"image": "Invalid or corrupted image file."})

    filename = f"review_{uuid.uuid4().hex[:12]}.{ext}"
    return InMemoryUploadedFile(
        file=output,
        field_name="image",
        name=filename,
        content_type=content_type,
        size=output.getbuffer().nbytes,
        charset=None,
    )


@transaction.atomic
def add_review_image(review, user, uploaded_file):
    """
    Validates ownership, image count, and image security before saving ReviewImage.
    """
    review = Review.objects.select_for_update().get(pk=review.pk)
    if review.user_id != user.id:
        raise ValidationError("You can only upload images to your own review.")

    if review.images.count() >= MAX_IMAGES_PER_REVIEW:
        raise ValidationError(
            f"A maximum of {MAX_IMAGES_PER_REVIEW} images is allowed per review."
        )

    clean_file = validate_and_sanitize_review_image(uploaded_file)
    return ReviewImage.objects.create(review=review, image=clean_file)


@transaction.atomic
def delete_review_image(review, image_id, user):
    """
    Deletes a ReviewImage owned by the requesting user and removes the file from storage.
    """
    review = Review.objects.select_for_update().get(pk=review.pk)
    if review.user_id != user.id:
        raise ValidationError("You can only delete images from your own review.")

    try:
        image_obj = ReviewImage.objects.get(id=image_id, review=review)
    except ReviewImage.DoesNotExist:
        raise ValidationError({"image_id": "Review image not found."})

    if image_obj.image:
        image_obj.image.delete(save=False)
    image_obj.delete()
