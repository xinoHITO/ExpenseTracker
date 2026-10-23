"""Image cleanup before the model sees it."""

from __future__ import annotations

import hashlib
import io

from PIL import Image, ImageOps


def image_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def prepare_image(data: bytes, max_side: int = 1600) -> bytes:
    """Fix EXIF rotation, cap the size, lift contrast a little and return JPEG bytes.

    Large photos slow the model down without making small print more legible
    than ~1600 px already does.
    """
    with Image.open(io.BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        img = ImageOps.autocontrast(img, cutoff=1)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=90)
        return out.getvalue()
