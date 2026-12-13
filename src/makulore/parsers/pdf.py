"""PDF parser using pypdf."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pypdf import PdfReader

MAX_PDF_PAGES = 1000
MAX_PDF_CHARS = 5_000_000


def parse_pdf_file(path: Path) -> tuple[str, dict[str, Any], str]:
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
        metadata: dict[str, Any] = {
            "page_count": total_pages,
            "author": str(getattr(info, "author", "") or "").strip(),
        }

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
            if text:
                if total_chars + len(text) > MAX_PDF_CHARS:
                    remaining = max(0, MAX_PDF_CHARS - total_chars)
                    if remaining:
                        sections.append(f"## Page {idx}\n\n{text[:remaining]}")
                    sections.append(f"_(Truncated at {MAX_PDF_CHARS} characters)_")
                    break
                total_chars += len(text)
                sections.append(f"## Page {idx}\n\n{text}")
            else:
                sections.append(f"## Page {idx}\n\n_(No extractable text on this page)_")

    return title or path.stem, metadata, "\n\n".join(sections)
