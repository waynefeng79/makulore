"""Portable Open Knowledge Format (OKF) exporter for Makulore knowledge bases."""

from __future__ import annotations

import json
import posixpath
import re
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from makulore.markdown_sync.renderer import is_safe_http_url
from makulore.models import (
    FolderCatalogItem,
    HeadingNode,
    RecordSummary,
    TitleCatalogItem,
    TitleDetail,
)
from makulore.parsers.media import IMAGE_EXT_BY_MIME, SUPPORTED_IMAGE_EXTENSIONS
from makulore.utils import (
    atomic_temp_path,
    close_unclosed_fences,
    escape_md_link_label,
    escape_md_url,
    extract_local_image_uuids,
    rewrite_local_image_md,
)

if TYPE_CHECKING:
    from makulore.client.api_client import MakuloreClient

OKF_VERSION = "0.3"
_OKF_RESERVED_STEMS = frozenset({"index", "log"})
_PLAIN_YAML_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_BASED_INT_RE = re.compile(r"^[+-]?0[xXoObB][0-9A-Fa-f_]+$")
_YAML_KEYWORDS = frozenset({"true", "false", "yes", "no", "on", "off", "null", "~", "y", "n"})


class OkfExportResult(BaseModel):
    output_path: str
    titles_exported: int
    folders_indexed: int
    files_written: int
    scoped_folder: str | None = None


def title_okf_type(folder_path: str) -> str:
    """Return the top folder below root as the OKF document `type` (or 'concept' at root)."""
    parts = [p for p in (folder_path or "").strip("/").split("/") if p]
    return parts[0] if parts else "concept"


def title_okf_tags(folder_path: str) -> list[str]:
    """Return all folder segments along `folder_path` as OKF `tags`."""
    return [p for p in (folder_path or "").strip("/").split("/") if p]


def _normalize_folder_filter(folder_path: str | None) -> str | None:
    if folder_path is None:
        return None
    parts = [p.strip() for p in folder_path.replace("\\", "/").split("/") if p.strip()]
    safe_parts: list[str] = []
    for part in parts:
        if part in {".", ".."}:
            continue
        seg = (
            part.lower()
            if re.fullmatch(r"[A-Za-z0-9._-]+", part)
            else re.sub(r"[^a-z0-9._-]+", "-", part.lower()).strip("-.")
        )
        if seg and seg not in {".", ".."}:
            safe_parts.append(seg)
    return "/".join(safe_parts) or None


def _normalize_base_url(base_url: str | None, *, strict: bool = False) -> str | None:
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        return None
    if not is_safe_http_url(cleaned):
        if strict:
            raise ValueError("base_url must start with http:// or https://")
        return None
    return cleaned


def _yaml_scalar(value: str) -> str:
    if not value:
        return '""'
    lower = value.lower()
    is_numeric = False
    try:
        float(value)
        is_numeric = True
    except ValueError:
        is_numeric = False
    if (
        _PLAIN_YAML_RE.match(value)
        and not value.startswith(("-", "."))
        and lower not in _YAML_KEYWORDS
        and not is_numeric
        and not _ISO_DATE_RE.match(value)
        and not _BASED_INT_RE.match(value)
    ):
        return value
    return json.dumps(value, ensure_ascii=False)


def _single_line_desc(text: str) -> str:
    return " ".join(text.split())


def _yaml_inline_list(items: Sequence[str]) -> str:
    return "[" + ", ".join(_yaml_scalar(item) for item in items) + "]"


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _relative_posix_path(from_file: str, to_file: str) -> str:
    base_dir = posixpath.dirname(from_file) or "."
    return posixpath.relpath(to_file, base_dir)


def _sanitize_rel_segment(seg: str, *, fallback: str = "") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", seg.strip()).strip("-.")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned


def _allocate_export_paths(titles: Sequence[TitleDetail]) -> dict[str, str]:
    """Map each Title ID to a unique bundle-relative POSIX `.md` path avoiding OKF reserved names."""
    ordered = sorted(titles, key=lambda t: (t.folder_path, t.slug, t.id))
    used_paths: set[str] = set()
    mapping: dict[str, str] = {}

    for title in ordered:
        stem = _sanitize_rel_segment(title.slug or "page", fallback="page")
        if stem.lower() in _OKF_RESERVED_STEMS:
            stem = f"{stem}-page"
        raw_parts = title.folder_path.replace("\\", "/").strip("/").split("/")
        safe_parts = [
            seg
            for p in raw_parts
            if p.strip() and (seg := _sanitize_rel_segment(p))
        ]
        folder = "/".join(safe_parts)
        candidate = f"{folder}/{stem}.md" if folder else f"{stem}.md"
        if candidate.lower() in used_paths:
            suffix = 2
            while True:
                alt = f"{folder}/{stem}-{suffix}.md" if folder else f"{stem}-{suffix}.md"
                if alt.lower() not in used_paths:
                    candidate = alt
                    break
                suffix += 1
        used_paths.add(candidate.lower())
        mapping[title.id] = candidate
    return mapping


def _iter_active_records(nodes: Sequence[HeadingNode]) -> list[RecordSummary]:
    out: list[RecordSummary] = []
    for node in nodes:
        for rec in node.records:
            if rec.status == "active":
                out.append(rec)
        if node.children:
            out.extend(_iter_active_records(node.children))
    return out


def _collect_title_sources(
    headings: Sequence[HeadingNode],
    *,
    base_url: str | None = None,
) -> list[dict[str, str]]:
    seen_ids: set[str] = set()
    sources: list[dict[str, str]] = []
    for rec in _iter_active_records(headings):
        if rec.source_id in seen_ids:
            continue
        seen_ids.add(rec.source_id)
        label = rec.source_title or rec.source_filename or rec.source_url or rec.source_id[:8]
        entry: dict[str, str] = {"title": label}
        if rec.source_filename:
            entry["filename"] = rec.source_filename
        if rec.source_url and is_safe_http_url(rec.source_url):
            entry["url"] = rec.source_url.strip()
        elif base_url:
            entry["url"] = f"{base_url}/sources/{rec.source_id}"
        sources.append(entry)
    return sources


def _format_portable_source(
    rec: RecordSummary,
    *,
    base_url: str | None = None,
) -> str:
    label = rec.source_title or rec.source_filename or rec.source_url or rec.source_id[:8]
    if rec.source_url and is_safe_http_url(rec.source_url):
        link = f"[{escape_md_link_label(label)}]({escape_md_url(rec.source_url)})"
    elif base_url:
        link = f"[{escape_md_link_label(label)}]({escape_md_url(f'{base_url}/sources/{rec.source_id}')})"
    else:
        link = label
    if rec.locator:
        link += f" ({rec.locator})"
    return link


def _render_okf_record_block(
    rec: RecordSummary,
    *,
    current_relpath: str,
    export_paths: Mapping[str, str],
    base_url: str | None = None,
    asset_paths: Mapping[str, str] | None = None,
) -> list[str]:
    short_id = rec.uuid[:8]
    date_part = rec.created_at[:10] if rec.created_at else ""
    source_ref = _format_portable_source(rec, base_url=base_url)

    def _rewrite_okf_image(alt: str, uid: str) -> str:
        if asset_paths and uid in asset_paths:
            rel_img = _relative_posix_path(current_relpath, asset_paths[uid])
            return f"![{alt}]({escape_md_url(rel_img)})"
        if base_url:
            return f"![{alt}]({escape_md_url(f'{base_url}/sources/{uid}/raw')})"
        return f"![{alt}](/sources/{uid}/raw)"

    safe_body = rewrite_local_image_md(
        close_unclosed_fences(rec.content_md.strip()), _rewrite_okf_image
    )
    meta_line = (
        f"> Source: {source_ref} | Record `{short_id}` | By `{rec.ingested_by}` on {date_part}"
    )
    active_links = [
        lt for lt in rec.linked_titles if lt.id in export_paths
    ]
    lines: list[str] = [safe_body, ""]
    if active_links:
        links_md = " · ".join(
            f"[{escape_md_link_label(lt.name)}]({escape_md_url(_relative_posix_path(current_relpath, export_paths[lt.id]))})"
            for lt in active_links
        )
        lines.append(f"{meta_line}  ")
        lines.append(f"> Links: {links_md}")
    else:
        lines.append(meta_line)
    lines.append("")
    return lines


def _render_okf_heading_tree(
    nodes: Sequence[HeadingNode],
    *,
    current_relpath: str,
    export_paths: Mapping[str, str],
    base_url: str | None = None,
    asset_paths: Mapping[str, str] | None = None,
) -> list[str]:
    lines: list[str] = []
    for node in nodes:
        active_records = [r for r in node.records if r.status == "active"]
        child_lines = (
            _render_okf_heading_tree(
                node.children,
                current_relpath=current_relpath,
                export_paths=export_paths,
                base_url=base_url,
                asset_paths=asset_paths,
            )
            if node.children
            else []
        )
        if not active_records and not child_lines:
            continue
        hashes = "#" * max(2, min(node.level, 6))
        lines.append(f"{hashes} {node.name}")
        lines.append("")
        for rec in active_records:
            lines.extend(
                _render_okf_record_block(
                    rec,
                    current_relpath=current_relpath,
                    export_paths=export_paths,
                    base_url=base_url,
                    asset_paths=asset_paths,
                )
            )
        lines.extend(child_lines)
    return lines


def render_okf_title_markdown(
    title: TitleDetail,
    *,
    current_relpath: str,
    export_paths: Mapping[str, str],
    exported_at: str,
    base_url: str | None = None,
    asset_paths: Mapping[str, str] | None = None,
) -> str:
    """Render a TitleDetail into an OKF-compliant concept Markdown file."""
    okf_type = title_okf_type(title.folder_path)
    okf_tags = title_okf_tags(title.folder_path)
    okf_status = "stable" if title.status == "active" else "deprecated"
    sources = _collect_title_sources(title.headings, base_url=base_url)

    lines: list[str] = [
        "---",
        f"type: {_yaml_scalar(okf_type)}",
        f"title: {_yaml_scalar(title.name)}",
    ]
    if title.description:
        lines.append(f"description: {_yaml_scalar(title.description)}")
    if base_url:
        lines.append(f"resource: {_yaml_scalar(f'{base_url}/kb/{title.full_path}')}")
    lines.append(f"tags: {_yaml_inline_list(okf_tags)}")
    lines.append(f"status: {_yaml_scalar(okf_status)}")
    if sources:
        lines.append("sources:")
        for src in sources:
            lines.append(f"  - title: {_yaml_scalar(src['title'])}")
            if "filename" in src:
                lines.append(f"    filename: {_yaml_scalar(src['filename'])}")
            if "url" in src:
                lines.append(f"    url: {_yaml_scalar(src['url'])}")
    lines.extend(
        [
            "generated:",
            "  by: makulore",
            f"  at: {_yaml_scalar(exported_at)}",
        ]
    )
    if title.updated_at:
        lines.append(f"updated_at: {_yaml_scalar(title.updated_at)}")
    lines.extend(
        [
            f"makulore_id: {_yaml_scalar(title.id)}",
            f"makulore_path: {_yaml_scalar(title.full_path)}",
            "---",
            "",
            f"# {title.name}",
            "",
        ]
    )

    if title.description:
        for desc_line in title.description.splitlines():
            lines.append(f"> {desc_line}" if desc_line.strip() else ">")
        lines.append("")

    body_lines = (
        _render_okf_heading_tree(
            title.headings,
            current_relpath=current_relpath,
            export_paths=export_paths,
            base_url=base_url,
            asset_paths=asset_paths,
        )
        if title.headings
        else []
    )
    if body_lines:
        lines.extend(body_lines)
    else:
        lines.append("_No knowledge records ingested yet._")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _collect_exported_folders(titles: Sequence[TitleDetail]) -> list[str]:
    folder_set: set[str] = set()
    for title in titles:
        parts = [p for p in title.folder_path.strip("/").split("/") if p]
        for idx in range(1, len(parts) + 1):
            folder_set.add("/".join(parts[:idx]))
    return sorted(folder_set)


def _render_root_index(
    *,
    titles: Sequence[TitleDetail],
    export_paths: Mapping[str, str],
    folder_paths: Sequence[str],
    folder_desc_map: Mapping[str, str],
    bundle_title: str,
    bundle_description: str,
    exported_at: str,
) -> str:
    lines: list[str] = [
        "---",
        f'okf_version: "{OKF_VERSION}"',
        f"title: {_yaml_scalar(bundle_title)}",
    ]
    if bundle_description:
        lines.append(f"description: {_yaml_scalar(bundle_description)}")
    lines.extend(
        [
            "generated:",
            "  by: makulore",
            f"  at: {_yaml_scalar(exported_at)}",
            "---",
            "",
            f"# {bundle_title}",
            "",
        ]
    )
    if bundle_description:
        for desc_line in bundle_description.splitlines():
            lines.append(f"> {desc_line}" if desc_line.strip() else ">")
        lines.append("")

    if folder_paths:
        lines.append("## Folders")
        lines.append("")
        for fp in folder_paths:
            depth = fp.count("/")
            indent = "  " * depth
            name = fp.rsplit("/", 1)[-1]
            desc = _single_line_desc(folder_desc_map.get(fp, ""))
            suffix = f" — {desc}" if desc else ""
            lines.append(
                f"{indent}- [{escape_md_link_label(name)}]({escape_md_url(f'{fp}/index.md')}){suffix}"
            )
        lines.append("")

    lines.append("## Pages")
    lines.append("")
    if titles:
        for title in sorted(titles, key=lambda t: export_paths[t.id]):
            relpath = export_paths[title.id]
            okf_type = title_okf_type(title.folder_path)
            clean_desc = _single_line_desc(title.description)
            desc = f" — {clean_desc}" if clean_desc else ""
            lines.append(
                f"- [{escape_md_link_label(title.name)}]({escape_md_url(relpath)}) (`{okf_type}`){desc}"
            )
    else:
        lines.append("_No pages exported._")
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _render_folder_index(
    folder_path: str,
    *,
    folder_desc_map: Mapping[str, str],
    direct_children: Sequence[str],
    direct_titles: Sequence[TitleDetail],
    export_paths: Mapping[str, str],
) -> str:
    folder_name = folder_path.rsplit("/", 1)[-1]
    lines: list[str] = [f"# {folder_name}", ""]
    desc = folder_desc_map.get(folder_path, "")
    if desc:
        for desc_line in desc.splitlines():
            lines.append(f"> {desc_line}" if desc_line.strip() else ">")
        lines.append("")

    lines.append("[Parent Index](../index.md)")
    lines.append("")

    if direct_children:
        lines.append("## Subfolders")
        lines.append("")
        for child_fp in direct_children:
            child_name = child_fp.rsplit("/", 1)[-1]
            child_desc = _single_line_desc(folder_desc_map.get(child_fp, ""))
            suffix = f" — {child_desc}" if child_desc else ""
            lines.append(
                f"- [{escape_md_link_label(child_name)}]({escape_md_url(f'{child_name}/index.md')}){suffix}"
            )
        lines.append("")

    if direct_titles:
        lines.append("## Pages")
        lines.append("")
        for title in sorted(direct_titles, key=lambda t: export_paths[t.id]):
            filename = posixpath.basename(export_paths[title.id])
            clean_tdesc = _single_line_desc(title.description)
            tdesc = f" — {clean_tdesc}" if clean_tdesc else ""
            lines.append(
                f"- [{escape_md_link_label(title.name)}]({escape_md_url(filename)}){tdesc}"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def build_okf_bundle_files(
    titles: Sequence[TitleDetail],
    folders: Sequence[FolderCatalogItem],
    *,
    bundle_title: str = "Makulore Knowledge Base",
    bundle_description: str | None = None,
    exported_at: str | None = None,
    base_url: str | None = None,
    asset_paths: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a mapping of `bundle_relpath -> utf8_markdown` for an OKF v0.3 bundle."""
    ts = exported_at or _utc_now_iso()
    base_url = _normalize_base_url(base_url, strict=False)
    folder_desc_map = {f.path.strip("/"): f.description for f in folders if f.path.strip("/")}
    root_desc = (
        bundle_description
        if bundle_description is not None
        else next((f.description for f in folders if not f.path.strip("/")), "")
    )

    export_paths = _allocate_export_paths(titles)
    folder_paths = _collect_exported_folders(titles)

    files: dict[str, str] = {}
    for title in titles:
        relpath = export_paths[title.id]
        files[relpath] = render_okf_title_markdown(
            title,
            current_relpath=relpath,
            export_paths=export_paths,
            exported_at=ts,
            base_url=base_url,
            asset_paths=asset_paths,
        )

    files["index.md"] = _render_root_index(
        titles=titles,
        export_paths=export_paths,
        folder_paths=folder_paths,
        folder_desc_map=folder_desc_map,
        bundle_title=bundle_title,
        bundle_description=root_desc,
        exported_at=ts,
    )

    folder_set = set(folder_paths)
    for fp in folder_paths:
        direct_children = sorted(
            cand
            for cand in folder_set
            if cand != fp and "/" not in cand[len(fp) + 1 :] and cand.startswith(f"{fp}/")
        )
        direct_titles = [t for t in titles if t.folder_path.strip("/") == fp]
        files[f"{fp}/index.md"] = _render_folder_index(
            fp,
            folder_desc_map=folder_desc_map,
            direct_children=direct_children,
            direct_titles=direct_titles,
            export_paths=export_paths,
        )

    return files


def write_okf_zip(
    output_path: Path,
    files: Mapping[str, str],
    *,
    binary_files: Mapping[str, bytes] | None = None,
) -> Path:
    """Atomically write an OKF bundle mapping (plus optional binary assets) to a `.zip` archive."""
    resolved = Path(output_path)
    with atomic_temp_path(resolved, prefix=".okf_", suffix=".zip") as tmp_path:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for relpath in sorted(files):
                zf.writestr(relpath, files[relpath].encode("utf-8"))
            if binary_files:
                for relpath in sorted(binary_files):
                    zf.writestr(relpath, binary_files[relpath])
    return resolved


def _collect_inline_image_uuids(titles: Sequence[TitleDetail]) -> list[str]:
    seen: dict[str, None] = {}
    for title in titles:
        for rec in _iter_active_records(title.headings):
            for uid in extract_local_image_uuids(rec.content_md):
                seen.setdefault(uid, None)
    return list(seen.keys())


def export_okf_from_client(
    client: MakuloreClient,
    output_path: Path,
    *,
    folder_path: str | None = None,
    bundle_title: str | None = None,
    include_archived: bool = False,
    base_url: str | None = None,
) -> OkfExportResult:
    """Fetch KB metadata & pages from `client` and export them as an OKF `.zip` bundle."""
    effective_base_url = (
        _normalize_base_url(base_url, strict=True)
        if (base_url is not None and base_url.strip())
        else _normalize_base_url(client.server_url, strict=False)
    )
    folders = client.list_folders()
    catalog: list[TitleCatalogItem] = client.list_titles(include_archived=include_archived)
    norm_folder = _normalize_folder_filter(folder_path)

    if norm_folder is not None:
        catalog = [
            t
            for t in catalog
            if t.folder_path == norm_folder or t.folder_path.startswith(f"{norm_folder}/")
        ]
        folder_exists = any(
            f.path == norm_folder or f.path.startswith(f"{norm_folder}/") for f in folders
        )
        if not catalog and not folder_exists:
            raise ValueError(f"Folder {norm_folder!r} not found")

    details: list[TitleDetail] = []
    batch_size = 20
    ids = [t.id for t in catalog]
    for idx in range(0, len(ids), batch_size):
        details.extend(client.get_titles_batch(ids[idx : idx + batch_size], include_inactive=False))

    asset_paths: dict[str, str] = {}
    binary_files: dict[str, bytes] = {}
    referenced_img_ids = _collect_inline_image_uuids(details)
    if referenced_img_ids:
        with tempfile.TemporaryDirectory(prefix="makulore_okf_assets_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            for uid in referenced_img_ids:
                try:
                    src = client.get_source(uid)
                except Exception:
                    continue
                if src.source_type != "file":
                    continue
                mime = (src.mime_type or "").split(";", 1)[0].strip().lower()
                ext = IMAGE_EXT_BY_MIME.get(mime) or Path(src.original_filename or "").suffix.lower()
                if ext not in SUPPORTED_IMAGE_EXTENSIONS:
                    continue
                dst = tmp_dir / f"{uid}{ext}"
                try:
                    client.download_source(uid, dst)
                except Exception:
                    continue
                rel_asset = f"assets/{uid}{ext}"
                asset_paths[uid] = rel_asset
                binary_files[rel_asset] = dst.read_bytes()

    effective_bundle_title = (
        bundle_title.strip()
        if bundle_title and bundle_title.strip()
        else (f"Makulore: {norm_folder}" if norm_folder else "Makulore Knowledge Base")
    )
    bundle_desc: str | None = (
        next((f.description for f in folders if f.path == norm_folder), "")
        if norm_folder
        else None
    )
    files = build_okf_bundle_files(
        details,
        folders,
        bundle_title=effective_bundle_title,
        bundle_description=bundle_desc,
        base_url=effective_base_url,
        asset_paths=asset_paths or None,
    )
    written_path = write_okf_zip(output_path, files, binary_files=binary_files or None)
    folders_indexed = sum(1 for k in files if k == "index.md" or k.endswith("/index.md"))
    return OkfExportResult(
        output_path=str(written_path),
        titles_exported=len(details),
        folders_indexed=folders_indexed,
        files_written=len(files) + len(binary_files),
        scoped_folder=norm_folder,
    )
