"""Deterministic Markdown generator, atomic file sync, and HTML converter."""

from __future__ import annotations

import html
import re
import threading
from pathlib import Path
from typing import Any

from markdown_it import MarkdownIt

from makulore.db.repository import MakuloreRepository, NotFoundError
from makulore.models import HeadingNode, RecordSummary, TitleDetail
from makulore.utils import (
    LOCAL_SOURCE_RAW_IMAGE_RE,
    atomic_write_text,
    close_unclosed_fences,
    escape_md_link_label,
    escape_md_url,
)

# Backward-compatible aliases kept for callers/tests importing from renderer.
_close_unclosed_fences = close_unclosed_fences
_escape_md_link_label = escape_md_link_label

_MD_RENDERER = (
    MarkdownIt("commonmark", {"html": False, "linkify": True, "typographer": False})
    .enable(["table", "strikethrough"])
)


def _render_safe_image(tokens: Any, idx: int, options: Any, env: Any) -> str:
    """Render inline images only for local `/sources/<uuid>/raw` assets; neutralize external/data URLs."""
    token = tokens[idx]
    src = (token.attrGet("src") or "").strip()
    alt_text = (
        _MD_RENDERER.renderer.renderInlineAsText(token.children, options, env)
        if token.children
        else (token.content or "")
    )
    escaped_alt = html.escape(alt_text, quote=True)
    if LOCAL_SOURCE_RAW_IMAGE_RE.fullmatch(src):
        escaped_src = html.escape(src, quote=True)
        return (
            f'<a class="wiki-image-link" href="{escaped_src}" target="_blank" '
            f'rel="noopener noreferrer"><img class="wiki-inline-image" '
            f'src="{escaped_src}" alt="{escaped_alt}" loading="lazy"></a>'
        )
    return f"[Image: {escaped_alt}]" if escaped_alt else "[Image]"


_MD_RENDERER.renderer.rules["image"] = _render_safe_image

_REC_ANCHOR_RE = re.compile(
    r"<p>&lt;a id=&quot;rec-([0-9a-fA-F-]+)&quot;&gt;&lt;/a&gt;</p>"
)
_HEADING_TAG_RE = re.compile(r"<h([1-6])>(.*?)</h\1>", re.DOTALL)
_HEADING_WITH_ID_RE = re.compile(r'<h([1-6]) id="([^"]+)">(.*?)</h\1>', re.DOTALL)


def heading_slug(name: str) -> str:
    """Deterministic URL/fragment slug for a heading name."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "section"


def is_safe_http_url(url: str) -> bool:
    lower = (url or "").strip().lower()
    return lower.startswith("http://") or lower.startswith("https://")


def _format_source_link(rec: RecordSummary) -> str:
    label = rec.source_title or rec.source_filename or rec.source_url or rec.source_id[:8]
    safe_label = escape_md_link_label(label)
    if rec.source_type == "url" and rec.source_url and is_safe_http_url(rec.source_url):
        safe_url = escape_md_url(rec.source_url)
        link = f"[{safe_label}]({safe_url}) ([source](/sources/{rec.source_id}))"
    else:
        link = f"[{safe_label}](/sources/{rec.source_id})"
    if rec.locator:
        link += f" ({rec.locator})"
    return link


def _render_record_block(rec: RecordSummary) -> list[str]:
    short_id = rec.uuid[:8]
    date_part = rec.created_at[:10] if rec.created_at else ""
    source_link = _format_source_link(rec)
    safe_body = close_unclosed_fences(rec.content_md.strip())
    meta_line = (
        f"> Source: {source_link} | Record: [`{short_id}`](#rec-{rec.uuid}) "
        f"| By `{rec.ingested_by}` on {date_part}"
    )
    active_links = [lt for lt in rec.linked_titles if lt.status == "active"]
    lines: list[str] = [
        f'<a id="rec-{rec.uuid}"></a>',
        "",
        safe_body,
        "",
    ]
    if active_links:
        links_md = " · ".join(
            f"[{escape_md_link_label(lt.name)}](/kb/{lt.full_path})"
            for lt in active_links
        )
        lines.append(f"{meta_line}  ")
        lines.append(f"> Links: {links_md}")
    else:
        lines.append(meta_line)
    lines.append("")
    return lines


def _render_heading_tree(nodes: list[HeadingNode]) -> list[str]:
    lines: list[str] = []
    for node in nodes:
        active_records = [r for r in node.records if r.status == "active"]
        child_lines = _render_heading_tree(node.children) if node.children else []
        if not active_records and not child_lines:
            continue
        hashes = "#" * max(2, min(node.level, 6))
        lines.append(f"{hashes} {node.name}")
        lines.append("")
        for rec in active_records:
            lines.extend(_render_record_block(rec))
        lines.extend(child_lines)
    return lines


def render_title_markdown(title: TitleDetail) -> str:
    """Render a TitleDetail into deterministic Markdown with frontmatter and record links."""
    lines: list[str] = [
        "---",
        f"title_id: {title.id}",
        f"path: {title.full_path}",
        f"updated_at: {title.updated_at}",
        "---",
        "",
        f"# {title.name}",
        "",
    ]
    if title.description:
        for desc_line in title.description.splitlines():
            lines.append(f"> {desc_line}" if desc_line.strip() else ">")
        lines.append("")

    body_lines = _render_heading_tree(title.headings) if title.headings else []
    if body_lines:
        lines.extend(body_lines)
    else:
        lines.append("_No knowledge records ingested yet._")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _plain_heading_text(raw_html_inner: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", raw_html_inner)).strip()


def _has_active_content(node: HeadingNode) -> bool:
    if any(r.status == "active" for r in node.records):
        return True
    return any(_has_active_content(child) for child in node.children)


def compute_heading_anchors(
    title_name: str,
    headings: list[HeadingNode],
    *,
    rendered_html: str = "",
) -> dict[str, str]:
    """Compute unique HTML heading anchor IDs matching render_markdown_to_html."""
    if rendered_html:
        html_headings: list[tuple[int, str, str]] = []
        for idx, match in enumerate(_HEADING_WITH_ID_RE.finditer(rendered_html)):
            lvl = int(match.group(1))
            hid = match.group(2)
            plain = _plain_heading_text(match.group(3))
            if idx == 0 and lvl == 1:
                continue
            html_headings.append((lvl, hid, plain))

        anchors: dict[str, str] = {}
        cursor = 0

        def walk_sync(nodes: list[HeadingNode]) -> None:
            nonlocal cursor
            for node in nodes:
                if not _has_active_content(node):
                    continue
                expected_lvl = max(2, min(node.level, 6))
                expected_plain = _plain_heading_text(_MD_RENDERER.renderInline(node.name))
                found_id = ""
                for idx in range(cursor, len(html_headings)):
                    h_lvl, h_id, h_plain = html_headings[idx]
                    if h_lvl == expected_lvl and h_plain == expected_plain:
                        found_id = h_id
                        cursor = idx + 1
                        break
                anchors[node.id] = found_id or heading_slug(node.name)
                if node.children:
                    walk_sync(node.children)

        walk_sync(headings)
        return anchors

    title_plain = _plain_heading_text(_MD_RENDERER.renderInline(title_name))
    seen_ids: dict[str, int] = {heading_slug(title_plain): 1}
    anchors = {}

    def walk(nodes: list[HeadingNode]) -> None:
        for node in nodes:
            if not _has_active_content(node):
                continue
            plain = _plain_heading_text(_MD_RENDERER.renderInline(node.name))
            base = heading_slug(plain)
            count = seen_ids.get(base, 0) + 1
            seen_ids[base] = count
            anchors[node.id] = base if count == 1 else f"{base}-{count}"
            if node.children:
                walk(node.children)

    walk(headings)
    return anchors


def strip_frontmatter(md_text: str) -> str:
    """Strip leading YAML frontmatter block if present."""
    normalized = md_text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return md_text
    end_idx = normalized.find("\n---\n", 4)
    if end_idx == -1:
        return md_text
    header_block = normalized[4:end_idx]
    if not all(
        not line.strip() or ":" in line for line in header_block.splitlines()
    ):
        return md_text
    return normalized[end_idx + 5 :]


def render_markdown_to_html(
    md_text: str, *, strip_yaml_frontmatter: bool = True
) -> str:
    """Convert Markdown text (optionally stripping YAML frontmatter) to sanitized HTML with heading IDs."""
    body = strip_frontmatter(md_text) if strip_yaml_frontmatter else md_text
    rendered = _MD_RENDERER.render(body)
    rendered = _REC_ANCHOR_RE.sub(r'<a id="rec-\1"></a>', rendered)

    seen_ids: dict[str, int] = {}

    def _add_heading_id(match: re.Match[str]) -> str:
        level, inner = match.group(1), match.group(2)
        plain = html.unescape(re.sub(r"<[^>]+>", "", inner))
        base = heading_slug(plain)
        count = seen_ids.get(base, 0) + 1
        seen_ids[base] = count
        hid = base if count == 1 else f"{base}-{count}"
        return f'<h{level} id="{hid}">{inner}</h{level}>'

    return _HEADING_TAG_RE.sub(_add_heading_id, rendered)


class MarkdownSyncManager:
    """Maintains the one-way server-side Markdown folder tree synchronized from SQLite."""

    def __init__(self, kb_root: Path) -> None:
        self.kb_root = kb_root.resolve()
        self.kb_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _safe_target(self, relpath: str) -> Path:
        clean = relpath.strip().replace("\\", "/").lstrip("/")
        target = (self.kb_root / clean).resolve()
        if target == self.kb_root:
            raise ValueError(f"Unsafe markdown relative path: {relpath!r}")
        try:
            target.relative_to(self.kb_root)
        except ValueError as exc:
            raise ValueError(f"Unsafe markdown relative path: {relpath!r}") from exc
        return target

    def _prune_empty_dirs(self, start_dir: Path) -> None:
        cur = start_dir.resolve()
        while cur != self.kb_root:
            try:
                cur.relative_to(self.kb_root)
            except ValueError:
                break
            try:
                if cur.exists() and cur.is_dir() and not any(cur.iterdir()):
                    cur.rmdir()
                    cur = cur.parent
                else:
                    break
            except OSError:
                break

    def write_title(self, title: TitleDetail, old_relpath: str | None = None) -> Path:
        with self._lock:
            relpath = title.markdown_relpath or f"{title.full_path}.md"
            target = self._safe_target(relpath)
            target.parent.mkdir(parents=True, exist_ok=True)

            content = render_title_markdown(title)
            already_current = False
            if target.exists():
                try:
                    if target.read_text(encoding="utf-8") == content:
                        already_current = True
                except OSError:
                    already_current = False
            if not already_current:
                atomic_write_text(target, content, prefix=".tmp_", suffix=".md")

            if old_relpath and old_relpath != relpath:
                self.delete_title_file(old_relpath)
            return target

    def apply_title_update(
        self,
        title: TitleDetail,
        old_relpath: str | None = None,
        *,
        repo: MakuloreRepository | None = None,
    ) -> Path | None:
        """Write markdown for active titles, or remove stale .md files for archived titles."""
        if repo is not None:
            with self._lock:
                result = self.sync_title(repo, title.id, old_relpath=old_relpath)
                if (
                    result is None
                    and title.markdown_relpath
                    and title.markdown_relpath != old_relpath
                ):
                    self.delete_title_file(title.markdown_relpath)
                ref_ids = repo.list_referencing_title_ids([title.id]) - {title.id}
                if ref_ids:
                    self.sync_titles(repo, ref_ids)
                return result

        if title.status != "active":
            self.delete_title_file(title.markdown_relpath)
            if old_relpath and old_relpath != title.markdown_relpath:
                self.delete_title_file(old_relpath)
            return None
        return self.write_title(title, old_relpath=old_relpath)

    def sync_moved_titles(
        self, repo: MakuloreRepository, moved_titles: list[tuple[str, str]]
    ) -> None:
        moved_ids = {tid for tid, _ in moved_titles}
        for tid, old_relpath in moved_titles:
            self.sync_title(repo, tid, old_relpath=old_relpath)
        if moved_ids:
            ref_ids = repo.list_referencing_title_ids(sorted(moved_ids)) - moved_ids
            if ref_ids:
                self.sync_titles(repo, ref_ids)

    def sync_title(
        self, repo: MakuloreRepository, title_id: str, old_relpath: str | None = None
    ) -> Path | None:
        with self._lock:
            try:
                detail = repo.get_title_by_ref(
                    title_id, include_inactive=False, include_backlinks=False
                )
            except NotFoundError:
                if old_relpath:
                    self.delete_title_file(old_relpath)
                return None
            return self.apply_title_update(detail, old_relpath=old_relpath)

    def sync_titles(self, repo: MakuloreRepository, title_ids: set[str] | list[str]) -> list[Path]:
        written: list[Path] = []
        for tid in sorted(set(title_ids)):
            path = self.sync_title(repo, tid)
            if path is not None:
                written.append(path)
        return written

    def delete_title_file(self, relpath: str) -> None:
        if not relpath:
            return
        with self._lock:
            target = self._safe_target(relpath)
            target.unlink(missing_ok=True)
            self._prune_empty_dirs(target.parent)

    def read_title_markdown(self, detail: TitleDetail) -> str:
        """Return rendered or synchronized disk Markdown safely under the sync lock."""
        expected = render_title_markdown(detail)
        if detail.status == "archived":
            return expected
        with self._lock:
            relpath = detail.markdown_relpath or f"{detail.full_path}.md"
            target = self._safe_target(relpath)
            if target.exists():
                try:
                    disk_text = target.read_text(encoding="utf-8")
                    if disk_text == expected:
                        return disk_text
                except OSError:
                    pass
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target, expected, prefix=".tmp_", suffix=".md")
            return expected

    def sync_all(self, repo: MakuloreRepository) -> list[Path]:
        with self._lock:
            details = repo.list_active_title_details()
            expected_files: set[Path] = set()
            written: list[Path] = []
            for detail in details:
                p = self.write_title(detail)
                expected_files.add(p.resolve())
                written.append(p)

            # Clean up stale .md files not matching any active title
            for md_file in list(self.kb_root.rglob("*.md")):
                if md_file.resolve() not in expected_files:
                    md_file.unlink(missing_ok=True)
                    self._prune_empty_dirs(md_file.parent)
            return written
