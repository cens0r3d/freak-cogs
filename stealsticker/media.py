"""Image preparation for StealSticker.

Everything in this module is plain Pillow work - no discord or redbot imports -
so the conversions can be tested with the bot's interpreter while a downloaded
file never touches the network.
"""

from __future__ import annotations

import io
import re
import unicodedata
from typing import NamedTuple, Optional

from PIL import Image, ImageOps

# Discord's limits (https://discord.com/developers/docs/resources/sticker, .../emoji)
STICKER_SIZE = 320
STICKER_BYTES = 512 * 1024
STICKER_NAME_MAX = 30
STICKER_ANIMATED_MS = 5000
EMOJI_SIZE = 128
EMOJI_BYTES = 256 * 1024
EMOJI_NAME_MAX = 32

#: Refuse to decode bigger sources than this - a 20000x20000 PNG would eat
#: gigabytes of RAM before any resize happens.
MAX_SOURCE_PIXELS = 40_000_000
MAX_SOURCE_BYTES = 8 * 1024 * 1024

IMAGE_SUFFIXES = (".png", ".apng", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")

_EMOJI_NAME_BAD = re.compile(r"[^a-z0-9_]+")
_STICKER_NAME_BAD = re.compile(r"[^\w +\-]+", re.UNICODE)
_FILE_SUFFIX = re.compile(r"\.[a-z0-9]{2,5}$")


class MediaError(Exception):
    """The downloaded file cannot be turned into a sticker or emoji."""


class Prepared(NamedTuple):
    """The finished upload."""

    data: bytes
    extension: str
    animated: bool


def is_image_attachment(content_type: Optional[str], filename: Optional[str]) -> bool:
    """Whether an attachment looks like an image worth downloading."""
    if content_type and content_type.startswith("image/"):
        return True
    return bool(filename) and filename.lower().endswith(IMAGE_SUFFIXES)


def is_gif(data: bytes) -> bool:
    """GIF87a / GIF89a magic header."""
    return data[:6] in (b"GIF87a", b"GIF89a")


def is_apng(data: bytes) -> bool:
    """PNG containing an ``acTL`` animation control chunk."""
    return data[:8] == b"\x89PNG\r\n\x1a\n" and b"acTL" in data[:4096]


def open_image(data: bytes) -> Image.Image:
    """Open and validate an image, translating every Pillow failure."""
    if not data:
        raise MediaError("the file is empty")
    try:
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > MAX_SOURCE_PIXELS:
            raise MediaError("the image is far too large")
        img.load()
    except MediaError:
        raise
    except Exception as exc:  # Pillow raises a whole zoo of exception types
        raise MediaError("the file is not a readable image") from exc
    return img


def animation_ms(data: bytes) -> int:
    """Total length of a GIF in milliseconds."""
    img = open_image(data)
    total = 0
    for index in range(getattr(img, "n_frames", 1)):
        img.seek(index)
        total += int(img.info.get("duration", 100) or 100)
    return total


def fit_square(img: Image.Image, size: int) -> Image.Image:
    """Scale to fit a transparent ``size`` x ``size`` square, keeping the ratio."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    width, height = img.size
    if width < 1 or height < 1:
        raise MediaError("the image has no pixels")
    scale = size / max(width, height)
    new = (max(1, round(width * scale)), max(1, round(height * scale)))
    if new != (width, height):
        img = img.resize(new, Image.LANCZOS)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(img, ((size - new[0]) // 2, (size - new[1]) // 2), img)
    return canvas


def _static_png(data: bytes, size: int) -> bytes:
    img = open_image(data)
    try:
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass
    frame = fit_square(img, size)
    buf = io.BytesIO()
    frame.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _animated_gif(
    data: bytes,
    *,
    size: int,
    max_ms: Optional[int],
    max_bytes: int,
) -> Optional[bytes]:
    """Re-render a GIF small enough for Discord, or ``None`` if that fails.

    Frames are dropped once the time budget is spent, so a long animation is
    shortened rather than rejected.
    """
    img = open_image(data)
    frames = []
    durations = []
    total = 0
    for index in range(getattr(img, "n_frames", 1)):
        img.seek(index)
        duration = int(img.info.get("duration", 100) or 100)
        if max_ms is not None and frames and total + duration > max_ms:
            break
        frames.append(fit_square(img.convert("RGBA"), size))
        durations.append(duration)
        total += duration
        if max_ms is not None and total >= max_ms:
            break
    if len(frames) < 2:
        return None

    for colors in (None, 64):
        buf = io.BytesIO()
        if colors is None:
            frames[0].save(
                buf,
                format="GIF",
                save_all=True,
                append_images=frames[1:],
                duration=durations,
                loop=0,
                optimize=True,
                disposal=2,
            )
        else:
            palette = [frame.quantize(colors=colors) for frame in frames]
            palette[0].save(
                buf,
                format="GIF",
                save_all=True,
                append_images=palette[1:],
                duration=durations,
                loop=0,
                optimize=True,
                disposal=2,
            )
        if buf.tell() <= max_bytes:
            return buf.getvalue()
    return None


def _prepare_animated(
    data: bytes, *, size: int, max_ms: Optional[int], max_bytes: int
) -> Optional[Prepared]:
    if is_gif(data):
        img = open_image(data)
        frames = getattr(img, "n_frames", 1)
        duration = animation_ms(data) if frames > 1 else 0
        fits = max(img.size) <= size and duration <= (max_ms or duration)
        if fits and len(data) <= max_bytes:
            return Prepared(data, "gif", True)
        rendered = _animated_gif(data, size=size, max_ms=max_ms, max_bytes=max_bytes)
        if rendered:
            return Prepared(rendered, "gif", True)
        return None
    if is_apng(data) and len(data) <= max_bytes:
        return Prepared(data, "png", True)
    return None


def prepare_sticker(data: bytes) -> Prepared:
    """Return upload-ready sticker bytes (PNG, APNG or animated GIF)."""
    if not data:
        raise MediaError("the file is empty")
    if len(data) > MAX_SOURCE_BYTES:
        raise MediaError("the source file is larger than 8 MiB")
    animated = _prepare_animated(
        data,
        size=STICKER_SIZE,
        max_ms=STICKER_ANIMATED_MS,
        max_bytes=STICKER_BYTES,
    )
    if animated is not None:
        return animated
    png = _static_png(data, STICKER_SIZE)
    if len(png) > STICKER_BYTES:
        raise MediaError("the converted sticker is still larger than 512 KiB")
    return Prepared(png, "png", False)


def prepare_emoji(data: bytes) -> Prepared:
    """Return upload-ready emoji bytes (PNG or animated GIF, max 256 KiB)."""
    if not data:
        raise MediaError("the file is empty")
    if len(data) > MAX_SOURCE_BYTES:
        raise MediaError("the source file is larger than 8 MiB")
    animated = _prepare_animated(
        data,
        size=EMOJI_SIZE,
        max_ms=None,
        max_bytes=EMOJI_BYTES,
    )
    if animated is not None:
        return animated
    png = _static_png(data, EMOJI_SIZE)
    if len(png) > EMOJI_BYTES:
        raise MediaError("the converted emoji is still larger than 256 KiB")
    return Prepared(png, "png", False)


def sanitize_sticker_name(raw: Optional[str]) -> str:
    """A 2-30 character sticker name."""
    text = unicodedata.normalize("NFKC", raw or "").strip()
    text = _FILE_SUFFIX.sub("", text)
    text = _STICKER_NAME_BAD.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" _-+")
    text = text[:STICKER_NAME_MAX].strip()
    return text if len(text) >= 2 else "sticker"


def sanitize_emoji_name(raw: Optional[str]) -> str:
    """A 2-32 character emoji name Discord accepts (``[a-z0-9_]``)."""
    text = unicodedata.normalize("NFKC", raw or "").strip().lower()
    text = _FILE_SUFFIX.sub("", text)
    text = _EMOJI_NAME_BAD.sub("_", text).strip("_")
    text = text[:EMOJI_NAME_MAX].strip("_")
    return text if len(text) >= 2 else "emoji"
