"""Plain text, Markdown, and JSON file parsers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from makulore.parsers._utils import extract_markdown_h1


def parse_text_file(path: Path) -> tuple[str, dict[str, Any], str]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    ext = path.suffix.lower()
    metadata: dict[str, Any] = {"extension": ext, "line_count": len(raw.splitlines())}

    if ext == ".json":
        try:
            parsed = json.loads(raw)
            pretty = json.dumps(parsed, indent=2, ensure_ascii=False)
            if isinstance(parsed, dict):
                metadata["top_level_keys"] = list(parsed.keys())[:50]
            body = f"```json\n{pretty}\n```"
        except json.JSONDecodeError:
            body = f"```json\n{raw}\n```"
        return path.stem, metadata, body

    title = extract_markdown_h1(raw) if ext in {".md", ".markdown"} else ""
    return title or path.stem, metadata, raw.strip()
