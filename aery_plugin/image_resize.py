"""Image resizing/compression helpers for LLM transport.

Mirrors the main Aery agent's ``coding-agent/src/utils/image-resize.ts``:
downscale to a max edge and re-encode, shrinking until the byte budget is met,
so providers never receive multi-megabyte inline payloads (which surface as
HTTP 400 from Cloud Code Assist / Antigravity and friends).
"""

import base64
import io
import logging

logger = logging.getLogger(__name__)

# Mirrors main Aery image-resize.ts defaults: Anthropic's internal 1568px
# recommendation, with an aggressive ~500 KB budget so multi-image contexts
# stay compact.
MAX_EDGE_PX = 1568
MAX_BYTES = 500 * 1024
JPEG_QUALITY = 80

# Ladder retried when the first encode still exceeds the byte budget
# (mirrors image-resize.ts qualitySteps/scaleSteps).
_QUALITY_STEPS = (70, 60, 50, 40)
_SCALE_STEPS = (1.0, 0.75, 0.5, 0.35, 0.25)


def _qimage_available() -> bool:
    try:
        from qgis.PyQt.QtGui import QImage  # noqa: F401
        return True
    except Exception:
        return False


def resize_image_data_uri(
    data_uri: str,
    max_edge: int = MAX_EDGE_PX,
    max_bytes: int = MAX_BYTES,
) -> str:
    """Resize/re-encode a ``data:image/...;base64,...`` URI within budget.

    Prefers QImage (always present inside QGIS); falls back to Pillow when
    running outside the QGIS runtime (e.g. unit tests). Returns the input
    unchanged when it already fits or when no encoder is available.
    """
    if not isinstance(data_uri, str) or not data_uri.startswith("data:image/"):
        return data_uri
    try:
        header, _, b64 = data_uri.partition(",")
        if not b64:
            return data_uri
        mime = header[5:].split(";")[0]
        raw = base64.b64decode(b64)
        if len(raw) <= max_bytes / 4:
            # Comfortable fast path (mirrors main Aery): don't re-encode.
            return data_uri

        if _qimage_available():
            return _resize_with_qimage(data_uri, raw, mime, max_edge, max_bytes)
        return _resize_with_pillow(data_uri, raw, mime, max_edge, max_bytes)
    except Exception:
        logger.debug("Image resize failed; sending original", exc_info=True)
        return data_uri


def _resize_with_qimage(data_uri: str, raw: bytes, mime: str, max_edge: int, max_bytes: int) -> str:
    """Resize via Qt (QImage/QBuffer). Present in every QGIS runtime."""
    from qgis.PyQt.QtCore import QBuffer, QIODevice
    from qgis.PyQt.QtGui import QImage

    img = QImage.fromData(raw)
    if img.isNull():
        return data_uri
    width, height = img.width(), img.height()
    if width <= max_edge and height <= max_edge and len(raw) <= max_bytes:
        return data_uri

    tw, th = _fit_dimensions(width, height, max_edge)
    scaled = img.scaled(tw, th)

    def encode(quality: int, scale: float) -> bytes | None:
        final_w = max(1, int(tw * scale))
        final_h = max(1, int(th * scale))
        source = scaled if scale == 1.0 else img.scaled(final_w, final_h)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        source.save(buf, "JPEG", quality)
        return bytes(buf.data())

    return _run_ladder(encode, data_uri, max_bytes)


def _resize_with_pillow(data_uri: str, raw: bytes, mime: str, max_edge: int, max_bytes: int) -> str:
    """Resize via Pillow for non-QGIS runtimes (tests, engine tooling)."""
    from PIL import Image

    img = Image.open(io.BytesIO(raw))
    width, height = img.size
    if width <= max_edge and height <= max_edge and len(raw) <= max_bytes:
        return data_uri

    tw, th = _fit_dimensions(width, height, max_edge)
    rgb = img.convert("RGB")

    def encode(quality: int, scale: float) -> bytes | None:
        final_w = max(1, int(tw * scale))
        final_h = max(1, int(th * scale))
        resized = rgb.resize((final_w, final_h))
        out = io.BytesIO()
        resized.save(out, format="JPEG", quality=quality)
        return out.getvalue()

    return _run_ladder(encode, data_uri, max_bytes)


def _run_ladder(encode, data_uri: str, max_bytes: int) -> str:
    """Walk the quality/scale ladder; return the first encode within budget.

    If no step fits (pathological aspect ratios, floor of the ladder), return
    the smallest successful encode rather than the multi-megabyte original.
    """
    best_uri = data_uri
    best_len = None
    for quality in (JPEG_QUALITY, *_QUALITY_STEPS):
        for scale in _SCALE_STEPS:
            encoded = encode(quality, scale)
            if encoded is None:
                continue
            if len(encoded) <= max_bytes:
                return "data:image/jpeg;base64," + base64.b64encode(encoded).decode()
            if best_len is None or len(encoded) < best_len:
                best_len = len(encoded)
                best_uri = "data:image/jpeg;base64," + base64.b64encode(encoded).decode()
    return best_uri


def _fit_dimensions(width: int, height: int, max_edge: int) -> tuple[int, int]:
    """Scale (width, height) proportionally so neither edge exceeds max_edge."""
    if width <= max_edge and height <= max_edge:
        return width, height
    if width >= height:
        return max_edge, max(1, round(height * max_edge / width))
    return max(1, round(width * max_edge / height)), max_edge
