"""Document and web content parsers for Makulore client ingestion."""

from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path

from makulore.models import ParsedDocument
from makulore.parsers.media import SUPPORTED_IMAGE_EXTENSIONS

SUPPORTED_LOCAL_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".json",
    ".pdf",
    ".docx",
    ".xlsx",
    ".pptx",
    ".eml",
    ".msg",
    *SUPPORTED_IMAGE_EXTENSIONS,
}
MAX_LOCAL_FILE_BYTES = 100 * 1024 * 1024


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_local_file(
    path: Path,
    *,
    staging_dir: Path | None = None,
    extract_attachments: bool = True,
) -> ParsedDocument:
    """Parse a supported local file into a ParsedDocument."""
    resolved = path.resolve()
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    ext = resolved.suffix.lower()
    if ext not in SUPPORTED_LOCAL_EXTENSIONS:
        raise ValueError(
            f"Unsupported file extension {ext!r}. Supported: {', '.join(sorted(SUPPORTED_LOCAL_EXTENSIONS))}"
        )

    size_bytes = resolved.stat().st_size
    if size_bytes > MAX_LOCAL_FILE_BYTES:
        raise ValueError(
            f"File {resolved.name} exceeds maximum allowed size of "
            f"{MAX_LOCAL_FILE_BYTES // (1024 * 1024)} MiB"
        )
    sha256 = compute_sha256(resolved)
    mime_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    attachments = []

    canonical_url: str | None = None
    try:
        if ext in SUPPORTED_IMAGE_EXTENSIONS:
            from makulore.parsers.media import parse_image_file

            title, metadata, md_body, mime_type = parse_image_file(
                resolved, staging_dir=staging_dir
            )
        elif ext in {".txt", ".md", ".markdown", ".json"}:
            from makulore.parsers.text import parse_text_file

            title, metadata, md_body = parse_text_file(resolved)
        elif ext == ".pdf":
            from makulore.parsers.pdf import parse_pdf_with_images

            title, metadata, md_body, attachments = parse_pdf_with_images(
                resolved,
                staging_dir=staging_dir,
                extract_images=extract_attachments,
            )
            mime_type = "application/pdf"
        elif ext == ".docx":
            from makulore.parsers.office import parse_docx_with_images

            title, metadata, md_body, attachments = parse_docx_with_images(
                resolved,
                staging_dir=staging_dir,
                extract_images=extract_attachments,
            )
        elif ext == ".xlsx":
            from makulore.parsers.office import parse_xlsx_file

            title, metadata, md_body = parse_xlsx_file(resolved)
        elif ext == ".pptx":
            from makulore.parsers.office import parse_pptx_with_images

            title, metadata, md_body, attachments = parse_pptx_with_images(
                resolved,
                staging_dir=staging_dir,
                extract_images=extract_attachments,
            )
        else:
            from makulore.parsers.email_parser import parse_email_file

            title, metadata, md_body, attachments = parse_email_file(
                resolved,
                staging_dir=staging_dir,
                extract_attachments=extract_attachments,
            )
            canonical_url = str(metadata.get("canonical_email_id") or "") or None
    except (ValueError, FileNotFoundError, OSError, RuntimeError):
        raise
    except Exception as exc:
        raise ValueError(f"Failed to parse {resolved.name}: {exc}") from exc

    return ParsedDocument(
        source_type="file",
        title=title or resolved.name,
        original_filename=resolved.name,
        local_path=str(resolved),
        canonical_url=canonical_url,
        sha256=sha256,
        mime_type=mime_type,
        size_bytes=size_bytes,
        metadata=metadata,
        parsed_markdown=md_body,
        attachments=attachments,
    )
