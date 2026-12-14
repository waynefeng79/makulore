"""Web, JIRA, and Confluence content fetchers plus pre-fetched stdin wrapper."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import re
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from makulore.config import ClientConfig
from makulore.models import ParsedAttachment, ParsedDocument
from makulore.parsers._utils import extract_markdown_h1, html_to_markdown
from makulore.parsers.media import (
    MAX_EMBEDDED_IMAGES,
    MAX_SINGLE_EMBEDDED_IMAGE_BYTES,
    is_candidate_image,
    stage_embedded_image,
)
from makulore.utils import escape_md_link_label


def detect_provider(url: str, explicit_provider: str | None = None) -> str:
    if explicit_provider:
        chosen = explicit_provider.strip().lower()
        if chosen not in {"auto", "web", "jira", "confluence"}:
            raise ValueError(
                f"Unsupported provider {explicit_provider!r}; expected auto, web, jira, or confluence"
            )
        if chosen != "auto":
            return chosen
    parsed = urlparse(url)
    if re.search(r"/browse/[A-Z][A-Z0-9_]+-\d+", parsed.path):
        return "jira"
    if (
        ("/wiki/" in parsed.path and re.search(r"/pages/\d+", parsed.path))
        or re.search(r"/spaces/[^/]+/pages/\d+", parsed.path)
    ):
        return "confluence"
    if "pageId" in parse_qs(parsed.query):
        return "confluence"
    return "web"


def _validate_http_url(url: str) -> str:
    cleaned = url.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"Unsupported or invalid URL (control characters not allowed): {url!r}")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Unsupported or invalid URL (expected http:// or https://): {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"Credentials embedded in URL are not allowed: {url!r}")
    return cleaned


def _normalized_origin_tuple(parsed_url: Any) -> tuple[str, str, int]:
    scheme = parsed_url.scheme.lower()
    host = (parsed_url.hostname or "").lower()
    port = parsed_url.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _origin_matches(configured_url: str, target_url: str) -> bool:
    if not configured_url.strip():
        return False
    cfg = urlparse(configured_url.strip())
    tgt = urlparse(target_url.strip())
    if not cfg.hostname or not tgt.hostname:
        return False
    return _normalized_origin_tuple(cfg) == _normalized_origin_tuple(tgt)


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
    )


def _check_safe_target_host(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in {"localhost", "metadata.google.internal"} or host.endswith(".localhost"):
        raise ValueError(f"Blocked unsafe target host in URL: {url!r}")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            return
        for info in infos:
            addr = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(str(addr).split("%", 1)[0])
            except ValueError:
                continue
            if _is_blocked_ip(resolved_ip):
                raise ValueError(
                    f"Blocked unsafe resolved IP ({resolved_ip}) for URL: {url!r}"
                ) from None
    else:
        if _is_blocked_ip(ip_obj):
            raise ValueError(f"Blocked unsafe IP target ({ip_obj}) in URL: {url!r}")


_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _fetch_bytes_safe(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    max_bytes: int,
    timeout: float = 20.0,
    text_only: bool = False,
    allow_404: bool = False,
) -> tuple[bytes, int, str, str, str]:
    current_url = _validate_http_url(url)
    _check_safe_target_host(current_url)
    req_headers = dict(headers or {})

    for _hop in range(_MAX_REDIRECTS + 1):
        with httpx.stream(
            "GET",
            current_url,
            headers=req_headers,
            timeout=timeout,
            follow_redirects=False,
        ) as resp:
            if resp.status_code in _REDIRECT_STATUSES and resp.headers.get("location"):
                next_raw = urljoin(current_url, resp.headers["location"])
                next_url = _validate_http_url(next_raw)
                _check_safe_target_host(next_url)
                if not _origin_matches(current_url, next_url):
                    req_headers.pop("Authorization", None)
                current_url = next_url
                continue

            if allow_404 and resp.status_code == 404:
                return b"", 404, "", "utf-8", str(resp.url)
            resp.raise_for_status()

            ctype = (resp.headers.get("content-type") or "").lower()
            if text_only and not _is_supported_text_ctype(ctype):
                raise ValueError(f"Unsupported non-text content-type {ctype!r} from {current_url}")
            raw_len = (resp.headers.get("content-length") or "").strip()
            if raw_len:
                try:
                    if int(raw_len) > max_bytes:
                        raise ValueError(
                            f"Fetched response from {current_url} exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MiB"
                        )
                except ValueError as len_exc:
                    if "exceeds maximum allowed size" in str(len_exc):
                        raise
            chunks: list[bytes] = []
            total_bytes = 0
            for chunk in resp.iter_bytes(65536):
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise ValueError(
                        f"Fetched response from {current_url} exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MiB"
                    )
                chunks.append(chunk)
            encoding = resp.encoding or "utf-8"
            final_url = str(resp.url)
            return b"".join(chunks), resp.status_code, ctype, encoding, final_url

    raise RuntimeError(f"Too many redirects while fetching {url}")


def _basic_auth_header(email: str, token: str) -> dict[str, str]:
    encoded = base64.b64encode(f"{email}:{token}".encode()).decode("ascii")
    return {"Authorization": f"Basic {encoded}"}


def _atlassian_auth_headers(
    *,
    configured_base: str,
    target_url: str,
    email: str,
    api_token: str,
    pat: str,
) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if _origin_matches(configured_base, target_url):
        if email and api_token:
            headers.update(_basic_auth_header(email, api_token))
        elif pat:
            headers["Authorization"] = f"Bearer {pat}"
    return headers


def _atlassian_binary_headers(
    *,
    configured_base: str,
    target_url: str,
    email: str,
    api_token: str,
    pat: str,
) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "image/*,*/*;q=0.8"}
    if _origin_matches(configured_base, target_url):
        if email and api_token:
            headers.update(_basic_auth_header(email, api_token))
        elif pat:
            headers["Authorization"] = f"Bearer {pat}"
    return headers


def _fetch_first_json_with_url(
    urls: list[str],
    headers: dict[str, str],
    *,
    label: str,
) -> tuple[dict[str, Any], str]:
    last_err = f"HTTP 404 on all endpoints for {label}"
    for idx, endpoint in enumerate(urls):
        is_last = idx == len(urls) - 1
        try:
            raw_bytes, status_code, _, encoding, final_url = _fetch_bytes_safe(
                endpoint,
                headers=headers,
                max_bytes=MAX_WEB_BYTES,
                allow_404=not is_last,
            )
            if status_code == 404 and not is_last:
                continue
            payload = json.loads(raw_bytes.decode(encoding or "utf-8", errors="replace"))
            if not isinstance(payload, dict):
                raise ValueError(f"Expected JSON object response from {endpoint}")
            return payload, final_url or endpoint
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            last_err = str(exc)
    raise RuntimeError(f"Failed to fetch {label}: {last_err}")


def _fetch_first_json(
    urls: list[str],
    headers: dict[str, str],
    *,
    label: str,
) -> dict[str, Any]:
    payload, _ = _fetch_first_json_with_url(urls, headers, label=label)
    return payload


MAX_WEB_IMAGE_TOTAL_BYTES = 50 * 1024 * 1024
_JIRA_CODE_BLOCK_RE = re.compile(
    r"(\{(?:code|noformat)(?::[^}]*)?\}.*?\{(?:code|noformat)\})",
    re.IGNORECASE | re.DOTALL,
)
_JIRA_IMG_TOKEN_RE = re.compile(r"!([^!\r\n|]+?)(?:\|([^!\r\n]*))?!")
_JIRA_ALT_PARAM_RE = re.compile(
    r'(?:^|,)\s*alt\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^,]*))',
    re.IGNORECASE,
)


class _RemoteImageStager:
    """Safely download, validate, deduplicate, and stage remote JIRA/Confluence images."""

    def __init__(
        self,
        *,
        staging_dir: Path,
        configured_base: str,
        email: str,
        api_token: str,
        pat: str,
    ) -> None:
        self.staging_dir = staging_dir
        self.configured_base = configured_base
        self.email = email
        self.api_token = api_token
        self.pat = pat
        self.attachments: list[ParsedAttachment] = []
        self.seen_sha256: set[str] = set()
        self.raw_sha_to_ref: dict[str, str] = {}
        self.url_cache: dict[str, str | None] = {}
        self.total_downloaded_bytes = 0

    def stage_url(
        self,
        download_url: str,
        *,
        stem_hint: str,
        locator: str,
        extra_meta: dict[str, Any] | None = None,
    ) -> str | None:
        try:
            clean_url = _validate_http_url(download_url)
        except ValueError:
            return None

        if clean_url in self.url_cache:
            return self.url_cache[clean_url]
        if len(self.attachments) >= MAX_EMBEDDED_IMAGES:
            self.url_cache[clean_url] = None
            return None
        remaining_budget = MAX_WEB_IMAGE_TOTAL_BYTES - self.total_downloaded_bytes
        if remaining_budget <= 0:
            self.url_cache[clean_url] = None
            return None

        headers = _atlassian_binary_headers(
            configured_base=self.configured_base,
            target_url=clean_url,
            email=self.email,
            api_token=self.api_token,
            pat=self.pat,
        )
        per_image_cap = min(MAX_SINGLE_EMBEDDED_IMAGE_BYTES, remaining_budget)
        try:
            raw_bytes, _, ctype, _, _ = _fetch_bytes_safe(
                clean_url,
                headers=headers,
                max_bytes=per_image_cap,
                timeout=15.0,
            )
        except (httpx.HTTPError, ValueError, RuntimeError, OSError):
            self.url_cache[clean_url] = None
            return None

        ctype_base = (ctype or "").split(";", 1)[0].strip().lower()
        if (
            ctype_base.startswith("text/")
            or "html" in ctype_base
            or "json" in ctype_base
            or "xml" in ctype_base
        ):
            self.url_cache[clean_url] = None
            return None

        self.total_downloaded_bytes += len(raw_bytes)
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        existing_ref = self.raw_sha_to_ref.get(raw_sha)
        if existing_ref is not None:
            self.url_cache[clean_url] = existing_ref
            return existing_ref

        ref_id = f"img-{len(self.attachments) + 1}"
        att = stage_embedded_image(
            raw_bytes,
            staging_dir=self.staging_dir,
            ref_id=ref_id,
            stem_hint=stem_hint,
            locator=locator,
            seen_sha256=self.seen_sha256,
            count_so_far=len(self.attachments),
        )
        if att is None:
            self.url_cache[clean_url] = None
            return None

        att.metadata["source_url"] = clean_url
        if extra_meta:
            att.metadata.update(extra_meta)
        self.attachments.append(att)
        self.raw_sha_to_ref[raw_sha] = att.ref_id
        self.url_cache[clean_url] = att.ref_id
        return att.ref_id


def _adf_to_text(
    node: Any,
    *,
    resolve_media: Callable[[dict[str, Any], str], str | None] | None = None,
) -> str:
    """Convert Atlassian Document Format (ADF) JSON nodes into Markdown text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    ntype = node.get("type", "")
    attrs = node.get("attrs") or {}
    if ntype == "text":
        return str(node.get("text", ""))
    if ntype == "hardBreak":
        return "\n"
    if ntype == "mention":
        return str(attrs.get("text") or "")
    if ntype == "emoji":
        return str(attrs.get("text") or attrs.get("shortName") or "")
    if ntype == "inlineCard":
        return str(attrs.get("url") or "")
    if ntype == "rule":
        return "---\n"
    if ntype == "media":
        if resolve_media is not None:
            return resolve_media(attrs, "") or ""
        return ""

    children = node.get("content", []) or []
    if ntype == "mediaSingle":
        caption_parts: list[str] = []
        media_children: list[dict[str, Any]] = []
        for ch in children:
            if not isinstance(ch, dict):
                continue
            if ch.get("type") == "caption":
                cap_txt = " ".join(
                    _adf_to_text(grand, resolve_media=resolve_media).strip()
                    for grand in (ch.get("content") or [])
                ).strip()
                if cap_txt:
                    caption_parts.append(cap_txt)
            elif ch.get("type") == "media":
                media_children.append(ch)
        caption = " ".join(caption_parts).strip()
        rendered_media: list[str] = []
        if resolve_media is not None:
            for mnode in media_children:
                mattrs = mnode.get("attrs") or {}
                md_img = resolve_media(mattrs, caption)
                if md_img:
                    rendered_media.append(md_img)
        if rendered_media:
            return "\n\n".join(rendered_media) + "\n"
        return f"{caption}\n" if caption else ""

    if ntype in {"mediaGroup", "mediaInline"}:
        parts = [_adf_to_text(c, resolve_media=resolve_media) for c in children]
        non_empty = [p for p in parts if p]
        if not non_empty:
            return ""
        return ("" if ntype == "mediaInline" else "\n\n").join(non_empty) + (
            "" if ntype == "mediaInline" else "\n"
        )

    if ntype == "table":
        rows: list[str] = []
        col_count = 0
        for ch in children:
            if isinstance(ch, dict) and ch.get("type") == "tableRow":
                cells = [
                    _adf_to_text(cell, resolve_media=resolve_media)
                    for cell in (ch.get("content") or [])
                ]
                if cells:
                    rows.append("| " + " | ".join(cells) + " |")
                    col_count = max(col_count, len(cells))
            else:
                rendered = _adf_to_text(ch, resolve_media=resolve_media)
                if rendered:
                    rows.append(rendered)
        if not rows:
            return ""
        if col_count >= 1:
            sep = "| " + " | ".join("---" for _ in range(col_count)) + " |"
            return "\n".join([rows[0], sep, *rows[1:]]) + "\n"
        return "\n".join(rows) + "\n"

    parts = [_adf_to_text(c, resolve_media=resolve_media) for c in children]
    if ntype in {"paragraph", "heading"}:
        joined = "".join(parts)
    else:
        joined = "\n".join(p for p in parts if p)

    if ntype == "heading":
        raw_level = attrs.get("level", 2)
        try:
            level = int(raw_level)
        except (TypeError, ValueError):
            level = 2
        clean_heading = " ".join(joined.split())
        return f"{'#' * max(1, min(level, 6))} {clean_heading}\n" if clean_heading else ""
    if ntype == "bulletList":
        return "\n".join(f"- {p.removeprefix('- ')}" for p in parts if p) + "\n"
    if ntype == "orderedList":
        return (
            "\n".join(f"{idx}. {p}" for idx, p in enumerate((x for x in parts if x), start=1))
            + "\n"
        )
    if ntype == "listItem":
        return "\n".join(p.strip() for p in parts if p and p.strip())
    if ntype in {"tableCell", "tableHeader"}:
        return " ".join(p.strip() for p in parts if p and p.strip()).replace("|", "\\|")
    if ntype == "tableRow":
        cells = [p for p in parts if p is not None]
        return "| " + " | ".join(cells) + " |" if cells else ""
    if ntype == "blockquote":
        return "\n".join(f"> {ln}" for ln in joined.splitlines()) + "\n"
    if ntype == "codeBlock":
        lang = str(attrs.get("language") or "").strip()
        return f"```{lang}\n{joined}\n```\n"
    return joined + ("\n" if ntype == "paragraph" and joined else "")


def _rewrite_jira_wiki_images(
    text: str,
    resolve_wiki_img: Callable[[str, str], str | None],
) -> str:
    if not text or "!" not in text:
        return text

    segments = _JIRA_CODE_BLOCK_RE.split(text)
    out_segments: list[str] = []
    for idx, seg in enumerate(segments):
        if idx % 2 == 1:
            out_segments.append(seg)
            continue
        pos = 0
        rebuilt: list[str] = []
        while pos < len(seg):
            m = _JIRA_IMG_TOKEN_RE.search(seg, pos)
            if m is None:
                rebuilt.append(seg[pos:])
                break
            target = m.group(1).strip()
            params = m.group(2) or ""
            alt = ""
            if params:
                am = _JIRA_ALT_PARAM_RE.search(params)
                if am:
                    alt = (am.group(1) or am.group(2) or am.group(3) or "").strip()
            repl = resolve_wiki_img(target, alt)
            if repl is not None:
                rebuilt.append(seg[pos : m.start()])
                rebuilt.append(repl)
                pos = m.end()
            else:
                rebuilt.append(seg[pos : m.start() + 1])
                pos = m.start() + 1
        out_segments.append("".join(rebuilt))
    return "".join(out_segments)


def fetch_jira_issue(
    url: str,
    config: ClientConfig,
    *,
    staging_dir: Path | None = None,
    extract_images: bool = True,
) -> ParsedDocument:
    url = _validate_http_url(url)
    parsed = urlparse(url)
    match = re.search(r"/browse/([A-Z][A-Z0-9_]+-\d+)", parsed.path)
    if not match:
        raise ValueError(f"Could not extract JIRA issue key from URL: {url}")
    issue_key = match.group(1)
    prefix = parsed.path[: match.start()].rstrip("/")
    base_url = f"{parsed.scheme}://{parsed.netloc}{prefix}".rstrip("/")
    headers = _atlassian_auth_headers(
        configured_base=config.jira_url,
        target_url=url,
        email=config.jira_email,
        api_token=config.jira_api_token,
        pat=config.jira_personal_token,
    )
    data = _fetch_first_json(
        [f"{base_url}/rest/api/{api_ver}/issue/{issue_key}" for api_ver in ("3", "2")],
        headers,
        label=f"JIRA issue {issue_key}",
    )

    fields = data.get("fields") or {}
    summary = str(fields.get("summary") or issue_key)
    status_name = str((fields.get("status") or {}).get("name") or "")
    issue_type = str((fields.get("issuetype") or {}).get("name") or "")
    assignee = str((fields.get("assignee") or {}).get("displayName") or "")
    labels = fields.get("labels") or []

    stager: _RemoteImageStager | None = None
    ordered_atts: list[dict[str, Any]] = []
    att_by_id: dict[str, dict[str, Any]] = {}
    att_by_name: dict[str, dict[str, Any]] = {}
    referenced_att_ids: set[str] = set()
    referenced_att_names: set[str] = set()

    if staging_dir is not None and extract_images:
        stager = _RemoteImageStager(
            staging_dir=staging_dir,
            configured_base=config.jira_url,
            email=config.jira_email,
            api_token=config.jira_api_token,
            pat=config.jira_personal_token,
        )
        for item in fields.get("attachment") or []:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("filename") or "").strip()
            mime = str(item.get("mimeType") or "").strip()
            content_url = str(item.get("content") or "").strip()
            att_id = str(item.get("id") or "").strip()
            if not content_url or not is_candidate_image(fname, mime):
                continue
            rec = {
                "id": att_id,
                "filename": fname or Path(urlparse(content_url).path).name or "attachment.png",
                "content_url": content_url,
                "mime": mime,
            }
            ordered_atts.append(rec)
            if att_id:
                att_by_id[att_id] = rec
            if fname:
                att_by_name.setdefault(fname.lower(), rec)

    def _find_jira_att(
        *,
        att_id: str = "",
        name: str = "",
        candidate_url: str = "",
    ) -> dict[str, Any] | None:
        if att_id and att_id in att_by_id:
            return att_by_id[att_id]
        if name and name.lower() in att_by_name:
            return att_by_name[name.lower()]
        if candidate_url:
            url_name = unquote(Path(urlparse(candidate_url).path).name).lower()
            if url_name in att_by_name:
                return att_by_name[url_name]
        return None

    def _mark_referenced(rec: dict[str, Any] | None) -> None:
        if rec is None:
            return
        if rec["id"]:
            referenced_att_ids.add(rec["id"])
        if rec["filename"]:
            referenced_att_names.add(rec["filename"].lower())

    def _make_adf_resolver(section_label: str) -> Callable[[dict[str, Any], str], str | None]:
        def _resolve(attrs: dict[str, Any], caption: str) -> str | None:
            if stager is None:
                return None
            media_type = str(attrs.get("type") or "file").strip().lower()
            ext_url = str(attrs.get("url") or "").strip() if media_type == "external" else ""
            att_id = str(attrs.get("id") or "").strip()
            fname = str(attrs.get("__fileName") or "").strip()
            alt_attr = str(attrs.get("alt") or "").strip()
            matched = _find_jira_att(att_id=att_id, name=fname or alt_attr, candidate_url=ext_url)
            if matched is not None:
                dl_url = matched["content_url"]
                stem = matched["filename"]
                _mark_referenced(matched)
                locator = f"{section_label} / {matched['filename']}"
            elif ext_url:
                dl_url = ext_url
                stem = fname or unquote(Path(urlparse(ext_url).path).name) or "external_image"
                locator = section_label
            else:
                return None
            ref_id = stager.stage_url(dl_url, stem_hint=stem, locator=locator)
            if not ref_id:
                return None
            label = caption or alt_attr or fname or (matched["filename"] if matched else "") or "image"
            return f"![{escape_md_link_label(label)}](asset://{ref_id})"

        return _resolve

    def _make_wiki_resolver(section_label: str) -> Callable[[str, str], str | None]:
        def _resolve(target: str, alt: str) -> str | None:
            if stager is None or not target:
                return None
            matched = _find_jira_att(name=target, candidate_url=target)
            if matched is not None:
                dl_url = matched["content_url"]
                stem = matched["filename"]
                _mark_referenced(matched)
                locator = f"{section_label} / {matched['filename']}"
            elif re.match(r"^https?://\S+$", target, re.IGNORECASE):
                dl_url = target
                stem = unquote(Path(urlparse(target).path).name) or "image"
                locator = section_label
            else:
                return None
            ref_id = stager.stage_url(dl_url, stem_hint=stem, locator=locator)
            if not ref_id:
                return None
            label = alt or (matched["filename"] if matched else target) or "image"
            return f"![{escape_md_link_label(label)}](asset://{ref_id})"

        return _resolve

    desc_raw = fields.get("description")
    if isinstance(desc_raw, dict):
        desc_text = _adf_to_text(
            desc_raw,
            resolve_media=_make_adf_resolver("Description") if stager is not None else None,
        )
    else:
        desc_text = str(desc_raw or "")
        if stager is not None:
            desc_text = _rewrite_jira_wiki_images(desc_text, _make_wiki_resolver("Description"))

    comments_list: list[str] = []
    comments = ((fields.get("comment") or {}).get("comments")) or []
    for c_idx, c in enumerate(comments, start=1):
        author = str((c.get("author") or {}).get("displayName") or "unknown")
        body_raw = c.get("body")
        c_label = f"Comment {c_idx} ({author})"
        if isinstance(body_raw, dict):
            c_body = _adf_to_text(
                body_raw,
                resolve_media=_make_adf_resolver(c_label) if stager is not None else None,
            )
        else:
            c_body = str(body_raw or "")
            if stager is not None:
                c_body = _rewrite_jira_wiki_images(c_body, _make_wiki_resolver(c_label))
        if c_body.strip():
            comments_list.append(f"### Comment by {author}\n\n{c_body.strip()}")

    sections = [
        f"# [{issue_key}] {summary}",
        "",
        f"- **URL:** {url}",
        f"- **Type:** {issue_type}",
        f"- **Status:** {status_name}",
    ]
    if assignee:
        sections.append(f"- **Assignee:** {assignee}")
    if labels:
        sections.append(f"- **Labels:** {', '.join(labels)}")
    sections.extend(["", "## Description", "", desc_text.strip() or "_(No description)_"])
    if comments_list:
        sections.extend(["", "## Comments", "", *comments_list])

    if stager is not None and ordered_atts:
        remaining_markers: list[str] = []
        for att in ordered_atts:
            if (att["id"] and att["id"] in referenced_att_ids) or (
                att["filename"] and att["filename"].lower() in referenced_att_names
            ):
                continue
            ref_id = stager.stage_url(
                att["content_url"],
                stem_hint=att["filename"],
                locator=f"Attachment: {att['filename']}",
            )
            if ref_id:
                remaining_markers.append(
                    f"![{escape_md_link_label(att['filename'])}](asset://{ref_id})"
                )
        if remaining_markers:
            sections.extend(["", "## Attached Images", "", "\n\n".join(remaining_markers)])

    meta: dict[str, Any] = {
        "provider": "jira",
        "issue_key": issue_key,
        "status": status_name,
        "issue_type": issue_type,
        "labels": labels,
    }
    staged_attachments = stager.attachments if stager is not None else []
    if staged_attachments:
        meta["extracted_image_count"] = len(staged_attachments)

    return ParsedDocument(
        source_type="url",
        title=f"{issue_key}: {summary}",
        canonical_url=url,
        mime_type="text/html",
        metadata=meta,
        parsed_markdown="\n".join(sections).strip(),
        attachments=staged_attachments,
    )


def _resolve_confluence_download_url(raw_path: str, *, origin: str, site_base: str) -> str:
    raw = raw_path.strip()
    if not raw:
        return ""
    lower = raw.lower()
    if lower.startswith(("http://", "https://")):
        return raw
    origin_clean = origin.rstrip("/")
    site_clean = site_base.rstrip("/")
    if raw.startswith("//"):
        scheme = urlparse(origin_clean).scheme or "https"
        return f"{scheme}:{raw}"
    site_prefix = urlparse(site_clean).path.rstrip("/")
    if raw.startswith("/"):
        if site_prefix and (raw == site_prefix or raw.startswith(site_prefix + "/")):
            return f"{origin_clean}{raw}"
        return f"{site_clean}{raw}" if site_prefix else f"{origin_clean}{raw}"
    return urljoin(f"{site_clean}/", raw)


def fetch_confluence_page(
    url: str,
    config: ClientConfig,
    *,
    staging_dir: Path | None = None,
    extract_images: bool = True,
) -> ParsedDocument:
    url = _validate_http_url(url)
    parsed = urlparse(url)
    page_id = ""
    m = re.search(r"/pages/(\d+)", parsed.path)
    if m:
        page_id = m.group(1)
    else:
        qs = parse_qs(parsed.query)
        if "pageId" in qs and qs["pageId"]:
            candidate = qs["pageId"][0].strip()
            if not re.fullmatch(r"\d+", candidate):
                raise ValueError(f"Invalid Confluence pageId parameter in URL: {url}")
            page_id = candidate
    if not page_id:
        raise ValueError(f"Could not extract Confluence pageId from URL: {url}")

    origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    prefixes: list[str] = []
    if "/wiki/" in parsed.path:
        prefixes.append(parsed.path.split("/wiki/", 1)[0].rstrip("/"))
    else:
        ctx_m = re.search(r"/(?:pages|display|spaces)(?:/|$)", parsed.path)
        if ctx_m:
            prefixes.append(parsed.path[: ctx_m.start()].rstrip("/"))
    if _origin_matches(config.confluence_url, url):
        cfg_path = urlparse(config.confluence_url.strip()).path.rstrip("/")
        if cfg_path and cfg_path not in prefixes:
            prefixes.append(cfg_path)
    if "" not in prefixes:
        prefixes.append("")

    headers = _atlassian_auth_headers(
        configured_base=config.confluence_url,
        target_url=url,
        email=config.confluence_email,
        api_token=config.confluence_api_token,
        pat=config.confluence_personal_token,
    )
    endpoints: list[str] = []
    for pref in prefixes:
        base_url = f"{origin}{pref}".rstrip("/")
        for candidate in (
            f"{base_url}/wiki/rest/api/content/{page_id}?expand=body.storage,version,space",
            f"{base_url}/rest/api/content/{page_id}?expand=body.storage,version,space",
        ):
            if candidate not in endpoints:
                endpoints.append(candidate)
    data, matched_endpoint = _fetch_first_json_with_url(
        endpoints, headers, label=f"Confluence page {page_id}"
    )

    title = str(data.get("title") or f"Confluence Page {page_id}")
    space_key = str((data.get("space") or {}).get("key") or "")
    version_num = (data.get("version") or {}).get("number")
    html_body = str(((data.get("body") or {}).get("storage") or {}).get("value") or "")

    stager: _RemoteImageStager | None = None
    staged_attachments: list[ParsedAttachment] = []
    md_body = ""
    if staging_dir is not None and extract_images:
        stager = _RemoteImageStager(
            staging_dir=staging_dir,
            configured_base=config.confluence_url,
            email=config.confluence_email,
            api_token=config.confluence_api_token,
            pat=config.confluence_personal_token,
        )
        matched_no_qs = matched_endpoint.split("?", 1)[0]
        suffix = f"/rest/api/content/{page_id}"
        derived_base = (
            matched_no_qs[: -len(suffix)] if matched_no_qs.endswith(suffix) else origin
        ).rstrip("/")
        links_base = str((data.get("_links") or {}).get("base") or "").strip()
        if links_base and _origin_matches(origin, links_base):
            site_base = links_base.rstrip("/")
        else:
            site_base = derived_base or origin

        att_by_name: dict[str, dict[str, str]] = {}
        page_image_attachments: list[dict[str, str]] = []
        try:
            att_payload = _fetch_first_json(
                [f"{matched_no_qs}/child/attachment?limit=100"],
                headers,
                label=f"Confluence attachments {page_id}",
            )
            att_links_base = str((att_payload.get("_links") or {}).get("base") or "").strip()
            att_site_base = (
                att_links_base.rstrip("/")
                if (att_links_base and _origin_matches(origin, att_links_base))
                else site_base
            )
            for item in att_payload.get("results") or []:
                if not isinstance(item, dict):
                    continue
                att_name = str(item.get("title") or "").strip()
                media_type = str((item.get("metadata") or {}).get("mediaType") or "").strip()
                if not att_name or not is_candidate_image(att_name, media_type):
                    continue
                dl_rel = str((item.get("_links") or {}).get("download") or "").strip()
                if not dl_rel:
                    dl_rel = f"/download/attachments/{page_id}/{quote(att_name, safe='')}"
                dl_url = _resolve_confluence_download_url(
                    dl_rel, origin=origin, site_base=att_site_base
                )
                if not dl_url:
                    continue
                rec = {
                    "name": att_name,
                    "name_lower": att_name.lower(),
                    "download_url": dl_url,
                }
                att_by_name.setdefault(rec["name_lower"], rec)
                page_image_attachments.append(rec)
        except (httpx.HTTPError, ValueError, RuntimeError):
            pass

        referenced_names: set[str] = set()
        if html_body:
            soup = BeautifulSoup(html_body, "html.parser")
            for tag in list(soup.find_all(["ac:image", "img"])):
                if tag.parent is None:
                    continue
                if tag.name == "ac:image":
                    cap_el = tag.find("ac:caption")
                    caption_txt = cap_el.get_text(" ", strip=True) if cap_el else ""
                    alt_attr = str(tag.get("ac:alt") or "").strip()
                    title_attr = str(tag.get("ac:title") or "").strip()

                    dl_url = ""
                    stem_hint = "confluence_image"
                    locator = f"Confluence page {page_id}"
                    matched_name_lower = ""

                    ri_att = tag.find("ri:attachment")
                    ri_url = tag.find("ri:url")
                    if ri_att is not None:
                        fname = str(ri_att.get("ri:filename") or "").strip()
                        if fname and ri_att.find("ri:page") is None:
                            stem_hint = fname
                            locator = f"Attachment: {fname}"
                            matched = att_by_name.get(fname.lower())
                            if matched is not None:
                                dl_url = matched["download_url"]
                                matched_name_lower = matched["name_lower"]
                            else:
                                dl_url = _resolve_confluence_download_url(
                                    f"/download/attachments/{page_id}/{quote(fname, safe='')}",
                                    origin=origin,
                                    site_base=site_base,
                                )
                                matched_name_lower = fname.lower()
                    elif ri_url is not None:
                        raw_val = str(ri_url.get("ri:value") or "").strip()
                        if raw_val:
                            dl_url = _resolve_confluence_download_url(
                                raw_val, origin=origin, site_base=site_base
                            )
                            stem_hint = (
                                unquote(Path(urlparse(dl_url).path).name) or "external_image"
                            )

                    if not dl_url:
                        continue
                    ref_id = stager.stage_url(dl_url, stem_hint=stem_hint, locator=locator)
                    if not ref_id:
                        continue
                    if matched_name_lower:
                        referenced_names.add(matched_name_lower)
                    clean_alt = caption_txt or alt_attr or title_attr or stem_hint or "image"
                    new_img = soup.new_tag(
                        "img",
                        src=f"asset://{ref_id}",
                        alt=escape_md_link_label(clean_alt),
                    )
                    tag.replace_with(new_img)
                    continue

                src_raw = str(tag.get("src") or "").strip()
                if not src_raw:
                    continue
                src_low = src_raw.lower()
                if src_low.startswith(("asset://", "data:")):
                    continue
                raw_classes = tag.get("class") or []
                cls_str = (
                    " ".join(str(c) for c in raw_classes)
                    if isinstance(raw_classes, list)
                    else str(raw_classes)
                ).lower()
                if "emoticon" in cls_str or "/images/icons/emoticons/" in src_low:
                    emoji_unicode = str(
                        tag.get("data-emoji-unicode") or tag.get("data-unicode") or ""
                    ).strip()
                    if emoji_unicode:
                        tag.replace_with(emoji_unicode)
                    else:
                        tag.decompose()
                    continue
                resolved_src = _resolve_confluence_download_url(
                    src_raw, origin=origin, site_base=site_base
                )
                if not resolved_src:
                    continue
                url_fname = unquote(Path(urlparse(resolved_src).path).name).strip()
                matched = att_by_name.get(url_fname.lower()) if url_fname else None
                locator = (
                    f"Attachment: {matched['name']}"
                    if matched is not None
                    else f"Confluence page {page_id}"
                )
                ref_id = stager.stage_url(
                    resolved_src,
                    stem_hint=url_fname or "image",
                    locator=locator,
                )
                if not ref_id:
                    continue
                if matched is not None:
                    referenced_names.add(matched["name_lower"])
                clean_alt = (
                    str(tag.get("alt") or "").strip()
                    or str(tag.get("title") or "").strip()
                    or url_fname
                    or "image"
                )
                tag["src"] = f"asset://{ref_id}"
                tag["alt"] = escape_md_link_label(clean_alt)

            md_body = html_to_markdown(str(soup))[1]

        if page_image_attachments:
            remaining_markers: list[str] = []
            for att in page_image_attachments:
                if att["name_lower"] in referenced_names:
                    continue
                ref_id = stager.stage_url(
                    att["download_url"],
                    stem_hint=att["name"],
                    locator=f"Attachment: {att['name']}",
                )
                if ref_id:
                    remaining_markers.append(
                        f"![{escape_md_link_label(att['name'])}](asset://{ref_id})"
                    )
            if remaining_markers:
                extra_sec = "## Attached Images\n\n" + "\n\n".join(remaining_markers)
                md_body = f"{md_body}\n\n{extra_sec}".strip() if md_body else extra_sec

        staged_attachments = stager.attachments
    else:
        md_body = html_to_markdown(html_body)[1] if html_body else ""

    meta: dict[str, Any] = {
        "provider": "confluence",
        "page_id": page_id,
        "space": space_key,
        "version": version_num,
    }
    if staged_attachments:
        meta["extracted_image_count"] = len(staged_attachments)

    return ParsedDocument(
        source_type="url",
        title=title,
        canonical_url=url,
        mime_type="text/html",
        metadata=meta,
        parsed_markdown=f"# {title}\n\n{md_body}".strip(),
        attachments=staged_attachments,
    )


MAX_WEB_BYTES = 10 * 1024 * 1024


def _is_supported_text_ctype(ctype: str) -> bool:
    return (
        not ctype
        or "html" in ctype
        or ctype.startswith("text/")
        or "json" in ctype
        or "xml" in ctype
        or "yaml" in ctype
        or "markdown" in ctype
    )


def fetch_generic_url(url: str) -> ParsedDocument:
    url = _validate_http_url(url)
    try:
        raw_bytes, status_code, ctype, encoding, final_url = _fetch_bytes_safe(
            url,
            max_bytes=MAX_WEB_BYTES,
            text_only=True,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Failed to fetch URL {url}: {exc}") from exc

    try:
        raw_text = raw_bytes.decode(encoding, errors="replace")
    except LookupError:
        raw_text = raw_bytes.decode("utf-8", errors="replace")

    if "html" in ctype or "<html" in raw_text[:500].lower():
        parsed_title, md_body = html_to_markdown(
            raw_text,
            strip_tags=(
                "script",
                "style",
                "nav",
                "footer",
                "noscript",
                "aside",
                "svg",
                "iframe",
                "template",
            ),
            prefer_main=True,
        )
        page_title = parsed_title or url
    else:
        page_title = url
        md_body = raw_text.strip()

    return ParsedDocument(
        source_type="url",
        title=page_title,
        canonical_url=final_url,
        mime_type=ctype.split(";")[0] or "text/html",
        metadata={"provider": "web", "status_code": status_code},
        parsed_markdown=md_body,
    )


def fetch_web_url(
    url: str,
    config: ClientConfig,
    *,
    provider: str | None = None,
    staging_dir: Path | None = None,
    extract_attachments: bool = True,
) -> ParsedDocument:
    cleaned = _validate_http_url(url)
    chosen = detect_provider(cleaned, explicit_provider=provider)
    if chosen == "jira":
        return fetch_jira_issue(
            cleaned,
            config,
            staging_dir=staging_dir,
            extract_images=extract_attachments,
        )
    if chosen == "confluence":
        return fetch_confluence_page(
            cleaned,
            config,
            staging_dir=staging_dir,
            extract_images=extract_attachments,
        )
    return fetch_generic_url(cleaned)


def parse_stdin_url(url: str, content: str, title: str = "") -> ParsedDocument:
    """Wrap pre-fetched web content (from stdin or agent tools) as a URL ParsedDocument."""
    url = _validate_http_url(url)
    stripped = content.strip()
    if not stripped:
        raise ValueError("Input content is empty.")
    inferred_title = title.strip()
    if re.search(
        r"<(?:!doctype|html|head|body|h1|h2|p|div|article|main|section|ul|ol|table)\b",
        stripped[:500],
        re.IGNORECASE,
    ):
        parsed_title, md_body = html_to_markdown(
            stripped,
            strip_tags=(
                "script",
                "style",
                "nav",
                "footer",
                "noscript",
                "aside",
                "svg",
                "iframe",
                "template",
            ),
            prefer_main=True,
        )
        if not inferred_title:
            inferred_title = parsed_title
    else:
        md_body = stripped
        if not inferred_title:
            inferred_title = extract_markdown_h1(md_body)

    return ParsedDocument(
        source_type="url",
        title=inferred_title or url,
        canonical_url=url,
        mime_type="text/html",
        metadata={"provider": "agent-prefetched"},
        parsed_markdown=md_body,
    )
