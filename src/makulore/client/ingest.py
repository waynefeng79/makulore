"""Two-stage ingestion preparation, preview, interactive editing, and commit."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table

from makulore.client.api_client import MakuloreAPIError, MakuloreClient
from makulore.client.chunker import (
    DEFAULT_MAX_CHUNK_CHARS,
    chunk_markdown,
    write_staged_chunks,
)
from makulore.client.decision_model import (
    DecisionClient,
    DecisionModelError,
    resolve_decision_client,
    triage_ingest_chunks,
    validate_decision_request,
)
from makulore.config import ClientConfig
from makulore.models import (
    CommitEntryPayload,
    CommitRequest,
    CommitResponse,
    DecisionIngestTriageResult,
    IngestionAttachmentSpec,
    IngestionPlan,
    IngestionPlanEntry,
    IngestionSourceSpec,
    ParsedDocument,
    PrepareOutput,
    ReingestMode,
    SourceChunk,
    SourceUrlCreate,
    TitleCreate,
    TitleExtractionContext,
    ValidationReport,
)
from makulore.parsers import parse_local_file
from makulore.parsers.clipboard import build_text_document, read_clipboard, read_clipboard_image
from makulore.parsers.outlook_com import export_current_outlook_email
from makulore.parsers.web import _validate_http_url, fetch_web_url, parse_stdin_url
from makulore.utils import (
    ASSET_IMAGE_MD_RE,
    extract_asset_refs,
    rewrite_asset_refs,
    truncate_text,
)


def _is_url(target: str) -> bool:
    lower = target.strip().lower()
    return lower.startswith("http://") or lower.startswith("https://")


def _is_outlook_target(target: str) -> bool:
    cleaned = target.strip()
    return cleaned.lower() in {"outlook", "outlook:current"} and not Path(cleaned).exists()


def _is_clipboard_target(target: str) -> bool:
    cleaned = target.strip()
    return cleaned.lower() in {"clipboard", "clip"} and not Path(cleaned).exists()


def _resolve_prep_temp_root(cfg: ClientConfig | None = None) -> Path:
    active_cfg = cfg or ClientConfig.load()
    custom_root = active_cfg.resolved_temp_dir()
    if custom_root is not None:
        custom_root.mkdir(parents=True, exist_ok=True)
        return custom_root
    return Path(tempfile.gettempdir()).resolve()


def prepare_ingestion(
    client: MakuloreClient,
    target: str,
    *,
    url: str | None = None,
    title: str | None = None,
    provider: str | None = None,
    extract_attachments: bool = True,
    stdin_content: str | None = None,
    out_dir: Path | None = None,
    client_config: ClientConfig | None = None,
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
    use_decision_model: bool | None = None,
    decision_client: DecisionClient | None = None,
) -> PrepareOutput:
    """Parse a local file or web URL, chunk content cleanly, check duplicates, and fetch/triage the heading catalog."""
    cfg = client_config or ClientConfig.load()
    validate_decision_request(
        cfg,
        use_decision_model=use_decision_model,
        decision_client=decision_client,
    )
    created_temp = out_dir is None
    if out_dir is not None:
        staging_path = out_dir
    else:
        temp_root = _resolve_prep_temp_root(cfg)
        staging_path = Path(tempfile.mkdtemp(prefix="makulore_prep_", dir=str(temp_root)))
    staging_path.mkdir(parents=True, exist_ok=True)

    try:
        doc: ParsedDocument
        if target == "-":
            content = stdin_content if stdin_content is not None else sys.stdin.read()
            if url:
                doc = parse_stdin_url(url, content, title=title or "")
            else:
                doc = build_text_document(
                    content,
                    staging_dir=staging_path,
                    title=title or "",
                    origin="raw-text",
                )
        elif _is_url(target):
            if stdin_content is not None:
                doc = parse_stdin_url(target, stdin_content, title=title or "")
            else:
                doc = fetch_web_url(
                    target,
                    cfg,
                    provider=provider,
                    staging_dir=staging_path,
                    extract_attachments=extract_attachments,
                )
        elif _is_outlook_target(target):
            exported_msg = export_current_outlook_email(staging_path)
            doc = parse_local_file(
                exported_msg,
                staging_dir=staging_path,
                extract_attachments=extract_attachments,
            )
        elif _is_clipboard_target(target):
            try:
                html_content, plain_text = read_clipboard()
            except ValueError as clip_exc:
                clip_img = read_clipboard_image(staging_path)
                if clip_img is None:
                    raise clip_exc
                doc = parse_local_file(
                    clip_img,
                    staging_dir=staging_path,
                    extract_attachments=extract_attachments,
                )
                doc.metadata["provider"] = "clipboard"
                if url and url.strip():
                    doc.metadata["source_url"] = _validate_http_url(url)
                doc.title = title.strip() if (title and title.strip()) else "Clipboard Image"
            else:
                doc = build_text_document(
                    plain_text,
                    staging_dir=staging_path,
                    html_content=html_content,
                    title=title or "",
                    url=url,
                    origin="clipboard",
                )
        else:
            doc = parse_local_file(
                Path(target),
                staging_dir=staging_path,
                extract_attachments=extract_attachments,
            )

        if title:
            doc.title = title.strip()

        check = client.check_source(sha256=doc.sha256, url=doc.canonical_url)
        catalog = client.get_heading_catalog(include_empty_titles=True)

        chunks: list[SourceChunk] = chunk_markdown(
            doc.parsed_markdown,
            source_ref="primary",
            max_chunk_chars=max_chunk_chars,
        )
        for att in doc.attachments:
            if att.parsed_markdown.strip():
                chunks.extend(
                    chunk_markdown(
                        att.parsed_markdown,
                        source_ref=att.ref_id,
                        max_chunk_chars=max_chunk_chars,
                    )
                )
        write_staged_chunks(staging_path, chunks)
        chunked = len(chunks) > 1 or sum(c.char_count for c in chunks) > max_chunk_chars

        starter_plan = IngestionPlan(
            source=IngestionSourceSpec(
                source_type=doc.source_type,
                title=doc.title,
                local_path=doc.local_path,
                original_filename=doc.original_filename,
                canonical_url=doc.canonical_url,
                sha256=doc.sha256,
                mime_type=doc.mime_type,
                metadata=doc.metadata,
                parsed_markdown=doc.parsed_markdown,
                attachments=[
                    IngestionAttachmentSpec(
                        ref_id=a.ref_id,
                        local_path=a.local_path,
                        original_filename=a.original_filename,
                        sha256=a.sha256,
                        mime_type=a.mime_type,
                        title=a.original_filename,
                        metadata=a.metadata,
                        parsed_markdown=a.parsed_markdown,
                    )
                    for a in doc.attachments
                ],
            ),
            reingest_mode="append",
            entries=[],
        )
        plan_template_path = staging_path / "plan_template.json"
        plan_template_path.write_text(
            starter_plan.model_dump_json(indent=2), encoding="utf-8"
        )

        decision_triage: DecisionIngestTriageResult | None = None
        extraction_context: list[TitleExtractionContext] = []
        decision_triage_error: str | None = None
        if catalog.titles and doc.metadata.get("media_type") != "image":
            try:
                with resolve_decision_client(
                    cfg,
                    use_decision_model=use_decision_model,
                    decision_client=decision_client,
                ) as dc:
                    if dc is not None:
                        decision_triage = triage_ingest_chunks(
                            dc,
                            chunks,
                            catalog,
                            threshold=cfg.decision_threshold,
                        )
                if decision_triage is not None and (
                    decision_triage.matched_heading_ids
                    or decision_triage.matched_title_ids
                ):
                    extraction_context = client.get_headings_context(
                        heading_ids=decision_triage.matched_heading_ids,
                        title_refs=decision_triage.matched_title_ids,
                    )
            except DecisionModelError as exc:
                if use_decision_model is True:
                    raise
                decision_triage = None
                extraction_context = []
                decision_triage_error = str(exc)
    except Exception:
        if created_temp:
            shutil.rmtree(staging_path, ignore_errors=True)
        raise

    return PrepareOutput(
        source=doc,
        duplicate=check.source if check.exists else None,
        catalog=catalog,
        chunked=chunked,
        chunks=chunks,
        staging_dir=str(staging_path.resolve()),
        plan_template_path=str(plan_template_path.resolve()),
        decision_triage=decision_triage,
        extraction_context=extraction_context,
        decision_triage_error=decision_triage_error,
    )


def build_plan_from_template(
    plan_template_path: Path,
    entries: list[IngestionPlanEntry] | list[dict[str, Any]],
    *,
    new_titles: list[TitleCreate] | list[dict[str, Any]] | None = None,
    reingest_mode: ReingestMode | None = None,
) -> IngestionPlan:
    """Hydrate a full IngestionPlan from a staged plan_template.json, optional new_titles, and compact entries."""
    plan = IngestionPlan.model_validate_json(
        plan_template_path.read_text(encoding="utf-8-sig")
    )
    if new_titles is not None:
        plan.new_titles = [
            nt if isinstance(nt, TitleCreate) else TitleCreate.model_validate(nt)
            for nt in new_titles
        ]
    plan.entries = [
        e if isinstance(e, IngestionPlanEntry) else IngestionPlanEntry.model_validate(e)
        for e in entries
    ]
    if reingest_mode is not None:
        plan.reingest_mode = reingest_mode
    return plan


def render_plan_preview(
    plan: IngestionPlan,
    report: ValidationReport,
    *,
    console: Console | None = None,
) -> None:
    con = console or Console()
    src_label = (
        plan.source.original_filename
        or plan.source.canonical_url
        or plan.source.title
        or "(source)"
    )
    summary_lines = [
        f"[bold]Source:[/bold] {rich_escape(src_label)} ({rich_escape(plan.source.source_type)})",
        f"[bold]Re-ingest mode:[/bold] {rich_escape(plan.reingest_mode)}",
    ]
    if plan.new_titles:
        summary_lines.append(f"[bold]Proposed new titles:[/bold] {len(plan.new_titles)}")
    summary_lines.append(f"[bold]Entries:[/bold] {len(plan.entries)}")
    con.print(Panel.fit("\n".join(summary_lines), title="Makulore Ingestion Preview"))

    for warn in report.warnings:
        con.print(f"[yellow]Warning:[/yellow] {rich_escape(warn)}")
    for err in report.errors:
        con.print(f"[red]Error:[/red] {rich_escape(err)}")

    if report.new_titles:
        nt_table = Table(title="Proposed New Titles", show_header=True, header_style="bold")
        nt_table.add_column("#", width=3)
        nt_table.add_column("Path", style="cyan")
        nt_table.add_column("Name")
        nt_table.add_column("Folder")
        nt_table.add_column("Status")
        nt_table.add_column("Description")
        for nt in report.new_titles:
            nt_badge = (
                "[yellow]NEW TITLE[/yellow]" if nt.status == "NEW" else "[red]ERROR[/red]"
            )
            nt_note = (
                nt.error
                if nt.status == "ERROR" and nt.error
                else (nt.description or nt.error or "")
            )
            nt_table.add_row(
                str(nt.index + 1),
                rich_escape(nt.full_path),
                rich_escape(nt.name),
                rich_escape(nt.folder_path or "(root)"),
                nt_badge,
                rich_escape(truncate_text(nt_note, 80)),
            )
        con.print(nt_table)

    if not report.entries:
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("#", width=3)
    table.add_column("Title", style="cyan")
    table.add_column("Heading Path")
    table.add_column("Status")
    table.add_column("Record Preview")

    for entry in report.entries:
        badge = {
            "EXISTING": "[green]EXISTING[/green]",
            "NEW": "[yellow]NEW[/yellow]",
            "ERROR": "[red]ERROR[/red]",
        }[entry.heading_status]
        title_label = rich_escape(entry.title_full_path or "(unresolved)")
        if entry.title_status == "NEW":
            title_label = f"[yellow][NEW TITLE][/yellow] {title_label}"
        h_path = " > ".join(entry.heading_path)
        preview = truncate_text(entry.content_md, 100)
        if entry.locator:
            preview += f" [{entry.locator}]"
        if entry.linked_title_paths:
            preview += f" (links: {', '.join(entry.linked_title_paths)})"
        if entry.supersedes_uuid:
            preview += f" (supersedes {entry.supersedes_uuid[:8]})"
        table.add_row(
            str(entry.index + 1),
            title_label,
            rich_escape(h_path),
            badge,
            rich_escape(preview),
        )

    con.print(table)


def _unquote_win_arg(arg: str) -> str:
    if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in {'"', "'"}:
        return arg[1:-1]
    return arg


def edit_plan_in_editor(plan_path: Path) -> IngestionPlan:
    default_editor = "notepad" if os.name == "nt" else "vi"
    editor = (os.environ.get("VISUAL") or os.environ.get("EDITOR") or default_editor).strip()
    parts = shlex.split(editor, posix=(os.name != "nt"))
    if os.name == "nt":
        parts = [_unquote_win_arg(p) for p in parts if _unquote_win_arg(p)]
        if parts:
            parts[0] = shutil.which(parts[0]) or parts[0]
    if not parts:
        parts = [default_editor]
    cmd = [*parts, str(plan_path)]
    subprocess.run(cmd, check=True)
    return IngestionPlan.model_validate_json(plan_path.read_text(encoding="utf-8-sig"))


def _extract_existing_source_uuid(exc: MakuloreAPIError) -> str | None:
    if (
        exc.status_code == 409
        and isinstance(exc.detail, dict)
        and exc.detail.get("existing_source_uuid")
    ):
        return str(exc.detail["existing_source_uuid"])
    return None


def commit_plan(
    client: MakuloreClient,
    plan_path: Path | None = None,
    *,
    plan: IngestionPlan | None = None,
    yes: bool = False,
    dry_run: bool = False,
    force: bool = False,
    reingest_mode: ReingestMode | None = None,
    quiet: bool = False,
    console: Console | None = None,
    input_fn: Callable[[str], str] = input,
    cleanup_dir: Path | None = None,
    client_config: ClientConfig | None = None,
) -> CommitResponse | None:
    if (plan is None) == (plan_path is None):
        raise ValueError("Provide either 'plan_path' or 'plan', not both or neither.")

    con = console or Console(quiet=quiet)
    active_plan = (
        plan.model_copy(deep=True)
        if plan is not None
        else IngestionPlan.model_validate_json(plan_path.read_text(encoding="utf-8-sig"))  # type: ignore[union-attr]
    )
    if reingest_mode is not None:
        active_plan.reingest_mode = reingest_mode

    report = client.validate_plan(active_plan)
    if not quiet:
        render_plan_preview(active_plan, report, console=con)

    if dry_run:
        if not report.valid:
            raise ValueError("Validation failed:\n" + "\n".join(report.errors))
        con.print("[green]Dry-run validation succeeded. Nothing committed.[/green]")
        return None

    while not yes:
        choice = input_fn("[y] Commit  [e] Edit plan  [n] Cancel: ").strip().lower()
        if choice in {"y", "yes"}:
            break
        if choice in {"n", "no", "q"}:
            con.print("Cancelled.")
            return None
        if choice in {"e", "edit"}:
            if plan_path is None:
                con.print("[red]Interactive editing requires a plan file on disk.[/red]")
                continue
            try:
                edited_plan = edit_plan_in_editor(plan_path)
                if reingest_mode is not None:
                    edited_plan.reingest_mode = reingest_mode
                report = client.validate_plan(edited_plan)
            except (ValueError, OSError, subprocess.CalledProcessError, MakuloreAPIError) as exc:
                con.print(f"[red]Failed to edit/validate plan:[/red] {rich_escape(str(exc))}")
                continue
            active_plan = edited_plan
            if not quiet:
                render_plan_preview(active_plan, report, console=con)
            continue
        con.print("Please enter 'y', 'e', or 'n'.")

    if not report.valid:
        raise ValueError("Validation failed:\n" + "\n".join(report.errors))

    # Pre-validate referenced local files & source_refs before creating sources
    referenced_refs: set[str] = {
        e.source_ref for e in active_plan.entries if e.source_ref != "primary"
    }
    for e in active_plan.entries:
        referenced_refs.update(extract_asset_refs(e.content_md) - {"primary"})
    att_by_ref = {att.ref_id: att for att in active_plan.source.attachments}
    missing_refs = referenced_refs - set(att_by_ref)
    if missing_refs:
        raise ValueError(f"Unknown source/asset ref values in entries: {', '.join(sorted(missing_refs))}")
    for ref in sorted(referenced_refs):
        att = att_by_ref[ref]
        if not att.local_path or not Path(att.local_path).is_file():
            raise FileNotFoundError(
                f"Attachment {ref!r} local_path not found: {att.local_path!r}"
            )

    effective_force = force or (active_plan.reingest_mode != "append")

    # For raw image sources that still hold the staging placeholder, index agent-extracted record summaries.
    upload_parsed_markdown = active_plan.source.parsed_markdown
    if (
        active_plan.source.metadata.get("media_type") == "image"
        and upload_parsed_markdown.lstrip().startswith("![")
        and "(asset://primary)" in upload_parsed_markdown
        and active_plan.entries
    ):
        summarized = [
            ASSET_IMAGE_MD_RE.sub("", e.content_md).strip()
            for e in active_plan.entries
        ]
        upload_parsed_markdown = "\n\n---\n\n".join(s for s in summarized if s)

    def _public_metadata(meta: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in meta.items() if k != "inspect_path"}

    # 1. Upload or register primary Source
    primary_meta = _public_metadata(active_plan.source.metadata)
    if active_plan.source.source_type == "file":
        if not active_plan.source.local_path:
            raise ValueError("plan.source.local_path is required for file sources")
        try:
            primary_src = client.upload_source(
                Path(active_plan.source.local_path),
                title=active_plan.source.title,
                metadata=primary_meta,
                parsed_markdown=upload_parsed_markdown,
                canonical_url=active_plan.source.canonical_url,
                force=effective_force,
            )
            primary_src_uuid = primary_src.uuid
        except MakuloreAPIError as exc:
            existing_uuid = None if effective_force else _extract_existing_source_uuid(exc)
            if existing_uuid is not None:
                primary_src_uuid = existing_uuid
            else:
                raise
    else:
        if not active_plan.source.canonical_url:
            raise ValueError("plan.source.canonical_url is required for url sources")
        try:
            primary_src = client.register_url_source(
                SourceUrlCreate(
                    canonical_url=active_plan.source.canonical_url,
                    title=active_plan.source.title,
                    metadata=primary_meta,
                    parsed_markdown=upload_parsed_markdown,
                    force=effective_force,
                )
            )
            primary_src_uuid = primary_src.uuid
        except MakuloreAPIError as exc:
            existing_uuid = None if effective_force else _extract_existing_source_uuid(exc)
            if existing_uuid is not None:
                primary_src_uuid = existing_uuid
            else:
                raise

    # 2. Upload only attachments referenced by entries (never overwrite unrelated attachments)
    source_uuid_map: dict[str, str] = {"primary": primary_src_uuid}
    for att in active_plan.source.attachments:
        if att.ref_id not in referenced_refs:
            continue
        try:
            uploaded_att = client.upload_source(
                Path(att.local_path),
                title=att.title or att.original_filename,
                metadata=_public_metadata(att.metadata),
                parsed_markdown=att.parsed_markdown,
                parent_source_uuid=primary_src_uuid,
                force=False,
            )
            source_uuid_map[att.ref_id] = uploaded_att.uuid
        except MakuloreAPIError as exc:
            existing_uuid = _extract_existing_source_uuid(exc)
            if existing_uuid is not None:
                source_uuid_map[att.ref_id] = existing_uuid
            else:
                raise

    # 3. Commit Headings + Records atomically
    commit_entries = [
        CommitEntryPayload(
            title_ref=entry.title_ref,
            heading_path=entry.heading_path,
            content_md=rewrite_asset_refs(entry.content_md, source_uuid_map),
            locator=entry.locator,
            supersedes_uuid=entry.supersedes_uuid,
            source_uuid=source_uuid_map[entry.source_ref],
            linked_title_refs=entry.linked_title_refs,
        )
        for entry in active_plan.entries
    ]
    result = client.commit_ingestion(
        CommitRequest(
            primary_source_uuid=primary_src_uuid,
            reingest_mode=active_plan.reingest_mode,
            new_titles=active_plan.new_titles,
            entries=commit_entries,
        )
    )
    try:
        allowed_temp_roots: set[Path] = {Path(tempfile.gettempdir()).resolve()}
        active_cfg = client_config or ClientConfig.load()
        custom_root = active_cfg.resolved_temp_dir()
        if custom_root is not None:
            allowed_temp_roots.add(custom_root)

        candidate_dirs: set[Path] = {plan_path.resolve().parent} if plan_path is not None else set()
        if cleanup_dir is not None:
            candidate_dirs.add(cleanup_dir.resolve())
        for raw_local in [active_plan.source.local_path, *(a.local_path for a in active_plan.source.attachments)]:
            if raw_local:
                p = Path(raw_local).resolve()
                for ancestor in p.parents:
                    if ancestor.parent in allowed_temp_roots and ancestor.name.startswith("makulore_prep_"):
                        candidate_dirs.add(ancestor)
                        break
        for cdir in candidate_dirs:
            if cdir.name.startswith("makulore_prep_") and cdir.parent in allowed_temp_roots:
                shutil.rmtree(cdir, ignore_errors=True)
    except (OSError, ValueError):
        pass
    if not quiet:
        title_note = (
            f"new titles: {len(result.created_titles)}, "
            if result.created_titles
            else ""
        )
        con.print(
            f"[green]Committed {len(result.created_records)} record(s)[/green] "
            f"from source [bold]{result.primary_source_uuid}[/bold] "
            f"({title_note}new headings: {len(result.created_headings)})."
        )
    return result
