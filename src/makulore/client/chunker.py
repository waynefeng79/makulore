"""Passage-first Markdown chunking and staging helpers for ingestion."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from makulore.models import SourceChunk
from makulore.utils import truncate_text

DEFAULT_MAX_CHUNK_CHARS = 12_000
PREVIEW_CHARS = 240

_VALID_CHUNK_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_PAGE_RE = re.compile(r"^##\s+Page\s+(\d+)\b.*$")
_SLIDE_RE = re.compile(r"^##\s+Slide\s+(\d+)\b.*$")
_SHEET_RE = re.compile(r"^##\s+Sheet:\s*(.+?)\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^(```|~~~)")
_TABLE_SEP_RE = re.compile(r"^\|[\s:|-]+\|?\s*$")


@dataclass(slots=True)
class _Passage:
    kind: Literal["preamble", "heading", "slide", "sheet", "page"]
    level: int
    label: str
    text: str
    heading_path: list[str] = field(default_factory=list)
    ancestor_lines: list[str] = field(default_factory=list)
    pages: list[int] = field(default_factory=list)


def _make_preview(text: str) -> str:
    return truncate_text(text, PREVIEW_CHARS)


def _truncate_label(label: str, limit: int = 80) -> str:
    return truncate_text(label, limit)


class _FenceTracker:
    """Track opening/closing backtick or tilde code fence state line by line."""

    def __init__(self) -> None:
        self.in_fence = False
        self.fence_char = ""

    def step(self, line: str) -> bool:
        """Advance fence state for `line`; returns True if `line` is a fence delimiter."""
        fence_m = _FENCE_RE.match(line.strip())
        if not fence_m:
            return False
        marker = fence_m.group(1)
        if not self.in_fence:
            self.in_fence = True
            self.fence_char = marker[0]
        elif marker[0] == self.fence_char:
            self.in_fence = False
            self.fence_char = ""
        return True


def _has_structural_passages(lines: list[str]) -> bool:
    tracker = _FenceTracker()
    for line in lines:
        if tracker.step(line) or tracker.in_fence or _PAGE_RE.match(line):
            continue
        if _SLIDE_RE.match(line) or _SHEET_RE.match(line) or _HEADING_RE.match(line):
            return True
    return False


def _split_paragraph_blocks_fence_aware(lines: list[str]) -> list[list[str]]:
    blocks: list[list[str]] = []
    cur: list[str] = []
    tracker = _FenceTracker()

    for line in lines:
        if tracker.step(line):
            cur.append(line)
            continue

        if not tracker.in_fence and not line.strip():
            if cur:
                blocks.append(cur)
                cur = []
            continue

        cur.append(line)

    if cur:
        blocks.append(cur)
    return blocks


def _parse_passages(text: str) -> list[_Passage]:
    lines = text.split("\n")
    if not _has_structural_passages(lines):
        # Unstructured / plain page-marked text: split at paragraph boundaries while tracking active pages
        passages: list[_Passage] = []
        blocks = _split_paragraph_blocks_fence_aware(lines)
        current_page: int | None = None
        pending_page_lines: list[str] = []
        pending_pages: list[int] = []

        for block in blocks:
            # Check if block consists purely of page markers (outside code fences)
            non_page_lines: list[str] = []
            tracker = _FenceTracker()
            for ln in block:
                if tracker.step(ln) or tracker.in_fence:
                    non_page_lines.append(ln)
                    continue
                if pm := _PAGE_RE.match(ln):
                    pnum = int(pm.group(1))
                    current_page = pnum
                    if pnum not in pending_pages:
                        pending_pages.append(pnum)
                else:
                    non_page_lines.append(ln)
            if not non_page_lines:
                pending_page_lines.extend(block)
                continue

            combined_lines = [*pending_page_lines, *block] if pending_page_lines else block
            block_pages = list(pending_pages)
            if current_page is not None and current_page not in block_pages:
                block_pages.insert(0, current_page)
            pending_page_lines = []
            pending_pages = []
            passages.append(
                _Passage(
                    kind="page" if block_pages else "preamble",
                    level=0,
                    label=str(block_pages[0]) if block_pages else "",
                    text="\n".join(combined_lines),
                    pages=block_pages,
                )
            )

        if pending_page_lines:
            passages.append(
                _Passage(
                    kind="page",
                    level=0,
                    label=str(pending_pages[0]) if pending_pages else "",
                    text="\n".join(pending_page_lines),
                    pages=pending_pages,
                )
            )
        return passages or [_Passage(kind="preamble", level=0, label="", text=text)]

    passages = []
    heading_stack: list[tuple[int, str, str]] = []
    current_page = None
    cur_kind: Literal["preamble", "heading", "slide", "sheet", "page"] = "preamble"
    cur_level = 0
    cur_label = ""
    cur_path: list[str] = []
    cur_ancestors: list[str] = []
    cur_pages: list[int] = []
    cur_lines: list[str] = []
    tracker = _FenceTracker()

    def add_page(target_pages: list[int], page_num: int) -> None:
        if page_num not in target_pages:
            target_pages.append(page_num)

    def flush(*, detach_trailing_pages: bool = False) -> None:
        if not cur_lines:
            return
        if detach_trailing_pages:
            # If a heading/slide/sheet starts right after "## Page N", don't attribute that page to the previous passage
            idx = len(cur_lines)
            saw_page = False
            while idx > 0:
                ln = cur_lines[idx - 1]
                if not ln.strip():
                    idx -= 1
                elif _PAGE_RE.match(ln):
                    saw_page = True
                    idx -= 1
                else:
                    break
            if saw_page:
                del cur_lines[idx:]
                # Recompute pages remaining in cur_lines; keep opening page if passage inherited one
                text_pages = _extract_pages_from_text("\n".join(cur_lines))
                first_page = cur_pages[0] if cur_pages else None
                cur_pages.clear()
                if first_page is not None and first_page not in text_pages and (
                    idx > 0 and not _PAGE_RE.match(cur_lines[0])
                ):
                    cur_pages.append(first_page)
                for pnum in text_pages:
                    if pnum not in cur_pages:
                        cur_pages.append(pnum)
        # If preamble has only blank lines and page markers, carry page metadata without emitting an empty chunk
        if cur_kind == "preamble" and not any(
            ln.strip() and not _PAGE_RE.match(ln) for ln in cur_lines
        ):
            return
        passages.append(
            _Passage(
                kind=cur_kind,
                level=cur_level,
                label=cur_label,
                text="\n".join(cur_lines),
                heading_path=list(cur_path),
                ancestor_lines=list(cur_ancestors),
                pages=list(cur_pages),
            )
        )

    for line in lines:
        if tracker.step(line):
            cur_lines.append(line)
            continue

        if not tracker.in_fence:
            if m := _PAGE_RE.match(line):
                current_page = int(m.group(1))
                add_page(cur_pages, current_page)
                cur_lines.append(line)
                continue
            if m := _SLIDE_RE.match(line):
                flush(detach_trailing_pages=True)
                heading_stack = []
                cur_kind, cur_level, cur_label = "slide", 2, m.group(1)
                cur_path, cur_ancestors = [], []
                cur_pages = [current_page] if current_page is not None else []
                cur_lines = [line]
                continue
            if m := _SHEET_RE.match(line):
                flush(detach_trailing_pages=True)
                heading_stack = []
                cur_kind, cur_level, cur_label = "sheet", 2, m.group(1).strip()
                cur_path, cur_ancestors = [], []
                cur_pages = [current_page] if current_page is not None else []
                cur_lines = [line]
                continue
            if m := _HEADING_RE.match(line):
                flush(detach_trailing_pages=True)
                level = len(m.group(1))
                label = m.group(2).strip()
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                ancestors = [raw for _, _, raw in heading_stack]
                heading_stack.append((level, label, line))
                cur_kind, cur_level, cur_label = "heading", level, label
                cur_path = [lbl for _, lbl, _ in heading_stack]
                cur_ancestors = ancestors
                cur_pages = [current_page] if current_page is not None else []
                cur_lines = [line]
                continue

        cur_lines.append(line)

    flush()
    return passages


def _extract_pages_from_text(text: str) -> list[int]:
    pages: list[int] = []
    tracker = _FenceTracker()
    for line in text.split("\n"):
        if tracker.step(line) or tracker.in_fence:
            continue
        if m := _PAGE_RE.match(line):
            num = int(m.group(1))
            if num not in pages:
                pages.append(num)
    return pages


def _first_page_marker_index(text: str) -> int:
    """Return the character offset of the first non-fenced page marker, or -1."""
    tracker = _FenceTracker()
    offset = 0
    for line in text.split("\n"):
        if not tracker.step(line) and not tracker.in_fence and _PAGE_RE.match(line):
            return offset
        offset += len(line) + 1
    return -1


def _format_page_range(pages: list[int]) -> str:
    if not pages:
        return ""
    if len(pages) == 1:
        return f"Page {pages[0]}"
    return f"Pages {pages[0]}-{pages[-1]}"


def _format_passage_locator(
    passages: list[_Passage],
    chunk_text: str,
    *,
    explicit_pages: list[int] | None = None,
) -> str:
    if explicit_pages is not None:
        pages = explicit_pages
    else:
        pages = []
        for p in passages:
            for num in p.pages:
                if num not in pages:
                    pages.append(num)
        for num in _extract_pages_from_text(chunk_text):
            if num not in pages:
                pages.append(num)
    page_tag = _format_page_range(pages)

    tagged = [p for p in passages if p.kind in {"heading", "slide", "sheet"}]
    if not tagged:
        return page_tag

    kinds = {p.kind for p in tagged}
    if kinds == {"slide"}:
        first, last = tagged[0].label, tagged[-1].label
        struct_tag = f"Slide {first}" if first == last else f"Slides {first}-{last}"
    elif kinds == {"sheet"}:
        unique = list(dict.fromkeys(p.label for p in tagged))
        if len(unique) == 1:
            struct_tag = _truncate_label(f"Sheet: {unique[0]}")
        elif len(unique) <= 3:
            struct_tag = _truncate_label(f"Sheets: {', '.join(unique)}")
        else:
            struct_tag = _truncate_label(
                f"Sheets: {unique[0]}, {unique[1]} (+{len(unique) - 2} more)"
            )
    else:
        first_path = " > ".join(tagged[0].heading_path) if tagged[0].heading_path else tagged[0].label
        last_path = " > ".join(tagged[-1].heading_path) if tagged[-1].heading_path else tagged[-1].label
        if len(tagged) == 1 or first_path == last_path:
            struct_tag = _truncate_label(first_path)
        elif (
            len(tagged) >= 2
            and tagged[0].heading_path
            and all(
                len(p.heading_path) >= len(tagged[0].heading_path)
                and p.heading_path[: len(tagged[0].heading_path)] == tagged[0].heading_path
                for p in tagged[1:]
            )
        ):
            if len(tagged) == 2:
                struct_tag = _truncate_label(last_path)
            else:
                struct_tag = _truncate_label(
                    f"{first_path} > {tagged[1].label} .. {tagged[-1].label}"
                )
        else:
            struct_tag = _truncate_label(f"{first_path} .. {last_path}")

    if page_tag and struct_tag:
        return f"{struct_tag} ({page_tag})"
    return struct_tag or page_tag


@dataclass(slots=True)
class _SectionNode:
    """Tree node representing a heading section (and its nested subsections) or a flat passage."""

    passage: _Passage
    children: list[_SectionNode] = field(default_factory=list)
    subtree_passages: list[_Passage] = field(default_factory=list)
    subtree_chars: int = 0


def _build_section_tree(passages: list[_Passage]) -> list[_SectionNode]:
    """Arrange flat parsed passages into a heading hierarchy tree."""
    roots: list[_SectionNode] = []
    stack: list[_SectionNode] = []

    for passage in passages:
        node = _SectionNode(passage=passage)
        if passage.kind == "heading":
            while stack and stack[-1].passage.level >= passage.level:
                stack.pop()
            if stack:
                stack[-1].children.append(node)
            else:
                roots.append(node)
            stack.append(node)
        else:
            stack.clear()
            roots.append(node)

    def _compute_metrics(node: _SectionNode) -> None:
        flat: list[_Passage] = [node.passage]
        for child in node.children:
            _compute_metrics(child)
            flat.extend(child.subtree_passages)
        node.subtree_passages = flat
        node.subtree_chars = sum(len(p.text) for p in flat) + 2 * (len(flat) - 1)

    for root in roots:
        _compute_metrics(root)
    return roots


def _compute_breadcrumb_prefix(
    first_passage: _Passage, content_len: int, max_chars: int
) -> str:
    if not first_passage.ancestor_lines:
        return ""
    candidate = "\n".join(first_passage.ancestor_lines)
    if len(candidate) + 80 <= max_chars and len(candidate) + 2 + content_len <= max_chars:
        return candidate
    return ""


def _is_ancestor_prefix_of(cur_passages: list[_Passage], target: _Passage) -> bool:
    if not cur_passages or target.kind != "heading":
        return False
    return all(
        p.kind == "heading"
        and len(p.heading_path) < len(target.heading_path)
        and target.heading_path[: len(p.heading_path)] == p.heading_path
        for p in cur_passages
    )


def _has_only_bare_headings(passages: list[_Passage]) -> bool:
    return bool(passages) and all(
        p.kind == "heading" and "\n" not in p.text.strip() for p in passages
    )


def _hard_slice_text(text: str, max_chars: int) -> list[str]:
    if not text:
        return [""]
    return [text[i : i + max_chars] for i in range(0, len(text), max_chars)]


def _split_lines_fallback(
    text: str, max_chars: int, *, first_overhead: int = 0
) -> list[str]:
    lines = text.split("\n")
    parts: list[str] = []
    buf: list[str] = []
    buf_len = 0

    for line in lines:
        part_limit = (
            max(1, max_chars - first_overhead)
            if not parts and first_overhead > 0 and max_chars > first_overhead
            else max_chars
        )
        if len(line) > part_limit:
            if buf:
                parts.append("\n".join(buf))
                buf, buf_len = [], 0
                part_limit = max_chars
            if not parts and part_limit < max_chars:
                parts.append(line[:part_limit])
                if remainder := line[part_limit:]:
                    parts.extend(_hard_slice_text(remainder, max_chars))
            else:
                parts.extend(_hard_slice_text(line, max_chars))
            continue
        add_len = len(line) if not buf else len(line) + 1
        if buf and buf_len + add_len > part_limit:
            parts.append("\n".join(buf))
            buf, buf_len = [line], len(line)
        else:
            buf.append(line)
            buf_len += add_len

    if buf:
        parts.append("\n".join(buf))
    return parts


def _split_oversized_paragraph(
    para: str, max_chars: int, *, first_overhead: int = 0
) -> list[str]:
    lines = para.split("\n")
    # Preserve Markdown pipe-table headers across continuation splits
    if (
        len(lines) >= 3
        and lines[0].lstrip().startswith("|")
        and _TABLE_SEP_RE.match(lines[1].strip())
    ):
        header_block = f"{lines[0]}\n{lines[1]}"
        header_len = len(header_block)
        first_limit = max_chars - first_overhead
        if (
            header_len + 2 < max_chars
            and first_limit > header_len + 2
            and all(len(row) + header_len + 1 <= max_chars for row in lines[2:])
            and (header_len + 1 + len(lines[2])) <= first_limit
        ):
            parts: list[str] = []
            cur_rows: list[str] = []
            cur_len = header_len
            for row in lines[2:]:
                part_limit = first_limit if not parts else max_chars
                add_len = 1 + len(row)
                if cur_rows and cur_len + add_len > part_limit:
                    parts.append("\n".join([header_block, *cur_rows]))
                    cur_rows = [row]
                    cur_len = header_len + add_len
                else:
                    cur_rows.append(row)
                    cur_len += add_len
            if cur_rows:
                parts.append("\n".join([header_block, *cur_rows]))
            return parts

    return _split_lines_fallback(para, max_chars, first_overhead=first_overhead)


def _split_oversized_passage(
    passage: _Passage, max_chars: int, *, ancestor_prefix: str = ""
) -> list[tuple[str, str]]:
    blocks = _split_paragraph_blocks_fence_aware(passage.text.split("\n"))
    paragraphs = ["\n".join(blk) for blk in blocks] or [passage.text]
    raw_parts: list[str] = []
    buf: list[str] = []
    has_breadcrumb_only = False
    if ancestor_prefix and len(ancestor_prefix) + 80 <= max_chars and (
        len(ancestor_prefix) + 2 + len(paragraphs[0]) <= max_chars
        or len(paragraphs[0]) > max_chars
    ):
        buf.append(ancestor_prefix)
        has_breadcrumb_only = True
    buf_len = len("\n\n".join(buf))

    for para in paragraphs:
        if len(para) > max_chars:
            prefix = "\n\n".join(buf)
            overhead = len(prefix) + 2 if prefix else 0
            if prefix and overhead + 80 <= max_chars:
                sub_parts = _split_oversized_paragraph(
                    para, max_chars, first_overhead=overhead
                )
                if sub_parts and overhead + len(sub_parts[0]) <= max_chars:
                    raw_parts.append(f"{prefix}\n\n{sub_parts[0]}")
                    raw_parts.extend(sub_parts[1:])
                    buf, buf_len = [], 0
                    has_breadcrumb_only = False
                    continue
            if buf:
                if not has_breadcrumb_only:
                    raw_parts.append(prefix)
                buf, buf_len = [], 0
                has_breadcrumb_only = False
            raw_parts.extend(_split_oversized_paragraph(para, max_chars))
            continue
        add_len = len(para) if not buf else len(para) + 2
        if buf and buf_len + add_len > max_chars:
            raw_parts.append("\n\n".join(buf))
            buf, buf_len = [para], len(para)
            has_breadcrumb_only = False
        else:
            buf.append(para)
            buf_len += add_len
            has_breadcrumb_only = False

    if buf:
        raw_parts.append("\n\n".join(buf))

    total = len(raw_parts)
    if total == 1:
        return [(_format_passage_locator([passage], raw_parts[0]), raw_parts[0])]
    out: list[tuple[str, str]] = []
    running_page = passage.pages[0] if passage.pages else None
    for idx, part in enumerate(raw_parts, start=1):
        part_pages = _extract_pages_from_text(part)
        if running_page is not None and (
            not part_pages or running_page not in part_pages
        ):
            # If content precedes any new ## Page marker in this part, it stays on running_page
            first_page_idx = _first_page_marker_index(part)
            if not part_pages or first_page_idx > 0:
                part_pages = [running_page, *part_pages]
        if part_pages:
            running_page = part_pages[-1]
        base_loc = _format_passage_locator([passage], part, explicit_pages=part_pages)
        loc = f"{base_loc} (part {idx}/{total})" if base_loc else f"Part {idx}/{total}"
        out.append((loc, part))
    return out


def chunk_markdown(
    text: str,
    *,
    source_ref: str = "primary",
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
) -> list[SourceChunk]:
    """Split Markdown by passage/heading boundaries first, keeping page breaks as locator metadata."""
    if not _VALID_CHUNK_ID_RE.match(source_ref):
        raise ValueError(f"Invalid source_ref for chunking: {source_ref!r}")
    if max_chunk_chars < 200:
        raise ValueError("max_chunk_chars must be >= 200")

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    passages = _parse_passages(normalized)

    if len(normalized) <= max_chunk_chars:
        locator = _format_passage_locator(passages, normalized)
        return [
            SourceChunk(
                chunk_id=f"{source_ref}-1",
                source_ref=source_ref,
                locator=locator,
                char_count=len(normalized),
                preview=_make_preview(normalized),
                content_md=normalized,
            )
        ]

    roots = _build_section_tree(passages)
    min_major_chunk_chars = min(max_chunk_chars // 4, 1500)
    emitted: list[tuple[str, str]] = []
    cur_passages: list[_Passage] = []
    cur_prefix = ""
    cur_len = 0

    def discard_cur() -> None:
        nonlocal cur_passages, cur_prefix, cur_len
        cur_passages = []
        cur_prefix = ""
        cur_len = 0

    def flush_cur() -> None:
        if cur_passages:
            body = "\n\n".join(p.text for p in cur_passages)
            joined = f"{cur_prefix}\n\n{body}" if cur_prefix else body
            emitted.append((_format_passage_locator(cur_passages, joined), joined))
            discard_cur()

    def _emit_oversized_leaf(passage: _Passage) -> None:
        if cur_passages:
            if _is_ancestor_prefix_of(cur_passages, passage) and _has_only_bare_headings(
                cur_passages
            ):
                discard_cur()
            else:
                flush_cur()
        ancestor = "\n".join(passage.ancestor_lines) if passage.ancestor_lines else ""
        emitted.extend(
            _split_oversized_passage(passage, max_chunk_chars, ancestor_prefix=ancestor)
        )

    def _append_passages(
        items: list[_Passage], total_chars: int, first_passage: _Passage
    ) -> None:
        nonlocal cur_passages, cur_prefix, cur_len
        if not cur_passages:
            cur_prefix = _compute_breadcrumb_prefix(first_passage, total_chars, max_chunk_chars)
            cur_passages = list(items)
            cur_len = (len(cur_prefix) + 2 if cur_prefix else 0) + total_chars
        else:
            cur_passages.extend(items)
            cur_len += 2 + total_chars

    def _pack_nodes(nodes: list[_SectionNode]) -> None:
        for node in nodes:
            if node.subtree_chars <= max_chunk_chars:
                is_anc = _is_ancestor_prefix_of(cur_passages, node.passage)
                if (
                    cur_passages
                    and not is_anc
                    and node.passage.kind in {"heading", "slide", "sheet"}
                    and cur_len >= min_major_chunk_chars
                ):
                    flush_cur()
                if cur_passages and cur_len + 2 + node.subtree_chars > max_chunk_chars:
                    if is_anc and _has_only_bare_headings(cur_passages):
                        discard_cur()
                    else:
                        flush_cur()
                _append_passages(node.subtree_passages, node.subtree_chars, node.passage)
                continue

            if not node.children:
                _emit_oversized_leaf(node.passage)
                continue

            # Oversized parent section: isolate from previous sibling, pack own intro, and descend
            is_anc = _is_ancestor_prefix_of(cur_passages, node.passage)
            if cur_passages and not is_anc:
                flush_cur()

            if len(node.passage.text) > max_chunk_chars:
                _emit_oversized_leaf(node.passage)
            else:
                if cur_passages and cur_len + 2 + len(node.passage.text) > max_chunk_chars:
                    if is_anc and _has_only_bare_headings(cur_passages):
                        discard_cur()
                    else:
                        flush_cur()
                _append_passages([node.passage], len(node.passage.text), node.passage)

            _pack_nodes(node.children)

    _pack_nodes(roots)
    flush_cur()

    return [
        SourceChunk(
            chunk_id=f"{source_ref}-{idx}",
            source_ref=source_ref,
            locator=locator,
            char_count=len(chunk_text),
            preview=_make_preview(chunk_text),
            content_md=chunk_text,
        )
        for idx, (locator, chunk_text) in enumerate(emitted, start=1)
    ]


def write_staged_chunks(staging_dir: Path, chunks: list[SourceChunk]) -> list[SourceChunk]:
    """Persist chunk text files and metadata manifest into <staging_dir>/chunks/."""
    chunks_dir = staging_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    chunks_root = chunks_dir.resolve()

    manifest: list[dict[str, object]] = []
    for chunk in chunks:
        if not _VALID_CHUNK_ID_RE.match(chunk.chunk_id):
            raise ValueError(f"Invalid chunk_id: {chunk.chunk_id!r}")
        file_path = (chunks_root / f"{chunk.chunk_id}.md").resolve()
        file_path.relative_to(chunks_root)
        file_path.write_text(chunk.content_md, encoding="utf-8")
        chunk.chunk_path = str(file_path)
        manifest.append(chunk.model_dump(exclude={"content_md"}))

    (chunks_root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return chunks


def read_staged_chunks(
    staging_dir: Path, chunk_ids: list[str] | None = None
) -> list[SourceChunk]:
    """Read staged chunk payloads cleanly from <staging_dir>/chunks/ with path validation."""
    chunks_dir = staging_dir / "chunks"
    if not chunks_dir.is_dir():
        raise FileNotFoundError(f"Chunks directory not found: {chunks_dir}")
    chunks_root = chunks_dir.resolve()
    manifest_path = (chunks_root / "manifest.json").resolve()
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Chunk manifest not found: {manifest_path}")

    manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_id: dict[str, dict[str, object]] = {
        str(item["chunk_id"]): item for item in manifest_raw
    }

    target_ids = list(by_id.keys()) if chunk_ids is None else list(chunk_ids)
    results: list[SourceChunk] = []
    for cid in target_ids:
        clean_id = cid.strip()
        if not _VALID_CHUNK_ID_RE.match(clean_id):
            raise ValueError(f"Invalid chunk_id: {cid!r}")
        meta = by_id.get(clean_id)
        if meta is None:
            raise FileNotFoundError(f"Unknown chunk_id: {cid!r}")
        target_path = (chunks_root / f"{clean_id}.md").resolve()
        try:
            target_path.relative_to(chunks_root)
        except ValueError as exc:
            raise ValueError(f"Invalid chunk_id path: {cid!r}") from exc
        if not target_path.is_file():
            raise FileNotFoundError(f"Chunk file missing: {target_path}")
        content = target_path.read_text(encoding="utf-8")
        results.append(
            SourceChunk(
                chunk_id=clean_id,
                source_ref=str(meta.get("source_ref", "primary")),
                locator=str(meta.get("locator", "")),
                char_count=int(meta.get("char_count", len(content))),  # type: ignore[arg-type]
                preview=str(meta.get("preview", "")),
                content_md=content,
                chunk_path=str(target_path),
            )
        )
    return results
