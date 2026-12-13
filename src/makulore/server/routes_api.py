"""REST API routes (/api/v1) for Makulore."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse

from makulore.config import ServerConfig
from makulore.db.repository import MakuloreRepository
from makulore.markdown_sync.renderer import MarkdownSyncManager
from makulore.models import (
    AskFeedback,
    AskPrepareRequest,
    AskPrepareResponse,
    AskRetrieveRequest,
    AskRetrieveResponse,
    AskTraceDetail,
    AskTraceSummary,
    AskTraceUpdate,
    CommitRequest,
    CommitResponse,
    CurationEvent,
    FolderDetail,
    FolderRenameRequest,
    FolderUpsert,
    HeadingCatalogResponse,
    HeadingContextRequest,
    HeadingMoveRequest,
    HeadingReorderRequest,
    IngestionPlan,
    LintReport,
    LintSeverity,
    PasswordUpdate,
    RecordUpdate,
    RecordWithTitle,
    SearchHit,
    SourceCheckResponse,
    SourceDetail,
    SourceSummary,
    SourceUpdate,
    SourceUrlCreate,
    TitleCatalogItem,
    TitleCreate,
    TitleDetail,
    TitleExtractionContext,
    TitleUpdate,
    TokenCreate,
    TokenCreatedResponse,
    TokenInfo,
    UserCreate,
    UserPublic,
    UserUpdate,
    ValidationReport,
)
from makulore.parsers._utils import sanitize_filename
from makulore.server.auth import (
    get_current_user_optional,
    is_trusted_user,
    require_admin,
    require_author,
    require_read_user,
    require_user,
)
from makulore.server.deps import get_config, get_repo, get_sync

router = APIRouter(prefix="/api/v1", tags=["api"])


MAX_UPLOAD_BYTES = 100 * 1024 * 1024
UPLOAD_CHUNK_SIZE = 64 * 1024


def _actor_label(user: UserPublic) -> str:
    return user.username


def _require_author_for_inactive(user: UserPublic | None, include_inactive: bool) -> None:
    if include_inactive and (user is None or user.role not in {"author", "admin"}):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Author or admin role required to view inactive or superseded records",
        )


def _raise_upload_too_large() -> None:
    raise HTTPException(
        status_code=413,
        detail=f"Upload exceeds maximum allowed size of {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB",
    )


def _raise_duplicate_source_conflict(
    existing: SourceSummary, conflict_message: str
) -> None:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "message": conflict_message,
            "existing_source_uuid": existing.uuid,
            "existing_title": existing.title,
            "record_count": existing.record_count,
        },
    )


def _resolve_duplicate_source(
    repo: MakuloreRepository,
    existing: SourceSummary,
    *,
    force: bool,
    conflict_message: str,
    title: str,
    metadata: dict[str, Any],
    parsed_markdown: str,
    source_type: str | None = None,
    original_filename: str | None = None,
    stored_relpath: str | None = None,
    sha256: str | None = None,
    mime_type: str | None = None,
    size_bytes: int | None = None,
) -> tuple[SourceSummary, str | None, set[str]]:
    if not force:
        _raise_duplicate_source_conflict(existing, conflict_message)
    return repo.update_source_content(
        existing.uuid,
        source_type=source_type,
        title=title or existing.title,
        metadata=metadata if metadata else None,
        parsed_markdown=parsed_markdown if parsed_markdown else None,
        original_filename=original_filename,
        stored_relpath=stored_relpath,
        sha256=sha256,
        mime_type=mime_type,
        size_bytes=size_bytes,
    )


@router.get("/health")
def health(
    config: ServerConfig = Depends(get_config),
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic | None = Depends(get_current_user_optional),
) -> dict[str, Any]:
    if user is None and not config.allow_anon_read:
        return {"status": "ok"}
    return {
        "status": "ok",
        "auth_mode": config.auth_mode,
        "stats": repo.get_stats(),
    }


def _ensure_persisted_user(user: UserPublic) -> None:
    if is_trusted_user(user):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Self-service account updates are not used in trusted auth mode",
        )


def _ensure_self_or_admin(actor: UserPublic, target_user_id: str) -> None:
    if actor.role != "admin" and actor.id != target_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only manage your own account",
        )


def _apply_user_update(
    repo: MakuloreRepository,
    actor: UserPublic,
    target_user_id: str,
    payload: UserUpdate,
) -> UserPublic:
    if payload.role is not None and actor.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins can change user roles",
        )
    return repo.update_user(
        target_user_id,
        display_name=payload.display_name,
        email=payload.email,
        role=payload.role,
    )


@router.get("/me", response_model=UserPublic)
def get_me(user: UserPublic = Depends(require_user)) -> UserPublic:
    return user


@router.patch("/me", response_model=UserPublic)
def update_me(
    payload: UserUpdate,
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic = Depends(require_user),
) -> UserPublic:
    _ensure_persisted_user(user)
    return _apply_user_update(repo, user, user.id, payload)


@router.put("/me/password")
def update_my_password(
    payload: PasswordUpdate,
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic = Depends(require_user),
) -> dict[str, str]:
    _ensure_persisted_user(user)
    repo.update_user_password(
        user.id,
        payload.new_password,
        current_password=payload.current_password,
        require_current=True,
    )
    return {"status": "password_updated"}


@router.get("/me/tokens", response_model=list[TokenInfo])
def list_my_tokens(
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic = Depends(require_user),
) -> list[TokenInfo]:
    _ensure_persisted_user(user)
    return repo.list_tokens(user_id=user.id)


@router.post("/me/tokens", response_model=TokenCreatedResponse, status_code=status.HTTP_201_CREATED)
def create_my_token(
    payload: TokenCreate,
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic = Depends(require_user),
) -> TokenCreatedResponse:
    _ensure_persisted_user(user)
    return repo.create_api_token(user_id=user.id, name=payload.name)


@router.delete("/me/tokens/{token_id}")
def revoke_my_token(
    token_id: str,
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic = Depends(require_user),
) -> dict[str, Any]:
    _ensure_persisted_user(user)
    tok = repo.get_token(token_id)
    if tok.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only revoke your own tokens",
        )
    repo.delete_token(token_id)
    return {"revoked": token_id}


# ------------------------------------------------------------------
# Folders (Shared Prompts & Descriptions)
# ------------------------------------------------------------------


@router.get("/folders", response_model=list[FolderDetail])
def list_folders(
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic | None = Depends(require_read_user),
) -> list[FolderDetail]:
    return repo.list_folders()


@router.put("/folders", response_model=FolderDetail)
def upsert_folder(
    payload: FolderUpsert,
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_admin),
) -> FolderDetail:
    return repo.upsert_folder(payload)


@router.post("/folders/rename", response_model=FolderDetail)
def rename_folder(
    payload: FolderRenameRequest,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_admin),
) -> FolderDetail:
    renamed, moved_titles = repo.rename_folder(
        payload.old_path,
        payload.new_path,
        description=payload.description,
        system_prompt=payload.system_prompt,
        actor=_actor_label(user),
    )
    sync.sync_moved_titles(repo, moved_titles)
    return renamed


@router.get("/folders/root", response_model=FolderDetail)
def get_root_folder(
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic | None = Depends(require_read_user),
) -> FolderDetail:
    return repo.get_folder("")


@router.delete("/folders/root")
def delete_root_folder(
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_admin),
) -> dict[str, Any]:
    deleted = repo.delete_folder_metadata("")
    return {"deleted": "", "existed": deleted}


@router.get("/folders/{folder_path:path}", response_model=FolderDetail)
def get_folder(
    folder_path: str,
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic | None = Depends(require_read_user),
) -> FolderDetail:
    return repo.get_folder(folder_path)


@router.delete("/folders/{folder_path:path}")
def delete_folder(
    folder_path: str,
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_admin),
) -> dict[str, Any]:
    deleted = repo.delete_folder_metadata(folder_path)
    return {"deleted": folder_path.strip("/"), "existed": deleted}


# ------------------------------------------------------------------
# Titles
# ------------------------------------------------------------------


@router.get("/titles")
def list_titles(
    tree: bool = Query(default=False),
    include_archived: bool = Query(default=False),
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic | None = Depends(require_read_user),
) -> list[TitleCatalogItem] | dict[str, Any]:
    catalog = repo.list_titles_catalog(include_archived=include_archived)
    if tree:
        active_catalog = [t for t in catalog if t.status == "active"]
        return {
            "titles": [t.model_dump() for t in catalog],
            "tree": [n.model_dump() for n in repo.build_folder_tree(catalog=active_catalog)],
        }
    return catalog


@router.post("/titles", response_model=TitleDetail, status_code=status.HTTP_201_CREATED)
def create_title(
    payload: TitleCreate,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_author),
) -> TitleDetail:
    created = repo.create_title(
        payload,
        actor=_actor_label(user),
        require_existing_folder=(user.role != "admin"),
    )
    sync.write_title(created)
    return created


@router.get("/catalog/headings", response_model=HeadingCatalogResponse)
def get_heading_catalog_endpoint(
    include_empty_titles: bool = Query(default=True),
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic | None = Depends(require_read_user),
) -> HeadingCatalogResponse:
    return repo.get_heading_catalog(include_empty_titles=include_empty_titles)


@router.post("/headings/context", response_model=list[TitleExtractionContext])
def get_headings_context_endpoint(
    payload: HeadingContextRequest,
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic | None = Depends(require_read_user),
) -> list[TitleExtractionContext]:
    _require_author_for_inactive(user, payload.include_inactive)
    return repo.get_headings_context(payload)


@router.get("/titles/batch", response_model=list[TitleDetail])
def get_titles_batch(
    refs: str = Query(..., description="Comma-separated title IDs or folder/slug paths"),
    include_inactive: bool = Query(default=False),
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic | None = Depends(require_read_user),
) -> list[TitleDetail]:
    _require_author_for_inactive(user, include_inactive)
    ref_list = [r.strip() for r in refs.split(",") if r.strip()]
    if not ref_list:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="refs parameter cannot be empty",
        )
    return repo.get_titles_batch(ref_list, include_inactive=include_inactive)


@router.put("/titles/{title_id:path}/headings/reorder")
def reorder_title_headings(
    title_id: str,
    payload: HeadingReorderRequest,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_author),
) -> dict[str, Any]:
    resolved_id = repo.reorder_headings(
        title_id,
        payload.parent_heading_id,
        payload.heading_ids,
        actor=_actor_label(user),
    )
    sync.sync_titles(repo, {resolved_id})
    return {
        "title_id": resolved_id,
        "parent_heading_id": payload.parent_heading_id,
        "heading_ids": payload.heading_ids,
    }


@router.put("/titles/{title_id:path}/headings/move")
def move_title_heading(
    title_id: str,
    payload: HeadingMoveRequest,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_author),
) -> dict[str, Any]:
    resolved_id = repo.move_heading(
        title_id,
        payload.heading_id,
        payload.new_parent_heading_id,
        payload.position,
        before_heading_id=payload.before_heading_id,
        after_heading_id=payload.after_heading_id,
        actor=_actor_label(user),
    )
    sync.sync_titles(repo, {resolved_id})
    return {
        "title_id": resolved_id,
        "heading_id": payload.heading_id,
        "new_parent_heading_id": payload.new_parent_heading_id,
        "position": payload.position,
        "before_heading_id": payload.before_heading_id,
        "after_heading_id": payload.after_heading_id,
    }


@router.get("/history/titles/{title_ref:path}", response_model=list[CurationEvent])
def get_title_history(
    title_ref: str,
    limit: int = Query(default=200, ge=1, le=500),
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_author),
) -> list[CurationEvent]:
    return repo.list_curation_events(title_id=title_ref, limit=limit)


@router.patch("/titles/{title_ref:path}", response_model=TitleDetail)
def update_title(
    title_ref: str,
    payload: TitleUpdate,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_admin),
) -> TitleDetail:
    updated, old_relpath = repo.update_title(title_ref, payload, actor=_actor_label(user))
    sync.apply_title_update(updated, old_relpath=old_relpath, repo=repo)
    return updated


@router.delete("/titles/{title_ref:path}")
def delete_title(
    title_ref: str,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    _: UserPublic = Depends(require_admin),
) -> dict[str, str]:
    ref_titles = repo.list_referencing_title_ids([title_ref])
    relpath = repo.delete_title(title_ref)
    sync.delete_title_file(relpath)
    if ref_titles:
        sync.sync_titles(repo, ref_titles)
    return {"deleted": title_ref, "markdown_removed": relpath}


@router.get("/titles/{title_ref:path}", response_model=TitleDetail)
def get_title(
    title_ref: str,
    include_inactive: bool = Query(default=False),
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic | None = Depends(require_read_user),
) -> TitleDetail:
    _require_author_for_inactive(user, include_inactive)
    return repo.get_title_by_ref(title_ref, include_inactive=include_inactive)


# ------------------------------------------------------------------
# Sources
# ------------------------------------------------------------------


@router.get("/sources/check", response_model=SourceCheckResponse)
def check_source(
    sha256: str | None = Query(default=None),
    url: str | None = Query(default=None),
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic | None = Depends(require_read_user),
) -> SourceCheckResponse:
    found: SourceSummary | None = None
    if sha256:
        found = repo.find_source_by_sha256(sha256.strip())
    if found is None and url:
        found = repo.find_source_by_url(url.strip())
    return SourceCheckResponse(exists=found is not None, source=found)


@router.post("/sources/upload", response_model=SourceSummary, status_code=status.HTTP_201_CREATED)
def upload_source(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(default=""),
    metadata_json: str = Form(default="{}"),
    parsed_markdown: str = Form(default=""),
    canonical_url: str | None = Form(default=None),
    parent_source_uuid: str | None = Form(default=None),
    force: bool = Form(default=False),
    repo: MakuloreRepository = Depends(get_repo),
    config: ServerConfig = Depends(get_config),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_author),
) -> SourceSummary:
    raw_len = request.headers.get("content-length")
    if raw_len:
        try:
            if int(raw_len) > MAX_UPLOAD_BYTES + (1024 * 1024):
                _raise_upload_too_large()
        except ValueError:
            pass

    if len(metadata_json.encode("utf-8")) > 1_048_576:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="metadata_json exceeds maximum allowed size of 1 MiB",
        )
    if len(parsed_markdown.encode("utf-8")) > 20 * 1024 * 1024:
        _raise_upload_too_large()

    cleaned_canonical = (canonical_url or "").strip() or None
    try:
        metadata = json.loads(metadata_json) if metadata_json.strip() else {}
        if not isinstance(metadata, dict):
            raise ValueError("metadata_json must be a JSON object")
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid metadata_json: {exc}",
        ) from exc

    config.uploads_dir.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    total_size = 0
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=str(config.uploads_dir), prefix=".upload_", delete=False
        ) as tmp:
            tmp_path = tmp.name
            while chunk := file.file.read(UPLOAD_CHUNK_SIZE):
                total_size += len(chunk)
                if total_size > MAX_UPLOAD_BYTES:
                    _raise_upload_too_large()
                hasher.update(chunk)
                tmp.write(chunk)

        digest = hasher.hexdigest()
        orig_name = file.filename or "upload.bin"
        safe_name = sanitize_filename(orig_name)
        guessed_mime = (
            file.content_type or mimetypes.guess_type(orig_name)[0] or "application/octet-stream"
        )

        existing = repo.find_source_by_sha256(digest)
        conflict_msg = "Duplicate file already exists with identical SHA-256"
        if existing is None and cleaned_canonical:
            existing = repo.find_source_by_url(cleaned_canonical)
            conflict_msg = "Duplicate email/source already exists with identical canonical ID"

        if existing is not None:
            if not force:
                _raise_duplicate_source_conflict(existing, conflict_msg)
            relpath = f"{existing.uuid}/{safe_name}"
            dest = (config.uploads_dir / existing.uuid / safe_name).resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            staged_path: Path | None = dest.parent / f".staging_{uuid.uuid4().hex}"
            assert staged_path is not None
            shutil.move(tmp_path, str(staged_path))
            tmp_path = None
            try:
                updated, old_relpath, affected_titles = _resolve_duplicate_source(
                    repo,
                    existing,
                    force=True,
                    conflict_message=conflict_msg,
                    source_type="file",
                    title=title,
                    metadata=metadata,
                    parsed_markdown=parsed_markdown,
                    original_filename=orig_name,
                    stored_relpath=relpath,
                    sha256=digest,
                    mime_type=guessed_mime,
                    size_bytes=total_size,
                )
                os.replace(staged_path, dest)
                staged_path = None
            finally:
                if staged_path is not None:
                    try:
                        staged_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            if old_relpath and old_relpath != relpath:
                delete_stored_source_file(config, old_relpath)
            if affected_titles:
                sync.sync_titles(repo, affected_titles)
            return updated

        source_uuid = str(uuid.uuid4())
        relpath = f"{source_uuid}/{safe_name}"
        dest = (config.uploads_dir / source_uuid / safe_name).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(tmp_path, str(dest))
        tmp_path = None

        try:
            return repo.create_source(
                source_uuid=source_uuid,
                source_type="file",
                title=title.strip() or orig_name,
                original_filename=orig_name,
                stored_relpath=relpath,
                canonical_url=cleaned_canonical,
                sha256=digest,
                mime_type=guessed_mime,
                size_bytes=total_size,
                parent_source_uuid=parent_source_uuid or None,
                metadata=metadata,
                parsed_markdown=parsed_markdown,
                ingested_by=_actor_label(user),
            )
        except Exception:
            try:
                dest.unlink(missing_ok=True)
                dest.parent.rmdir()
            except OSError:
                pass
            raise
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


@router.post("/sources/url", response_model=SourceSummary, status_code=status.HTTP_201_CREATED)
def register_url_source(
    payload: SourceUrlCreate,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_author),
) -> SourceSummary:
    canonical = payload.canonical_url.strip()

    existing = repo.find_source_by_url(canonical)
    if existing is not None:
        updated, _, affected_titles = _resolve_duplicate_source(
            repo,
            existing,
            force=payload.force,
            conflict_message="Duplicate URL source already exists",
            title=payload.title,
            metadata=payload.metadata,
            parsed_markdown=payload.parsed_markdown,
        )
        if affected_titles:
            sync.sync_titles(repo, affected_titles)
        return updated

    return repo.create_source(
        source_type="url",
        title=payload.title.strip() or canonical,
        canonical_url=canonical,
        mime_type="text/html",
        parent_source_uuid=payload.parent_source_uuid,
        metadata=payload.metadata,
        parsed_markdown=payload.parsed_markdown,
        ingested_by=_actor_label(user),
    )


def delete_stored_source_file(config: ServerConfig, stored_relpath: str | None) -> None:
    """Safely unlink an uploaded local source file and its empty UUID directory."""
    if not stored_relpath:
        return
    uploads_root = config.uploads_dir.resolve()
    target = (uploads_root / stored_relpath).resolve()
    if target == uploads_root:
        return
    try:
        target.relative_to(uploads_root)
    except ValueError:
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        return
    if target.parent != uploads_root:
        try:
            target.parent.rmdir()
        except OSError:
            pass


@router.get("/sources", response_model=list[SourceSummary])
def list_sources(
    limit: int = Query(default=200, ge=1, le=1000),
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic | None = Depends(require_read_user),
) -> list[SourceSummary]:
    return repo.list_sources(limit=limit, include_content=False)


@router.get("/sources/{source_uuid}", response_model=SourceDetail)
def get_source(
    source_uuid: str,
    include_inactive: bool = Query(default=False),
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic | None = Depends(require_read_user),
) -> SourceDetail:
    _require_author_for_inactive(user, include_inactive)
    return repo.get_source(source_uuid, include_inactive=include_inactive)


@router.patch("/sources/{source_uuid}", response_model=SourceSummary)
def update_source(
    source_uuid: str,
    payload: SourceUpdate,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_admin),
) -> SourceSummary:
    updated, affected_titles = repo.rename_source(
        source_uuid, payload.title, actor=_actor_label(user)
    )
    if affected_titles:
        sync.sync_titles(repo, affected_titles)
    return updated


@router.delete("/sources/{source_uuid}")
def delete_source(
    source_uuid: str,
    repo: MakuloreRepository = Depends(get_repo),
    config: ServerConfig = Depends(get_config),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_admin),
) -> dict[str, Any]:
    affected_titles, stored_relpath = repo.delete_source(source_uuid, actor=_actor_label(user))
    delete_stored_source_file(config, stored_relpath)
    if affected_titles:
        sync.sync_titles(repo, affected_titles)
    return {"deleted": source_uuid, "affected_titles": sorted(affected_titles)}


_SAFE_INLINE_MIMES = {
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "text/plain",
}


def _safe_content_disposition(disposition: str, filename: str) -> str:
    clean_raw = re.sub(r"[\r\n]+", " ", filename).strip() or "download.bin"
    ascii_fallback = re.sub(r'[^A-Za-z0-9._ -]', "_", clean_raw).strip() or "download.bin"
    encoded = quote(clean_raw, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def build_raw_source_response(
    source_uuid: str,
    *,
    download: bool,
    repo: MakuloreRepository,
    config: ServerConfig,
) -> FileResponse:
    """Build a safe inline or attachment FileResponse for an uploaded local source file."""
    src = repo.get_source_file_meta(source_uuid)

    if src["source_type"] != "file" or not src["stored_relpath"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Source is a URL and has no stored local file",
        )

    uploads_root = config.uploads_dir.resolve()
    target = (uploads_root / str(src["stored_relpath"])).resolve()
    try:
        target.relative_to(uploads_root)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file path") from exc

    if target == uploads_root or not target.exists() or not target.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stored file missing on disk")

    raw_mime = str(src["mime_type"] or "application/octet-stream").split(";", 1)[0].strip().lower()
    disposition = "inline" if (not download and raw_mime in _SAFE_INLINE_MIMES) else "attachment"
    media_type = raw_mime if disposition == "inline" else "application/octet-stream"
    filename = str(src["original_filename"] or "") or target.name
    resp_headers = {
        "Content-Disposition": _safe_content_disposition(disposition, filename),
        "X-Content-Type-Options": "nosniff",
    }
    if disposition == "inline":
        resp_headers["Content-Security-Policy"] = (
            "default-src 'none'; object-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'self'"
        )
    return FileResponse(
        path=target,
        media_type=media_type,
        headers=resp_headers,
    )


@router.get("/sources/{source_uuid}/raw")
def download_source_raw(
    source_uuid: str,
    download: bool = Query(default=False),
    repo: MakuloreRepository = Depends(get_repo),
    config: ServerConfig = Depends(get_config),
    _: UserPublic | None = Depends(require_read_user),
) -> FileResponse:
    return build_raw_source_response(
        source_uuid,
        download=download,
        repo=repo,
        config=config,
    )


# ------------------------------------------------------------------
# Ingestion Validation & Commit + Records
# ------------------------------------------------------------------


@router.post("/ingest/validate", response_model=ValidationReport)
def validate_ingestion(
    plan: IngestionPlan,
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_author),
) -> ValidationReport:
    return repo.validate_plan(plan)


@router.post("/ingest/commit", response_model=CommitResponse, status_code=status.HTTP_201_CREATED)
def commit_ingestion(
    payload: CommitRequest,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_author),
) -> CommitResponse:
    result, affected_title_ids = repo.commit_ingestion(payload, ingested_by=_actor_label(user))
    sync.sync_titles(repo, affected_title_ids)
    return result


@router.patch("/records/{record_uuid}", response_model=RecordWithTitle)
def update_record(
    record_uuid: str,
    payload: RecordUpdate,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_author),
) -> RecordWithTitle:
    updated, affected_title_ids = repo.update_record(
        record_uuid, payload, actor=_actor_label(user)
    )
    sync.sync_titles(repo, affected_title_ids)
    return updated


@router.get("/records/{record_uuid}/history", response_model=list[CurationEvent])
def get_record_history(
    record_uuid: str,
    limit: int = Query(default=100, ge=1, le=500),
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_author),
) -> list[CurationEvent]:
    return repo.list_curation_events(record_uuid=record_uuid, limit=limit)


@router.delete("/records/{record_uuid}")
def delete_record(
    record_uuid: str,
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    user: UserPublic = Depends(require_author),
) -> dict[str, str]:
    affected_title_ids = repo.delete_record(record_uuid, actor=_actor_label(user))
    sync.sync_titles(repo, affected_title_ids)
    return {"deleted": record_uuid}


# ------------------------------------------------------------------
# Search & Admin
# ------------------------------------------------------------------


@router.get("/search", response_model=list[SearchHit])
def search_kb(
    q: str = Query(..., min_length=1),
    type: str | None = Query(default=None),
    title_id: str | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=200),
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic | None = Depends(require_read_user),
) -> list[SearchHit]:
    return repo.search(q, entity_type=type, title_id=title_id, limit=limit)


@router.get("/users", response_model=list[UserPublic])
def list_users(
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_admin),
) -> list[UserPublic]:
    return repo.list_users()


@router.post("/users", response_model=UserPublic, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserCreate,
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_admin),
) -> UserPublic:
    return repo.create_user(
        username=payload.username,
        display_name=payload.display_name,
        email=payload.email,
        role=payload.role,
        password=payload.password,
    )


@router.get("/users/{user_id}", response_model=UserPublic)
def get_user(
    user_id: str,
    repo: MakuloreRepository = Depends(get_repo),
    actor: UserPublic = Depends(require_user),
) -> UserPublic:
    _ensure_self_or_admin(actor, user_id)
    return repo.get_user_by_id(user_id)


@router.patch("/users/{user_id}", response_model=UserPublic)
def update_user(
    user_id: str,
    payload: UserUpdate,
    repo: MakuloreRepository = Depends(get_repo),
    actor: UserPublic = Depends(require_user),
) -> UserPublic:
    _ensure_self_or_admin(actor, user_id)
    return _apply_user_update(repo, actor, user_id, payload)


@router.put("/users/{user_id}/password")
def update_user_password(
    user_id: str,
    payload: PasswordUpdate,
    repo: MakuloreRepository = Depends(get_repo),
    actor: UserPublic = Depends(require_user),
) -> dict[str, str]:
    _ensure_self_or_admin(actor, user_id)
    repo.update_user_password(
        user_id,
        payload.new_password,
        current_password=payload.current_password,
        require_current=(actor.role != "admin"),
    )
    return {"status": "password_updated"}


@router.delete("/users/{user_id}")
def delete_user(
    user_id: str,
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_admin),
) -> dict[str, str]:
    repo.delete_user(user_id)
    return {"deleted": user_id}


@router.get("/users/{user_id}/tokens", response_model=list[TokenInfo])
def list_user_tokens(
    user_id: str,
    repo: MakuloreRepository = Depends(get_repo),
    actor: UserPublic = Depends(require_user),
) -> list[TokenInfo]:
    _ensure_self_or_admin(actor, user_id)
    return repo.list_tokens(user_id=user_id)


@router.post("/users/{user_id}/tokens", response_model=TokenCreatedResponse, status_code=status.HTTP_201_CREATED)
def create_user_token(
    user_id: str,
    payload: TokenCreate,
    repo: MakuloreRepository = Depends(get_repo),
    actor: UserPublic = Depends(require_user),
) -> TokenCreatedResponse:
    _ensure_self_or_admin(actor, user_id)
    return repo.create_api_token(user_id=user_id, name=payload.name)


@router.delete("/tokens/{token_id}")
def revoke_token(
    token_id: str,
    repo: MakuloreRepository = Depends(get_repo),
    actor: UserPublic = Depends(require_user),
) -> dict[str, Any]:
    tok = repo.get_token(token_id)
    _ensure_self_or_admin(actor, tok.user_id)
    repo.delete_token(token_id)
    return {"revoked": token_id}


@router.post("/admin/sync-md")
def resync_all_markdown(
    repo: MakuloreRepository = Depends(get_repo),
    sync: MarkdownSyncManager = Depends(get_sync),
    _: UserPublic = Depends(require_admin),
) -> dict[str, Any]:
    repo.rebuild_fts()
    written = sync.sync_all(repo)
    return {"synced_files": len(written)}


# ------------------------------------------------------------------
# Heading-First Q&A (makulore ask) & Admin Trace Management
# ------------------------------------------------------------------


@router.post("/ask/prepare", response_model=AskPrepareResponse)
def ask_prepare_endpoint(
    payload: AskPrepareRequest,
    repo: MakuloreRepository = Depends(get_repo),
    config: ServerConfig = Depends(get_config),
    user: UserPublic = Depends(require_user),
) -> AskPrepareResponse:
    hit_quota = payload.record_hit_quota or config.ask_hit_quota
    return repo.ask_prepare(
        payload.question,
        asked_by=_actor_label(user),
        record_hit_quota=hit_quota,
    )


@router.post("/ask/retrieve", response_model=AskRetrieveResponse)
def ask_retrieve_endpoint(
    payload: AskRetrieveRequest,
    repo: MakuloreRepository = Depends(get_repo),
    config: ServerConfig = Depends(get_config),
    user: UserPublic = Depends(require_user),
) -> AskRetrieveResponse:
    return repo.ask_retrieve(
        payload,
        actor=_actor_label(user),
        is_admin=(user.role == "admin"),
        default_record_quota=config.ask_record_quota,
    )


@router.patch("/ask/{ask_id}", response_model=AskTraceSummary)
def update_ask_trace_endpoint(
    ask_id: str,
    payload: AskTraceUpdate,
    repo: MakuloreRepository = Depends(get_repo),
    user: UserPublic = Depends(require_user),
) -> AskTraceSummary:
    return repo.update_ask_trace(
        ask_id,
        payload,
        actor=_actor_label(user),
        is_admin=(user.role == "admin"),
    )


@router.get("/asks", response_model=list[AskTraceSummary])
def list_ask_traces_endpoint(
    feedback: AskFeedback | None = Query(default=None),
    asked_by: str | None = Query(default=None),
    q: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_admin),
) -> list[AskTraceSummary]:
    return repo.list_ask_traces(
        feedback=feedback,
        asked_by=asked_by,
        q=q,
        limit=limit,
    )


@router.get("/asks/{ask_id}", response_model=AskTraceDetail)
def get_ask_trace_endpoint(
    ask_id: str,
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_admin),
) -> AskTraceDetail:
    return repo.get_ask_trace(ask_id)


@router.delete("/asks/{ask_id}")
def delete_ask_trace_endpoint(
    ask_id: str,
    repo: MakuloreRepository = Depends(get_repo),
    _: UserPublic = Depends(require_admin),
) -> dict[str, str]:
    repo.delete_ask_trace(ask_id)
    return {"deleted": ask_id}


@router.get("/lint", response_model=LintReport)
def lint_kb_endpoint(
    folder: str | None = Query(default=None),
    title: str | None = Query(default=None),
    severity: LintSeverity | None = Query(default=None),
    checks: list[str] | None = Query(default=None),
    bloated_heading: int | None = Query(default=None, ge=2, le=500),
    bloated_title: int | None = Query(default=None, ge=2, le=2000),
    stale_days: int | None = Query(default=None, ge=1, le=3650),
    duplicate_similarity: float | None = Query(default=None, ge=0.2, le=1.0),
    limit: int = Query(default=200, ge=1, le=1000),
    repo: MakuloreRepository = Depends(get_repo),
    config: ServerConfig = Depends(get_config),
    user: UserPublic = Depends(require_author),
) -> LintReport:
    return repo.lint_kb(
        folder_path=folder,
        title_ref=title,
        severity=severity,
        checks=checks,
        include_ask_gaps=(user.role == "admin"),
        bloated_heading=(
            bloated_heading if bloated_heading is not None else config.lint_bloated_heading
        ),
        bloated_title=(
            bloated_title if bloated_title is not None else config.lint_bloated_title
        ),
        stale_days=stale_days if stale_days is not None else config.lint_stale_days,
        duplicate_similarity=(
            duplicate_similarity
            if duplicate_similarity is not None
            else config.lint_duplicate_similarity
        ),
        limit=limit,
    )
