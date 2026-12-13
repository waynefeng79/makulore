"""PDF parser using pypdf with optional deduplicated figure extraction."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pypdf import PdfReader

from makulore.models import ParsedAttachment
from makulore.parsers.media import stage_embedded_image

MAX_PDF_PAGES = 1000
MAX_PDF_CHARS = 5_000_000


def parse_pdf_with_images(
    path: Path,
    *,
    staging_dir: Path | None = None,
    extract_images: bool = True,
) -> tuple[str, dict[str, Any], str, list[ParsedAttachment]]:
    """Parse PDF text page-by-page and stage meaningful embedded figures into `staging_dir`."""
    attachments: list[ParsedAttachment] = []
    seen_sha256: set[str] = set()

    with path.open("rb") as handle:
        reader = PdfReader(handle)
        if reader.is_encrypted:
            try:
                decrypted = reader.decrypt("")
            except Exception as exc:
                raise ValueError(
                    f"PDF is encrypted and cannot be parsed: {path.name}"
                ) from exc
            if not decrypted:
                raise ValueError(f"PDF is password-protected and cannot be parsed: {path.name}")
        info = reader.metadata
        title = ""
        if info and getattr(info, "title", None):
            title = str(info.title).strip()

        total_pages = len(reader.pages)
        sections: list[str] = []
        if not total_pages:
            sections.append("_(Empty PDF: 0 pages)_")
        total_chars = 0
        for idx, page in enumerate(reader.pages, start=1):
            if idx > MAX_PDF_PAGES:
                sections.append(f"_(Truncated at {MAX_PDF_PAGES} pages)_")
                break
            try:
                text = (page.extract_text() or "").strip()
            except Exception:
                text = ""

            page_img_markers: list[str] = []
            if extract_images and staging_dir is not None:
                try:
                    page_images = list(getattr(page, "images", []) or [])
                except Exception:
                    page_images = []
                page_fig_num = 0
                for raw_img in page_images:
                    img_data = getattr(raw_img, "data", b"")
                    if not isinstance(img_data, (bytes, bytearray)) or not img_data:
                        continue
                    next_fig_num = page_fig_num + 1
                    ref_id = f"img-{len(attachments) + 1}"
                    locator = f"Page {idx} / Figure {next_fig_num}"
                    att = stage_embedded_image(
                        bytes(img_data),
                        staging_dir=staging_dir,
                        ref_id=ref_id,
                        stem_hint=str(
                            getattr(raw_img, "name", None) or f"page_{idx}_fig_{next_fig_num}"
                        ),
                        locator=locator,
                        seen_sha256=seen_sha256,
                        count_so_far=len(attachments),
                    )
                    if att is not None:
                        page_fig_num = next_fig_num
                        attachments.append(att)
                        page_img_markers.append(
                            f"![Page {idx} Figure {next_fig_num}](asset://{att.ref_id})"
                        )

            img_block = "\n\n".join(page_img_markers)
            if text:
                if total_chars + len(text) > MAX_PDF_CHARS:
                    remaining = max(0, MAX_PDF_CHARS - total_chars)
                    if remaining:
                        part = f"## Page {idx}\n\n{text[:remaining]}"
                        if img_block:
                            part += f"\n\n{img_block}"
                        sections.append(part)
                    sections.append(f"_(Truncated at {MAX_PDF_CHARS} characters)_")
                    break
                total_chars += len(text)
                part = f"## Page {idx}\n\n{text}"
                if img_block:
                    part += f"\n\n{img_block}"
                sections.append(part)
            elif img_block:
                sections.append(f"## Page {idx}\n\n{img_block}")
            else:
                sections.append(f"## Page {idx}\n\n_(No extractable text on this page)_")

    metadata: dict[str, Any] = {
        "page_count": total_pages,
        "author": str(getattr(info, "author", "") or "").strip(),
    }
    if attachments:
        metadata["extracted_image_count"] = len(attachments)
    return title or path.stem, metadata, "\n\n".join(sections), attachments


def parse_pdf_file(path: Path) -> tuple[str, dict[str, Any], str]:
    """Parse PDF text page-by-page (3-tuple wrapper preserving backward compatibility)."""
    title, metadata, md_body, _ = parse_pdf_with_images(
        path, staging_dir=None, extract_images=False
    )
    return title, metadata, md_body
