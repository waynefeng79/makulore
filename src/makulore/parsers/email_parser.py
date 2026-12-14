"""Outlook (.msg) and standard (.eml) email parser with attachment extraction."""

from __future__ import annotations

import email
import hashlib
import mimetypes
import tempfile
from email import policy
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from bs4 import BeautifulSoup, UnicodeDammit

from makulore.models import ParsedAttachment
from makulore.parsers._utils import html_to_markdown, sanitize_filename
from makulore.parsers.media import (
    IMAGE_EXT_BY_MIME,
    MAX_EMBEDDED_IMAGES,
    is_candidate_image,
    stage_embedded_image,
)
from makulore.utils import escape_md_link_label, remap_asset_refs

MAX_MIME_DEPTH = 20
MAX_EMAIL_ATTACHMENTS = 50
MAX_EMAIL_ATTACHMENTS_BYTES = 100 * 1024 * 1024
_DOC_WITH_IMAGES_EXTS = frozenset({".pdf", ".docx", ".pptx"})


def _safe_att_filename(name: str, index: int) -> str:
    return sanitize_filename(name, default=f"attachment_{index}.bin")


def _normalize_cid(raw: str) -> str:
    return unquote(raw.strip()).strip("<>").strip().lower()


class _EmailImageContext:
    """Track inline CID images, attached images, and 1-level attached-doc figures."""

    def __init__(self, img_staging_dir: Path) -> None:
        self.img_staging_dir = img_staging_dir
        self.attachments: list[ParsedAttachment] = []
        self.seen_sha256: set[str] = set()
        self.sha_to_ref: dict[str, str] = {}
        self.raw_sha_to_ref: dict[str, str] = {}
        self.cid_to_ref: dict[str, tuple[str, str]] = {}
        self.email_image_entries: list[tuple[str, str]] = []
        self.image_count = 0

    def stage_email_image(
        self,
        raw_bytes: bytes,
        *,
        orig_name: str,
        locator: str,
        cid: str = "",
    ) -> str | None:
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        existing_ref = self.raw_sha_to_ref.get(raw_sha)
        if existing_ref is not None:
            if cid:
                self.cid_to_ref.setdefault(cid, (existing_ref, orig_name))
            return existing_ref

        ref_id = f"img-{self.image_count + 1}"
        att = stage_embedded_image(
            raw_bytes,
            staging_dir=self.img_staging_dir,
            ref_id=ref_id,
            stem_hint=orig_name,
            locator=locator,
            seen_sha256=self.seen_sha256,
            count_so_far=self.image_count,
        )
        if att is None:
            return None

        self.image_count += 1
        self.attachments.append(att)
        self.raw_sha_to_ref[raw_sha] = att.ref_id
        self.sha_to_ref[att.sha256] = att.ref_id
        self.email_image_entries.append((att.ref_id, orig_name))
        if cid:
            self.cid_to_ref[cid] = (att.ref_id, orig_name)
        return att.ref_id

    def register_doc_images(
        self,
        parent_ref_id: str,
        parent_name: str,
        sub_doc_md: str,
        sub_attachments: list[ParsedAttachment],
    ) -> str:
        if not sub_attachments:
            return sub_doc_md
        ref_map: dict[str, str | None] = {}
        for sub_att in sub_attachments:
            old_ref = sub_att.ref_id
            existing_ref = self.sha_to_ref.get(sub_att.sha256)
            if existing_ref is not None:
                ref_map[old_ref] = existing_ref
                if sub_att.local_path:
                    Path(sub_att.local_path).unlink(missing_ok=True)
                continue
            if self.image_count >= MAX_EMBEDDED_IMAGES:
                ref_map[old_ref] = None
                if sub_att.local_path:
                    Path(sub_att.local_path).unlink(missing_ok=True)
                continue

            new_ref = f"{parent_ref_id}-{old_ref}"
            sub_att.ref_id = new_ref
            old_loc = str(sub_att.metadata.get("locator") or "").strip()
            sub_att.metadata["locator"] = (
                f"Attachment: {parent_name} / {old_loc}"
                if old_loc
                else f"Attachment: {parent_name}"
            )
            sub_att.metadata["parent_attachment_ref"] = parent_ref_id
            self.image_count += 1
            self.seen_sha256.add(sub_att.sha256)
            self.sha_to_ref[sub_att.sha256] = new_ref
            self.attachments.append(sub_att)
            ref_map[old_ref] = new_ref
        return remap_asset_refs(sub_doc_md, ref_map)


def _render_email_html_with_cids(
    html_text: str,
    cid_to_ref: dict[str, tuple[str, str]],
) -> tuple[str, set[str]]:
    soup = BeautifulSoup(html_text, "html.parser")
    inline_refs: set[str] = set()
    for img in list(soup.find_all("img")):
        src = str(img.get("src") or "").strip()
        if not src.lower().startswith("cid:"):
            continue
        cid = _normalize_cid(src[4:])
        match = cid_to_ref.get(cid)
        if match is None:
            img.decompose()
            continue
        ref_id, orig_name = match
        clean_alt = (
            str(img.get("alt") or "").strip()
            or str(img.get("title") or "").strip()
            or orig_name
            or "image"
        )
        img["src"] = f"asset://{ref_id}"
        img["alt"] = escape_md_link_label(clean_alt)
        inline_refs.add(ref_id)
    _, md_body = html_to_markdown(str(soup))
    return md_body, inline_refs


def _select_email_body(
    plain_body: str,
    html_text: str,
    img_ctx: _EmailImageContext | None,
) -> tuple[str, set[str]]:
    if html_text.strip() and img_ctx is not None and img_ctx.cid_to_ref:
        html_md, inline_refs = _render_email_html_with_cids(html_text, img_ctx.cid_to_ref)
        if inline_refs:
            return html_md, inline_refs
        return (plain_body or html_md), set()
    if plain_body.strip():
        return plain_body, set()
    if html_text.strip():
        html_md, _ = _render_email_html_with_cids(html_text, {})
        return html_md, set()
    return "", set()


def _append_unreferenced_email_images(
    body: str,
    img_ctx: _EmailImageContext | None,
    inline_refs: set[str],
) -> str:
    if img_ctx is None or not img_ctx.email_image_entries:
        return body
    markers: list[str] = []
    seen_refs: set[str] = set()
    for ref_id, orig_name in img_ctx.email_image_entries:
        if ref_id in inline_refs or ref_id in seen_refs:
            continue
        seen_refs.add(ref_id)
        markers.append(f"![{escape_md_link_label(orig_name)}](asset://{ref_id})")
    if not markers:
        return body
    extra = "## Attached Images\n\n" + "\n\n".join(markers)
    cleaned_body = body.strip()
    return f"{cleaned_body}\n\n{extra}".strip() if cleaned_body else extra


def _save_and_parse_attachment(
    *,
    raw_bytes: bytes,
    orig_name: str,
    index: int,
    att_dir: Path,
    img_ctx: _EmailImageContext | None = None,
) -> ParsedAttachment:
    from makulore.parsers import SUPPORTED_LOCAL_EXTENSIONS, parse_local_file

    ref_id = f"att-{index}"
    safe_name = _safe_att_filename(orig_name, index)
    dest = att_dir / f"{index:02d}_{safe_name}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw_bytes)

    digest = hashlib.sha256(raw_bytes).hexdigest()
    mime = mimetypes.guess_type(orig_name)[0] or "application/octet-stream"
    parsed_md = ""
    meta: dict[str, Any] = {}

    ext = dest.suffix.lower()
    if ext in _DOC_WITH_IMAGES_EXTS and img_ctx is not None:
        try:
            sub_staging = att_dir / f"att_{index}_assets"
            sub_doc = parse_local_file(dest, staging_dir=sub_staging, extract_attachments=True)
            parsed_md = img_ctx.register_doc_images(
                ref_id,
                orig_name,
                sub_doc.parsed_markdown,
                sub_doc.attachments,
            )
            meta = sub_doc.metadata
        except Exception as exc:
            meta = {"parse_error": str(exc)}
    elif ext in SUPPORTED_LOCAL_EXTENSIONS:
        try:
            sub_doc = parse_local_file(dest, staging_dir=None, extract_attachments=False)
            parsed_md = sub_doc.parsed_markdown
            meta = sub_doc.metadata
        except Exception as exc:
            meta = {"parse_error": str(exc)}

    return ParsedAttachment(
        ref_id=ref_id,
        original_filename=orig_name,
        local_path=str(dest.resolve()),
        sha256=digest,
        mime_type=mime,
        size_bytes=len(raw_bytes),
        metadata=meta,
        parsed_markdown=parsed_md,
    )


def _format_email_markdown(
    *,
    subject: str,
    sender: str,
    to: str,
    cc: str,
    date: str,
    body: str,
    attachments: list[ParsedAttachment],
) -> str:
    lines = [
        f"# {subject or '(No Subject)'}",
        "",
        f"- **From:** {sender}",
        f"- **To:** {to}",
    ]
    if cc:
        lines.append(f"- **Cc:** {cc}")
    if date:
        lines.append(f"- **Date:** {date}")
    top_level_atts = [a for a in attachments if not a.metadata.get("parent_attachment_ref")]
    if top_level_atts:
        att_list = ", ".join(f"`{a.original_filename}` ({a.ref_id})" for a in top_level_atts)
        lines.append(f"- **Attachments:** {att_list}")
    lines.extend(["", "---", "", body.strip()])
    return "\n".join(lines).strip()


def _normalize_message_id(raw_mid: str) -> str:
    return raw_mid.strip().strip("<>").strip().lower()


def _build_email_canonical_id(
    message_id: str,
    *,
    subject: str,
    sender: str,
    date: str,
    body: str,
) -> tuple[str, str]:
    norm_mid = _normalize_message_id(message_id)
    if norm_mid:
        return norm_mid, f"mid:{norm_mid}"
    basis = f"{subject.strip()}|{sender.strip()}|{date.strip()}|{body.strip()}"
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()
    return "", f"email-sha256:{digest}"


def _build_email_result(
    *,
    path: Path,
    subject: str,
    sender: str,
    to: str,
    cc: str,
    date: str,
    message_id: str,
    body: str,
    attachments: list[ParsedAttachment],
    image_count: int = 0,
) -> tuple[str, dict[str, Any], str, list[ParsedAttachment]]:
    norm_mid, canonical_id = _build_email_canonical_id(
        message_id, subject=subject, sender=sender, date=date, body=body
    )
    metadata: dict[str, Any] = {
        "from": sender,
        "to": to,
        "cc": cc,
        "date": date,
        "subject": subject,
        "attachment_count": len(attachments),
        "canonical_email_id": canonical_id,
    }
    if norm_mid:
        metadata["message_id"] = norm_mid
    if image_count > 0:
        metadata["extracted_image_count"] = image_count
    md_text = _format_email_markdown(
        subject=subject,
        sender=sender,
        to=to,
        cc=cc,
        date=date,
        body=body,
        attachments=attachments,
    )
    return subject or path.stem, metadata, md_text, attachments


def _extract_part_text(part: Any) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
    except (KeyError, LookupError, UnicodeDecodeError, ValueError):
        pass
    payload = part.get_payload(decode=True)
    if isinstance(payload, (bytes, bytearray)):
        charset = part.get_content_charset() or "utf-8"
        try:
            return bytes(payload).decode(charset, errors="replace")
        except LookupError:
            return bytes(payload).decode("utf-8", errors="replace")
    return ""


def _safe_header(msg: Any, name: str) -> str:
    try:
        return str(msg.get(name, "") or "").strip()
    except (ValueError, KeyError, IndexError, TypeError, LookupError):
        return ""


def _parse_eml(
    path: Path,
    att_dir: Path | None,
    extract_attachments: bool,
    img_staging_dir: Path | None = None,
) -> tuple[str, dict[str, Any], str, list[ParsedAttachment]]:
    msg = email.message_from_bytes(path.read_bytes(), policy=policy.default)
    subject = _safe_header(msg, "Subject")
    sender = _safe_header(msg, "From")
    to = _safe_header(msg, "To")
    cc = _safe_header(msg, "Cc")
    date = _safe_header(msg, "Date")
    message_id = _safe_header(msg, "Message-ID")

    plain_parts: list[str] = []
    html_parts: list[str] = []
    non_image_attachments: list[ParsedAttachment] = []
    img_ctx = (
        _EmailImageContext(img_staging_dir)
        if (extract_attachments and att_dir is not None and img_staging_dir is not None)
        else None
    )
    att_idx = 0
    raw_part_count = 0
    att_total_bytes = 0

    def _record_limits(byte_len: int) -> None:
        nonlocal raw_part_count, att_total_bytes
        if raw_part_count >= MAX_EMAIL_ATTACHMENTS:
            raise ValueError(
                f"Email exceeds maximum attachment count ({MAX_EMAIL_ATTACHMENTS})"
            )
        att_total_bytes += byte_len
        if att_total_bytes > MAX_EMAIL_ATTACHMENTS_BYTES:
            raise ValueError(
                f"Email attachments exceed maximum total size of "
                f"{MAX_EMAIL_ATTACHMENTS_BYTES // (1024 * 1024)} MiB"
            )
        raw_part_count += 1

    def _walk_part(part: Any, *, depth: int = 0) -> None:
        nonlocal att_idx
        if depth > MAX_MIME_DEPTH:
            return
        ctype = (part.get_content_type() or "").lower()
        disp = (_safe_header(part, "Content-Disposition").split(";", 1)[0]).lower()
        cid = _normalize_cid(_safe_header(part, "Content-ID"))
        try:
            filename = part.get_filename()
        except (ValueError, TypeError, LookupError):
            filename = None

        if ctype == "message/rfc822":
            if extract_attachments and att_dir is not None:
                raw_payload = part.get_payload()
                if isinstance(raw_payload, list) and raw_payload and hasattr(raw_payload[0], "as_bytes"):
                    raw_bytes = raw_payload[0].as_bytes()
                elif isinstance(raw_payload, (bytes, bytearray)):
                    raw_bytes = bytes(raw_payload)
                else:
                    raw_bytes = part.as_bytes()
                if raw_bytes:
                    _record_limits(len(raw_bytes))
                    att_idx += 1
                    non_image_attachments.append(
                        _save_and_parse_attachment(
                            raw_bytes=raw_bytes,
                            orig_name=filename or f"attached_email_{att_idx}.eml",
                            index=att_idx,
                            att_dir=att_dir,
                            img_ctx=img_ctx,
                        )
                    )
            return

        if part.is_multipart():
            for child in part.get_payload() or []:
                _walk_part(child, depth=depth + 1)
            return

        is_img = is_candidate_image(filename or "", ctype)
        if disp == "attachment" or filename or (is_img and (disp == "inline" or bool(cid))):
            if extract_attachments and att_dir is not None:
                payload = part.get_payload(decode=True) or b""
                if payload:
                    _record_limits(len(payload))
                    if is_img and img_ctx is not None:
                        img_name = (filename or "").strip()
                        if not img_name:
                            cid_stem = cid.split("@", 1)[0] if cid else f"inline_image_{raw_part_count}"
                            ext = IMAGE_EXT_BY_MIME.get(ctype, ".png")
                            img_name = f"{cid_stem}{ext}" if not Path(cid_stem).suffix else cid_stem
                        elif not Path(img_name).suffix and ctype in IMAGE_EXT_BY_MIME:
                            img_name = f"{img_name}{IMAGE_EXT_BY_MIME[ctype]}"
                        loc = f"Inline CID: {cid}" if cid else f"Attachment: {img_name}"
                        img_ctx.stage_email_image(
                            payload,
                            orig_name=img_name,
                            locator=loc,
                            cid=cid,
                        )
                    else:
                        att_idx += 1
                        non_image_attachments.append(
                            _save_and_parse_attachment(
                                raw_bytes=payload,
                                orig_name=filename or f"attachment_{att_idx}.bin",
                                index=att_idx,
                                att_dir=att_dir,
                                img_ctx=img_ctx,
                            )
                        )
            return

        if ctype not in {"text/plain", "text/html"}:
            return
        content = _extract_part_text(part)
        if not content:
            return
        if ctype == "text/plain":
            plain_parts.append(content.strip())
        else:
            html_parts.append(content)

    if msg.is_multipart():
        for top_child in msg.get_payload() or []:
            _walk_part(top_child, depth=1)
    else:
        ctype = (msg.get_content_type() or "").lower()
        if ctype in {"text/plain", "text/html"} or ctype.startswith("text/"):
            content = _extract_part_text(msg)
            if content:
                if ctype == "text/html":
                    html_parts.append(content)
                else:
                    plain_parts.append(content.strip())

    plain_body = "\n\n".join(p for p in plain_parts if p)
    html_text = "\n".join(html_parts)
    selected_body, inline_refs = _select_email_body(plain_body, html_text, img_ctx)
    final_body = _append_unreferenced_email_images(selected_body, img_ctx, inline_refs)
    all_attachments = [*non_image_attachments, *(img_ctx.attachments if img_ctx else [])]

    return _build_email_result(
        path=path,
        subject=subject,
        sender=sender,
        to=to,
        cc=cc,
        date=date,
        message_id=message_id,
        body=final_body,
        attachments=all_attachments,
        image_count=img_ctx.image_count if img_ctx else 0,
    )


def _extract_msg_message_id(msg: Any) -> str:
    raw = str(getattr(msg, "messageId", "") or "").strip()
    if raw:
        return raw
    header = getattr(msg, "header", None)
    if header is not None and hasattr(header, "get"):
        return str(header.get("Message-ID") or header.get("message-id") or "").strip()
    return ""


def _decode_msg_html(msg_obj: Any) -> str:
    html_body = getattr(msg_obj, "htmlBody", None)
    if isinstance(html_body, (bytes, bytearray)):
        str_enc = str(getattr(msg_obj, "stringEncoding", None) or "").strip() or "utf-8"
        decoded_html = UnicodeDammit(bytes(html_body)).unicode_markup
        if not decoded_html:
            try:
                decoded_html = bytes(html_body).decode(str_enc, errors="replace")
            except LookupError:
                decoded_html = bytes(html_body).decode("utf-8", errors="replace")
        return decoded_html
    if isinstance(html_body, str):
        return html_body
    return ""


def _extract_msg_body(msg_obj: Any) -> str:
    """Extract plain text or HTML->Markdown body from an extract_msg message/attachment."""
    raw_body = str(getattr(msg_obj, "body", "") or "").strip()
    if raw_body:
        return raw_body
    html_body = _decode_msg_html(msg_obj)
    if html_body.strip():
        _, md_body = html_to_markdown(html_body)
        return md_body
    return ""


def _parse_msg(
    path: Path,
    att_dir: Path | None,
    extract_attachments: bool,
    img_staging_dir: Path | None = None,
) -> tuple[str, dict[str, Any], str, list[ParsedAttachment]]:
    import extract_msg  # Lazy import so non-.msg parsing stays fast

    msg = extract_msg.openMsg(str(path))
    img_ctx = (
        _EmailImageContext(img_staging_dir)
        if (extract_attachments and att_dir is not None and img_staging_dir is not None)
        else None
    )
    try:
        subject = str(getattr(msg, "subject", "") or "").strip()
        sender = str(getattr(msg, "sender", "") or "").strip()
        to = str(getattr(msg, "to", "") or "").strip()
        cc = str(getattr(msg, "cc", "") or "").strip()
        date = str(getattr(msg, "date", "") or "").strip()
        message_id = _extract_msg_message_id(msg)

        plain_body = str(getattr(msg, "body", "") or "").strip()
        html_text = _decode_msg_html(msg)

        non_image_attachments: list[ParsedAttachment] = []
        if extract_attachments and att_dir is not None:
            saved_idx = 0
            raw_part_count = 0
            att_total_bytes = 0
            for att in getattr(msg, "attachments", []) or []:
                data = getattr(att, "data", None)
                att_cid = _normalize_cid(
                    str(getattr(att, "cid", None) or getattr(att, "contentId", None) or "")
                )
                att_mime = str(getattr(att, "mimetype", None) or "").strip().lower()
                att_name = (
                    getattr(att, "longFilename", None)
                    or getattr(att, "shortFilename", None)
                    or getattr(att, "name", None)
                    or f"attachment_{raw_part_count + 1}.bin"
                )
                if isinstance(data, (bytes, bytearray)) and data:
                    raw_bytes = bytes(data)
                    orig_att_name = str(att_name)
                    is_img = is_candidate_image(orig_att_name, att_mime)
                elif data is not None and (hasattr(data, "body") or hasattr(data, "subject")):
                    emb_subj = str(getattr(data, "subject", "") or "").strip() or str(att_name)
                    emb_from = str(getattr(data, "sender", "") or "").strip()
                    emb_date = str(getattr(data, "date", "") or "").strip()
                    emb_body = _extract_msg_body(data)
                    emb_md = _format_email_markdown(
                        subject=emb_subj,
                        sender=emb_from,
                        to=str(getattr(data, "to", "") or "").strip(),
                        cc=str(getattr(data, "cc", "") or "").strip(),
                        date=emb_date,
                        body=emb_body,
                        attachments=[],
                    )
                    raw_bytes = emb_md.encode("utf-8")
                    base_stem = Path(str(att_name)).stem or f"embedded_email_{saved_idx + 1}"
                    orig_att_name = f"{base_stem}.md"
                    is_img = False
                else:
                    continue
                if raw_part_count >= MAX_EMAIL_ATTACHMENTS:
                    raise ValueError(
                        f"Email exceeds maximum attachment count ({MAX_EMAIL_ATTACHMENTS})"
                    )
                att_total_bytes += len(raw_bytes)
                if att_total_bytes > MAX_EMAIL_ATTACHMENTS_BYTES:
                    raise ValueError(
                        f"Email attachments exceed maximum total size of "
                        f"{MAX_EMAIL_ATTACHMENTS_BYTES // (1024 * 1024)} MiB"
                    )
                raw_part_count += 1
                if is_img and img_ctx is not None:
                    if not Path(orig_att_name).suffix and att_mime in IMAGE_EXT_BY_MIME:
                        orig_att_name = f"{orig_att_name}{IMAGE_EXT_BY_MIME[att_mime]}"
                    loc = f"Inline CID: {att_cid}" if att_cid else f"Attachment: {orig_att_name}"
                    img_ctx.stage_email_image(
                        raw_bytes,
                        orig_name=orig_att_name,
                        locator=loc,
                        cid=att_cid,
                    )
                else:
                    saved_idx += 1
                    non_image_attachments.append(
                        _save_and_parse_attachment(
                            raw_bytes=raw_bytes,
                            orig_name=orig_att_name,
                            index=saved_idx,
                            att_dir=att_dir,
                            img_ctx=img_ctx,
                        )
                    )
    finally:
        close_fn = getattr(msg, "close", None)
        if callable(close_fn):
            close_fn()

    selected_body, inline_refs = _select_email_body(plain_body, html_text, img_ctx)
    final_body = _append_unreferenced_email_images(selected_body, img_ctx, inline_refs)
    all_attachments = [*non_image_attachments, *(img_ctx.attachments if img_ctx else [])]

    return _build_email_result(
        path=path,
        subject=subject,
        sender=sender,
        to=to,
        cc=cc,
        date=date,
        message_id=message_id,
        body=final_body,
        attachments=all_attachments,
        image_count=img_ctx.image_count if img_ctx else 0,
    )


def parse_email_file(
    path: Path,
    *,
    staging_dir: Path | None = None,
    extract_attachments: bool = True,
) -> tuple[str, dict[str, Any], str, list[ParsedAttachment]]:
    import shutil

    created_temp = False
    att_dir: Path | None = None
    img_staging_dir: Path | None = None
    if extract_attachments:
        if staging_dir is not None:
            att_dir = staging_dir / "attachments"
            img_staging_dir = staging_dir
        else:
            att_dir = Path(tempfile.mkdtemp(prefix="makulore_att_"))
            img_staging_dir = att_dir
            created_temp = True

    try:
        if path.suffix.lower() == ".msg":
            res = _parse_msg(path, att_dir, extract_attachments, img_staging_dir)
        else:
            res = _parse_eml(path, att_dir, extract_attachments, img_staging_dir)
    except Exception:
        if created_temp and att_dir is not None:
            shutil.rmtree(att_dir, ignore_errors=True)
        raise
    if created_temp and att_dir is not None and not res[3]:
        shutil.rmtree(att_dir, ignore_errors=True)
    return res
