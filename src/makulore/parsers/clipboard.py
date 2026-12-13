"""Clipboard (Teams CF_HTML / plain text) and raw-text passage ingestion."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from makulore.models import ParsedDocument
from makulore.parsers import MAX_LOCAL_FILE_BYTES, compute_sha256
from makulore.parsers._utils import extract_markdown_h1, html_to_markdown, sanitize_filename
from makulore.parsers.media import MAX_IMAGE_PIXELS, SUPPORTED_IMAGE_EXTENSIONS
from makulore.parsers.web import _validate_http_url

_WIN_CLIPBOARD_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms

$text = [System.Windows.Forms.Clipboard]::GetText([System.Windows.Forms.TextDataFormat]::UnicodeText)
if ($null -eq $text) { $text = "" }

$html = ""
$obj = [System.Windows.Forms.Clipboard]::GetDataObject()
if ($null -ne $obj -and $obj.GetDataPresent("HTML Format")) {
    $raw = $obj.GetData("HTML Format")
    if ($raw -is [System.IO.MemoryStream]) {
        $html = [System.Text.Encoding]::UTF8.GetString($raw.ToArray())
    } elseif ($raw -is [byte[]]) {
        $html = [System.Text.Encoding]::UTF8.GetString($raw)
    } else {
        $html = [string]$raw
    }
}

Write-Output (@{ text = $text; html = $html } | ConvertTo-Json -Compress)
""".strip()

_START_FRAG = "<!--StartFragment-->"
_END_FRAG = "<!--EndFragment-->"


def extract_cf_html_fragment(raw_cf_html: str) -> str:
    """Strip Windows CF_HTML headers and extract the fragment HTML."""
    start_idx = raw_cf_html.find(_START_FRAG)
    if start_idx != -1:
        frag_start = start_idx + len(_START_FRAG)
        end_idx = raw_cf_html.find(_END_FRAG, frag_start)
        if end_idx != -1:
            return raw_cf_html[frag_start:end_idx].strip()
        return raw_cf_html[frag_start:].strip()
    tag_idx = raw_cf_html.find("<")
    return raw_cf_html[tag_idx:].strip() if tag_idx != -1 else raw_cf_html.strip()


def read_clipboard() -> tuple[str, str]:
    """Read (html_content, plain_text) from the OS clipboard."""
    html_content = ""
    plain_text = ""

    if os.name == "nt":
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-STA",
                    "-Command",
                    _WIN_CLIPBOARD_PS,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Timed out reading Windows clipboard") from exc
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"Failed to read Windows clipboard: {err}")
        raw_out = (proc.stdout or "").strip()
        if raw_out:
            try:
                payload = json.loads(raw_out.splitlines()[-1])
                if isinstance(payload, dict):
                    html_content = str(payload.get("html") or "")
                    plain_text = str(payload.get("text") or "")
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Unexpected clipboard response: {exc}") from exc
    elif sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["pbpaste"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Timed out reading clipboard via pbpaste") from exc
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to read clipboard via pbpaste: {proc.stderr.strip()}")
        plain_text = proc.stdout or ""
    else:
        found_tool = False
        for cmd in (
            ["wl-paste", "--no-newline"],
            ["xclip", "-selection", "clipboard", "-o"],
            ["xsel", "--clipboard", "--output"],
        ):
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                )
                found_tool = True
            except FileNotFoundError:
                continue
            except subprocess.TimeoutExpired:
                found_tool = True
                continue
            if proc.returncode == 0:
                plain_text = proc.stdout or ""
                break
        if not found_tool:
            raise RuntimeError("No supported clipboard utility found (tried wl-paste, xclip, xsel).")

    if not html_content.strip() and not plain_text.strip():
        raise ValueError("Clipboard is empty (no text or HTML found).")
    return html_content, plain_text


def read_clipboard_image(staging_dir: Path) -> Path | None:
    """Capture an image or single copied image file path from the OS clipboard, if present."""
    try:
        from PIL import Image, ImageGrab
    except Exception:
        return None

    try:
        grabbed = ImageGrab.grabclipboard()
    except Exception:
        return None

    if grabbed is None:
        return None

    staging_dir.mkdir(parents=True, exist_ok=True)
    if isinstance(grabbed, Image.Image):
        with grabbed:
            width, height = grabbed.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                return None
            dest = staging_dir / "clipboard-image.png"
            grabbed.save(dest, format="PNG")
            return dest

    if isinstance(grabbed, list) and len(grabbed) == 1:
        candidate = Path(str(grabbed[0]))
        if (
            candidate.exists()
            and candidate.is_file()
            and candidate.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
            and candidate.stat().st_size <= MAX_LOCAL_FILE_BYTES
        ):
            safe_name = sanitize_filename(
                candidate.name, default="clipboard-image" + candidate.suffix.lower()
            )
            dest = staging_dir / safe_name
            shutil.copy2(candidate, dest)
            return dest
    return None


def _infer_title(md_body: str, html_title: str, explicit_title: str, default_title: str) -> str:
    if explicit_title.strip():
        return explicit_title.strip()
    h1 = extract_markdown_h1(md_body)
    if h1:
        return h1
    if html_title.strip():
        return html_title.strip()
    for line in md_body.splitlines():
        cleaned = re.sub(r"^[>#\-*\s`]+", "", line).strip()
        if cleaned:
            return cleaned[:77] + "..." if len(cleaned) > 80 else cleaned
    return default_title


def build_text_document(
    plain_text: str,
    *,
    staging_dir: Path,
    html_content: str = "",
    title: str = "",
    url: str | None = None,
    origin: str = "clipboard",
) -> ParsedDocument:
    """Build a ParsedDocument from clipboard HTML/text or a raw text passage."""
    html_title = ""
    md_body = ""
    if html_content.strip():
        fragment = extract_cf_html_fragment(html_content)
        if fragment:
            html_title, md_body = html_to_markdown(
                fragment, strip_tags=("script", "style", "noscript")
            )
    if not md_body.strip():
        md_body = plain_text.strip()
    if not md_body.strip():
        raise ValueError("Input content is empty.")

    default_title = "Clipboard Note" if origin == "clipboard" else "Text Note"
    resolved_title = _infer_title(md_body, html_title, title, default_title)

    if url and url.strip():
        canonical_url = _validate_http_url(url)
        return ParsedDocument(
            source_type="url",
            title=resolved_title,
            canonical_url=canonical_url,
            mime_type="text/markdown",
            metadata={"provider": origin},
            parsed_markdown=md_body,
        )

    staging_dir.mkdir(parents=True, exist_ok=True)
    slug_base = sanitize_filename(
        re.sub(r"\s+", "-", resolved_title.lower()),
        default="note",
        max_len=80,
    )
    if slug_base.endswith(".md"):
        filename = slug_base
    else:
        filename = f"{slug_base}.md"
    dest = staging_dir / filename
    dest.write_text(md_body.rstrip() + "\n", encoding="utf-8", newline="\n")
    digest = compute_sha256(dest)
    return ParsedDocument(
        source_type="file",
        title=resolved_title,
        original_filename=dest.name,
        local_path=str(dest.resolve()),
        sha256=digest,
        mime_type="text/markdown",
        size_bytes=dest.stat().st_size,
        metadata={"provider": origin},
        parsed_markdown=md_body,
    )
