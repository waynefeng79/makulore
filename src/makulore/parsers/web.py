"""Web, JIRA, and Confluence content fetchers plus pre-fetched stdin wrapper."""

from __future__ import annotations

import base64
import ipaddress
import json
import re
import socket
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from makulore.config import ClientConfig
from makulore.models import ParsedDocument
from makulore.parsers._utils import extract_markdown_h1, html_to_markdown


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


def _fetch_first_json(
    urls: list[str],
    headers: dict[str, str],
    *,
    label: str,
) -> dict[str, Any]:
    last_err = f"HTTP 404 on all endpoints for {label}"
    for idx, endpoint in enumerate(urls):
        is_last = idx == len(urls) - 1
        try:
            raw_bytes, status_code, _, encoding, _ = _fetch_bytes_safe(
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
            return payload
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            last_err = str(exc)
    raise RuntimeError(f"Failed to fetch {label}: {last_err}")


def _adf_to_text(node: Any) -> str:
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

    children = node.get("content", []) or []
    if ntype == "table":
        rows: list[str] = []
        col_count = 0
        for ch in children:
            if isinstance(ch, dict) and ch.get("type") == "tableRow":
                cells = [_adf_to_text(cell) for cell in (ch.get("content") or [])]
                if cells:
                    rows.append("| " + " | ".join(cells) + " |")
                    col_count = max(col_count, len(cells))
            else:
                rendered = _adf_to_text(ch)
                if rendered:
                    rows.append(rendered)
        if not rows:
            return ""
        if col_count >= 1:
            sep = "| " + " | ".join("---" for _ in range(col_count)) + " |"
            return "\n".join([rows[0], sep, *rows[1:]]) + "\n"
        return "\n".join(rows) + "\n"

    parts = [_adf_to_text(c) for c in children]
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


def fetch_jira_issue(url: str, config: ClientConfig) -> ParsedDocument:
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

    desc_raw = fields.get("description")
    desc_text = _adf_to_text(desc_raw) if isinstance(desc_raw, dict) else str(desc_raw or "")

    comments_list: list[str] = []
    comments = ((fields.get("comment") or {}).get("comments")) or []
    for c in comments:
        author = str((c.get("author") or {}).get("displayName") or "unknown")
        body_raw = c.get("body")
        c_body = _adf_to_text(body_raw) if isinstance(body_raw, dict) else str(body_raw or "")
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

    return ParsedDocument(
        source_type="url",
        title=f"{issue_key}: {summary}",
        canonical_url=url,
        mime_type="text/html",
        metadata={
            "provider": "jira",
            "issue_key": issue_key,
            "status": status_name,
            "issue_type": issue_type,
            "labels": labels,
        },
        parsed_markdown="\n".join(sections).strip(),
    )


def fetch_confluence_page(url: str, config: ClientConfig) -> ParsedDocument:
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
    data = _fetch_first_json(endpoints, headers, label=f"Confluence page {page_id}")

    title = str(data.get("title") or f"Confluence Page {page_id}")
    space_key = str((data.get("space") or {}).get("key") or "")
    version_num = (data.get("version") or {}).get("number")
    html_body = str(((data.get("body") or {}).get("storage") or {}).get("value") or "")
    md_body = html_to_markdown(html_body)[1] if html_body else ""

    return ParsedDocument(
        source_type="url",
        title=title,
        canonical_url=url,
        mime_type="text/html",
        metadata={
            "provider": "confluence",
            "page_id": page_id,
            "space": space_key,
            "version": version_num,
        },
        parsed_markdown=f"# {title}\n\n{md_body}".strip(),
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
) -> ParsedDocument:
    cleaned = _validate_http_url(url)
    chosen = detect_provider(cleaned, explicit_provider=provider)
    if chosen == "jira":
        return fetch_jira_issue(cleaned, config)
    if chosen == "confluence":
        return fetch_confluence_page(cleaned, config)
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
