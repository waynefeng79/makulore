"""Safe image validation, preview downscaling, and embedded figure extraction."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from makulore.models import ParsedAttachment
from makulore.parsers._utils import sanitize_filename
from makulore.utils import escape_md_link_label

SUPPORTED_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
CANDIDATE_IMAGE_EXTENSIONS = SUPPORTED_IMAGE_EXTENSIONS | {".bmp", ".tif", ".tiff"}

IMAGE_MIME_BY_EXT: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

IMAGE_EXT_BY_FORMAT: dict[str, str] = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "WEBP": ".webp",
    "GIF": ".gif",
}

IMAGE_EXT_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

MAX_IMAGE_FILE_BYTES = 100 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_PREVIEW_DIM = 2048
MAX_MCP_IMAGE_DIM = 1600
MIN_EMBEDDED_IMAGE_DIM = 150
MIN_EMBEDDED_IMAGE_BYTES = 256
MAX_EMBEDDED_IMAGES = 40
MAX_SINGLE_EMBEDDED_IMAGE_BYTES = 20 * 1024 * 1024

if Image.MAX_IMAGE_PIXELS is None or Image.MAX_IMAGE_PIXELS > MAX_IMAGE_PIXELS:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


def is_candidate_image(filename: str, mime_type: str = "") -> bool:
    """Return True when MIME type or filename indicates a supported raster image candidate."""
    ctype = (mime_type or "").split(";", 1)[0].strip().lower()
    if ctype.startswith("image/"):
        return ctype != "image/svg+xml"
    return Path(filename).suffix.lower() in CANDIDATE_IMAGE_EXTENSIONS


def _check_pixel_budget(width: int, height: int, filename: str) -> None:
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions ({width}x{height}) for {filename!r}")
    if width * height > MAX_IMAGE_PIXELS:
        raise ValueError(
            f"Image {filename!r} ({width}x{height}) exceeds maximum pixel limit ({MAX_IMAGE_PIXELS:,})"
        )


def _effective_dimensions(img: Image.Image) -> tuple[int, int]:
    width, height = img.size
    try:
        exif = img.getexif()
        if exif and exif.get(274) in {5, 6, 7, 8}:
            return height, width
    except Exception:
        pass
    return width, height


def _normalize_and_encode_png(
    img: Image.Image, *, max_dim: int | None = None
) -> tuple[bytes, int, int]:
    normalized = ImageOps.exif_transpose(img)
    if normalized.mode not in ("RGB", "RGBA", "L", "LA"):
        normalized = normalized.convert("RGBA" if "A" in normalized.getbands() else "RGB")
    if max_dim is not None and max(normalized.size) > max_dim:
        normalized.thumbnail((max_dim, max_dim))
    out_w, out_h = normalized.size
    buf = io.BytesIO()
    normalized.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), out_w, out_h


def _read_bounded_image_bytes(path: Path) -> bytes:
    size = path.stat().st_size
    if size > MAX_IMAGE_FILE_BYTES:
        raise ValueError(
            f"Image {path.name!r} exceeds maximum allowed size of "
            f"{MAX_IMAGE_FILE_BYTES // (1024 * 1024)} MiB"
        )
    return path.read_bytes()


def validate_and_inspect_image_bytes(
    data: bytes,
    *,
    allow_transcode: bool = False,
    filename: str = "image",
) -> tuple[bytes, str, str, int, int, str]:
    """Validate image bytes safely and return `(bytes, ext, mime, width, height, format)`."""
    if not data:
        raise ValueError(f"Empty image data for {filename!r}")
    try:
        with Image.open(io.BytesIO(data)) as opened:
            fmt = (opened.format or "").upper()
            raw_w, raw_h = opened.size
            _check_pixel_budget(raw_w, raw_h, filename)
            opened.load()
            width, height = _effective_dimensions(opened)
            if fmt in IMAGE_EXT_BY_FORMAT:
                ext = IMAGE_EXT_BY_FORMAT[fmt]
                mime = IMAGE_MIME_BY_EXT[ext]
                return data, ext, mime, width, height, fmt
            if allow_transcode:
                png_bytes, out_w, out_h = _normalize_and_encode_png(opened)
                return png_bytes, ".png", "image/png", out_w, out_h, "PNG"
            raise ValueError(f"Unsupported image format {fmt or 'unknown'!r} for {filename!r}")
    except ValueError:
        raise
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"Invalid or unsafe image {filename!r}: {exc}") from exc


def parse_image_file(
    path: Path,
    *,
    staging_dir: Path | None = None,
) -> tuple[str, dict[str, Any], str, str]:
    """Validate a standalone local image and optionally create a downscaled inspection preview."""
    raw = _read_bounded_image_bytes(path)
    resolved = path.resolve()
    inspect_path = resolved
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            fmt = (opened.format or "").upper()
            if fmt not in IMAGE_EXT_BY_FORMAT:
                raise ValueError(f"Unsupported image format {fmt or 'unknown'!r} for {path.name!r}")
            raw_w, raw_h = opened.size
            _check_pixel_budget(raw_w, raw_h, path.name)
            opened.load()
            width, height = _effective_dimensions(opened)
            ext = IMAGE_EXT_BY_FORMAT[fmt]
            mime = IMAGE_MIME_BY_EXT[ext]
            if staging_dir is not None and max(width, height) > MAX_PREVIEW_DIM:
                staging_dir.mkdir(parents=True, exist_ok=True)
                safe_stem = sanitize_filename(path.stem, default="image", max_len=80)
                preview_dest = staging_dir / f"preview_{safe_stem}.png"
                preview_bytes, _, _ = _normalize_and_encode_png(opened, max_dim=MAX_PREVIEW_DIM)
                preview_dest.write_bytes(preview_bytes)
                inspect_path = preview_dest.resolve()
    except ValueError:
        raise
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"Invalid or unsafe image {path.name!r}: {exc}") from exc

    title = path.stem or path.name
    metadata: dict[str, Any] = {
        "media_type": "image",
        "width": width,
        "height": height,
        "format": fmt,
        "inspect_path": str(inspect_path),
    }
    safe_alt = escape_md_link_label(title)
    parsed_md = (
        f"![{safe_alt}](asset://primary)\n\n"
        f"_(Image source: {width}x{height} {fmt}; inspect `{inspect_path}` to extract knowledge records.)_"
    )
    return title, metadata, parsed_md, mime


def stage_embedded_image(
    data: bytes,
    *,
    staging_dir: Path,
    ref_id: str,
    stem_hint: str,
    locator: str,
    seen_sha256: set[str],
    count_so_far: int,
) -> ParsedAttachment | None:
    """Validate, filter noise, deduplicate, and stage an embedded document image."""
    if count_so_far >= MAX_EMBEDDED_IMAGES:
        return None
    if len(data) < MIN_EMBEDDED_IMAGE_BYTES or len(data) > MAX_SINGLE_EMBEDDED_IMAGE_BYTES:
        return None
    try:
        img_bytes, ext, mime, width, height, fmt = validate_and_inspect_image_bytes(
            data, allow_transcode=True, filename=stem_hint
        )
    except ValueError:
        return None
    if width < MIN_EMBEDDED_IMAGE_DIM or height < MIN_EMBEDDED_IMAGE_DIM:
        return None

    digest = hashlib.sha256(img_bytes).hexdigest()
    if digest in seen_sha256:
        return None
    seen_sha256.add(digest)

    assets_dir = staging_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = sanitize_filename(Path(stem_hint).stem or ref_id, default=ref_id, max_len=60)
    filename = f"{ref_id}_{safe_stem}{ext}"
    dest = assets_dir / filename
    dest.write_bytes(img_bytes)

    return ParsedAttachment(
        ref_id=ref_id,
        original_filename=filename,
        local_path=str(dest.resolve()),
        sha256=digest,
        mime_type=mime,
        size_bytes=len(img_bytes),
        metadata={
            "media_type": "image",
            "width": width,
            "height": height,
            "format": fmt,
            "locator": locator,
            "inspect_path": str(dest.resolve()),
        },
        parsed_markdown="",
    )


def encode_image_bytes_for_mcp(
    raw: bytes,
    *,
    filename: str = "image",
    max_dim: int = MAX_MCP_IMAGE_DIM,
) -> tuple[bytes, str, int, int]:
    """Validate and encode image bytes in one decode pass for MCP `ImageContent`, downscaling if needed."""
    if not raw:
        raise ValueError(f"Empty image data for {filename!r}")
    if len(raw) > MAX_IMAGE_FILE_BYTES:
        raise ValueError(
            f"Image {filename!r} exceeds maximum allowed size of "
            f"{MAX_IMAGE_FILE_BYTES // (1024 * 1024)} MiB"
        )
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            fmt = (opened.format or "").upper()
            if fmt not in IMAGE_EXT_BY_FORMAT:
                raise ValueError(f"Unsupported image format {fmt or 'unknown'!r} for {filename!r}")
            raw_w, raw_h = opened.size
            _check_pixel_budget(raw_w, raw_h, filename)
            opened.load()
            width, height = _effective_dimensions(opened)
            if max(width, height) <= max_dim:
                ext = IMAGE_EXT_BY_FORMAT[fmt]
                return raw, IMAGE_MIME_BY_EXT[ext], width, height
            png_bytes, out_w, out_h = _normalize_and_encode_png(opened, max_dim=max_dim)
            return png_bytes, "image/png", out_w, out_h
    except ValueError:
        raise
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"Invalid or unsafe image {filename!r}: {exc}") from exc


def encode_image_for_mcp(path: Path, *, max_dim: int = MAX_MCP_IMAGE_DIM) -> tuple[bytes, str, int, int]:
    """Load an image file safely in one decode pass for MCP `ImageContent`, downscaling if needed."""
    raw = _read_bounded_image_bytes(path)
    return encode_image_bytes_for_mcp(raw, filename=path.name, max_dim=max_dim)
