"""Photo intake: pick a size, download into memory, shrink and strip metadata. Never on disk."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO
from typing import Literal

from PIL import Image as PILImage
from PIL import ImageOps

from bridge.core.model import PHOTO_BUDGET_S, Image
from bridge.core.telegram_api import DownloadError, FileSource, FileTooLargeError
from bridge.core.updates import Incoming, PhotoSize

MAX_PHOTO_BYTES = 10 * 1024 * 1024
# Decompression-bomb guard, checked from the header before any pixel is decoded.
MAX_PIXELS = 40_000_000
ALLOWED_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
_DECODERS = ("JPEG", "PNG", "WEBP")
JPEG_QUALITY = 85

# Pillow's own guard as a second line: it raises past twice this many pixels.
PILImage.MAX_IMAGE_PIXELS = MAX_PIXELS

RejectReason = Literal["not_image", "too_large", "unreadable", "download_failed", "too_slow"]


class PhotoError(Exception):
    def __init__(self, reason: RejectReason) -> None:
        super().__init__(reason)
        self.reason: RejectReason = reason


@dataclass(frozen=True)
class Photos:
    images: tuple[Image, ...]
    # Only the first photo's id is kept with the meal; the bytes are never stored.
    file_id: str | None


def choose_size(sizes: Sequence[PhotoSize], max_side: int) -> PhotoSize:
    """Largest size whose long side fits max_side; the smallest one when none does."""
    fitting = [
        s
        for s in sizes
        if max(s.width, s.height) <= max_side
        and (s.file_size is None or s.file_size <= MAX_PHOTO_BYTES)
    ]
    return max(fitting, key=_area) if fitting else min(sizes, key=_area)


def _area(size: PhotoSize) -> int:
    return size.width * size.height


def preprocess(data: bytes, max_side: int) -> Image:
    """Re-encode as JPEG within max_side; re-encoding drops EXIF and every other metadata."""
    if len(data) > MAX_PHOTO_BYTES:
        raise PhotoError("too_large")
    try:
        with PILImage.open(BytesIO(data), formats=_DECODERS) as img:
            if img.width * img.height > MAX_PIXELS:
                raise PhotoError("too_large")
            if img.format == "JPEG":
                # Lets libjpeg decode at a reduced scale instead of full size, then shrink.
                img.draft("RGB", (max_side, max_side))
            # Apply the orientation tag before it is stripped, so the model sees it upright.
            upright = ImageOps.exif_transpose(img).convert("RGB")
        upright.thumbnail((max_side, max_side))
        out = BytesIO()
        upright.save(out, "JPEG", quality=JPEG_QUALITY)
    except PILImage.DecompressionBombError as exc:
        raise PhotoError("too_large") from exc
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        # Pillow reports corrupt or unsupported input through all of these.
        raise PhotoError("unreadable") from exc
    return Image("image/jpeg", out.getvalue())


def _file_ids(message: Incoming, max_side: int) -> list[str]:
    ids = [choose_size(sizes, max_side).file_id for sizes in message.photos if sizes]
    for doc in message.documents:
        if doc.mime_type not in ALLOWED_MIME_TYPES:
            raise PhotoError("not_image")
        if doc.file_size is not None and doc.file_size > MAX_PHOTO_BYTES:
            raise PhotoError("too_large")
        ids.append(doc.file_id)
    return ids


async def fetch(files: FileSource, message: Incoming, max_side: int) -> Photos:
    """Every photo of the message (or album) ready for the model; raises PhotoError."""
    file_ids = _file_ids(message, max_side)
    images: list[Image] = []
    try:
        async with asyncio.timeout(PHOTO_BUDGET_S):
            for fid in file_ids:
                blob = await files.download(fid, MAX_PHOTO_BYTES)
                # Decoding is CPU-bound; a thread keeps other chats' queues moving meanwhile.
                # shortcut: a decode still running at the deadline finishes in its thread.
                images.append(await asyncio.to_thread(preprocess, blob, max_side))
    except FileTooLargeError as exc:
        raise PhotoError("too_large") from exc
    except DownloadError as exc:
        raise PhotoError("download_failed") from exc
    except TimeoutError as exc:
        # Slow download or slow decode alike: the photos did not fit the budget.
        raise PhotoError("too_slow") from exc
    return Photos(tuple(images), file_ids[0] if file_ids else None)
