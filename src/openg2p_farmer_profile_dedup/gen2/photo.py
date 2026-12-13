"""Shrinks a Fayda photo to what the registry's farmer photo field takes."""

import base64
import io

from PIL import Image, ImageOps

MAX_SIDE = 750
MAX_BYTES = 100 * 1024
QUALITIES = (90, 80, 70, 60, 50, 40)


class PhotoError(Exception):
    pass


def prepare_photo(encoded: str) -> dict[str, str]:
    try:
        data = base64.b64decode("".join(encoded.split()), validate=True)
        with Image.open(io.BytesIO(data)) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
    except (ValueError, OSError, Image.DecompressionBombError) as error:
        raise PhotoError(f"unreadable image ({type(error).__name__})") from None

    image.thumbnail((MAX_SIDE, MAX_SIDE))
    while True:
        for quality in QUALITIES:
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=quality, optimize=True)
            if buffer.tell() <= MAX_BYTES:
                return {
                    "name": "fayda_photo.jpg",
                    "type": "image/jpeg",
                    "data": base64.b64encode(buffer.getvalue()).decode("ascii"),
                }
        image = image.resize((max(1, image.width // 2), max(1, image.height // 2)))
