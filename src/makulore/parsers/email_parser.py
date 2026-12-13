"""Outlook (.msg) and standard (.eml) email parser with attachment extraction."""

from __future__ import annotations

import email
import hashlib
import mimetypes
import tempfile
from email import policy
from pathlib import Path
from typing import Any

from bs4 import UnicodeDammit

from makulore.models import ParsedAttachment
from makulore.parsers._utils import html_to_markdown, sanitize_filename

MAX_MIME_DEPTH = 20
MAX_EMAIL_ATTACHMENTS = 50
MAX_EMAIL_ATTACHMENTS_BYTES = 100 * 1024 * 1024


def _safe_att_filename(name: str, index: int) -> str:
    return sanitize_filename(name, default=f"attachment_{index}.bin")


def _save_and_parse_attachment(
    *,
    raw_bytes: bytes,
    orig_name: str,
    index: int,
    att_dir: Path,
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

    if dest.suffix.lower() in SUPPORTED_LOCAL_EXTENSIONS:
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
    if attachments:
        att_list = ", ".join(f"`{a.original_filename}` ({a.ref_id})" for a in attachments)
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
    path: Path, att_dir: Path | None, extract_attachments: bool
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
    attachments: list[ParsedAttachment] = []
    att_idx = 0
    att_total_bytes = 0

    def _walk_part(part: Any, *, depth: int = 0) -> None:
        nonlocal att_idx, att_total_bytes
        if depth > MAX_MIME_DEPTH:
            return
        ctype = (part.get_content_type() or "").lower()
        disp = (_safe_header(part, "Content-Disposition").split(";", 1)[0]).lower()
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
                    if att_idx >= MAX_EMAIL_ATTACHMENTS:
                        raise ValueError(
                            f"Email exceeds maximum attachment count ({MAX_EMAIL_ATTACHMENTS})"
                        )
                    att_total_bytes += len(raw_bytes)
                    if att_total_bytes > MAX_EMAIL_ATTACHMENTS_BYTES:
                        raise ValueError(
                            f"Email attachments exceed maximum total size of "
                            f"{MAX_EMAIL_ATTACHMENTS_BYTES // (1024 * 1024)} MiB"
                        )
                    att_idx += 1
                    attachments.append(
                        _save_and_parse_attachment(
                            raw_bytes=raw_bytes,
                            orig_name=filename or f"attached_email_{att_idx}.eml",
                            index=att_idx,
                            att_dir=att_dir,
                        )
                    )
            return

        if part.is_multipart():
            for child in part.get_payload() or []:
                _walk_part(child, depth=depth + 1)
            return

        if disp == "attachment" or filename:
            if extract_attachments and att_dir is not None:
                payload = part.get_payload(decode=True) or b""
                if payload:
                    if att_idx >= MAX_EMAIL_ATTACHMENTS:
                        raise ValueError(
                            f"Email exceeds maximum attachment count ({MAX_EMAIL_ATTACHMENTS})"
                        )
                    att_total_bytes += len(payload)
                    if att_total_bytes > MAX_EMAIL_ATTACHMENTS_BYTES:
                        raise ValueError(
                            f"Email attachments exceed maximum total size of "
                            f"{MAX_EMAIL_ATTACHMENTS_BYTES // (1024 * 1024)} MiB"
                        )
                    att_idx += 1
                    attachments.append(
                        _save_and_parse_attachment(
                            raw_bytes=payload,
                            orig_name=filename or f"attachment_{att_idx}.bin",
                            index=att_idx,
                            att_dir=att_dir,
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

    body = "\n\n".join(p for p in plain_parts if p)
    if not body and html_parts:
        _, body = html_to_markdown("\n".join(html_parts))

    return _build_email_result(
        path=path,
        subject=subject,
        sender=sender,
        to=to,
        cc=cc,
        date=date,
        message_id=message_id,
        body=body,
        attachments=attachments,
    )


def _extract_msg_message_id(msg: Any) -> str:
    raw = str(getattr(msg, "messageId", "") or "").strip()
    if raw:
        return raw
    header = getattr(msg, "header", None)
    if header is not None and hasattr(header, "get"):
        return str(header.get("Message-ID") or header.get("message-id") or "").strip()
    return ""


def _extract_msg_body(msg_obj: Any) -> str:
    """Extract plain text or HTML->Markdown body from an extract_msg message/attachment."""
    raw_body = str(getattr(msg_obj, "body", "") or "").strip()
    if raw_body:
        return raw_body
    html_body = getattr(msg_obj, "htmlBody", None)
    if isinstance(html_body, (bytes, bytearray)):
        str_enc = str(getattr(msg_obj, "stringEncoding", None) or "").strip() or "utf-8"
        decoded_html = UnicodeDammit(bytes(html_body)).unicode_markup
        if not decoded_html:
            try:
                decoded_html = bytes(html_body).decode(str_enc, errors="replace")
            except LookupError:
                decoded_html = bytes(html_body).decode("utf-8", errors="replace")
        html_body = decoded_html
    if isinstance(html_body, str) and html_body.strip():
        _, md_body = html_to_markdown(html_body)
        return md_body
    return ""


def _parse_msg(
    path: Path, att_dir: Path | None, extract_attachments: bool
) -> tuple[str, dict[str, Any], str, list[ParsedAttachment]]:
    import extract_msg  # Lazy import so non-.msg parsing stays fast

    msg = extract_msg.openMsg(str(path))
    try:
        subject = str(getattr(msg, "subject", "") or "").strip()
        sender = str(getattr(msg, "sender", "") or "").strip()
        to = str(getattr(msg, "to", "") or "").strip()
        cc = str(getattr(msg, "cc", "") or "").strip()
        date = str(getattr(msg, "date", "") or "").strip()
        message_id = _extract_msg_message_id(msg)

        raw_body = _extract_msg_body(msg)

        attachments: list[ParsedAttachment] = []
        if extract_attachments and att_dir is not None:
            saved_idx = 0
            att_total_bytes = 0
            for att in getattr(msg, "attachments", []) or []:
                data = getattr(att, "data", None)
                att_name = (
                    getattr(att, "longFilename", None)
                    or getattr(att, "shortFilename", None)
                    or getattr(att, "name", None)
                    or f"attachment_{saved_idx + 1}.bin"
                )
                if isinstance(data, (bytes, bytearray)) and data:
                    raw_bytes = bytes(data)
                    orig_att_name = str(att_name)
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
                else:
                    continue
                if saved_idx >= MAX_EMAIL_ATTACHMENTS:
                    raise ValueError(
                        f"Email exceeds maximum attachment count ({MAX_EMAIL_ATTACHMENTS})"
                    )
                att_total_bytes += len(raw_bytes)
                if att_total_bytes > MAX_EMAIL_ATTACHMENTS_BYTES:
                    raise ValueError(
                        f"Email attachments exceed maximum total size of "
                        f"{MAX_EMAIL_ATTACHMENTS_BYTES // (1024 * 1024)} MiB"
                    )
                saved_idx += 1
                attachments.append(
                    _save_and_parse_attachment(
                        raw_bytes=raw_bytes,
                        orig_name=orig_att_name,
                        index=saved_idx,
                        att_dir=att_dir,
                    )
                )
    finally:
        close_fn = getattr(msg, "close", None)
        if callable(close_fn):
            close_fn()

    return _build_email_result(
        path=path,
        subject=subject,
        sender=sender,
        to=to,
        cc=cc,
        date=date,
        message_id=message_id,
        body=raw_body,
        attachments=attachments,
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
    if extract_attachments:
        if staging_dir is not None:
            att_dir = staging_dir / "attachments"
        else:
            att_dir = Path(tempfile.mkdtemp(prefix="makulore_att_"))
            created_temp = True

    try:
        if path.suffix.lower() == ".msg":
            res = _parse_msg(path, att_dir, extract_attachments)
        else:
            res = _parse_eml(path, att_dir, extract_attachments)
    except Exception:
        if created_temp and att_dir is not None:
            shutil.rmtree(att_dir, ignore_errors=True)
        raise
    if created_temp and att_dir is not None and not res[3]:
        shutil.rmtree(att_dir, ignore_errors=True)
    return res
