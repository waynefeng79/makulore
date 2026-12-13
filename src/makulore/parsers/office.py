"""MS Office parsers for DOCX, XLSX, and PPTX files."""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import openpyxl
from docx import Document
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from makulore.models import ParsedAttachment
from makulore.parsers.media import stage_embedded_image

_R_EMBED_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
_R_ID_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_A_BLIP_TAG = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
_V_IMAGEDATA_TAG = "{urn:schemas-microsoft-com:vml}imagedata"

MAX_XLSX_ROWS = 250
MAX_XLSX_COLS = 30
MAX_XLSX_SCAN_ROWS = 5000
MAX_XLSX_SHEETS = 100
MAX_OOXML_ENTRIES = 5000
MAX_OOXML_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
MAX_OOXML_RATIO = 100
MAX_DOCX_SDT_DEPTH = 16
MAX_DOCX_BLOCKS = 20_000
MAX_PPTX_GROUP_DEPTH = 16
MAX_PPTX_SLIDES = 500


def _validate_ooxml_zip(path: Path) -> None:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_OOXML_ENTRIES:
                raise ValueError(
                    f"OOXML archive {path.name} has {len(infos)} entries (max {MAX_OOXML_ENTRIES})"
                )
            total_uncompressed = 0
            total_compressed = 0
            for info in infos:
                total_uncompressed += info.file_size
                total_compressed += info.compress_size
                if total_uncompressed > MAX_OOXML_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        f"OOXML archive {path.name} uncompressed size exceeds "
                        f"{MAX_OOXML_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB"
                    )
            if total_uncompressed > 10 * 1024 * 1024 and (
                total_uncompressed > max(total_compressed, 1) * MAX_OOXML_RATIO
            ):
                raise ValueError(
                    f"OOXML archive {path.name} exceeds safe compression ratio ({MAX_OOXML_RATIO}:1)"
                )
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid OOXML archive {path.name}: {exc}") from exc


def _escape_md_cell(val: Any) -> str:
    if val is None:
        return ""
    text = str(val).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    return text.replace("|", "\\|").strip()


def _rows_to_markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    normalized = [r + [""] * (width - len(r)) for r in rows]
    header = "| " + " | ".join(normalized[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = ["| " + " | ".join(r) + " |" for r in normalized[1:]]
    return "\n".join([header, sep, *body])


def _office_table_to_markdown(table_rows: Any) -> str:
    rows = [[_escape_md_cell(cell.text) for cell in row.cells] for row in table_rows]
    return _rows_to_markdown_table(rows)


def _iter_docx_elements(parent: Any, *, depth: int = 0) -> Any:
    if depth > MAX_DOCX_SDT_DEPTH:
        return
    for child in parent.iterchildren():
        if isinstance(child, (CT_P, CT_Tbl)):
            yield child
        else:
            tag = getattr(child, "tag", "")
            if isinstance(tag, str) and tag.endswith("}sdt"):
                for sub in child.iterchildren():
                    sub_tag = getattr(sub, "tag", "")
                    if isinstance(sub_tag, str) and sub_tag.endswith("}sdtContent"):
                        yield from _iter_docx_elements(sub, depth=depth + 1)


def _extract_docx_paragraph_images(
    para_el: Any,
    doc: Any,
    *,
    staging_dir: Path,
    attachments: list[ParsedAttachment],
    seen_sha256: set[str],
    fig_counter: list[int],
) -> list[str]:
    related_parts = getattr(doc.part, "related_parts", {}) or {}
    markers: list[str] = []
    for node in para_el.iter():
        rid: str | None = None
        if node.tag == _A_BLIP_TAG:
            rid = node.get(_R_EMBED_ATTR)
        elif node.tag == _V_IMAGEDATA_TAG:
            rid = node.get(_R_ID_ATTR)
        if not rid:
            continue
        rel_part = related_parts.get(rid)
        blob = getattr(rel_part, "blob", None)
        if not isinstance(blob, (bytes, bytearray)) or not blob:
            continue
        next_fig = fig_counter[0] + 1
        ref_id = f"img-{len(attachments) + 1}"
        att = stage_embedded_image(
            bytes(blob),
            staging_dir=staging_dir,
            ref_id=ref_id,
            stem_hint=str(getattr(rel_part, "partname", f"figure_{next_fig}")),
            locator=f"Figure {next_fig}",
            seen_sha256=seen_sha256,
            count_so_far=len(attachments),
        )
        if att is not None:
            fig_counter[0] = next_fig
            attachments.append(att)
            markers.append(f"![Figure {next_fig}](asset://{att.ref_id})")
    return markers


def parse_docx_with_images(
    path: Path,
    *,
    staging_dir: Path | None = None,
    extract_images: bool = True,
) -> tuple[str, dict[str, Any], str, list[ParsedAttachment]]:
    """Parse DOCX paragraphs/tables and optionally stage meaningful embedded figures."""
    _validate_ooxml_zip(path)
    doc = Document(str(path))
    blocks: list[str] = []
    title = ""
    paragraph_count = 0
    table_count = 0
    truncated = False
    attachments: list[ParsedAttachment] = []
    seen_sha256: set[str] = set()
    fig_counter = [0]

    for child in _iter_docx_elements(doc.element.body):
        if len(blocks) >= MAX_DOCX_BLOCKS:
            truncated = True
            break
        if isinstance(child, CT_P):
            para = Paragraph(child, doc)
            text = para.text.strip()
            img_markers = (
                _extract_docx_paragraph_images(
                    child,
                    doc,
                    staging_dir=staging_dir,
                    attachments=attachments,
                    seen_sha256=seen_sha256,
                    fig_counter=fig_counter,
                )
                if (extract_images and staging_dir is not None)
                else []
            )
            if not text and not img_markers:
                continue
            if text:
                paragraph_count += 1
                style_name = (para.style.name if para.style else "") or ""
                if style_name.startswith("Heading"):
                    suffix = style_name.replace("Heading", "").strip()
                    level = int(suffix) if suffix.isdigit() else 2
                    level = max(1, min(level, 6))
                    if level == 1 and not title:
                        title = text
                    blocks.append(f"{'#' * level} {text}")
                elif style_name == "Title" and not title:
                    title = text
                    blocks.append(f"# {text}")
                else:
                    blocks.append(text)
            blocks.extend(img_markers)
        elif isinstance(child, CT_Tbl):
            tbl = Table(child, doc)
            table_count += 1
            md_tbl = _office_table_to_markdown(tbl.rows)
            if md_tbl:
                blocks.append(md_tbl)

    if truncated:
        blocks.append(f"_(Truncated at {MAX_DOCX_BLOCKS} document blocks)_")

    metadata: dict[str, Any] = {
        "paragraph_count": paragraph_count,
        "table_count": table_count,
    }
    if attachments:
        metadata["extracted_image_count"] = len(attachments)
    return title or path.stem, metadata, "\n\n".join(blocks), attachments


def parse_docx_file(path: Path) -> tuple[str, dict[str, Any], str]:
    title, metadata, md_body, _ = parse_docx_with_images(
        path, staging_dir=None, extract_images=False
    )
    return title, metadata, md_body


def parse_xlsx_file(path: Path) -> tuple[str, dict[str, Any], str]:
    _validate_ooxml_zip(path)
    wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
    sections: list[str] = []
    all_sheets = list(wb.sheetnames)
    sheet_names = all_sheets[:MAX_XLSX_SHEETS]

    try:
        for sheet_name in sheet_names:
            ws = wb[sheet_name]
            if not hasattr(ws, "iter_rows"):
                sections.append(f"## Sheet: {sheet_name}\n\n_(Chart sheet skipped)_")
                continue
            collected_rows: list[list[str]] = []
            trunc_reason = ""
            for r_idx, row in enumerate(
                ws.iter_rows(values_only=True, max_row=MAX_XLSX_SCAN_ROWS + 1, max_col=MAX_XLSX_COLS),
                start=1,
            ):
                if r_idx > MAX_XLSX_SCAN_ROWS:
                    trunc_reason = f"Scanned {MAX_XLSX_SCAN_ROWS} rows"
                    break
                cells = [_escape_md_cell(c) for c in row[:MAX_XLSX_COLS]]
                while cells and cells[-1] == "":
                    cells.pop()
                if any(c != "" for c in cells):
                    if len(collected_rows) >= MAX_XLSX_ROWS:
                        trunc_reason = f"Truncated at {MAX_XLSX_ROWS} rows"
                        break
                    collected_rows.append(cells)

            if not collected_rows:
                sections.append(f"## Sheet: {sheet_name}\n\n_(Empty sheet)_")
                continue

            table_md = _rows_to_markdown_table(collected_rows)
            note = f"\n\n_({trunc_reason})_" if trunc_reason else ""
            sections.append(f"## Sheet: {sheet_name}\n\n{table_md}{note}")
        if len(all_sheets) > MAX_XLSX_SHEETS:
            sections.append(f"_(Truncated at {MAX_XLSX_SHEETS} sheets)_")
    finally:
        wb.close()

    metadata: dict[str, Any] = {"sheet_count": len(all_sheets), "sheets": sheet_names}
    return path.stem, metadata, "\n\n".join(sections)


def _extract_pptx_shape(
    shape: Any,
    title_shape: Any,
    parts: list[str],
    *,
    slide_idx: int = 0,
    staging_dir: Path | None = None,
    attachments: list[ParsedAttachment] | None = None,
    seen_sha256: set[str] | None = None,
    slide_img_counter: list[int] | None = None,
    depth: int = 0,
) -> None:
    if depth > MAX_PPTX_GROUP_DEPTH:
        return
    if title_shape is not None and shape == title_shape:
        return
    if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
        lines = [p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip()]
        if lines:
            parts.append("\n".join(f"- {ln}" for ln in lines))
    if getattr(shape, "has_table", False) and shape.has_table:
        tbl_md = _office_table_to_markdown(shape.table.rows)
        if tbl_md:
            parts.append(tbl_md)
    if (
        staging_dir is not None
        and attachments is not None
        and seen_sha256 is not None
        and slide_img_counter is not None
        and getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.PICTURE
    ):
        try:
            pic_img = shape.image
            blob = pic_img.blob
            stem_hint = getattr(pic_img, "filename", None) or f"slide_{slide_idx}_image"
        except Exception:
            blob = b""
            stem_hint = f"slide_{slide_idx}_image"
        if isinstance(blob, (bytes, bytearray)) and blob:
            next_img = slide_img_counter[0] + 1
            ref_id = f"img-{len(attachments) + 1}"
            att = stage_embedded_image(
                bytes(blob),
                staging_dir=staging_dir,
                ref_id=ref_id,
                stem_hint=str(stem_hint),
                locator=f"Slide {slide_idx} / Image {next_img}",
                seen_sha256=seen_sha256,
                count_so_far=len(attachments),
            )
            if att is not None:
                slide_img_counter[0] = next_img
                attachments.append(att)
                parts.append(f"![Slide {slide_idx} Image {next_img}](asset://{att.ref_id})")
    group_shapes = getattr(shape, "shapes", None)
    if group_shapes is not None:
        for sub_shape in group_shapes:
            _extract_pptx_shape(
                sub_shape,
                title_shape,
                parts,
                slide_idx=slide_idx,
                staging_dir=staging_dir,
                attachments=attachments,
                seen_sha256=seen_sha256,
                slide_img_counter=slide_img_counter,
                depth=depth + 1,
            )


def parse_pptx_with_images(
    path: Path,
    *,
    staging_dir: Path | None = None,
    extract_images: bool = True,
) -> tuple[str, dict[str, Any], str, list[ParsedAttachment]]:
    """Parse PPTX slides/tables/notes and optionally stage meaningful embedded figures."""
    _validate_ooxml_zip(path)
    prs = Presentation(str(path))
    slides_md: list[str] = []
    first_title = ""
    total_slides = len(prs.slides)
    attachments: list[ParsedAttachment] = []
    seen_sha256: set[str] = set()

    for idx, slide in enumerate(prs.slides, start=1):
        if idx > MAX_PPTX_SLIDES:
            slides_md.append(f"_(Truncated at {MAX_PPTX_SLIDES} slides)_")
            break
        title_shape = slide.shapes.title
        slide_title = ""
        if title_shape and title_shape.text:
            slide_title = title_shape.text.strip()
            if idx == 1 and not first_title:
                first_title = slide_title

        header = f"## Slide {idx}" + (f": {slide_title}" if slide_title else "")
        parts: list[str] = [header]
        slide_img_counter = [0]

        for shape in slide.shapes:
            _extract_pptx_shape(
                shape,
                title_shape,
                parts,
                slide_idx=idx,
                staging_dir=staging_dir if extract_images else None,
                attachments=attachments if extract_images else None,
                seen_sha256=seen_sha256 if extract_images else None,
                slide_img_counter=slide_img_counter if extract_images else None,
            )

        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append(f"> Speaker Notes: {notes}")

        slides_md.append("\n\n".join(parts))

    metadata: dict[str, Any] = {"slide_count": total_slides}
    if attachments:
        metadata["extracted_image_count"] = len(attachments)
    return first_title or path.stem, metadata, "\n\n".join(slides_md), attachments


def parse_pptx_file(path: Path) -> tuple[str, dict[str, Any], str]:
    title, metadata, md_body, _ = parse_pptx_with_images(
        path, staging_dir=None, extract_images=False
    )
    return title, metadata, md_body
