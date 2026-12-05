from io import BytesIO
import uuid

from django.core.files.uploadedfile import InMemoryUploadedFile
from PIL import Image, UnidentifiedImageError
from rest_framework.exceptions import ValidationError


MAX_IMAGE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_IMAGE_WIDTH = 4096
MAX_IMAGE_HEIGHT = 4096
ALLOWED_IMAGE_FORMATS = {
    "JPEG": ("jpg", "image/jpeg"),
    "PNG": ("png", "image/png"),
    "WEBP": ("webp", "image/webp"),
}


def validate_and_sanitize_image(
    uploaded_file,
    field_name="image",
    prefix="img",
    max_size_bytes=MAX_IMAGE_SIZE_BYTES,
    max_width=MAX_IMAGE_WIDTH,
    max_height=MAX_IMAGE_HEIGHT,
):
    """
    Validates actual image bytes using Pillow (JPEG, PNG, WEBP only),
    enforces size and dimension limits, and re-encodes the image
    to strip unnecessary metadata/EXIF.
    """
    if uploaded_file is None:
        return None

    if uploaded_file.size > max_size_bytes:
        raise ValidationError("Image size must not exceed 5 MB.")

    try:
        uploaded_file.seek(0)
        with Image.open(uploaded_file) as img:
            img.verify()

        uploaded_file.seek(0)
        with Image.open(uploaded_file) as img:
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_IMAGE_FORMATS:
                raise ValidationError(
                    "Unsupported image format. Only JPEG, PNG, and WEBP are allowed."
                )

            width, height = img.size
            if width > max_width or height > max_height:
                raise ValidationError(
                    f"Image dimensions must not exceed {max_width}x{max_height} pixels."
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
        raise ValidationError("Invalid or corrupted image file.")

    filename = f"{prefix}_{uuid.uuid4().hex[:12]}.{ext}"
    return InMemoryUploadedFile(
        file=output,
        field_name=field_name,
        name=filename,
        content_type=content_type,
        size=output.getbuffer().nbytes,
        charset=None,
    )
