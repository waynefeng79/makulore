"""Thin MCP stdio server wrapping Makulore client primitives."""

from __future__ import annotations

import atexit
import base64
import functools
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mcp.types import ImageContent, TextContent

try:
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # pragma: no cover - mcp v1 fallback
    from mcp.server.fastmcp import FastMCP as MCPServer
    from mcp.server.fastmcp.exceptions import ToolError

from makulore.client.api_client import MakuloreClient
from makulore.client.chunker import DEFAULT_MAX_CHUNK_CHARS, read_staged_chunks
from makulore.client.decision_model import prepare_and_maybe_retrieve_ask
from makulore.client.ingest import build_plan_from_template, commit_plan, prepare_ingestion
from makulore.config import ClientConfig
from makulore.models import (
    AskFeedback,
    AskTraceUpdate,
    FolderUpsert,
    IngestionPlan,
    LintSeverity,
    RecordStatus,
    RecordUpdate,
    ReingestMode,
    TitleCreate,
    TitleStatus,
    TitleUpdate,
)
from makulore.parsers.media import (
    IMAGE_EXT_BY_MIME,
    MAX_IMAGE_FILE_BYTES,
    SUPPORTED_IMAGE_EXTENSIONS,
    encode_image_bytes_for_mcp,
    encode_image_for_mcp,
)

mcp = MCPServer("makulore")

class _ClientSlot:
    def __init__(self, client: MakuloreClient, key: tuple[str, str, str, str]) -> None:
        self.client = client
        self.key = key
        self.refs = 0
        self.retired = False


_CLIENT_LOCK = threading.Lock()
_SHARED_SLOT: _ClientSlot | None = None


def _get_or_rotate_slot(*, acquire_ref: bool = False) -> tuple[_ClientSlot, MakuloreClient | None]:
    global _SHARED_SLOT
    cfg = ClientConfig.load()
    ca_path = cfg.resolved_ca_cert()
    ca_key = ""
    if ca_path is not None:
        try:
            ca_key = f"{ca_path}:{ca_path.stat().st_mtime_ns}"
        except OSError:
            ca_key = str(ca_path)
    key = (cfg.server_url, cfg.token, cfg.user_name, ca_key)
    to_close: MakuloreClient | None = None
    with _CLIENT_LOCK:
        if _SHARED_SLOT is None or _SHARED_SLOT.key != key:
            if _SHARED_SLOT is not None:
                _SHARED_SLOT.retired = True
                if _SHARED_SLOT.refs == 0:
                    to_close = _SHARED_SLOT.client
            _SHARED_SLOT = _ClientSlot(MakuloreClient.from_config(cfg), key)
        if acquire_ref:
            _SHARED_SLOT.refs += 1
        return _SHARED_SLOT, to_close


def get_client() -> MakuloreClient:
    slot, to_close = _get_or_rotate_slot(acquire_ref=False)
    if to_close is not None:
        to_close.close()
    return slot.client


_DEFAULT_GET_CLIENT = get_client


def _close_shared_client() -> None:
    global _SHARED_SLOT
    to_close: MakuloreClient | None = None
    with _CLIENT_LOCK:
        if _SHARED_SLOT is not None:
            _SHARED_SLOT.retired = True
            if _SHARED_SLOT.refs == 0:
                to_close = _SHARED_SLOT.client
            _SHARED_SLOT = None
    if to_close is not None:
        to_close.close()


atexit.register(_close_shared_client)


@contextmanager
def _tool_client() -> Iterator[MakuloreClient]:
    if get_client is not _DEFAULT_GET_CLIENT:
        with get_client() as client:
            yield client
        return

    slot, to_close = _get_or_rotate_slot(acquire_ref=True)
    if to_close is not None:
        to_close.close()
    try:
        yield slot.client
    finally:
        close_retired: MakuloreClient | None = None
        with _CLIENT_LOCK:
            slot.refs -= 1
            if slot.retired and slot.refs == 0:
                close_retired = slot.client
        if close_retired is not None:
            close_retired.close()


def _mcp_error_boundary[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except (ValueError, OSError, RuntimeError) as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


@mcp.tool()
@_mcp_error_boundary
def prepare_ingestion_tool(
    target: str,
    url: str | None = None,
    title: str | None = None,
    provider: str | None = None,
    extract_attachments: bool = True,
    prefetched_content: str | None = None,
    out_dir: str | None = None,
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
    use_decision_model: bool | None = None,
) -> dict[str, Any]:
    """Parse and structure-chunk a local file (documents, `.png`/`.jpg`/`.webp`/`.gif` images, `.eml`/`.msg` emails with inline/attached images and attached-doc figures, plus embedded PDF/PPTX/DOCX figures), Outlook email ('outlook'), clipboard ('clipboard' text or screenshot), raw text ('-' + prefetched_content), or URL (including JIRA/Confluence images); check duplicates and return the full Heading catalog (or pre-triaged extraction_context when a decision model is enabled)."""
    if target == "-" and prefetched_content is None:
        raise ValueError("prefetched_content is required when target is '-' in MCP mode")
    explicit_out = Path(out_dir).expanduser() if (out_dir and out_dir.strip()) else None
    with _tool_client() as client:
        prep = prepare_ingestion(
            client,
            target,
            url=url,
            title=title,
            provider=provider,
            extract_attachments=extract_attachments,
            stdin_content=prefetched_content,
            out_dir=explicit_out,
            max_chunk_chars=max_chunk_chars,
            use_decision_model=use_decision_model,
        )
        return prep.to_compact_dict()


@mcp.tool()
@_mcp_error_boundary
def get_ingestion_chunks(
    staging_dir: str,
    chunk_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Read staged source chunks from staging_dir on demand (all chunks if chunk_ids is omitted)."""
    chunks = read_staged_chunks(Path(staging_dir), chunk_ids=chunk_ids)
    return [c.model_dump(exclude={"chunk_path"}) for c in chunks]


@mcp.tool()
@_mcp_error_boundary
def get_ingestion_media(
    staging_dir: str,
    ref_ids: list[str] | None = None,
) -> list[TextContent | ImageContent]:
    """Return staged standalone/embedded images from `staging_dir` for multimodal inspection (max 5 images per call)."""
    staging_root = Path(staging_dir).expanduser().resolve()
    plan_path = staging_root / "plan_template.json"
    if not plan_path.is_file():
        raise ValueError(f"Staging plan_template.json not found in {staging_root}")

    plan = IngestionPlan.model_validate_json(plan_path.read_text(encoding="utf-8-sig"))
    primary_local = Path(plan.source.local_path).resolve() if plan.source.local_path else None
    candidates: dict[str, tuple[Path, dict[str, Any], bool]] = {}
    if plan.source.metadata.get("media_type") == "image":
        raw_p = str(plan.source.metadata.get("inspect_path") or plan.source.local_path or "").strip()
        if raw_p:
            candidates["primary"] = (Path(raw_p).resolve(), plan.source.metadata, False)
    for att in plan.source.attachments:
        if att.metadata.get("media_type") == "image" and att.local_path:
            candidates[att.ref_id] = (Path(att.local_path).resolve(), att.metadata, True)

    if not candidates:
        return [TextContent(type="text", text="No staged image assets found in this ingestion.")]

    max_per_call = 5
    if ref_ids is not None:
        clean_refs = [r.strip() for r in ref_ids if r.strip()]
        unknown = [r for r in clean_refs if r not in candidates]
        if unknown:
            raise ValueError(f"Unknown image ref_id(s): {', '.join(unknown)}")
        if len(clean_refs) > max_per_call:
            raise ValueError(f"Request at most {max_per_call} images per get_ingestion_media call")
        selected = clean_refs
        remaining: list[str] = []
    else:
        all_refs = list(candidates.keys())
        selected = all_refs[:max_per_call]
        remaining = all_refs[max_per_call:]

    out: list[TextContent | ImageContent] = []
    for ref in selected:
        img_path, meta, must_stay_inside = candidates[ref]
        if must_stay_inside:
            try:
                img_path.relative_to(staging_root)
            except ValueError as exc:
                raise ValueError(f"Staged asset path for {ref!r} escapes staging_dir") from exc
        else:
            in_staging = True
            try:
                img_path.relative_to(staging_root)
            except ValueError:
                in_staging = False
            if not in_staging and (primary_local is None or img_path != primary_local):
                raise ValueError(f"Image path for {ref!r} must be inside staging_dir or source.local_path")
        if img_path.suffix.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
            raise ValueError(f"Unsupported image extension for {ref!r}: {img_path.suffix!r}")
        if not img_path.is_file():
            raise ValueError(f"Image file missing for {ref!r}: {img_path}")
        img_bytes, mime, w, h = encode_image_for_mcp(img_path)
        b64 = base64.b64encode(img_bytes).decode("ascii")
        loc = str(meta.get("locator") or "").strip()
        loc_note = f" | locator={loc}" if loc else ""
        out.append(
            TextContent(
                type="text",
                text=f"ref_id={ref} | size={w}x{h} | markdown=![caption](asset://{ref}){loc_note}",
            )
        )
        out.append(
            ImageContent.model_validate({"type": "image", "data": b64, "mimeType": mime})
        )

    if remaining:
        out.append(
            TextContent(
                type="text",
                text=f"More staged images available ({len(remaining)} remaining): {', '.join(remaining)}. Call get_ingestion_media(staging_dir=..., ref_ids=[...]) to inspect them.",
            )
        )
    return out


@mcp.tool()
@_mcp_error_boundary
def get_headings(
    heading_ids: list[str] | None = None,
    title_refs: list[str] | None = None,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    """Stage 2 of ingest: fetch Title extraction prompts, heading outline paths, and active records ONLY for the selected heading_ids (subtree-expanded) or title_refs."""
    with _tool_client() as client:
        return [
            ctx.model_dump()
            for ctx in client.get_headings_context(
                heading_ids=heading_ids,
                title_refs=title_refs,
                include_inactive=include_inactive,
            )
        ]


@mcp.tool()
@_mcp_error_boundary
def list_titles(include_archived: bool = False) -> list[dict[str, Any]]:
    """List the compact catalog of Titles (id, folder_path, slug, full_path, name, description, record_count, status); excludes archived Titles unless include_archived=True."""
    with _tool_client() as client:
        return [t.model_dump() for t in client.list_titles(include_archived=include_archived)]


@mcp.tool()
@_mcp_error_boundary
def get_titles(refs: list[str], include_inactive: bool = False) -> list[dict[str, Any]]:
    """Batch-fetch Title details (effective_system_prompt, inherited_prompts, system_prompt, nested headings, and records) for matched Title IDs or paths."""
    with _tool_client() as client:
        return [
            t.model_dump()
            for t in client.get_titles_batch(refs, include_inactive=include_inactive)
        ]


def _resolve_plan_input(
    *,
    plan_file_path: str | None = None,
    plan_json: dict[str, Any] | None = None,
    plan_template_path: str | None = None,
    entries: list[dict[str, Any]] | None = None,
    new_titles: list[dict[str, Any]] | None = None,
    reingest_mode: ReingestMode | None = None,
    allow_file_path: bool = False,
) -> tuple[IngestionPlan | None, Path | None, Path | None]:
    has_file = bool(allow_file_path and plan_file_path and plan_file_path.strip())
    has_json = plan_json is not None
    has_tpl = bool(plan_template_path and plan_template_path.strip())
    if (int(has_file) + int(has_json) + int(has_tpl)) != 1:
        if allow_file_path:
            raise ValueError(
                "Provide either 'plan_file_path', 'plan_json', or 'plan_template_path' (not multiple or none)."
            )
        raise ValueError(
            "Provide either 'plan_json' or 'plan_template_path', not both or neither."
        )
    if has_tpl:
        if entries is None:
            raise ValueError(
                "'entries' is required when using 'plan_template_path'."
            )
        tpl_path = Path(plan_template_path)  # type: ignore[arg-type]
        plan = build_plan_from_template(
            tpl_path, entries, new_titles=new_titles, reingest_mode=reingest_mode
        )
        return plan, None, tpl_path.parent
    if has_json:
        plan = IngestionPlan.model_validate(plan_json)
        if new_titles is not None:
            plan.new_titles = [TitleCreate.model_validate(nt) for nt in new_titles]
        if reingest_mode is not None:
            plan.reingest_mode = reingest_mode
        return plan, None, None
    if entries is not None or new_titles is not None:
        raise ValueError(
            "Do not pass 'entries' or 'new_titles' together with 'plan_file_path'."
        )
    return None, Path(plan_file_path), None  # type: ignore[arg-type]


@mcp.tool()
@_mcp_error_boundary
def validate_ingestion_plan(
    plan_json: dict[str, Any] | None = None,
    plan_template_path: str | None = None,
    entries: list[dict[str, Any]] | None = None,
    new_titles: list[dict[str, Any]] | None = None,
    reingest_mode: ReingestMode | None = None,
) -> dict[str, Any]:
    """Validate an IngestionPlan (via plan_template_path + entries + optional new_titles in existing non-root folders, or full plan_json) against the server and see NEW TITLE / EXISTING / NEW heading status."""
    plan, _, _ = _resolve_plan_input(
        plan_json=plan_json,
        plan_template_path=plan_template_path,
        entries=entries,
        new_titles=new_titles,
        reingest_mode=reingest_mode,
        allow_file_path=False,
    )
    assert plan is not None
    with _tool_client() as client:
        return client.validate_plan(plan).model_dump()


@mcp.tool()
@_mcp_error_boundary
def commit_ingestion_plan(
    plan_file_path: str | None = None,
    force: bool = False,
    reingest_mode: ReingestMode | None = None,
    plan_json: dict[str, Any] | None = None,
    plan_template_path: str | None = None,
    entries: list[dict[str, Any]] | None = None,
    new_titles: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Upload sources and atomically commit an approved IngestionPlan including any proposed new_titles in existing non-root folders, headings, and records (via plan_template_path + entries + optional new_titles, inline plan_json, or plan_file_path)."""
    plan, plan_path, cleanup_dir = _resolve_plan_input(
        plan_file_path=plan_file_path,
        plan_json=plan_json,
        plan_template_path=plan_template_path,
        entries=entries,
        new_titles=new_titles,
        reingest_mode=reingest_mode,
        allow_file_path=True,
    )
    with _tool_client() as client:
        res = commit_plan(
            client,
            plan_path,
            plan=plan,
            yes=True,
            force=force,
            reingest_mode=reingest_mode if plan_path is not None else None,
            quiet=True,
            cleanup_dir=cleanup_dir,
        )
        if res is None:
            raise RuntimeError("Ingestion commit did not return a result")
        return res.model_dump()


@mcp.tool()
@_mcp_error_boundary
def search_kb(
    query: str,
    entity_type: str | None = None,
    title_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Full-text search across Makulore Titles, Headings, Records, and Sources; optionally filter by entity_type ('record'|'title'|'heading'|'source') or title_id (Title UUID or 'folder/slug' path)."""
    with _tool_client() as client:
        return [
            h.model_dump()
            for h in client.search(query, entity_type=entity_type, title_id=title_id, limit=limit)
        ]


@mcp.tool()
@_mcp_error_boundary
def get_source(source_uuid: str) -> dict[str, Any]:
    """Fetch source metadata, parsed preview, child attachments, and active linked records on active Titles."""
    with _tool_client() as client:
        return client.get_source(source_uuid).model_dump()


@mcp.tool()
@_mcp_error_boundary
def get_source_media(source_uuids: list[str]) -> list[TextContent | ImageContent]:
    """Fetch stored image Sources from the Makulore server for multimodal inspection during Q&A or review (max 5 images per call)."""
    clean_ids: list[str] = []
    seen_ids: set[str] = set()
    for raw_uid in source_uuids:
        uid = raw_uid.strip()
        if uid and uid not in seen_ids:
            seen_ids.add(uid)
            clean_ids.append(uid)
    if not clean_ids:
        raise ValueError("Provide at least one source_uuid in source_uuids.")
    max_per_call = 5
    if len(clean_ids) > max_per_call:
        raise ValueError(f"Request at most {max_per_call} images per get_source_media call")

    out: list[TextContent | ImageContent] = []
    with _tool_client() as client:
        srv_url = (getattr(client, "server_url", "") or ClientConfig.load().server_url).rstrip("/")
        for uid in clean_ids:
            src = client.get_source(uid)
            mime_base = (src.mime_type or "").split(";", 1)[0].strip().lower()
            ext = Path(src.original_filename or "").suffix.lower()
            if src.source_type != "file" or (
                mime_base not in IMAGE_EXT_BY_MIME and ext not in SUPPORTED_IMAGE_EXTENSIONS
            ):
                raise ValueError(
                    f"Source {src.uuid} ({src.original_filename or src.title}) is not an image source."
                )
            raw_bytes, _ = client.fetch_source_bytes(src.uuid, max_bytes=MAX_IMAGE_FILE_BYTES)
            img_bytes, mime, w, h = encode_image_bytes_for_mcp(
                raw_bytes, filename=src.original_filename or src.uuid
            )
            b64 = base64.b64encode(img_bytes).decode("ascii")
            loc = str((src.metadata or {}).get("locator") or "").strip()
            loc_note = f" | locator={loc}" if loc else ""
            out.append(
                TextContent(
                    type="text",
                    text=(
                        f"source_uuid={src.uuid} | title={src.title} "
                        f"| size={w}x{h} | url={srv_url}/sources/{src.uuid}/raw{loc_note}"
                    ),
                )
            )
            out.append(
                ImageContent.model_validate({"type": "image", "data": b64, "mimeType": mime})
            )
    return out


@mcp.tool()
@_mcp_error_boundary
def create_title(
    name: str,
    folder_path: str = "",
    slug: str = "",
    description: str = "",
    system_prompt: str = "",
) -> dict[str, Any]:
    """Create a new KB Title (author or admin in token mode; authors must target an existing non-root folder)."""
    with _tool_client() as client:
        return client.create_title(
            TitleCreate(
                name=name,
                folder_path=folder_path,
                slug=slug,
                description=description,
                system_prompt=system_prompt,
            )
        ).model_dump()


@mcp.tool()
@_mcp_error_boundary
def update_title(
    title_id: str,
    name: str | None = None,
    folder_path: str | None = None,
    slug: str | None = None,
    description: str | None = None,
    system_prompt: str | None = None,
    status: TitleStatus | None = None,
) -> dict[str, Any]:
    """Update an existing Title's metadata, description, system prompt, or status ('active'/'archived')."""
    with _tool_client() as client:
        return client.update_title(
            title_id,
            TitleUpdate(
                name=name,
                folder_path=folder_path,
                slug=slug,
                description=description,
                system_prompt=system_prompt,
                status=status,
            ),
        ).model_dump()


@mcp.tool()
@_mcp_error_boundary
def list_folders() -> list[dict[str, Any]]:
    """List all folders with their shared descriptions, shared system prompts, and title counts."""
    with _tool_client() as client:
        return [f.model_dump() for f in client.list_folders()]


@mcp.tool()
@_mcp_error_boundary
def set_folder_prompt(
    path: str = "",
    description: str | None = None,
    system_prompt: str | None = None,
) -> dict[str, Any]:
    """Set or update a folder's shared description and inherited extraction system prompt."""
    with _tool_client() as client:
        return client.upsert_folder(
            FolderUpsert(path=path, description=description, system_prompt=system_prompt)
        ).model_dump()


@mcp.tool()
@_mcp_error_boundary
def ask_prepare(
    question: str,
    record_hit_quota: int | None = None,
    record_quota: int | None = None,
    use_decision_model: bool | None = None,
) -> dict[str, Any]:
    """Step 1 of makulore ask: create an ask trace and return the full Heading outline (or auto-retrieved records in one shot when a decision model is enabled)."""
    with _tool_client() as client:
        return prepare_and_maybe_retrieve_ask(
            client,
            question,
            record_hit_quota=record_hit_quota,
            record_quota=record_quota,
            use_decision_model=use_decision_model,
        )


@mcp.tool()
@_mcp_error_boundary
def ask_retrieve(
    ask_id: str,
    heading_ids: list[str] | None = None,
    title_refs: list[str] | None = None,
    queries: list[str] | None = None,
    record_quota: int | None = None,
) -> dict[str, Any]:
    """Step 2 of makulore ask: fetch compact active records under selected heading_ids (subtree-expanded), title_refs, and/or grounded PRF queries."""
    with _tool_client() as client:
        payload = client.ask_retrieve(
            ask_id,
            heading_ids=heading_ids,
            title_refs=title_refs,
            queries=queries,
            record_quota=record_quota,
        ).to_compact_dict()
        payload["server_url"] = (
            getattr(client, "server_url", "") or ClientConfig.load().server_url
        ).rstrip("/")
        return payload


@mcp.tool()
@_mcp_error_boundary
def ask_save_answer(
    ask_id: str,
    answer_md: str,
    cited_record_uuids: list[str] | None = None,
) -> dict[str, Any]:
    """Save the final synthesized Markdown answer and cited record UUIDs on an ask trace."""
    if not answer_md.strip():
        raise ValueError("answer_md cannot be blank")
    with _tool_client() as client:
        return client.update_ask_trace(
            ask_id,
            AskTraceUpdate(answer_md=answer_md.strip(), cited_record_uuids=cited_record_uuids),
        ).model_dump()


@mcp.tool()
@_mcp_error_boundary
def ask_set_feedback(
    ask_id: str,
    feedback: AskFeedback,
    note: str = "",
) -> dict[str, Any]:
    """Record optional user feedback ('good', 'bad', or 'none') and diagnostic note on an ask trace."""
    with _tool_client() as client:
        return client.update_ask_trace(
            ask_id,
            AskTraceUpdate(feedback=feedback, feedback_note=note),
        ).model_dump()


@mcp.tool()
@_mcp_error_boundary
def lint_kb(
    folder: str | None = None,
    title: str | None = None,
    severity: LintSeverity | None = None,
    checks: list[str] | None = None,
    bloated_heading: int | None = None,
    bloated_title: int | None = None,
    stale_days: int | None = None,
    duplicate_similarity: float | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Run deterministic structural, link, record, and Q&A gap checks over the KB (or scope to a folder/Title) and return a compact LintReport."""
    with _tool_client() as client:
        return client.lint_kb(
            folder=folder,
            title=title,
            severity=severity,
            checks=checks,
            bloated_heading=bloated_heading,
            bloated_title=bloated_title,
            stale_days=stale_days,
            duplicate_similarity=duplicate_similarity,
            limit=limit,
        ).to_compact_dict()


@mcp.tool()
@_mcp_error_boundary
def update_record(
    record_uuid: str,
    content_md: str | None = None,
    locator: str | None = None,
    title_id: str | None = None,
    heading_path: list[str] | None = None,
    status: RecordStatus | None = None,
    superseded_by_uuid: str | None = None,
    linked_title_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Update an existing Record's content, locator, Title, heading_path, status ('active'|'superseded'|'archived'), superseded_by_uuid, or linked_title_ids (author/admin)."""
    with _tool_client() as client:
        return client.update_record(
            record_uuid,
            RecordUpdate(
                content_md=content_md,
                locator=locator,
                title_id=title_id,
                heading_path=heading_path,
                status=status,
                superseded_by_uuid=superseded_by_uuid,
                linked_title_ids=linked_title_ids,
            ),
        ).model_dump()


def run_mcp_server() -> None:
    mcp.run()
