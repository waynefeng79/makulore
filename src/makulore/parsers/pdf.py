"""PDF parser using pypdf."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pypdf import PdfReader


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

        metadata: dict[str, Any] = {
            "page_count": len(reader.pages),
            "author": str(getattr(info, "author", "") or "").strip(),
        }

        sections: list[str] = []
        if not reader.pages:
            sections.append("_(Empty PDF: 0 pages)_")
        for idx, page in enumerate(reader.pages, start=1):
            try:
                text = (page.extract_text() or "").strip()
            except Exception:
                text = ""
            if text:
                sections.append(f"## Page {idx}\n\n{text}")
            else:
                sections.append(f"## Page {idx}\n\n_(No extractable text on this page)_")

    return title or path.stem, metadata, "\n\n".join(sections)
