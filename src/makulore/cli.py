"""Typer CLI entrypoint for Makulore server, client, and MCP server."""

from __future__ import annotations

import html
import json
import re
import sys
import tomllib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, NoReturn

import typer
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table

from makulore.client.api_client import MakuloreClient
from makulore.client.chunker import DEFAULT_MAX_CHUNK_CHARS, read_staged_chunks
from makulore.client.decision_model import prepare_and_maybe_retrieve_ask
from makulore.client.okf_export import export_okf_from_client
from makulore.client.skill_install import install_skill, resolve_skill_names
from makulore.config import (
    ClientConfig,
    DecisionProvider,
    ServerConfig,
    build_ca_ssl_context,
    find_skill_path,
)
from makulore.models import (
    AskFeedback,
    AskTraceUpdate,
    FolderUpsert,
    IngestionPlan,
    PasswordUpdate,
    RecordStatus,
    RecordUpdate,
    ReingestMode,
    TitleCreate,
    TitleStatus,
    TitleUpdate,
    UserRole,
    UserUpdate,
)
from makulore.utils import truncate_text

app = typer.Typer(name="makulore", help="Makulore shared engineering knowledge base CLI.", no_args_is_help=True)
config_app = typer.Typer(help="View or update local Makulore client configuration.", no_args_is_help=True)
folders_app = typer.Typer(help="Manage shared folder descriptions and system prompts.", no_args_is_help=True)
titles_app = typer.Typer(help="List, inspect, create, update, archive, restore, and delete KB Titles.", no_args_is_help=True)
headings_app = typer.Typer(help="Fetch heading-scoped extraction context and records.", no_args_is_help=True)
records_app = typer.Typer(help="Update or curate individual KB Records.", no_args_is_help=True)
ingest_app = typer.Typer(help="Prepare, validate, and commit knowledge ingestion.", no_args_is_help=True)
ask_app = typer.Typer(help="Heading-first Q&A retrieval, answer logging, feedback, and trace inspection.", no_args_is_help=True)
sources_app = typer.Typer(help="Inspect and download ingested Sources.", no_args_is_help=True)
account_app = typer.Typer(help="Manage your own profile, password, and API tokens.", no_args_is_help=True)
users_app = typer.Typer(help="Manage users and API tokens (admin).", no_args_is_help=True)
skill_app = typer.Typer(help="Locate, print, or install bundled coding-agent SKILL.md files.", no_args_is_help=True)
mcp_app = typer.Typer(help="Run the Makulore MCP stdio server or install/uninstall coding-agent MCP configs.")
export_app = typer.Typer(help="Export knowledge base content into portable formats.", no_args_is_help=True)

app.add_typer(config_app, name="config")
app.add_typer(folders_app, name="folders")
app.add_typer(titles_app, name="titles")
app.add_typer(headings_app, name="headings")
app.add_typer(records_app, name="records")
app.add_typer(ingest_app, name="ingest")
app.add_typer(ask_app, name="ask")
app.add_typer(sources_app, name="sources")
app.add_typer(account_app, name="account")
app.add_typer(users_app, name="users")
app.add_typer(skill_app, name="skill")
app.add_typer(mcp_app, name="mcp")
app.add_typer(export_app, name="export")

console = Console()


def _get_client() -> MakuloreClient:
    return MakuloreClient.from_config()


def _fail(msg: str) -> NoReturn:
    typer.secho(f"Error: {msg}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1)


@contextmanager
def _api_client() -> Iterator[MakuloreClient]:
    try:
        with _get_client() as client:
            yield client
    except (
        PydanticValidationError,
        tomllib.TOMLDecodeError,
        ValueError,
        OSError,
        RuntimeError,
    ) as exc:
        _fail(str(exc))


def _safe_echo(text: str) -> None:
    try:
        typer.echo(text)
    except UnicodeEncodeError:
        buf = getattr(sys.stdout, "buffer", None)
        if buf is not None:
            buf.write((text + "\n").encode("utf-8"))
            buf.flush()
        else:  # pragma: no cover - fallback when stdout has no buffer
            typer.echo(text.encode("ascii", errors="backslashreplace").decode("ascii"))


def _emit_json(data: BaseModel | Sequence[BaseModel]) -> None:
    if isinstance(data, BaseModel):
        _safe_echo(data.model_dump_json(indent=2))
    else:
        _safe_echo(json.dumps([item.model_dump() for item in data], indent=2))


def _format_search_snippet(raw: str) -> str:
    parts: list[str] = []
    last = 0
    for m in re.finditer(r"<mark>(.*?)</mark>", raw, flags=re.DOTALL):
        if m.start() > last:
            parts.append(rich_escape(html.unescape(raw[last : m.start()])))
        parts.append(f"[bold yellow]{rich_escape(html.unescape(m.group(1)))}[/bold yellow]")
        last = m.end()
    if last < len(raw):
        parts.append(rich_escape(html.unescape(raw[last:])))
    return "".join(parts)


# ------------------------------------------------------------------
# Server & MCP
# ------------------------------------------------------------------


@app.command("serve")
def serve_cmd(
    host: str | None = typer.Option(None, "--host", help="Bind host"),
    port: int | None = typer.Option(None, "--port", help="Bind port"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Data directory"),
    auth_mode: str | None = typer.Option(None, "--auth-mode", help="Auth mode: token or trusted"),
    allow_anon_read: bool | None = typer.Option(
        None, "--allow-anon-read/--require-auth-read", help="Allow anonymous read access"
    ),
) -> None:
    """Run the Makulore FastAPI server."""
    import uvicorn

    from makulore.server.app import create_app

    overrides: dict[str, object] = {}
    if host is not None:
        overrides["host"] = host
    if port is not None:
        overrides["port"] = port
    if data_dir is not None:
        overrides["data_dir"] = data_dir
    if auth_mode is not None:
        overrides["auth_mode"] = auth_mode
    if allow_anon_read is not None:
        overrides["allow_anon_read"] = allow_anon_read

    try:
        cfg = ServerConfig.from_env(**overrides)
    except (ValueError, PydanticValidationError) as exc:
        _fail(str(exc))
    fastapi_app = create_app(cfg)
    boot = fastapi_app.state.auth.bootstrap_info
    if boot:
        console.print(
            f"[yellow]Initial admin created:[/yellow] username=[bold]{rich_escape(boot['username'])}[/bold] "
            f"password=[bold]{rich_escape(boot['password'])}[/bold] token=[bold]{rich_escape(boot['token'])}[/bold]"
        )
    uvicorn.run(fastapi_app, host=cfg.host, port=cfg.port)


@mcp_app.callback(invoke_without_command=True)
def mcp_callback(ctx: typer.Context) -> None:
    """Run the Makulore MCP stdio server (default) or manage agent MCP configurations."""
    if ctx.invoked_subcommand is None:
        from makulore.client.mcp_server import run_mcp_server

        run_mcp_server()


@mcp_app.command("serve")
def mcp_serve_cmd() -> None:
    """Run the Makulore MCP stdio server for coding agents."""
    from makulore.client.mcp_server import run_mcp_server

    run_mcp_server()


def _parse_install_scope(scope: str) -> Literal["global", "project"]:
    scope_norm = scope.strip().lower()
    if scope_norm == "global":
        return "global"
    if scope_norm == "project":
        return "project"
    _fail(f"Invalid scope {scope!r}; expected 'global' or 'project'.")


def _render_mcp_results_table(title: str, results: Sequence[Any]) -> None:
    table = Table(title=title)
    table.add_column("Server", style="magenta")
    table.add_column("Agent", style="cyan")
    table.add_column("Format")
    table.add_column("Status", style="green")
    table.add_column("Path")
    for item in results:
        table.add_row(
            rich_escape(item.server),
            rich_escape(item.agent),
            rich_escape(item.format),
            rich_escape(item.status),
            rich_escape(item.path),
        )
    console.print(table)


@mcp_app.command("install")
def mcp_install_cmd(
    agent: list[str] | None = typer.Option(
        None,
        "--agent",
        "-a",
        help="Target agent(s): all, antigravity, copilot (~/.copilot/mcp-config.json / .mcp.json), vscode (legacy mcp.json), claude, cursor, codex (repeatable; default: all)",
    ),
    scope: str = typer.Option("global", "--scope", "-s", help="Install scope: global or project"),
    project_dir: Path | None = typer.Option(
        None,
        "--project-dir",
        help="Project root when --scope project (defaults to current working directory)",
    ),
    command: str = typer.Option("makulore", "--command", help="Executable/command written to MCP config"),
    server_name: str = typer.Option("makulore", "--server-name", help="Server key name in MCP config"),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite a conflicting existing server entry"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Install Makulore MCP server config for coding agents without overwriting other servers."""
    from makulore.client.mcp_install import install_mcp

    typed_scope = _parse_install_scope(scope)
    try:
        results = install_mcp(
            agent or (),
            scope=typed_scope,
            force=force,
            command=command,
            server_name=server_name,
            project_dir=project_dir,
        )
    except (ValueError, OSError) as exc:
        _fail(str(exc))

    if json_out:
        _emit_json(results)
        return

    _render_mcp_results_table("Makulore MCP Install", results)


@mcp_app.command("uninstall")
def mcp_uninstall_cmd(
    agent: list[str] | None = typer.Option(
        None,
        "--agent",
        "-a",
        help="Target agent(s): all, antigravity, copilot (~/.copilot/mcp-config.json / .mcp.json), vscode (legacy mcp.json), claude, cursor, codex (repeatable; default: all)",
    ),
    scope: str = typer.Option("global", "--scope", "-s", help="Uninstall scope: global or project"),
    project_dir: Path | None = typer.Option(
        None,
        "--project-dir",
        help="Project root when --scope project (defaults to current working directory)",
    ),
    server_name: str = typer.Option("makulore", "--server-name", help="Server key name to remove"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Remove Makulore MCP server entry from coding-agent configs while preserving other entries."""
    from makulore.client.mcp_install import uninstall_mcp

    typed_scope = _parse_install_scope(scope)
    try:
        results = uninstall_mcp(
            agent or (),
            scope=typed_scope,
            server_name=server_name,
            project_dir=project_dir,
        )
    except (ValueError, OSError) as exc:
        _fail(str(exc))

    if json_out:
        _emit_json(results)
        return

    _render_mcp_results_table("Makulore MCP Uninstall", results)


# ------------------------------------------------------------------
# Config
# ------------------------------------------------------------------


@config_app.command("show")
def config_show() -> None:
    """Display active client configuration with secret tokens masked."""
    try:
        cfg = ClientConfig.load()
    except (tomllib.TOMLDecodeError, ValueError, PydanticValidationError, OSError) as exc:
        _fail(f"Failed to load client configuration: {exc}")
    masked = cfg.model_dump()
    for secret_key in (
        "token",
        "jira_api_token",
        "jira_personal_token",
        "confluence_api_token",
        "confluence_personal_token",
        "decision_api_key",
    ):
        if masked.get(secret_key):
            val = str(masked[secret_key])
            masked[secret_key] = val[:6] + "..." if len(val) > 6 else "***"
    _safe_echo(json.dumps(masked, indent=2))


@config_app.command("set")
def config_set(
    server: str | None = typer.Option(None, "--server", help="Makulore server URL"),
    token: str | None = typer.Option(None, "--token", help="API bearer token"),
    user: str | None = typer.Option(None, "--user", help="Engineer username for trusted mode"),
    decision_provider: DecisionProvider | None = typer.Option(
        None, "--decision-provider", help="Optional Stage 1 decision model provider: none | jev | google"
    ),
    decision_api_key: str | None = typer.Option(
        None, "--decision-api-key", help="API key for TypeSafe Jev or Google Gemini Decisions API"
    ),
    decision_model: str | None = typer.Option(
        None, "--decision-model", help="Override default decision model (e.g. jev-latest or gemini-decision-1)"
    ),
    decision_base_url: str | None = typer.Option(
        None, "--decision-base-url", help="Override decision API endpoint URL"
    ),
    decision_threshold: float | None = typer.Option(
        None, "--decision-threshold", min=0.05, max=0.99, help="Minimum noul probability threshold (0.05..0.99)"
    ),
    temp_dir: str | None = typer.Option(
        None,
        "--temp-dir",
        help="Custom parent directory for temporary ingestion staging folders (pass '' to reset to OS temp)",
    ),
    ca_cert: str | None = typer.Option(
        None,
        "--ca-cert",
        help="Path to a custom PEM CA certificate (e.g. Caddy internal root.crt) for HTTPS verification; pass '' to reset to system CAs",
    ),
) -> None:
    """Save server URL, API token, trusted username, CA cert, decision model, or temp dir settings to config.toml."""
    try:
        cfg = ClientConfig.load(include_env=False)
    except (tomllib.TOMLDecodeError, PydanticValidationError, OSError) as exc:
        _fail(f"Failed to load client configuration: {exc}")
    if server is not None:
        cfg.server_url = server.rstrip("/")
    if token is not None:
        cfg.token = token
    if user is not None:
        cfg.user_name = user
    if decision_provider is not None:
        cfg.decision_provider = decision_provider
    if decision_api_key is not None:
        cfg.decision_api_key = decision_api_key
    if decision_model is not None:
        cfg.decision_model = decision_model
    if decision_base_url is not None:
        cfg.decision_base_url = decision_base_url
    if decision_threshold is not None:
        cfg.decision_threshold = decision_threshold
    if temp_dir is not None:
        cfg.temp_dir = temp_dir.strip()
    if ca_cert is not None:
        cleaned_ca = ca_cert.strip()
        if not cleaned_ca:
            cfg.ca_cert = ""
        else:
            resolved_ca = Path(cleaned_ca).expanduser().resolve()
            try:
                build_ca_ssl_context(resolved_ca)
            except ValueError as exc:
                _fail(str(exc))
            cfg.ca_cert = str(resolved_ca)
    try:
        saved_path = cfg.save()
    except OSError as exc:
        _fail(f"Failed to save client configuration: {exc}")
    console.print(f"Saved configuration to [bold]{rich_escape(str(saved_path))}[/bold]")


# ------------------------------------------------------------------
# Folders
# ------------------------------------------------------------------


@folders_app.command("list")
def folders_list(
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """List folders with shared descriptions, prompts, and active Title counts."""
    with _api_client() as client:
        items = client.list_folders()

    if json_out:
        _emit_json(items)
        return

    table = Table(title="Makulore Folders")
    table.add_column("Path", style="cyan")
    table.add_column("Titles", justify="right")
    table.add_column("Description")
    table.add_column("Shared Prompt")
    for item in items:
        prompt_preview = truncate_text(item.system_prompt, 60)
        table.add_row(
            rich_escape(item.path or "(root)"),
            str(item.title_count),
            rich_escape(item.description),
            rich_escape(prompt_preview),
        )
    console.print(table)


@folders_app.command("set")
def folders_set(
    path: str = typer.Option("", "--path", help="Folder path (empty for global root)"),
    description: str | None = typer.Option(None, "--description", help="Shared routing description"),
    prompt: str | None = typer.Option(None, "--prompt", help="Shared extraction system prompt"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Create or update a folder's shared routing description and extraction prompt."""
    with _api_client() as client:
        saved = client.upsert_folder(
            FolderUpsert(path=path, description=description, system_prompt=prompt)
        )

    if json_out:
        _emit_json(saved)
    else:
        console.print(f"Saved folder [bold]{rich_escape(saved.path or '(root)')}[/bold]")


@folders_app.command("delete")
def folders_delete(
    path: str = typer.Argument("", help="Folder path (empty or 'root' for root)"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm clearing folder metadata"),
) -> None:
    """Clear a folder's stored description and system prompt metadata."""
    target = "" if path.strip().lower() == "root" else path
    if not yes:
        typer.confirm(f"Clear shared prompt & description for folder {target or '(root)'!r}?", abort=True)
    with _api_client() as client:
        res = client.delete_folder_metadata(target)
    console.print(f"Cleared: {rich_escape(str(res))}")


# ------------------------------------------------------------------
# Titles
# ------------------------------------------------------------------


@titles_app.command("list")
def titles_list(
    include_archived: bool = typer.Option(
        False, "--include-archived", help="Include archived titles"
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """List KB Titles and record counts (active only by default)."""
    with _api_client() as client:
        items = client.list_titles(include_archived=include_archived)

    if json_out:
        _emit_json(items)
        return

    table = Table(title="Makulore Titles")
    table.add_column("ID", style="dim")
    table.add_column("Path", style="cyan")
    table.add_column("Name")
    if include_archived:
        table.add_column("Status")
    table.add_column("Records", justify="right")
    table.add_column("Description")
    for item in items:
        row_cells = [
            item.id,
            rich_escape(item.full_path),
            rich_escape(item.name),
        ]
        if include_archived:
            row_cells.append(rich_escape(item.status))
        row_cells.extend([str(item.record_count), rich_escape(item.description)])
        table.add_row(*row_cells)
    console.print(table)


@titles_app.command("get")
def titles_get(
    refs: list[str] = typer.Argument(..., help="Title IDs or folder/slug paths"),
    include_inactive: bool = typer.Option(False, "--include-inactive", help="Include superseded/archived records"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Fetch full Title details, effective system prompts, headings, and records."""
    with _api_client() as client:
        details = client.get_titles_batch(refs, include_inactive=include_inactive)

    if json_out:
        _emit_json(details)
        return

    for d in details:
        status_tag = " [yellow](archived)[/yellow]" if d.status == "archived" else ""
        console.print(
            f"\n[bold cyan]{rich_escape(d.name)}[/bold cyan] ({rich_escape(d.full_path)}){status_tag} [dim]{rich_escape(d.id)}[/dim]"
        )
        if d.description:
            console.print(f"  Description: {rich_escape(d.description)}")
        if d.effective_system_prompt:
            console.print(f"  Effective System Prompt: {rich_escape(d.effective_system_prompt)}")
        elif d.system_prompt:
            console.print(f"  System Prompt: {rich_escape(d.system_prompt)}")
        console.print(f"  Headings: {len(d.headings)} top-level")


@titles_app.command("create")
def titles_create(
    name: str = typer.Option(..., "--name", help="Display name of the Title"),
    folder: str = typer.Option("", "--folder", help="Folder path (e.g. platform/auth)"),
    slug: str = typer.Option("", "--slug", help="Optional custom slug"),
    description: str = typer.Option("", "--description", help="Routing description"),
    prompt: str = typer.Option("", "--prompt", help="Extraction system prompt"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Create a new KB Title (author in existing non-root folder, or admin)."""
    with _api_client() as client:
        created = client.create_title(
            TitleCreate(
                folder_path=folder,
                slug=slug,
                name=name,
                description=description,
                system_prompt=prompt,
            )
        )

    if json_out:
        _emit_json(created)
    else:
        console.print(f"Created Title [bold]{rich_escape(created.full_path)}[/bold] (id={created.id})")


@titles_app.command("update")
def titles_update(
    title_id: str = typer.Argument(..., help="Title ID or path"),
    name: str | None = typer.Option(None, "--name", help="New display name"),
    folder: str | None = typer.Option(None, "--folder", help="New folder path"),
    slug: str | None = typer.Option(None, "--slug", help="New URL/file slug"),
    description: str | None = typer.Option(None, "--description", help="New routing description"),
    prompt: str | None = typer.Option(None, "--prompt", help="New extraction system prompt"),
    status: TitleStatus | None = typer.Option(None, "--status", help="active or archived"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Update a Title's metadata, folder, prompt, or status (admin)."""
    with _api_client() as client:
        updated = client.update_title(
            title_id,
            TitleUpdate(
                name=name,
                folder_path=folder,
                slug=slug,
                description=description,
                system_prompt=prompt,
                status=status,
            ),
        )

    if json_out:
        _emit_json(updated)
    else:
        console.print(f"Updated Title [bold]{rich_escape(updated.full_path)}[/bold]")


@titles_app.command("archive")
def titles_archive(
    title_id: str = typer.Argument(..., help="Title ID or folder/slug path"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Archive a Title (hides from sidebar/search/ingestion and removes its .md file)."""
    with _api_client() as client:
        updated = client.update_title(title_id, TitleUpdate(status="archived"))

    if json_out:
        _emit_json(updated)
    else:
        console.print(f"Archived Title [bold]{rich_escape(updated.full_path)}[/bold]")


@titles_app.command("restore")
def titles_restore(
    title_id: str = typer.Argument(..., help="Title ID or folder/slug path"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Restore an archived Title back to active state."""
    with _api_client() as client:
        updated = client.update_title(title_id, TitleUpdate(status="active"))

    if json_out:
        _emit_json(updated)
    else:
        console.print(f"Restored Title [bold]{rich_escape(updated.full_path)}[/bold]")


@titles_app.command("delete")
def titles_delete(
    title_id: str = typer.Argument(..., help="Title ID or path"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm deletion"),
) -> None:
    """Permanently delete a Title and all of its headings and records (admin)."""
    if not yes:
        typer.confirm(f"Delete title {title_id!r} and all its records?", abort=True)
    with _api_client() as client:
        res = client.delete_title(title_id)
    console.print(f"Deleted: {rich_escape(str(res))}")


# ------------------------------------------------------------------
# Headings Context (Stage 2 Ingest)
# ------------------------------------------------------------------


@headings_app.command("get")
def headings_get(
    heading_id: list[str] | None = typer.Option(
        None, "--heading-id", help="Heading ID to fetch with subtree active records (repeatable)"
    ),
    title: list[str] | None = typer.Option(
        None, "--title", help="Title ID or folder/slug path for proposing new headings (repeatable)"
    ),
    include_inactive: bool = typer.Option(False, "--include-inactive", help="Include superseded/archived records"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Fetch Title extraction prompts, heading outline paths, and records ONLY for selected headings."""
    hids = heading_id or []
    trefs = title or []
    if not hids and not trefs:
        _fail("Provide at least one --heading-id or --title.")
    with _api_client() as client:
        contexts = client.get_headings_context(
            heading_ids=hids,
            title_refs=trefs,
            include_inactive=include_inactive,
        )

    if json_out:
        _emit_json(contexts)
        return

    for ctx in contexts:
        console.print(
            f"\n[bold cyan]{rich_escape(ctx.name)}[/bold cyan] ({rich_escape(ctx.full_path)}) [dim]{rich_escape(ctx.id)}[/dim]"
        )
        if ctx.effective_system_prompt:
            console.print(f"  Effective System Prompt: {rich_escape(ctx.effective_system_prompt)}")
        console.print(
            f"  Existing heading paths: {len(ctx.existing_heading_paths)} · "
            f"Selected headings: {len(ctx.selected_headings)}"
        )
        for sh in ctx.selected_headings:
            console.print(
                f"    - {' > '.join(rich_escape(p) for p in sh.path)} "
                f"[dim](id={sh.id}, recs={len(sh.records)})[/dim]"
            )


# ------------------------------------------------------------------
# Ingestion
# ------------------------------------------------------------------


@ingest_app.command("prepare")
def ingest_prepare(
    target: str = typer.Argument(
        ...,
        help="Local file path, URL, 'outlook' (Classic Outlook email), 'clipboard' (copied Teams/text), or '-' (stdin / --text)",
    ),
    url: str | None = typer.Option(None, "--url", help="Canonical URL for stdin, clipboard (e.g. Teams message link), or pre-fetched URL"),
    title: str | None = typer.Option(None, "--title", help="Override source title"),
    text: str | None = typer.Option(None, "--text", help="Inline raw text passage (used with target '-')"),
    provider: str | None = typer.Option(None, "--provider", help="auto|jira|confluence|web"),
    no_attachments: bool = typer.Option(False, "--no-attachments", help="Skip email attachment extraction"),
    out_dir: Path | None = typer.Option(None, "--out", help="Staging directory for plan_template.json, chunks, and attachments"),
    max_chunk_chars: int = typer.Option(
        DEFAULT_MAX_CHUNK_CHARS, "--max-chunk-chars", min=200, help="Maximum characters per Stage 1 source chunk"
    ),
    decision: bool | None = typer.Option(
        None, "--decision/--no-decision", help="Use or bypass configured decision model (jev/google) for Stage 1 triage"
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Parse/chunk a source, check duplicates, and return the full compact Heading catalog (or decision triage results)."""
    from makulore.client.ingest import prepare_ingestion

    with _api_client() as client:
        prep = prepare_ingestion(
            client,
            target,
            url=url,
            title=title,
            provider=provider,
            extract_attachments=not no_attachments,
            stdin_content=text,
            out_dir=out_dir,
            max_chunk_chars=max_chunk_chars,
            use_decision_model=decision,
        )

    if json_out:
        _safe_echo(json.dumps(prep.to_compact_dict(), indent=2, ensure_ascii=False))
        return

    console.print(f"[bold]Source:[/bold] {rich_escape(prep.source.title)} ({rich_escape(prep.source.source_type)})")
    if prep.duplicate:
        console.print(
            f"[yellow]Duplicate found:[/yellow] source UUID={prep.duplicate.uuid} "
            f"({prep.duplicate.record_count} existing records)"
        )
    console.print(
        f"[bold]Catalog:[/bold] {len(prep.catalog.titles)} title(s), "
        f"{prep.catalog.total_active_headings} active heading(s)"
    )
    chunk_mode = "chunked" if prep.chunked else "inline"
    console.print(f"[bold]Chunks:[/bold] {len(prep.chunks)} ({chunk_mode})")
    if prep.decision_triage is not None:
        dt = prep.decision_triage
        console.print(
            f"[bold]Decision Triage ({rich_escape(dt.provider)}/{rich_escape(dt.model)}):[/bold] "
            f"{len(dt.chunk_matches)}/{len(prep.chunks)} matched chunk(s), "
            f"{len(dt.matched_heading_ids)} heading(s), {len(dt.matched_title_ids)} new-heading title(s)"
        )
    elif prep.decision_triage_error:
        console.print(f"[yellow]Decision triage fallback:[/yellow] {rich_escape(prep.decision_triage_error)}")
    console.print(f"[bold]Starter plan written to:[/bold] {rich_escape(str(prep.plan_template_path))}")


@ingest_app.command("chunks")
def ingest_chunks(
    staging_dir: Path = typer.Argument(..., help="Staging directory returned by 'ingest prepare'"),
    chunk_id: list[str] | None = typer.Option(
        None, "--chunk-id", help="Specific chunk ID(s) to read (repeatable; defaults to all)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Read staged source chunks from staging_dir on demand."""
    try:
        chunks = read_staged_chunks(staging_dir, chunk_ids=chunk_id)
    except (ValueError, OSError) as exc:
        _fail(str(exc))

    if json_out:
        payload = [c.model_dump(exclude={"chunk_path"}) for c in chunks]
        _safe_echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    for c in chunks:
        loc_info = f" [{rich_escape(c.locator)}]" if c.locator else ""
        console.print(f"\n[bold cyan]{rich_escape(c.chunk_id)}[/bold cyan]{loc_info} ({c.char_count} chars)")
        _safe_echo(c.content_md)


@ingest_app.command("validate")
def ingest_validate(
    plan_file: Path = typer.Argument(..., help="Path to plan JSON file"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Validate an IngestionPlan JSON file against the server without committing."""
    from makulore.client.ingest import render_plan_preview

    try:
        plan = IngestionPlan.model_validate_json(plan_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        _fail(f"Failed to load plan file {plan_file}: {exc}")
    with _api_client() as client:
        report = client.validate_plan(plan)

    if json_out:
        _emit_json(report)
        if not report.valid:
            raise typer.Exit(code=1)
        return

    render_plan_preview(plan, report, console=console)
    if not report.valid:
        raise typer.Exit(code=1)


@ingest_app.command("commit")
def ingest_commit(
    plan_file: Path = typer.Argument(..., help="Path to filled plan JSON file"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Commit without interactive confirmation"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate and preview only"),
    force: bool = typer.Option(False, "--force", help="Force re-ingestion if source already exists"),
    mode: ReingestMode | None = typer.Option(
        None, "--mode", help="Re-ingest mode: append | supersede_previous | replace_previous"
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Preview, optionally edit, and commit an IngestionPlan to the server."""
    from makulore.client.ingest import commit_plan

    if json_out and not yes and not dry_run:
        _fail("--json requires --yes (or --dry-run) to avoid interactive prompts.")
    with _api_client() as client:
        result = commit_plan(
            client,
            plan_file,
            yes=yes,
            dry_run=dry_run,
            force=force,
            reingest_mode=mode,
            quiet=json_out,
            console=Console(quiet=True) if json_out else console,
        )

    if json_out:
        if result is not None:
            _emit_json(result)
        elif dry_run:
            _safe_echo(json.dumps({"valid": True, "dry_run": True, "committed": False}, indent=2))


# ------------------------------------------------------------------
# Search, Sources, Users, Skill
# ------------------------------------------------------------------


@app.command("search")
def search_cmd(
    query: str = typer.Argument(..., help="Full-text search query"),
    entity_type: str | None = typer.Option(None, "--type", help="Filter by entity type: record|title|heading|source"),
    title_id: str | None = typer.Option(None, "--title-id", help="Restrict results to a Title ID or folder/slug path"),
    limit: int = typer.Option(20, "--limit", help="Maximum number of results to return"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Full-text search across Titles, Headings, Records, and Sources."""
    with _api_client() as client:
        hits = client.search(query, entity_type=entity_type, title_id=title_id, limit=limit)

    if json_out:
        _emit_json(hits)
        return

    if not hits:
        console.print("No results found.")
        return

    table = Table(title=f"Search Results: {rich_escape(query)}")
    table.add_column("Type")
    table.add_column("Title / Path", style="cyan")
    table.add_column("Heading")
    table.add_column("Snippet")
    for h in hits:
        table.add_row(
            rich_escape(h.entity_type),
            rich_escape(h.title_path or h.entity_id),
            rich_escape(h.heading_path),
            _format_search_snippet(h.snippet),
        )
    console.print(table)


@sources_app.command("show")
def sources_show(
    source_uuid: str = typer.Argument(..., help="Source UUID"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Show metadata, attachments, and linked records for an ingested Source."""
    with _api_client() as client:
        detail = client.get_source(source_uuid)

    if json_out:
        _emit_json(detail)
        return

    console.print(f"[bold]{rich_escape(detail.title)}[/bold] ({rich_escape(detail.source_type)}) uuid={detail.uuid}")
    console.print(
        f"By {rich_escape(detail.ingested_by)} at {detail.created_at} · {len(detail.records)} record(s)"
    )


@sources_app.command("download")
def sources_download(
    source_uuid: str = typer.Argument(..., help="Source UUID"),
    out: Path = typer.Option(..., "--out", "-o", help="Destination file path"),
) -> None:
    """Download the original stored file for a file-backed Source."""
    with _api_client() as client:
        saved = client.download_source(source_uuid, out)
    console.print(f"Downloaded to [bold]{rich_escape(str(saved))}[/bold]")


# ------------------------------------------------------------------
# Self-service Account
# ------------------------------------------------------------------


@account_app.command("show")
def account_show(json_out: bool = typer.Option(False, "--json", help="Emit JSON output")) -> None:
    """Show your current authenticated profile and role."""
    with _api_client() as client:
        me = client.get_me()
    if json_out:
        _emit_json(me)
        return
    console.print(
        f"[bold]{rich_escape(me.display_name)}[/bold] ({rich_escape(me.username)}) "
        f"role={rich_escape(me.role)} email={rich_escape(me.email)}"
    )


@account_app.command("update")
def account_update(
    name: str | None = typer.Option(None, "--name", help="Display name"),
    email: str | None = typer.Option(None, "--email", help="Email address"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Update your own display name or email address."""
    with _api_client() as client:
        me = client.update_me(UserUpdate(display_name=name, email=email))
    if json_out:
        _emit_json(me)
    else:
        console.print(f"Updated profile for [bold]{rich_escape(me.username)}[/bold]")


@account_app.command("password")
def account_password(
    new_password: str = typer.Option(..., "--new-password", prompt=True, hide_input=True, confirmation_prompt=True, help="New password"),
    current_password: str | None = typer.Option(None, "--current-password", help="Existing password"),
) -> None:
    """Change your own login password."""
    effective_current = (
        current_password
        if current_password is not None
        else typer.prompt("Current password", default="", hide_input=True, show_default=False)
    )
    with _api_client() as client:
        client.change_my_password(
            PasswordUpdate(new_password=new_password, current_password=effective_current)
        )
    console.print("Password updated.")


@account_app.command("tokens")
def account_tokens(json_out: bool = typer.Option(False, "--json", help="Emit JSON output")) -> None:
    """List your personal API bearer tokens."""
    with _api_client() as client:
        tokens = client.list_my_tokens()
    if json_out:
        _emit_json(tokens)
        return
    table = Table(title="My API Tokens")
    table.add_column("ID", style="dim")
    table.add_column("Name")
    table.add_column("Prefix")
    table.add_column("Last Used")
    for t in tokens:
        table.add_row(t.id, rich_escape(t.name), rich_escape(t.token_prefix), t.last_used_at or "never")
    console.print(table)


@account_app.command("token-create")
def account_token_create(
    name: str = typer.Option("cli-token", "--name", help="Label for the new token"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Create a new personal API bearer token (printed once)."""
    with _api_client() as client:
        tok = client.create_my_token(name=name)
    if json_out:
        _emit_json(tok)
    else:
        console.print(f"Token (save now): [bold green]{tok.token}[/bold green]")


@account_app.command("token-revoke")
def account_token_revoke(token_id: str = typer.Argument(..., help="Token ID to revoke")) -> None:
    """Revoke one of your API bearer tokens."""
    with _api_client() as client:
        client.revoke_my_token(token_id)
    console.print(f"Revoked token {rich_escape(token_id)}")


# ------------------------------------------------------------------
# Admin Users
# ------------------------------------------------------------------


@users_app.command("list")
def users_list(json_out: bool = typer.Option(False, "--json", help="Emit JSON output")) -> None:
    """List all user accounts (admin)."""
    with _api_client() as client:
        users = client.list_users()
    if json_out:
        _emit_json(users)
        return
    table = Table(title="Makulore Users")
    table.add_column("ID", style="dim")
    table.add_column("Username", style="cyan")
    table.add_column("Display Name")
    table.add_column("Email")
    table.add_column("Role")
    for u in users:
        table.add_row(
            u.id,
            rich_escape(u.username),
            rich_escape(u.display_name),
            rich_escape(u.email),
            rich_escape(u.role),
        )
    console.print(table)


@users_app.command("create")
def users_create(
    username: str = typer.Option(..., "--username", help="Login username"),
    name: str = typer.Option(..., "--name", help="Display name"),
    email: str = typer.Option("", "--email", help="Email address"),
    role: UserRole = typer.Option("author", "--role", help="reader, author, or admin"),
    password: str = typer.Option("", "--password", help="Optional initial password"),
) -> None:
    """Create a new user account (admin)."""
    with _api_client() as client:
        user = client.create_user(username, name, email=email, role=role, password=password)
    console.print(f"Created user [bold]{rich_escape(user.username)}[/bold] (id={user.id}, role={user.role})")


@users_app.command("update")
def users_update(
    user_id: str = typer.Argument(..., help="User ID"),
    name: str | None = typer.Option(None, "--name", help="New display name"),
    email: str | None = typer.Option(None, "--email", help="New email address"),
    role: UserRole | None = typer.Option(None, "--role", help="reader, author, or admin"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Update a user's display name, email, or role (admin)."""
    with _api_client() as client:
        user = client.update_user(
            user_id, UserUpdate(display_name=name, email=email, role=role)
        )
    if json_out:
        _emit_json(user)
    else:
        console.print(f"Updated user [bold]{rich_escape(user.username)}[/bold] (role={user.role})")


@users_app.command("password")
def users_password(
    user_id: str = typer.Argument(..., help="User ID"),
    new_password: str = typer.Option(..., "--new-password", prompt=True, hide_input=True, help="New password"),
) -> None:
    """Reset a user's login password (admin)."""
    with _api_client() as client:
        client.set_user_password(user_id, PasswordUpdate(new_password=new_password))
    console.print(f"Updated password for user {rich_escape(user_id)}")


@users_app.command("delete")
def users_delete(
    user_id: str = typer.Argument(..., help="User ID"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm user deletion"),
) -> None:
    """Delete a user account (admin)."""
    if not yes:
        typer.confirm(f"Delete user {user_id!r}?", abort=True)
    with _api_client() as client:
        client.delete_user(user_id)
    console.print(f"Deleted user {rich_escape(user_id)}")


@users_app.command("token")
def users_token(
    user_id: str = typer.Argument(..., help="User ID"),
    name: str = typer.Option("cli-token", "--name", help="Label for the new token"),
) -> None:
    """Issue a new API bearer token for a user (admin)."""
    with _api_client() as client:
        tok = client.create_token(user_id, name=name)
    console.print(f"Token (save now): [bold green]{tok.token}[/bold green]")


@users_app.command("token-revoke")
def users_token_revoke(token_id: str = typer.Argument(..., help="Token ID to revoke")) -> None:
    """Revoke any user's API bearer token (admin)."""
    with _api_client() as client:
        client.revoke_token(token_id)
    console.print(f"Revoked token {rich_escape(token_id)}")


def _resolve_single_skill_path(skill: str) -> Path:
    if not skill.strip() or skill.strip().lower() == "all":
        _fail("Specify a single skill name (ingest, ask, or lint), not 'all' or blank.")
    try:
        resolved = resolve_skill_names([skill])
        if len(resolved) != 1:
            _fail("Specify a single skill name (ingest, ask, or lint).")
    except ValueError as exc:
        _fail(str(exc))
    return find_skill_path(resolved[0])


@skill_app.command("path")
def skill_path(
    skill: str = typer.Option("makulore-ingest", "--skill", help="Skill name: ingest|ask|lint|makulore-ingest|makulore-ask|makulore-lint"),
) -> None:
    """Print the filesystem path to a bundled SKILL.md."""
    _safe_echo(str(_resolve_single_skill_path(skill)))


@skill_app.command("print")
def skill_print(
    skill: str = typer.Option("makulore-ingest", "--skill", help="Skill name: ingest|ask|lint|makulore-ingest|makulore-ask|makulore-lint"),
) -> None:
    """Print the full contents of a bundled SKILL.md."""
    path = _resolve_single_skill_path(skill)
    if not path.exists():
        _fail(f"Skill file not found at {path}")
    _safe_echo(path.read_text(encoding="utf-8"))


@skill_app.command("install")
def skill_install_cmd(
    skill: list[str] | None = typer.Option(
        None,
        "--skill",
        help="Skill(s) to install: all, ingest (makulore-ingest), ask (makulore-ask), lint (makulore-lint) (repeatable; default: all)",
    ),
    agent: list[str] | None = typer.Option(
        None,
        "--agent",
        "-a",
        help="Target agent(s): all, antigravity, claude, copilot, codex, cursor, agents (repeatable; default: all)",
    ),
    scope: str = typer.Option("global", "--scope", "-s", help="Install scope: global or project"),
    project_dir: Path | None = typer.Option(
        None,
        "--project-dir",
        help="Project root when --scope project (defaults to current working directory)",
    ),
    link: bool = typer.Option(
        False,
        "--link/--copy",
        help="Link (symlink / Windows junction) instead of copying files",
    ),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite an existing installation"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Install bundled Makulore skills into coding-agent directories."""
    typed_scope = _parse_install_scope(scope)

    try:
        results = install_skill(
            agent or (),
            scope=typed_scope,
            link=link,
            force=force,
            project_dir=project_dir,
            skills=skill,
        )
    except (ValueError, OSError) as exc:
        _fail(str(exc))

    if json_out:
        _emit_json(results)
        return

    table = Table(title="Makulore Skill Install")
    table.add_column("Skill", style="magenta")
    table.add_column("Agent", style="cyan")
    table.add_column("Mode")
    table.add_column("Status", style="green")
    table.add_column("Path")
    for item in results:
        table.add_row(
            rich_escape(item.skill),
            rich_escape(item.agent),
            rich_escape(item.mode),
            rich_escape(item.status),
            rich_escape(item.path),
        )
    console.print(table)


# ------------------------------------------------------------------
# Heading-First Q&A (makulore ask)
# ------------------------------------------------------------------


def _render_ask_record(
    title: str, heading: str, uuid: str, content_md: str
) -> None:
    console.print(
        f"\n[cyan]{rich_escape(title)}[/cyan] > {rich_escape(heading)} "
        f"[dim]({uuid[:8]})[/dim]"
    )
    console.print(rich_escape(content_md))


@ask_app.command("prepare")
def ask_prepare_cmd(
    question: str = typer.Argument(..., help="User question to answer against the KB"),
    hit_quota: int | None = typer.Option(
        None, "--hit-quota", min=1, max=100, help="Maximum BM25 record hints used to tag headings"
    ),
    record_quota: int | None = typer.Option(
        None, "--record-quota", min=1, max=500, help="Total record cap when auto-retrieving via a decision model"
    ),
    decision: bool | None = typer.Option(
        None, "--decision/--no-decision", help="Use or bypass configured decision model (jev/google) for Stage 1 selection"
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Step 1: create an ask trace and return the full Heading map (or auto-retrieved records via decision model)."""
    with _api_client() as client:
        payload = prepare_and_maybe_retrieve_ask(
            client,
            question,
            record_hit_quota=hit_quota,
            record_quota=record_quota,
            use_decision_model=decision,
        )
    if json_out:
        _safe_echo(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return

    console.print(f"[bold]Ask ID:[/bold] {rich_escape(str(payload['ask_id']))}")
    if payload.get("auto_retrieved"):
        dt = payload.get("decision_triage", {})
        console.print(
            f"[bold]Decision Model ({rich_escape(str(dt.get('provider', '')))}/"
            f"{rich_escape(str(dt.get('model', '')))}):[/bold] "
            f"auto-retrieved {len(payload.get('records', []))}/{payload.get('total_matching_records', 0)} record(s)"
        )
        for rec in payload.get("records", []):
            _render_ask_record(
                rec["title"], rec["heading"], rec["uuid"], rec["content_md"]
            )
        return

    if payload.get("decision_triage_error"):
        console.print(f"[yellow]Decision triage fallback:[/yellow] {rich_escape(str(payload['decision_triage_error']))}")
    titles = payload.get("titles", [])
    console.print(
        f"[bold]Titles:[/bold] {len(titles)} · [bold]Active Headings:[/bold] {payload.get('total_active_headings', 0)}"
    )
    for t in titles:
        console.print(f"\n[cyan]{rich_escape(t['path'])}[/cyan] ({t['recs']} recs)")
        for h in t.get("headings", []):
            hits = h.get("bm25_hits", 0)
            hint = f" [green][BM25 x{hits}][/green]" if hits else ""
            console.print(
                f"  - {rich_escape(h['path'])} "
                f"[dim](id={h['id']}, recs={h['recs']})[/dim]{hint}"
            )


@ask_app.command("retrieve")
def ask_retrieve_cmd(
    ask_id: str = typer.Option(..., "--ask-id", help="Ask trace ID returned by 'ask prepare'"),
    heading_id: list[str] | None = typer.Option(
        None, "--heading-id", help="Candidate heading ID to fetch (repeatable; includes child headings)"
    ),
    title: list[str] | None = typer.Option(
        None, "--title", help="Candidate Title ID or folder/slug path (repeatable)"
    ),
    query: list[str] | None = typer.Option(
        None, "--query", "-q", help="Grounded PRF search query for RRF ranking (repeatable)"
    ),
    record_quota: int | None = typer.Option(
        None, "--record-quota", min=1, max=500, help="Total Step 2 record cap (elastic 85% headings / 15% unseen BM25+RRF)"
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Step 2: retrieve active records under candidate headings/titles and log Step 2 to the trace."""
    with _api_client() as client:
        server_url = (getattr(client, "server_url", "") or ClientConfig.load().server_url).rstrip("/")
        res = client.ask_retrieve(
            ask_id,
            heading_ids=heading_id or [],
            title_refs=title or [],
            queries=query or [],
            record_quota=record_quota,
        )
    if json_out:
        payload = res.to_compact_dict()
        payload["server_url"] = server_url
        _safe_echo(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return

    console.print(
        f"[bold]Retrieved {len(res.records)}/{res.total_matching_records} record(s)[/bold]"
        + (" [yellow](capped by --record-quota)[/yellow]" if res.records_truncated else "")
    )
    for rec in res.records:
        _render_ask_record(
            rec.title_full_path,
            " > ".join(rec.heading_path),
            rec.uuid,
            rec.content_md,
        )


@ask_app.command("answer")
def ask_answer_cmd(
    ask_id: str = typer.Argument(..., help="Ask trace ID"),
    text: str | None = typer.Option(None, "--text", help="Final Markdown answer (or omit to read stdin)"),
    file: Path | None = typer.Option(None, "--file", "-f", help="Path to Markdown file (use '-' for stdin)"),
    cited: list[str] | None = typer.Option(None, "--cited", help="Cited record UUID (repeatable)"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Save the final synthesized answer and cited record UUIDs on an ask trace."""
    if text is not None and file is not None:
        _fail("Provide either --text or --file, not both.")

    if text is not None:
        answer_md = text
    elif file is not None and str(file) != "-":
        try:
            answer_md = file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            _fail(f"Failed to read answer file {file}: {exc}")
    else:
        if file is None and sys.stdin.isatty():
            _fail("Provide --text, --file, or pipe Markdown via stdin.")
        answer_md = sys.stdin.read()

    if not answer_md.strip():
        _fail("Answer text cannot be blank.")

    with _api_client() as client:
        updated = client.update_ask_trace(
            ask_id,
            AskTraceUpdate(answer_md=answer_md.strip(), cited_record_uuids=cited),
        )
    if json_out:
        _emit_json(updated)
    else:
        console.print(f"Saved answer to ask trace [bold]{rich_escape(updated.id)}[/bold]")


@ask_app.command("feedback")
def ask_feedback_cmd(
    ask_id: str = typer.Argument(..., help="Ask trace ID"),
    feedback: AskFeedback = typer.Argument(..., help="Feedback rating: good | bad | none"),
    note: str = typer.Option("", "--note", help="Optional user diagnostic note"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Record optional user feedback ('good', 'bad', or 'none') on an ask trace."""
    with _api_client() as client:
        updated = client.update_ask_trace(
            ask_id,
            AskTraceUpdate(feedback=feedback, feedback_note=note),
        )
    if json_out:
        _emit_json(updated)
    else:
        console.print(
            f"Feedback for [bold]{rich_escape(updated.id)}[/bold] set to "
            f"[bold]{rich_escape(updated.feedback)}[/bold]"
        )


@ask_app.command("list")
def ask_list_cmd(
    feedback: AskFeedback | None = typer.Option(None, "--feedback", help="Filter by feedback: good|bad|none"),
    asked_by: str | None = typer.Option(None, "--asked-by", help="Filter by asking username"),
    q: str = typer.Option("", "--q", help="Substring filter over question/user/answer"),
    limit: int = typer.Option(50, "--limit", min=1, max=500, help="Maximum traces to return"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """List saved ask traces (admin)."""
    with _api_client() as client:
        traces = client.list_ask_traces(
            feedback=feedback, asked_by=asked_by, q=q, limit=limit
        )
    if json_out:
        _emit_json(traces)
        return
    table = Table(title="Makulore Ask Traces")
    table.add_column("ID", style="dim")
    table.add_column("User", style="cyan")
    table.add_column("Feedback")
    table.add_column("Hdgs->Recs", justify="right")
    table.add_column("Question")
    for t in traces:
        q_preview = truncate_text(t.question, 60)
        table.add_row(
            t.id[:8],
            rich_escape(t.asked_by),
            rich_escape(t.feedback),
            f"{t.step1_heading_count}->{t.step2_record_count}",
            rich_escape(q_preview),
        )
    console.print(table)


@ask_app.command("show")
def ask_show_cmd(
    ask_id: str = typer.Argument(..., help="Ask trace ID"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Inspect a hydrated ask trace for diagnostics (admin)."""
    with _api_client() as client:
        detail = client.get_ask_trace(ask_id)
    if json_out:
        _emit_json(detail)
        return
    console.print(f"[bold]Trace:[/bold] {rich_escape(detail.id)} · [bold]By:[/bold] {rich_escape(detail.asked_by)} · [bold]Feedback:[/bold] {rich_escape(detail.feedback)}")
    console.print(f"[bold]Question:[/bold] {rich_escape(detail.question)}")
    step1_info = f"quota {detail.step1_heading_quota}" if detail.step1_heading_quota else "full catalog"
    step2_info = f"quota {detail.step2_record_quota}" if detail.step2_record_quota else "all"
    console.print(
        f"[bold]Step 1:[/bold] {len(detail.step1_headings)} headings ({step1_info}) · "
        f"[bold]Step 2:[/bold] {len(detail.step2_records)} records ({step2_info})"
    )
    if detail.answer_md:
        console.print(f"\n[bold]Answer:[/bold]\n{rich_escape(detail.answer_md)}")


@ask_app.command("delete")
def ask_delete_cmd(
    ask_id: str = typer.Argument(..., help="Ask trace ID"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm trace deletion"),
) -> None:
    """Delete an ask trace (admin)."""
    if not yes:
        typer.confirm(f"Delete ask trace {ask_id!r}?", abort=True)
    with _api_client() as client:
        res = client.delete_ask_trace(ask_id)
    console.print(f"Deleted: {rich_escape(str(res))}")


@app.command("lint")
def lint_cmd(
    folder: str | None = typer.Option(None, "--folder", help="Limit lint to a folder subtree"),
    title: str | None = typer.Option(None, "--title", help="Limit lint to a single Title ID or path"),
    severity: str | None = typer.Option(None, "--severity", help="Filter by severity ('warning' or 'info')"),
    check: list[str] | None = typer.Option(None, "--check", help="Filter specific check code (repeatable)"),
    bloated_heading: int | None = typer.Option(None, "--bloated-heading", min=2, max=500, help="Override bloated heading threshold"),
    bloated_title: int | None = typer.Option(None, "--bloated-title", min=2, max=2000, help="Override bloated title threshold"),
    stale_days: int | None = typer.Option(None, "--stale-days", min=1, max=3650, help="Override stale record threshold (days)"),
    duplicate_similarity: float | None = typer.Option(None, "--duplicate-similarity", min=0.2, max=1.0, help="Override near-duplicate token Jaccard threshold"),
    limit: int = typer.Option(200, "--limit", min=1, max=1000, help="Maximum issues to return"),
    json_out: bool = typer.Option(False, "--json", help="Emit compact JSON output"),
) -> None:
    """Run deterministic structural, link, record, and Q&A gap checks across the KB."""
    with _api_client() as client:
        report = client.lint_kb(
            folder=folder,
            title=title,
            severity=severity,
            checks=check,
            bloated_heading=bloated_heading,
            bloated_title=bloated_title,
            stale_days=stale_days,
            duplicate_similarity=duplicate_similarity,
            limit=limit,
        )
    if json_out:
        _safe_echo(json.dumps(report.to_compact_dict(), indent=2, ensure_ascii=False))
        return

    summary = (
        f"[bold]Scanned:[/bold] {report.scanned_titles} title(s), {report.scanned_records} record(s)\n"
        f"[bold]Issues:[/bold] {report.total_issues} "
        f"(warnings: {report.counts_by_severity.get('warning', 0)}, "
        f"info: {report.counts_by_severity.get('info', 0)})"
    )
    if report.truncated:
        summary += f"\n[dim]Showing first {len(report.issues)} of {report.total_issues} issues.[/dim]"
    console.print(Panel.fit(summary, title="Makulore KB Lint"))

    if not report.issues:
        console.print("[green]No lint issues found.[/green]")
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("Sev", width=7)
    table.add_column("Code", style="cyan")
    table.add_column("Target")
    table.add_column("Message")
    for iss in report.issues:
        sev_label = "[yellow]warning[/yellow]" if iss.severity == "warning" else "[blue]info[/blue]"
        target_lbl = iss.title_full_path or iss.folder_path or (
            f"src:{iss.source_uuid[:8]}" if iss.source_uuid else (f"ask:{iss.ask_id[:8]}" if iss.ask_id else "-")
        )
        msg_text = rich_escape(iss.message)
        if iss.suggestion:
            msg_text += f"\n[dim]{rich_escape(iss.suggestion)}[/dim]"
        table.add_row(sev_label, rich_escape(iss.code), rich_escape(target_lbl), msg_text)
    console.print(table)


@export_app.command("okf")
def export_okf_cmd(
    output: Path = typer.Option(
        Path("wiki-okf.zip"),
        "--output",
        "-o",
        help="Destination OKF .zip archive path",
    ),
    folder: str | None = typer.Option(
        None, "--folder", "-f", help="Limit export to a folder subtree"
    ),
    bundle_title: str | None = typer.Option(
        None, "--title", help="Override root index.md bundle title"
    ),
    include_archived: bool = typer.Option(
        False, "--include-archived", help="Include archived Titles in the export"
    ),
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        help="Override server base URL used for OKF resource/source links (defaults to configured server URL)",
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit compact JSON summary"),
) -> None:
    """Export the KB as an Open Knowledge Format (OKF) Markdown + YAML frontmatter .zip bundle."""
    with _api_client() as client:
        result = export_okf_from_client(
            client,
            output,
            folder_path=folder,
            bundle_title=bundle_title,
            include_archived=include_archived,
            base_url=base_url,
        )
    if json_out:
        _emit_json(result)
        return
    scope_line = (
        f"[bold]Scope:[/bold] {rich_escape(result.scoped_folder)}\n"
        if result.scoped_folder
        else ""
    )
    summary = (
        f"[bold]Output:[/bold] {rich_escape(result.output_path)}\n"
        f"{scope_line}"
        f"[bold]Exported:[/bold] {result.titles_exported} title(s), "
        f"{result.folders_indexed} index file(s), {result.files_written} total file(s)"
    )
    console.print(Panel.fit(summary, title="Makulore OKF Export"))


@records_app.command("update")
def records_update_cmd(
    record_uuid: str = typer.Argument(..., help="Record UUID to update"),
    content: str | None = typer.Option(None, "--content", help="Updated Markdown content"),
    locator: str | None = typer.Option(None, "--locator", help="Updated locator string"),
    title_id: str | None = typer.Option(None, "--title-id", help="Move record to another Title ID or path"),
    heading: list[str] | None = typer.Option(None, "--heading", help="Target heading path segment (repeatable)"),
    heading_id: str | None = typer.Option(None, "--heading-id", help="Move record to an existing Heading ID"),
    status_val: RecordStatus | None = typer.Option(None, "--status", help="New status: active, superseded, or archived"),
    superseded_by: str | None = typer.Option(None, "--superseded-by", help="Superseding Record UUID"),
    link: list[str] | None = typer.Option(None, "--link", help="Linked Title ID or path (repeatable; replaces link list)"),
    clear_links: bool = typer.Option(False, "--clear-links", help="Clear all linked Titles on this record"),
    json_out: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Update a Record's content, locator, heading placement, status, or wiki links (author/admin)."""
    if clear_links and link is not None:
        _fail("Use either --link or --clear-links, not both")
    linked_ids: list[str] | None = [] if clear_links else link
    payload = RecordUpdate(
        content_md=content,
        locator=locator,
        title_id=title_id,
        heading_path=heading,
        heading_id=heading_id,
        status=status_val,
        superseded_by_uuid=superseded_by,
        linked_title_ids=linked_ids,
    )
    with _api_client() as client:
        updated = client.update_record(record_uuid, payload)
    if json_out:
        _emit_json(updated)
        return
    console.print(
        f"Updated record [bold]{rich_escape(updated.uuid[:8])}[/bold] in "
        f"[cyan]{rich_escape(updated.title_full_path)}[/cyan] ({rich_escape(updated.status)})"
    )
