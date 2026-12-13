"""Jinja2 Web UI routes for Makulore."""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError as PydanticValidationError

from makulore.config import ServerConfig
from makulore.db.repository import (
    ConflictError,
    MakuloreRepository,
    NotFoundError,
    ValidationError,
)
from makulore.markdown_sync.renderer import (
    MarkdownSyncManager,
    compute_heading_anchors,
    heading_slug,
    is_safe_http_url,
    render_markdown_to_html,
)
from makulore.models import (
    ALL_LINT_CHECKS,
    AskFeedback,
    AskTraceUpdate,
    CurationEvent,
    FolderDetail,
    FolderTreeNode,
    FolderUpsert,
    HeadingNode,
    LintReport,
    LintThresholds,
    RecordUpdate,
    TitleCatalogItem,
    TitleCreate,
    TitleStatus,
    TitleUpdate,
    UserPublic,
)
from makulore.server.auth import (
    FLASH_TOKEN_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE,
    AuthService,
    get_auth_service,
    get_current_user_optional,
    is_trusted_user,
)
from makulore.server.deps import get_config, get_repo, get_sync
from makulore.server.routes_api import build_raw_source_response, delete_stored_source_file

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(tags=["web"])


def _actor_label(user: UserPublic) -> str:
    return user.username


def _cookie_secure(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    cfg = getattr(request.app.state, "config", None)
    if cfg is not None and getattr(cfg, "trust_proxy_headers", False):
        proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
        return proto == "https"
    return False


def _tree_node_id(path: str) -> str:
    safe_prefix = re.sub(r"[^a-z0-9_-]", "_", path.lower()) or "root"
    suffix = hashlib.sha1(path.encode("utf-8")).hexdigest()[:6]
    return f"{safe_prefix}_{suffix}"


def _base_context(
    request: Request,
    user: UserPublic | None,
    *,
    active_path: str = "",
    page_title: str = "Makulore",
    catalog: list[TitleCatalogItem] | None = None,
    folders: list[FolderDetail] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    repo = get_repo(request)
    auth = get_auth_service(request)
    if catalog is None and folders is None:
        catalog_list, folders_list = repo.get_navigation_data()
    else:
        catalog_list = catalog if catalog is not None else repo.list_titles_catalog()
        folders_list = folders if folders is not None else repo.list_folders()
    root_folder = next((f for f in folders_list if f.path == ""), None)
    root_title_count = sum(1 for t in catalog_list if t.folder_path == "")
    root_tree = [
        FolderTreeNode(
            name="(root)",
            kind="folder",
            path="",
            folder_path="",
            description=root_folder.description if root_folder else "",
            has_system_prompt=bool(root_folder and root_folder.system_prompt.strip()),
            title_count=root_title_count,
            children=repo.build_folder_tree(catalog=catalog_list, folders=folders_list),
        )
    ]
    current_url = _strip_flash_params(_request_path_with_query(request))
    ctx: dict[str, Any] = {
        "request": request,
        "user": user,
        "auth_mode": auth.config.auth_mode,
        "tree": root_tree,
        "active_path": active_path,
        "current_url_path": current_url,
        "page_title": page_title,
        "render_md": render_markdown_to_html,
        "tree_node_id": _tree_node_id,
        "is_safe_http_url": is_safe_http_url,
    }
    if extra:
        ctx.update(extra)
    return ctx


def _safe_return_to(return_to: str, default: str) -> str:
    cleaned = (return_to or "").strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return default
    if not cleaned.startswith("/") or cleaned.startswith("//") or cleaned.startswith("/\\"):
        return default
    parsed = urlsplit(cleaned)
    if parsed.scheme or parsed.netloc:
        return default
    return cleaned


def _strip_flash_params(url: str) -> str:
    parts = urlsplit(url)
    filtered = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k not in {"msg", "error"}
    ]
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(filtered, quote_via=quote), parts.fragment)
    )


def _redirect_with_param(base_url: str, key: str, value: str) -> str:
    parts = urlsplit(base_url)
    filtered = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k not in {"msg", "error"}
    ]
    filtered.append((key, value))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(filtered, quote_via=quote), parts.fragment)
    )


def _redirect(
    target: str,
    default: str = "/",
    *,
    msg: str = "",
    error: str = "",
) -> RedirectResponse:
    dest = _safe_return_to(target, default)
    if error:
        dest = _redirect_with_param(dest, "error", error)
    elif msg:
        dest = _redirect_with_param(dest, "msg", msg)
    return RedirectResponse(url=dest, status_code=status.HTTP_303_SEE_OTHER)


def _reject_if_trusted(actor: UserPublic, feature: str) -> RedirectResponse | None:
    if is_trusted_user(actor):
        return _redirect("/account", error=f"{feature} is disabled in trusted mode")
    return None


def _request_path_with_query(request: Request) -> str:
    return (
        f"{request.url.path}?{request.url.query}"
        if request.url.query
        else str(request.url.path)
    )


def _login_redirect(request: Request) -> RedirectResponse:
    next_url = quote(_request_path_with_query(request), safe="/")
    return RedirectResponse(url=f"/login?next={next_url}", status_code=status.HTTP_303_SEE_OTHER)


def _require_web_read(
    request: Request, user: UserPublic | None
) -> RedirectResponse | None:
    auth = get_auth_service(request)
    if user is None and not auth.config.allow_anon_read:
        return _login_redirect(request)
    return None


def _require_web_user(request: Request, user: UserPublic | None) -> UserPublic:
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")
    return user


def _require_web_author(request: Request, user: UserPublic | None) -> UserPublic:
    actor = _require_web_user(request, user)
    if actor.role not in {"author", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Author or admin role required",
        )
    return actor


def _require_web_admin(request: Request, user: UserPublic | None) -> UserPublic:
    actor = _require_web_user(request, user)
    if actor.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin role required")
    return actor


def _require_web_author_page(
    request: Request, user: UserPublic | None
) -> RedirectResponse | None:
    if user is None:
        return _login_redirect(request)
    _require_web_author(request, user)
    return None


def _require_web_admin_page(
    request: Request, user: UserPublic | None
) -> RedirectResponse | None:
    if user is None:
        return _login_redirect(request)
    _require_web_admin(request, user)
    return None


def _set_session_cookie(
    resp: Response,
    request: Request,
    auth: AuthService,
    user_id: str,
    *,
    token_id: str | None = None,
) -> None:
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        auth.sign_session(user_id, token_id=token_id),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
    )


def _set_flash_token_cookie(
    resp: Response,
    request: Request,
    auth: AuthService,
    raw_token: str,
    *,
    user_id: str,
    token_id: str,
) -> None:
    resp.set_cookie(
        FLASH_TOKEN_COOKIE_NAME,
        auth.sign_flash_token(raw_token, user_id=user_id, token_id=token_id),
        max_age=120,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
    )


def _consume_flash_token(
    request: Request,
    auth: AuthService,
    *,
    expected_user_id: str,
    expected_token_id: str,
) -> tuple[str, bool]:
    raw_flash = request.cookies.get(FLASH_TOKEN_COOKIE_NAME, "")
    flash_tok, clear_flash = auth.verify_flash_token(
        raw_flash,
        expected_user_id=expected_user_id,
        expected_token_id=expected_token_id,
    )
    return (flash_tok or "", clear_flash)


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next: str = Query(default="/"),
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    auth: AuthService = Depends(get_auth_service),
) -> Response:
    safe_next = _safe_return_to(next, "/")
    if auth.config.auth_mode == "trusted" or user is not None:
        return RedirectResponse(url=safe_next, status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"next": safe_next, "error": error, "page_title": "Sign In - Makulore"},
    )


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(default=""),
    password: str = Form(default=""),
    token: str = Form(default=""),
    next: str = Form(default="/"),
    repo: MakuloreRepository = Depends(get_repo),
    auth: AuthService = Depends(get_auth_service),
) -> Response:
    found: UserPublic | None = None
    login_token_id: str | None = None
    if token.strip():
        tok_res = repo.authenticate_token_with_id(token.strip())
        if tok_res is not None:
            found, login_token_id = tok_res
    elif username.strip() and password:
        found = repo.verify_user_credentials(username.strip(), password)

    if found is None:
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "next": _safe_return_to(next, "/"),
                "error": "Invalid username/password or API token.",
                "page_title": "Sign In - Makulore",
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    safe_next = _safe_return_to(next, "/")
    resp = RedirectResponse(url=safe_next, status_code=status.HTTP_303_SEE_OTHER)
    _set_session_cookie(resp, request, auth, found.id, token_id=login_token_id)
    return resp


@router.post("/logout")
def logout_submit() -> RedirectResponse:
    resp = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie(SESSION_COOKIE_NAME)
    return resp


@router.get("/", response_class=HTMLResponse)
def index_page(
    request: Request,
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    redir = _require_web_read(request, user)
    if redir is not None:
        return redir
    ctx = _base_context(
        request,
        user,
        page_title="Makulore Knowledge Base",
        extra={
            "stats": repo.get_stats(),
            "recent_records": repo.list_recent_records(limit=10),
            "recent_sources": repo.list_sources(limit=10, include_content=False),
        },
    )
    return templates.TemplateResponse(request, "index.html", ctx)


def _collect_record_uuids(headings: list[HeadingNode]) -> list[str]:
    """Collect all record UUIDs present across a heading tree in order."""
    uuids: list[str] = []
    for h in headings:
        for rec in h.records:
            uuids.append(rec.uuid)
        if h.children:
            uuids.extend(_collect_record_uuids(h.children))
    return uuids


def _collect_active_record_choices(
    headings: list[HeadingNode],
) -> tuple[list[dict[str, str]], set[str], list[str]]:
    """Collect active record dropdown choices, active UUIDs, and all visible UUIDs in one pass."""
    choices: list[dict[str, str]] = []
    active_uuids: set[str] = set()
    all_uuids: list[str] = []

    def walk(nodes: list[HeadingNode]) -> None:
        for h in nodes:
            heading_label = " / ".join(h.path) if h.path else h.name
            for rec in h.records:
                all_uuids.append(rec.uuid)
                if rec.status == "active":
                    active_uuids.add(rec.uuid)
                    compact = " ".join(rec.content_md.split())
                    snippet = compact[:52] + "..." if len(compact) > 55 else compact
                    choices.append(
                        {
                            "uuid": rec.uuid,
                            "heading_label": heading_label,
                            "snippet": snippet,
                        }
                    )
            if h.children:
                walk(h.children)

    walk(headings)
    return choices, active_uuids, all_uuids


@router.get("/kb/{title_path:path}", response_class=HTMLResponse)
def title_wiki_page(
    request: Request,
    title_path: str,
    mode: str = Query(default="wiki"),
    history: bool = Query(default=False),
    active_only: bool | None = Query(default=None),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> Response:
    redir = _require_web_read(request, user)
    if redir is not None:
        return redir

    if mode not in {"wiki", "manage", "raw", "history"}:
        mode = "wiki"
    show_active_only = active_only if active_only is not None else (not history)
    can_curate = bool(user and user.role in {"author", "admin"})
    include_inactive = can_curate and (
        mode == "history" or (mode == "manage" and not show_active_only)
    )
    try:
        detail = repo.get_title_by_ref(title_path, include_inactive=include_inactive)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if mode in {"manage", "history"} and not can_curate:
        return RedirectResponse(
            url=f"/kb/{detail.full_path}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    raw_markdown = ""
    wiki_html = ""
    if mode in {"wiki", "raw"}:
        raw_markdown = sync.read_title_markdown(detail)
        if mode == "wiki":
            wiki_html = render_markdown_to_html(raw_markdown)

    history_count = repo.count_curation_events(detail.id) if can_curate else 0
    title_history: list[CurationEvent] = []
    existing_record_uuids: set[str] = set()
    active_record_uuids: set[str] = set()
    title_active_records: list[dict[str, str]] = []
    active_record_label_map: dict[str, str] = {}
    record_history_map: dict[str, list[CurationEvent]] = {}
    all_titles: list[TitleCatalogItem] = []

    if mode == "history":
        title_history = repo.list_curation_events(title_id=detail.id, limit=250)
        existing_record_uuids = set(_collect_record_uuids(detail.headings))
    elif mode == "manage":
        all_titles = repo.list_titles_catalog()
        title_active_records, active_record_uuids, visible_uuids = _collect_active_record_choices(
            detail.headings
        )
        for cand in title_active_records:
            label = f"{cand['uuid'][:8]} · {cand['heading_label']}"
            if cand["snippet"]:
                label += f" — {cand['snippet']}"
            active_record_label_map[cand["uuid"]] = label
        manage_events = repo.list_curation_events_for_records(visible_uuids, limit=1000)
        for ev in manage_events:
            if ev.record_uuid:
                record_history_map.setdefault(ev.record_uuid, []).append(ev)

    heading_anchor_map = (
        compute_heading_anchors(detail.name, detail.headings, rendered_html=wiki_html)
        if mode == "wiki"
        else {}
    )
    curate_titles: list[dict[str, Any]] = [
        {"id": t.id, "full_path": t.full_path} for t in all_titles
    ]
    if mode == "manage" and detail.status == "archived" and all(t.id != detail.id for t in all_titles):
        curate_titles.append(
            {"id": detail.id, "full_path": f"{detail.full_path} (archived)", "archived": True}
        )
    curate_catalog_payload = {
        "titles": curate_titles,
        "records": title_active_records,
    }
    ctx = _base_context(
        request,
        user,
        active_path=detail.full_path,
        page_title=f"{detail.name} - Makulore",
        catalog=all_titles if mode == "manage" else None,
        extra={
            "title_detail": detail,
            "wiki_html": wiki_html,
            "raw_markdown": raw_markdown,
            "mode": mode,
            "active_only": show_active_only,
            "can_curate": can_curate,
            "active_record_label_map": active_record_label_map,
            "curate_catalog_json": curate_catalog_payload,
            "history_count": history_count,
            "title_history": title_history,
            "existing_record_uuids": existing_record_uuids,
            "active_record_uuids": active_record_uuids,
            "record_history_map": record_history_map,
            "heading_anchor_map": heading_anchor_map,
            "heading_slug": heading_slug,
        },
    )
    return templates.TemplateResponse(request, "title_page.html", ctx)


@router.post("/records/{record_uuid}/edit")
def web_edit_record(
    request: Request,
    record_uuid: str,
    content_md: str = Form(...),
    locator: str = Form(default=""),
    title_id: str = Form(...),
    heading_path_str: str = Form(...),
    status_val: str = Form(default="active"),
    superseded_by_uuid: str = Form(default=""),
    linked_title_ids: list[str] = Form(default=[]),
    active_only: str = Form(default="1"),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> RedirectResponse:
    actor = _require_web_author(request, user)
    raw_hpath = heading_path_str.strip()
    if ">" in raw_hpath:
        heading_path = [p.strip() for p in raw_hpath.split(">") if p.strip()]
    elif " / " in raw_hpath:
        heading_path = [p.strip() for p in raw_hpath.split(" / ") if p.strip()]
    elif raw_hpath:
        heading_path = [raw_hpath]
    else:
        heading_path = ["General"]
    if not heading_path:
        heading_path = ["General"]
    clean_sup = (superseded_by_uuid.strip() or None) if status_val == "superseded" else None
    clean_links = [tid.strip() for tid in linked_title_ids if tid and tid.strip()]
    try:
        payload = RecordUpdate(
            content_md=content_md,
            locator=locator,
            title_id=title_id,
            heading_path=heading_path,
            status=status_val,  # type: ignore[arg-type]
            superseded_by_uuid=clean_sup,
            linked_title_ids=clean_links,
        )
        updated, affected = repo.update_record(
            record_uuid,
            payload,
            actor=_actor_label(actor),
            preserve_archived_links=(active_only != "0"),
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValidationError, PydanticValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sync.sync_titles(repo, affected)
    qs = "mode=manage" if active_only != "0" else "mode=manage&active_only=0"
    return RedirectResponse(
        url=f"/kb/{updated.title_full_path}?{qs}#rec-{updated.uuid}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/records/{record_uuid}/delete")
def web_delete_record(
    request: Request,
    record_uuid: str,
    return_to: str = Form(default="/"),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> RedirectResponse:
    actor = _require_web_author(request, user)
    try:
        affected = repo.delete_record(record_uuid, actor=_actor_label(actor))
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    sync.sync_titles(repo, affected)
    safe_target = _safe_return_to(return_to, "/")
    return RedirectResponse(url=safe_target, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/sources/{source_uuid}", response_class=HTMLResponse)
def source_viewer_page(
    request: Request,
    source_uuid: str,
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    redir = _require_web_read(request, user)
    if redir is not None:
        return redir
    can_curate = bool(user and user.role in {"author", "admin"})
    try:
        src = repo.get_source(source_uuid, include_inactive=can_curate)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    preview_html = render_markdown_to_html(src.parsed_markdown) if src.parsed_markdown else ""
    raw_mime = (src.mime_type or "").split(";", 1)[0].strip().lower()
    ctx = _base_context(
        request,
        user,
        page_title=f"Source: {src.title} - Makulore",
        extra={
            "source": src,
            "can_curate": can_curate,
            "preview_html": preview_html,
            "is_pdf": src.source_type == "file"
            and bool(src.stored_relpath)
            and raw_mime == "application/pdf",
        },
    )
    return templates.TemplateResponse(request, "source_view.html", ctx)


@router.get("/sources/{source_uuid}/raw")
def source_raw_file(
    request: Request,
    source_uuid: str,
    download: bool = Query(default=False),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    config: ServerConfig = Depends(get_config),
) -> Response:
    redir = _require_web_read(request, user)
    if redir is not None:
        return redir
    return build_raw_source_response(
        source_uuid,
        download=download,
        repo=repo,
        config=config,
    )


@router.get("/search", response_class=HTMLResponse)
def search_page(
    request: Request,
    q: str = Query(default=""),
    type: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    redir = _require_web_read(request, user)
    if redir is not None:
        return redir

    hits = repo.search(q, entity_type=type or None, limit=50) if q.strip() else []
    ctx = _base_context(
        request,
        user,
        page_title=f"Search: {q} - Makulore" if q else "Search - Makulore",
        extra={"query": q, "entity_type": type, "hits": hits},
    )
    return templates.TemplateResponse(request, "search.html", ctx)


@router.get("/manage/titles", response_class=HTMLResponse)
def manage_titles_page(
    request: Request,
    q: str = Query(default=""),
    include_archived: bool = Query(default=False),
    msg: str = Query(default=""),
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    redir = _require_web_read(request, user)
    if redir is not None:
        return redir
    all_titles_full = repo.list_titles_catalog(include_archived=True)
    active_titles = [t for t in all_titles_full if t.status == "active"]
    archived_count = len(all_titles_full) - len(active_titles)
    titles = all_titles_full if include_archived else active_titles
    needle = q.strip().lower()
    if needle:
        titles = [
            t
            for t in titles
            if needle in t.full_path.lower() or needle in t.name.lower()
        ]
    ctx = _base_context(
        request,
        user,
        page_title="Manage Titles - Makulore",
        catalog=active_titles,
        extra={
            "titles": titles,
            "filter_q": q.strip(),
            "include_archived": include_archived,
            "archived_count": archived_count,
            "msg": msg,
            "error": error,
        },
    )
    return templates.TemplateResponse(request, "manage_titles.html", ctx)


@router.post("/manage/titles/quick")
def quick_create_title_submit(
    request: Request,
    name: str = Form(...),
    folder_path: str = Form(default=""),
    return_to: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> RedirectResponse:
    actor = _require_web_author(request, user)
    target = _safe_return_to(return_to, "/manage/titles")
    try:
        created = repo.create_title(
            TitleCreate(name=name, folder_path=folder_path),
            actor=_actor_label(actor),
            require_existing_folder=(actor.role != "admin"),
        )
    except (ValidationError, PydanticValidationError, ConflictError) as exc:
        return RedirectResponse(
            url=_redirect_with_param(target, "error", str(exc)),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    sync.write_title(created)
    dest = (
        _redirect_with_param(target, "msg", f"Created {created.full_path}")
        if not return_to
        else _strip_flash_params(target)
    )
    return RedirectResponse(url=dest, status_code=status.HTTP_303_SEE_OTHER)


def _render_new_title_form(
    request: Request,
    user: UserPublic | None,
    repo: MakuloreRepository,
    *,
    error: str = "",
    form_values: dict[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    catalog, folders = repo.get_navigation_data()
    ctx = _base_context(
        request,
        user,
        page_title="New Title - Makulore",
        catalog=catalog,
        folders=folders,
        extra={
            "title_obj": None,
            "error": error,
            "existing_folders": [f.path for f in folders if f.path],
            "form_values": form_values or {},
        },
    )
    return templates.TemplateResponse(request, "title_form.html", ctx, status_code=status_code)


@router.get("/manage/titles/new", response_class=HTMLResponse)
def new_title_form(
    request: Request,
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    if (redir := _require_web_author_page(request, user)) is not None:
        return redir
    return _render_new_title_form(request, user, repo)


@router.post("/manage/titles/new")
def create_title_submit(
    request: Request,
    name: str = Form(...),
    folder_path: str = Form(default=""),
    slug: str = Form(default=""),
    description: str = Form(default=""),
    system_prompt: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> Response:
    actor = _require_web_author(request, user)
    try:
        created = repo.create_title(
            TitleCreate(
                name=name,
                folder_path=folder_path,
                slug=slug,
                description=description,
                system_prompt=system_prompt,
            ),
            actor=_actor_label(actor),
            require_existing_folder=(actor.role != "admin"),
        )
    except (ValidationError, PydanticValidationError, ConflictError) as exc:
        return _render_new_title_form(
            request,
            user,
            repo,
            error=str(exc),
            form_values={
                "name": name,
                "folder_path": folder_path,
                "slug": slug,
                "description": description,
                "system_prompt": system_prompt,
            },
            status_code=400,
        )

    sync.write_title(created)
    return RedirectResponse(url=f"/kb/{created.full_path}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/manage/titles/{title_id}/edit", response_class=HTMLResponse)
def edit_title_form(
    request: Request,
    title_id: str,
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    if (redir := _require_web_admin_page(request, user)) is not None:
        return redir
    try:
        detail = repo.get_title_by_ref(title_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ctx = _base_context(
        request,
        user,
        active_path=detail.full_path,
        page_title=f"Edit {detail.name} - Makulore",
        extra={"title_obj": detail, "error": ""},
    )
    return templates.TemplateResponse(request, "title_form.html", ctx)


@router.post("/manage/titles/{title_id}/edit")
def edit_title_submit(
    request: Request,
    title_id: str,
    name: str = Form(...),
    folder_path: str = Form(default=""),
    slug: str = Form(default=""),
    description: str = Form(default=""),
    system_prompt: str = Form(default=""),
    status_val: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> Response:
    actor = _require_web_admin(request, user)
    parsed_status: TitleStatus | None = (
        status_val  # type: ignore[assignment]
        if status_val in {"active", "archived"}
        else None
    )
    try:
        updated, old_relpath = repo.update_title(
            title_id,
            TitleUpdate(
                name=name,
                folder_path=folder_path,
                slug=(slug.strip() or name),
                description=description,
                system_prompt=system_prompt,
                status=parsed_status,
            ),
            actor=_actor_label(actor),
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValidationError, PydanticValidationError, ConflictError) as exc:
        try:
            detail = repo.get_title_by_ref(title_id)
        except NotFoundError as nf_exc:
            raise HTTPException(status_code=404, detail=str(nf_exc)) from nf_exc
        ctx = _base_context(
            request,
            user,
            page_title=f"Edit {detail.name} - Makulore",
            extra={"title_obj": detail, "error": str(exc)},
        )
        return templates.TemplateResponse(request, "title_form.html", ctx, status_code=400)

    sync.apply_title_update(updated, old_relpath=old_relpath, repo=repo)
    return RedirectResponse(url=f"/kb/{updated.full_path}", status_code=status.HTTP_303_SEE_OTHER)


def _set_title_status_submit(
    request: Request,
    title_id: str,
    new_status: TitleStatus,
    return_to: str,
    user: UserPublic | None,
    repo: MakuloreRepository,
    sync: MarkdownSyncManager,
) -> RedirectResponse:
    actor = _require_web_admin(request, user)
    try:
        updated, old_relpath = repo.update_title(
            title_id,
            TitleUpdate(status=new_status),
            actor=_actor_label(actor),
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    sync.apply_title_update(updated, old_relpath=old_relpath, repo=repo)
    verb = "Archived" if new_status == "archived" else "Restored"
    return _redirect(return_to, "/manage/titles", msg=f"{verb} {updated.full_path}")


@router.post("/manage/titles/{title_id}/archive")
def archive_title_submit(
    request: Request,
    title_id: str,
    return_to: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> RedirectResponse:
    return _set_title_status_submit(request, title_id, "archived", return_to, user, repo, sync)


@router.post("/manage/titles/{title_id}/restore")
def restore_title_submit(
    request: Request,
    title_id: str,
    return_to: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> RedirectResponse:
    return _set_title_status_submit(request, title_id, "active", return_to, user, repo, sync)


@router.post("/manage/titles/{title_id}/delete")
def delete_title_submit(
    request: Request,
    title_id: str,
    return_to: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> RedirectResponse:
    _require_web_admin(request, user)
    target = _safe_return_to(return_to, "/manage/titles")
    ref_titles: set[str] = set()
    try:
        ref_titles = repo.list_referencing_title_ids([title_id])
        relpath = repo.delete_title(title_id)
    except NotFoundError:
        relpath = ""
    except ValidationError as exc:
        return _redirect(target, "/manage/titles", error=str(exc))
    if relpath:
        sync.delete_title_file(relpath)
        if ref_titles:
            sync.sync_titles(repo, ref_titles)
    deleted_kb_path = f"/kb/{relpath[:-3]}" if relpath.endswith(".md") else ""
    target_path = urlsplit(target).path.rstrip("/")
    if deleted_kb_path and target_path == deleted_kb_path.rstrip("/"):
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    if target_path == f"/manage/titles/{title_id}" or target_path.startswith(
        f"/manage/titles/{title_id}/"
    ):
        return _redirect("/manage/titles", "/manage/titles", msg="Title deleted")
    dest = (
        _redirect_with_param(target, "msg", "Title deleted")
        if not return_to
        else _strip_flash_params(target)
    )
    return RedirectResponse(url=dest, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/manage/folders", response_class=HTMLResponse)
def manage_folders_page(
    request: Request,
    q: str = Query(default=""),
    msg: str = Query(default=""),
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    redir = _require_web_read(request, user)
    if redir is not None:
        return redir
    all_folders = repo.list_folders()
    folders = all_folders
    needle = q.strip().lower()
    if needle:
        folders = [
            f
            for f in folders
            if needle in (f.path or "(root)").lower()
        ]
    ctx = _base_context(
        request,
        user,
        page_title="Manage Folders - Makulore",
        folders=all_folders,
        extra={"folders": folders, "filter_q": q.strip(), "msg": msg, "error": error},
    )
    return templates.TemplateResponse(request, "manage_folders.html", ctx)


@router.get("/manage/folders/new", response_class=HTMLResponse)
def new_folder_form(
    request: Request,
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
) -> Response:
    if (redir := _require_web_admin_page(request, user)) is not None:
        return redir
    ctx = _base_context(
        request,
        user,
        page_title="Configure Folder - Makulore",
        extra={"folder_obj": None, "error": error},
    )
    return templates.TemplateResponse(request, "folder_form.html", ctx)


@router.get("/manage/folders/edit", response_class=HTMLResponse)
def edit_folder_form(
    request: Request,
    path: str = Query(default=""),
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    if (redir := _require_web_admin_page(request, user)) is not None:
        return redir
    try:
        folder_obj = repo.get_folder(path)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ctx = _base_context(
        request,
        user,
        page_title=f"Edit Folder: {folder_obj.path or '(root)'} - Makulore",
        extra={"folder_obj": folder_obj, "error": error},
    )
    return templates.TemplateResponse(request, "folder_form.html", ctx)


@router.post("/manage/folders/quick")
def quick_create_folder_submit(
    request: Request,
    name: str = Form(...),
    parent_path: str = Form(default=""),
    return_to: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> RedirectResponse:
    _require_web_admin(request, user)
    target = _safe_return_to(return_to, "/manage/folders")
    clean_name = name.strip().strip("/\\")
    if not clean_name:
        return RedirectResponse(
            url=_redirect_with_param(target, "error", "Folder name cannot be empty"),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    clean_parent = parent_path.strip().strip("/\\")
    target_path = f"{clean_parent}/{clean_name}" if clean_parent else clean_name
    try:
        try:
            repo.get_folder(target_path)
        except NotFoundError:
            pass
        else:
            return RedirectResponse(
                url=_redirect_with_param(target, "error", f"Folder {target_path!r} already exists"),
                status_code=status.HTTP_303_SEE_OTHER,
            )
        saved = repo.upsert_folder(FolderUpsert(path=target_path))
    except ValidationError as exc:
        return RedirectResponse(
            url=_redirect_with_param(target, "error", str(exc)),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    dest = (
        _redirect_with_param(target, "msg", f"Created folder {saved.path}")
        if not return_to
        else _strip_flash_params(target)
    )
    return RedirectResponse(url=dest, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/manage/folders/save")
def save_folder_submit(
    request: Request,
    path: str = Form(default=""),
    original_path: str = Form(default=""),
    is_create: str = Form(default=""),
    description: str = Form(default=""),
    system_prompt: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> RedirectResponse:
    actor = _require_web_admin(request, user)
    if original_path.strip():
        try:
            saved, moved_titles = repo.rename_folder(
                original_path,
                path,
                description=description,
                system_prompt=system_prompt,
                actor=_actor_label(actor),
            )
        except (ValidationError, NotFoundError, ConflictError) as exc:
            return _redirect(
                f"/manage/folders/edit?path={quote(original_path)}",
                error=str(exc),
            )
        sync.sync_moved_titles(repo, moved_titles)
        orig_clean = original_path.strip().strip("/")
        msg_text = (
            f"Moved folder {orig_clean} to {saved.path}"
            if saved.path != orig_clean
            else f"Saved folder {saved.path}"
        )
        return _redirect("/manage/folders", msg=msg_text)

    if is_create == "1" and not original_path.strip():
        try:
            existing_folder = repo.get_folder(path)
        except NotFoundError:
            existing_folder = None
        except ValidationError as exc:
            return _redirect("/manage/folders/new", error=str(exc))
        if existing_folder is not None and (
            existing_folder.updated_at or existing_folder.path == ""
        ):
            label = existing_folder.path or "(root)"
            return _redirect(
                "/manage/folders/new",
                error=f"Folder {label!r} is already configured; edit it from Manage Folders instead.",
            )

    try:
        saved = repo.upsert_folder(
            FolderUpsert(path=path, description=description, system_prompt=system_prompt)
        )
    except ValidationError as exc:
        return _redirect("/manage/folders", error=str(exc))
    label = saved.path or "(root)"
    return _redirect("/manage/folders", msg=f"Saved folder {label}")


@router.post("/manage/folders/delete")
def delete_folder_submit(
    request: Request,
    path: str = Form(default=""),
    return_to: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> RedirectResponse:
    _require_web_admin(request, user)
    target = _safe_return_to(return_to, "/manage/folders")
    target_path = urlsplit(target).path.rstrip("/")
    if target_path == "/manage/folders/edit":
        target = "/manage/folders"
        return_to = ""
    try:
        repo.delete_empty_folder(path)
    except ValidationError as exc:
        return RedirectResponse(
            url=_redirect_with_param(target, "error", str(exc)),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    dest = (
        _redirect_with_param(target, "msg", f"Deleted folder {path}")
        if not return_to
        else _strip_flash_params(target)
    )
    return RedirectResponse(url=dest, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/manage/sources", response_class=HTMLResponse)
def manage_sources_page(
    request: Request,
    q: str = Query(default=""),
    msg: str = Query(default=""),
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    redir = _require_web_read(request, user)
    if redir is not None:
        return redir
    sources = repo.list_sources(include_content=False)
    needle = q.strip().lower()
    if needle:
        sources = [
            s
            for s in sources
            if needle in s.title.lower()
            or needle in (s.original_filename or "").lower()
            or needle in (s.canonical_url or "").lower()
            or needle in s.ingested_by.lower()
        ]
    ctx = _base_context(
        request,
        user,
        page_title="Manage Sources - Makulore",
        extra={"sources": sources, "filter_q": q.strip(), "msg": msg, "error": error},
    )
    return templates.TemplateResponse(request, "manage_sources.html", ctx)


@router.post("/manage/sources/{source_uuid}/edit")
def edit_source_submit(
    request: Request,
    source_uuid: str,
    title: str = Form(...),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> RedirectResponse:
    actor = _require_web_admin(request, user)
    try:
        updated, affected_titles = repo.rename_source(
            source_uuid, title, actor=_actor_label(actor)
        )
    except (ValidationError, NotFoundError) as exc:
        return _redirect("/manage/sources", error=str(exc))
    if affected_titles:
        sync.sync_titles(repo, affected_titles)
    return _redirect("/manage/sources", msg=f"Renamed source to {updated.title}")


@router.post("/manage/sources/{source_uuid}/delete")
def delete_source_submit(
    request: Request,
    source_uuid: str,
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    config: ServerConfig = Depends(get_config),
    sync: MarkdownSyncManager = Depends(get_sync),
) -> RedirectResponse:
    actor = _require_web_admin(request, user)
    try:
        affected_titles, stored_relpath = repo.delete_source(
            source_uuid, actor=_actor_label(actor)
        )
    except NotFoundError as exc:
        return _redirect("/manage/sources", error=str(exc))
    delete_stored_source_file(config, stored_relpath)
    if affected_titles:
        sync.sync_titles(repo, affected_titles)
    return _redirect("/manage/sources", msg="Deleted source and its records")


@router.get("/account", response_class=HTMLResponse)
def account_page(
    request: Request,
    msg: str = Query(default=""),
    error: str = Query(default=""),
    new_token_id: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    auth: AuthService = Depends(get_auth_service),
) -> Response:
    if user is None:
        return _login_redirect(request)
    is_trusted = is_trusted_user(user)
    tokens = [] if is_trusted else repo.list_tokens(user_id=user.id)
    new_token, clear_flash = _consume_flash_token(
        request, auth, expected_user_id=user.id, expected_token_id=new_token_id
    )
    ctx = _base_context(
        request,
        user,
        page_title="My Account - Makulore",
        extra={
            "is_trusted": is_trusted,
            "tokens": tokens,
            "msg": msg,
            "error": error,
            "new_token": new_token,
            "new_token_id": new_token_id,
        },
    )
    resp = templates.TemplateResponse(request, "account.html", ctx)
    resp.headers["Cache-Control"] = "no-store"
    if clear_flash:
        resp.delete_cookie(FLASH_TOKEN_COOKIE_NAME)
    return resp


@router.post("/account/profile")
def account_update_profile(
    request: Request,
    display_name: str = Form(...),
    email: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> RedirectResponse:
    actor = _require_web_user(request, user)
    if (blocked := _reject_if_trusted(actor, "Profile editing")) is not None:
        return blocked
    try:
        repo.update_user(actor.id, display_name=display_name, email=email)
    except (NotFoundError, ValidationError) as exc:
        return _redirect("/account", error=str(exc))
    return _redirect("/account", msg="Profile updated")


@router.post("/account/password")
def account_update_password(
    request: Request,
    current_password: str = Form(default=""),
    new_password: str = Form(...),
    confirm_password: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    auth: AuthService = Depends(get_auth_service),
) -> RedirectResponse:
    actor = _require_web_user(request, user)
    if (blocked := _reject_if_trusted(actor, "Password management")) is not None:
        return blocked
    if new_password != confirm_password:
        return _redirect("/account", error="New password and confirmation do not match")
    try:
        repo.update_user_password(
            actor.id,
            new_password,
            current_password=current_password,
            require_current=True,
        )
    except (NotFoundError, ValidationError) as exc:
        return _redirect("/account", error=str(exc))
    resp = _redirect("/account", msg="Password updated")
    _set_session_cookie(resp, request, auth, actor.id)
    return resp


@router.post("/account/tokens")
def account_create_token(
    request: Request,
    name: str = Form(default="cli-token"),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    auth: AuthService = Depends(get_auth_service),
) -> RedirectResponse:
    actor = _require_web_user(request, user)
    if (blocked := _reject_if_trusted(actor, "Tokens")) is not None:
        return blocked
    try:
        created = repo.create_api_token(user_id=actor.id, name=name)
    except (NotFoundError, ValidationError) as exc:
        return _redirect("/account", error=str(exc))
    resp = RedirectResponse(
        url=f"/account?new_token_id={quote(created.id, safe='')}#api-tokens",
        status_code=status.HTTP_303_SEE_OTHER,
    )
    _set_flash_token_cookie(
        resp, request, auth, created.token, user_id=actor.id, token_id=created.id
    )
    return resp


@router.post("/account/tokens/{token_id}/revoke")
def account_revoke_token(
    request: Request,
    token_id: str,
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> RedirectResponse:
    actor = _require_web_user(request, user)
    if (blocked := _reject_if_trusted(actor, "Tokens")) is not None:
        return blocked
    try:
        tok = repo.get_token(token_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if tok.user_id != actor.id and actor.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only revoke your own tokens",
        )
    repo.delete_token(token_id)
    return _redirect("/account", msg="Token revoked")


@router.get("/manage/users", response_class=HTMLResponse)
def manage_users_page(
    request: Request,
    q: str = Query(default=""),
    msg: str = Query(default=""),
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    if (redir := _require_web_admin_page(request, user)) is not None:
        return redir
    token_counts = repo.count_tokens_by_user()
    users = repo.list_users()
    needle = q.strip().lower()
    if needle:
        users = [
            u
            for u in users
            if needle in u.username.lower()
            or needle in u.display_name.lower()
            or needle in u.email.lower()
            or needle in u.role.lower()
        ]
    ctx = _base_context(
        request,
        user,
        page_title="Manage Users - Makulore",
        extra={
            "users": users,
            "filter_q": q.strip(),
            "token_counts": token_counts,
            "msg": msg,
            "error": error,
        },
    )
    return templates.TemplateResponse(request, "manage_users.html", ctx)


@router.get("/manage/users/new", response_class=HTMLResponse)
def new_user_form(
    request: Request,
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
) -> Response:
    if (redir := _require_web_admin_page(request, user)) is not None:
        return redir
    ctx = _base_context(
        request,
        user,
        page_title="New User - Makulore",
        extra={"target_user": None, "error": error},
    )
    return templates.TemplateResponse(request, "user_form.html", ctx)


@router.post("/manage/users/new")
def create_user_submit(
    request: Request,
    username: str = Form(...),
    display_name: str = Form(...),
    email: str = Form(default=""),
    role: str = Form(default="author"),
    password: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    _require_web_admin(request, user)
    try:
        created = repo.create_user(
            username=username,
            display_name=display_name,
            email=email,
            role=role,
            password=password,
        )
    except (ValidationError, ConflictError) as exc:
        ctx = _base_context(
            request,
            user,
            page_title="New User - Makulore",
            extra={
                "target_user": None,
                "error": str(exc),
            },
        )
        return templates.TemplateResponse(request, "user_form.html", ctx, status_code=400)
    return _redirect("/manage/users", msg=f"Created user {created.username}")


@router.get("/manage/users/{user_id}/edit", response_class=HTMLResponse)
def edit_user_form(
    request: Request,
    user_id: str,
    msg: str = Query(default=""),
    error: str = Query(default=""),
    new_token_id: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    auth: AuthService = Depends(get_auth_service),
) -> Response:
    if (redir := _require_web_admin_page(request, user)) is not None:
        return redir
    try:
        target_user = repo.get_user_by_id(user_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    new_token, clear_flash = _consume_flash_token(
        request, auth, expected_user_id=user_id, expected_token_id=new_token_id
    )
    ctx = _base_context(
        request,
        user,
        page_title=f"Edit {target_user.username} - Makulore",
        extra={
            "target_user": target_user,
            "user_tokens": repo.list_tokens(user_id=user_id),
            "msg": msg,
            "error": error,
            "new_token": new_token,
            "new_token_id": new_token_id,
        },
    )
    resp = templates.TemplateResponse(request, "user_form.html", ctx)
    resp.headers["Cache-Control"] = "no-store"
    if clear_flash:
        resp.delete_cookie(FLASH_TOKEN_COOKIE_NAME)
    return resp


@router.post("/manage/users/{user_id}/edit")
def edit_user_submit(
    request: Request,
    user_id: str,
    display_name: str = Form(...),
    email: str = Form(default=""),
    role: str = Form(default="author"),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> RedirectResponse:
    _require_web_admin(request, user)
    safe_uid = quote(user_id, safe="")
    try:
        updated = repo.update_user(
            user_id,
            display_name=display_name,
            email=email,
            role=role,
        )
    except (NotFoundError, ValidationError) as exc:
        return _redirect(f"/manage/users/{safe_uid}/edit", error=str(exc))
    return _redirect(
        f"/manage/users/{safe_uid}/edit",
        msg=f"Updated user {updated.username}",
    )


@router.post("/manage/users/{user_id}/password")
def admin_password_submit(
    request: Request,
    user_id: str,
    new_password: str = Form(...),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    auth: AuthService = Depends(get_auth_service),
) -> RedirectResponse:
    actor = _require_web_admin(request, user)
    safe_uid = quote(user_id, safe="")
    try:
        repo.update_user_password(user_id, new_password, require_current=False)
    except (NotFoundError, ValidationError) as exc:
        return _redirect(f"/manage/users/{safe_uid}/edit", error=str(exc))
    resp = _redirect(f"/manage/users/{safe_uid}/edit", msg="Password updated")
    if actor.id == user_id:
        _set_session_cookie(resp, request, auth, actor.id)
    return resp


@router.post("/manage/users/{user_id}/delete")
def delete_user_submit(
    request: Request,
    user_id: str,
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> RedirectResponse:
    _require_web_admin(request, user)
    try:
        repo.delete_user(user_id)
    except (NotFoundError, ValidationError) as exc:
        return _redirect("/manage/users", error=str(exc))
    return _redirect("/manage/users", msg="User deleted")


@router.post("/manage/users/{user_id}/tokens")
def create_token_submit(
    request: Request,
    user_id: str,
    name: str = Form(default="cli-token"),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    auth: AuthService = Depends(get_auth_service),
) -> RedirectResponse:
    _require_web_admin(request, user)
    safe_uid = quote(user_id, safe="")
    try:
        created = repo.create_api_token(user_id=user_id, name=name)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        return _redirect(f"/manage/users/{safe_uid}/edit", error=str(exc))
    resp = RedirectResponse(
        url=f"/manage/users/{safe_uid}/edit?new_token_id={quote(created.id, safe='')}#api-tokens",
        status_code=status.HTTP_303_SEE_OTHER,
    )
    _set_flash_token_cookie(
        resp, request, auth, created.token, user_id=user_id, token_id=created.id
    )
    return resp


@router.post("/manage/tokens/{token_id}/revoke")
def revoke_token_submit(
    request: Request,
    token_id: str,
    return_to: str = Form(default="/manage/users"),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> RedirectResponse:
    _require_web_admin(request, user)
    repo.delete_token(token_id)
    return _redirect(return_to, "/manage/users", msg="Token revoked")


# ------------------------------------------------------------------
# Admin Ask Trace Diagnostics (/manage/asks)
# ------------------------------------------------------------------


@router.get("/manage/asks", response_class=HTMLResponse)
def manage_asks_page(
    request: Request,
    q: str = Query(default=""),
    feedback: str = Query(default=""),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    msg: str = Query(default=""),
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    if (redir := _require_web_admin_page(request, user)) is not None:
        return redir
    fb_filter = feedback if feedback in {"good", "bad", "none"} else ""
    clean_q = q.strip()
    rows = repo.list_ask_traces(
        feedback=fb_filter or None,
        q=clean_q,
        limit=limit + 1,
        offset=offset,
    )
    has_more = len(rows) > limit
    traces = rows[:limit]
    prev_offset = max(0, offset - limit)
    next_offset = offset + limit
    ctx = _base_context(
        request,
        user,
        page_title="Ask Logs - Makulore",
        extra={
            "traces": traces,
            "filter_q": clean_q,
            "feedback_filter": fb_filter,
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
            "prev_offset": prev_offset,
            "next_offset": next_offset,
            "msg": msg,
            "error": error,
        },
    )
    return templates.TemplateResponse(request, "manage_asks.html", ctx)


@router.get("/manage/asks/{ask_id}", response_class=HTMLResponse)
def ask_trace_detail_page(
    request: Request,
    ask_id: str,
    msg: str = Query(default=""),
    error: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> Response:
    if (redir := _require_web_admin_page(request, user)) is not None:
        return redir
    try:
        trace = repo.get_ask_trace(ask_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    answer_html = (
        render_markdown_to_html(trace.answer_md, strip_yaml_frontmatter=False)
        if trace.answer_md.strip()
        else ""
    )
    ctx = _base_context(
        request,
        user,
        page_title="Ask Trace - Makulore",
        extra={
            "trace": trace,
            "answer_html": answer_html,
            "msg": msg,
            "error": error,
        },
    )
    return templates.TemplateResponse(request, "ask_detail.html", ctx)


@router.post("/manage/asks/{ask_id}/feedback")
def update_ask_feedback_submit(
    request: Request,
    ask_id: str,
    feedback: str = Form(...),
    feedback_note: str = Form(default=""),
    return_to: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> RedirectResponse:
    actor = _require_web_admin(request, user)
    default_target = f"/manage/asks/{quote(ask_id, safe='')}"
    if feedback not in {"none", "good", "bad"}:
        return _redirect(return_to, default_target, error="Invalid feedback value")
    typed_fb: AskFeedback = feedback  # type: ignore[assignment]
    try:
        repo.update_ask_trace(
            ask_id,
            AskTraceUpdate(feedback=typed_fb, feedback_note=feedback_note),
            actor=_actor_label(actor),
            is_admin=True,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _redirect(return_to, default_target, msg="Feedback updated")


@router.post("/manage/asks/{ask_id}/delete")
def delete_ask_trace_submit(
    request: Request,
    ask_id: str,
    return_to: str = Form(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
) -> RedirectResponse:
    _require_web_admin(request, user)
    try:
        repo.delete_ask_trace(ask_id)
    except NotFoundError:
        pass
    safe_target = _safe_return_to(return_to, "/manage/asks")
    target_path = urlsplit(safe_target).path.rstrip("/")
    if target_path == f"/manage/asks/{ask_id}":
        safe_target = "/manage/asks"
    return _redirect(safe_target, "/manage/asks", msg="Ask trace deleted")


def _parse_num_override(
    raw: str,
    *,
    default: int | float,
    min_val: int | float,
    max_val: int | float,
    label: str,
    as_int: bool,
) -> int | float:
    cleaned = raw.strip()
    if not cleaned:
        return default
    try:
        val: int | float = int(cleaned) if as_int else float(cleaned)
    except ValueError as exc:
        kind = "an integer" if as_int else "a number"
        raise ValidationError(f"{label} must be {kind}") from exc
    if not as_int and not math.isfinite(float(val)):
        raise ValidationError(f"{label} must be a finite number")
    if not min_val <= val <= max_val:
        raise ValidationError(f"{label} must be between {min_val} and {max_val}")
    return val


def _parse_int_override(
    raw: str, *, default: int, min_val: int, max_val: int, label: str
) -> int:
    return int(
        _parse_num_override(
            raw,
            default=default,
            min_val=min_val,
            max_val=max_val,
            label=label,
            as_int=True,
        )
    )


def _parse_float_override(
    raw: str, *, default: float, min_val: float, max_val: float, label: str
) -> float:
    return float(
        _parse_num_override(
            raw,
            default=default,
            min_val=min_val,
            max_val=max_val,
            label=label,
            as_int=False,
        )
    )


@router.get("/manage/lint", response_class=HTMLResponse)
def manage_lint_page(
    request: Request,
    folder: str = Query(default=""),
    title: str = Query(default=""),
    severity: str = Query(default=""),
    check: str = Query(default=""),
    bloated_heading: str = Query(default=""),
    bloated_title: str = Query(default=""),
    stale_days: str = Query(default=""),
    duplicate_similarity: str = Query(default=""),
    user: UserPublic | None = Depends(get_current_user_optional),
    repo: MakuloreRepository = Depends(get_repo),
    config: ServerConfig = Depends(get_config),
) -> Response:
    if (redir := _require_web_author_page(request, user)) is not None:
        return redir

    catalog, folders = repo.get_navigation_data()
    error_msg = ""
    report: LintReport | None = None
    clean_sev = severity.strip() if severity.strip() in {"warning", "info"} else ""
    try:
        bh_val = _parse_int_override(
            bloated_heading,
            default=config.lint_bloated_heading,
            min_val=2,
            max_val=500,
            label="Bloated heading threshold",
        )
        bt_val = _parse_int_override(
            bloated_title,
            default=config.lint_bloated_title,
            min_val=2,
            max_val=2000,
            label="Bloated title threshold",
        )
        sd_val = _parse_int_override(
            stale_days,
            default=config.lint_stale_days,
            min_val=1,
            max_val=3650,
            label="Stale days threshold",
        )
        ds_val = _parse_float_override(
            duplicate_similarity,
            default=config.lint_duplicate_similarity,
            min_val=0.2,
            max_val=1.0,
            label="Duplicate similarity threshold",
        )
        report = repo.lint_kb(
            folder_path=folder or None,
            title_ref=title or None,
            severity=clean_sev or None,  # type: ignore[arg-type]
            checks=[check] if check.strip() else None,
            include_ask_gaps=(user is not None and user.role == "admin"),
            bloated_heading=bh_val,
            bloated_title=bt_val,
            stale_days=sd_val,
            duplicate_similarity=ds_val,
        )
    except (NotFoundError, ValidationError) as exc:
        error_msg = str(exc)

    displayed_issues = report.issues if report is not None else []
    available_checks = [
        c
        for c in ALL_LINT_CHECKS
        if c != "ask_knowledge_gap" or (user is not None and user.role == "admin")
    ]
    ctx = _base_context(
        request,
        user,
        page_title="Knowledge Base Lint - Makulore",
        catalog=catalog,
        folders=folders,
        extra={
            "report": report,
            "displayed_issues": displayed_issues,
            "folder_options": [f.path for f in folders if f.path],
            "available_checks": available_checks,
            "filter_folder": folder.strip(),
            "filter_title": title.strip(),
            "filter_severity": clean_sev,
            "filter_check": check.strip(),
            "bloated_heading_val": bloated_heading.strip(),
            "bloated_title_val": bloated_title.strip(),
            "stale_days_val": stale_days.strip(),
            "duplicate_similarity_val": duplicate_similarity.strip(),
            "default_thresholds": LintThresholds(
                bloated_heading=config.lint_bloated_heading,
                bloated_title=config.lint_bloated_title,
                stale_days=config.lint_stale_days,
                duplicate_similarity=config.lint_duplicate_similarity,
            ),
            "error": error_msg,
        },
    )
    return templates.TemplateResponse(request, "manage_lint.html", ctx)
