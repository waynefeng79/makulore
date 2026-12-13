"""Shared utility helpers for Makulore document and web parsers."""

from __future__ import annotations

import re
from pathlib import Path

from bs4 import BeautifulSoup
from markdownify import MarkdownConverter

_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_filename(
    filename: str,
    *,
    default: str = "upload.bin",
    max_len: int = 120,
) -> str:
    """Sanitize a client or email attachment filename while preserving its extension."""
    cleaned_raw = re.sub(r"[\x00-\x1f\x7f]+", "", filename.replace("\\", "/"))
    base = Path(cleaned_raw).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip("._ ")
    if not cleaned:
        return default
    if cleaned.split(".", 1)[0].upper() in _WIN_RESERVED_NAMES:
        cleaned = f"file_{cleaned}"
    if len(cleaned) > max_len:
        suffix = Path(cleaned).suffix[:20]
        stem = cleaned[: max(1, max_len - len(suffix))].rstrip("._ ") or "file"
        cleaned = f"{stem}{suffix}"
    return cleaned


def html_to_markdown(
    html: str,
    *,
    strip_tags: tuple[str, ...] = ("script", "style", "noscript", "svg", "iframe", "template"),
    prefer_main: bool = False,
) -> tuple[str, str]:
    """Convert HTML into (page_title, markdown_body) stripping noisy tags."""
    soup = BeautifulSoup(html, "html.parser")
    page_title = soup.title.get_text(" ", strip=True) if soup.title else ""
    if not page_title:
        first_h1 = soup.find("h1")
        if first_h1:
            page_title = first_h1.get_text(" ", strip=True)

    for tag in soup(list(strip_tags)):
        tag.decompose()
    for img in soup.find_all("img"):
        src_val = str(img.get("src") or "").strip().lower()
        if src_val.startswith("data:"):
            img.decompose()

    if prefer_main:
        target = soup.find("main")
        if target is None:
            articles = soup.find_all("article")
            target = articles[0] if len(articles) == 1 else (soup.body or soup)
    else:
        target = soup.body or soup
    md_body = MarkdownConverter(heading_style="ATX").convert_soup(target).strip()
    return page_title, md_body


def extract_markdown_h1(md_text: str) -> str:
    """Return the first top-level `# Heading` outside fenced code blocks."""
    in_fence = False
    for line in md_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence and stripped.startswith("# "):
            return stripped[2:].strip()
    return ""
