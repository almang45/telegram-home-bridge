import asyncio
import contextvars
import sys
import time
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image as PILImage
from PIL import JpegImagePlugin

from bridge.core.updates import Document, Incoming, PhotoSize
from bridge.handlers.calorie import photos
from bridge.handlers.calorie.photos import PhotoError, choose_size, fetch, preprocess
from tests.fakes import GROUP_A, FakeTelegram

_writes: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("writes", default=None)


def _audit(event: str, args: tuple[Any, ...]) -> None:
    # Records every file opened for writing while a test is watching.
    seen = _writes.get()
    if seen is None or event != "open":
        return
    path, mode, flags = args
    if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
        isinstance(flags, int) and flags & 0b11
    ):
        seen.append(str(path))


sys.addaudithook(_audit)


def jpeg(width: int = 64, height: int = 48, exif: bool = False) -> bytes:
    img = PILImage.new("RGB", (width, height), "orange")
    out = BytesIO()
    if exif:
        meta = PILImage.Exif()
        meta[0x010F] = "SecretCam"  # Make
        meta[0x0112] = 6  # Orientation: rotate 90
        img.save(out, "JPEG", exif=meta.tobytes())
    else:
        img.save(out, "JPEG")
    return out.getvalue()


def message(*sizes: tuple[PhotoSize, ...], document: Document | None = None) -> Incoming:
    return messages(*sizes, documents=() if document is None else (document,))


def messages(*sizes: tuple[PhotoSize, ...], documents: tuple[Document, ...] = ()) -> Incoming:
    return Incoming(
        1, "message", GROUP_A, "supergroup", None, 1, 10, photos=sizes, documents=documents
    )


SIZES = (
    PhotoSize("s", 90, 60, 1_000),
    PhotoSize("m", 1280, 960, 100_000),
    PhotoSize("l", 2560, 1920, 900_000),
)


def test_choose_size_largest_under_limit() -> None:
    assert choose_size(SIZES, 1568).file_id == "m"
    assert choose_size(SIZES, 4000).file_id == "l"
    assert choose_size(SIZES, 50).file_id == "s"


def test_choose_size_skips_sizes_over_byte_limit() -> None:
    huge = PhotoSize("h", 1000, 1000, photos.MAX_PHOTO_BYTES + 1)
    assert choose_size((SIZES[0], huge), 4000).file_id == "s"


def test_preprocess_shrinks_and_strips_exif() -> None:
    out = preprocess(jpeg(3000, 1000, exif=True), 1000)
    assert out.media_type == "image/jpeg"
    with PILImage.open(BytesIO(out.data)) as img:
        # Rotated upright by the orientation tag, then fitted into 1000 px.
        assert max(img.size) == 1000
        assert img.size[1] > img.size[0]
        assert len(img.getexif()) == 0
    assert b"SecretCam" not in out.data


def test_preprocess_rejects_non_image() -> None:
    with pytest.raises(PhotoError) as err:
        preprocess(b"%PDF-1.7 not an image", 1000)
    assert err.value.reason == "unreadable"


def test_preprocess_rejects_unsupported_format() -> None:
    out = BytesIO()
    PILImage.new("RGB", (4, 4)).save(out, "BMP")
    with pytest.raises(PhotoError) as err:
        preprocess(out.getvalue(), 1000)
    assert err.value.reason == "unreadable"


def test_preprocess_rejects_too_many_bytes() -> None:
    with pytest.raises(PhotoError) as err:
        preprocess(b"x" * (photos.MAX_PHOTO_BYTES + 1), 1000)
    assert err.value.reason == "too_large"


def test_preprocess_rejects_decompression_bomb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(photos, "MAX_PIXELS", 100)
    with pytest.raises(PhotoError) as err:
        preprocess(jpeg(20, 20), 1000)
    assert err.value.reason == "too_large"


def test_pillow_bomb_guard_is_set() -> None:
    assert PILImage.MAX_IMAGE_PIXELS == photos.MAX_PIXELS


async def test_fetch_album_in_memory_only() -> None:
    tg = FakeTelegram()
    tg.files = {"m": jpeg(), "m2": jpeg(exif=True)}
    second = (PhotoSize("s2", 90, 60, 1), PhotoSize("m2", 800, 600, 1))
    seen: list[str] = []
    token = _writes.set(seen)
    try:
        got = await fetch(tg, message(SIZES, second), 1568)
    finally:
        _writes.reset(token)
    assert tg.downloads == ["m", "m2"]
    assert len(got.images) == 2
    assert got.file_id == "m"
    assert seen == []


def test_audit_hook_sees_writes(tmp_path: Path) -> None:
    seen: list[str] = []
    token = _writes.set(seen)
    try:
        (tmp_path / "probe.jpg").write_bytes(b"x")
    finally:
        _writes.reset(token)
    assert seen == [str(tmp_path / "probe.jpg")]


async def test_fetch_rejects_non_image_document_without_downloading() -> None:
    tg = FakeTelegram()
    doc = Document("d", "application/pdf", 10)
    with pytest.raises(PhotoError) as err:
        await fetch(tg, message(document=doc), 1568)
    assert err.value.reason == "not_image"
    assert tg.downloads == []


async def test_fetch_rejects_oversized_document_without_downloading() -> None:
    tg = FakeTelegram()
    doc = Document("d", "image/png", photos.MAX_PHOTO_BYTES + 1)
    with pytest.raises(PhotoError) as err:
        await fetch(tg, message(document=doc), 1568)
    assert err.value.reason == "too_large"
    assert tg.downloads == []


async def test_fetch_accepts_image_document() -> None:
    tg = FakeTelegram()
    tg.files = {"d": jpeg()}
    got = await fetch(tg, message(document=Document("d", "image/jpeg", None)), 1568)
    assert got.file_id == "d"
    assert len(got.images) == 1


async def test_fetch_maps_download_errors() -> None:
    tg = FakeTelegram()
    tg.files = {"m": b"x" * 20}
    with pytest.raises(PhotoError) as err:
        await fetch(tg, message((PhotoSize("missing", 10, 10, None),)), 1568)
    assert err.value.reason == "download_failed"
    with pytest.raises(PhotoError) as err:
        await fetch(tg, message((PhotoSize("m", 10, 10, None),)), 1568)
    assert err.value.reason == "unreadable"


async def test_fetch_maps_oversized_download(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(photos, "MAX_PHOTO_BYTES", 5)
    tg = FakeTelegram()
    tg.files = {"m": b"x" * 20}
    with pytest.raises(PhotoError) as err:
        await fetch(tg, message((PhotoSize("m", 10, 10, None),)), 1568)
    assert err.value.reason == "too_large"


async def test_fetch_gives_up_after_the_download_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(photos, "PHOTO_BUDGET_S", 0.01)

    class Slow(FakeTelegram):
        async def download(self, file_id: str, max_bytes: int) -> bytes:
            await asyncio.sleep(1)
            return b""

    with pytest.raises(PhotoError) as err:
        await fetch(Slow(), message(SIZES), 1568)
    assert err.value.reason == "download_failed"


async def test_fetch_album_of_documents_sends_every_image() -> None:
    tg = FakeTelegram()
    tg.files = {"d1": jpeg(), "d2": jpeg()}
    docs = (Document("d1", "image/jpeg", 100), Document("d2", "image/png", 100))
    got = await fetch(tg, messages(documents=docs), 1568)
    assert tg.downloads == ["d1", "d2"]
    assert len(got.images) == 2


async def test_decode_counts_against_the_photo_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(photos, "PHOTO_BUDGET_S", 0.05)

    def slow(data: bytes, max_side: int) -> Any:
        time.sleep(0.2)
        raise AssertionError("budget should have expired first")

    monkeypatch.setattr(photos, "preprocess", slow)
    tg = FakeTelegram()
    tg.files = {"m": jpeg()}
    with pytest.raises(PhotoError) as err:
        await fetch(tg, message((PhotoSize("m", 10, 10, None),)), 1568)
    assert err.value.reason == "download_failed"


def test_jpeg_is_decoded_at_reduced_scale(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, tuple[int, int]]] = []
    real = JpegImagePlugin.JpegImageFile.draft

    def spy(self: Any, mode: str, size: tuple[int, int]) -> Any:
        calls.append((mode, size))
        return real(self, mode, size)

    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft", spy)
    out = preprocess(jpeg(4000, 3000), 1000)
    assert calls == [("RGB", (1000, 1000))]
    with PILImage.open(BytesIO(out.data)) as img:
        assert max(img.size) == 1000
