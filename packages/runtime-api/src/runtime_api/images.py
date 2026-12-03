"""Image dimensions every model-bound image is bounded to, on the backend and the runtime.

Anthropic rejects a request carrying more than twenty images when any side exceeds
3000 pixels, and an image stays in a thread's history, so one oversized screenshot
fails every later turn. Bounding images as they enter history keeps it append-only.
"""

import asyncio
import base64
import binascii
import logging
from collections.abc import Sequence
from io import BytesIO
from typing import ClassVar, Final

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

_MAX_SIDE: Final = 2000
_MAX_PIXELS: Final = 40_000_000
"""Larger images are left as they are rather than decoded: about 160 MB as RGBA."""


class ImageResizer:
    """Bound still PNG, JPEG and WebP dimensions, leaving other images' bytes as they are.

    Decoding and re-encoding run in a worker thread, so a large image never blocks the loop.
    """

    FORMATS: ClassVar[frozenset[str]] = frozenset({"PNG", "JPEG", "WEBP"})

    @classmethod
    async def resize(cls, content: bytes) -> bytes:
        return await asyncio.to_thread(cls._resize, content)

    @classmethod
    async def bound_blocks(cls, content: Sequence[object]) -> list[object]:
        """``content`` with each inline ``image`` or data-URL ``image_url`` block bounded."""
        return list(await asyncio.gather(*(cls._bound_block(block) for block in content)))

    @classmethod
    def _resize(cls, content: bytes) -> bytes:
        try:
            with Image.open(BytesIO(content)) as image:
                if (
                    image.format not in cls.FORMATS
                    or max(image.size) <= _MAX_SIDE
                    or getattr(image, "is_animated", False)
                ):
                    return content
                if image.width * image.height > _MAX_PIXELS:
                    logger.warning("An image is too large to resize", extra={"size": image.size})
                    return content
                image_format = image.format
                upright = ImageOps.exif_transpose(image)
                upright.thumbnail((_MAX_SIDE, _MAX_SIDE), Image.Resampling.LANCZOS)
                output = BytesIO()
                upright.save(output, format=image_format)
                return output.getvalue()
        except OSError, ValueError, Image.DecompressionBombError:
            logger.warning("An image could not be resized", exc_info=True)
            return content

    @classmethod
    async def _resize_base64(cls, encoded: str) -> str:
        try:
            content = base64.b64decode(encoded, validate=True)
        except binascii.Error:
            return encoded
        resized = await cls.resize(content)
        return encoded if resized is content else base64.b64encode(resized).decode("ascii")

    @classmethod
    async def _bound_block(cls, block: object) -> object:
        if not isinstance(block, dict):
            return block
        if block.get("type") == "image":
            encoded = block.get("base64")
            if not isinstance(encoded, str):
                return block
            return {**block, "base64": await cls._resize_base64(encoded)}
        if block.get("type") != "image_url":
            return block
        image_url = block.get("image_url")
        url = image_url.get("url") if isinstance(image_url, dict) else image_url
        if not isinstance(url, str):
            return block
        header, separator, encoded = url.partition(",")
        if not separator or not header.startswith("data:") or not header.endswith(";base64"):
            return block
        bounded = f"{header},{await cls._resize_base64(encoded)}"
        return {
            **block,
            "image_url": {**image_url, "url": bounded} if isinstance(image_url, dict) else bounded,
        }
