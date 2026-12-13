"""Shared server-side service orchestrators pairing DB mutations with disk/sync work."""

from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import HTTPException, status
from fastapi.responses import FileResponse

from makulore.config import ServerConfig
from makulore.db.repository import MakuloreRepository
from makulore.markdown_sync.renderer import MarkdownSyncManager
from makulore.models import (
    FolderDetail,
    RecordUpdate,
    RecordWithTitle,
    SourceSummary,
    TitleCreate,
    TitleDetail,
    TitleUpdate,
    UserPublic,
)

_SAFE_INLINE_MIMES = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "text/plain",
    }
)


def actor_label(user: UserPublic) -> str:
    """Return canonical audit actor string for an authenticated user."""
    return user.username


def _safe_content_disposition(disposition: str, filename: str) -> str:
    clean_raw = re.sub(r"[\r\n]+", " ", filename).strip() or "download.bin"
    ascii_fallback = re.sub(r"[^A-Za-z0-9._ -]", "_", clean_raw).strip() or "download.bin"
    encoded = quote(clean_raw, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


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
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file path"
        ) from exc

    if target == uploads_root or not target.exists() or not target.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Stored file missing on disk"
        )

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


def create_title_and_sync(
    repo: MakuloreRepository,
    sync: MarkdownSyncManager,
    payload: TitleCreate,
    *,
    actor: str,
    require_existing_folder: bool,
) -> TitleDetail:
    created = repo.create_title(
        payload,
        actor=actor,
        require_existing_folder=require_existing_folder,
    )
    sync.write_title(created)
    return created


def update_title_and_sync(
    repo: MakuloreRepository,
    sync: MarkdownSyncManager,
    title_ref: str,
    payload: TitleUpdate,
    *,
    actor: str,
) -> TitleDetail:
    updated, old_relpath = repo.update_title(title_ref, payload, actor=actor)
    sync.apply_title_update(updated, old_relpath=old_relpath, repo=repo)
    return updated


def delete_title_and_sync(
    repo: MakuloreRepository,
    sync: MarkdownSyncManager,
    title_ref: str,
) -> str:
    relpath, ref_titles = repo.delete_title_with_refs(title_ref)
    if relpath:
        sync.delete_title_file(relpath)
    if ref_titles:
        sync.sync_titles(repo, ref_titles)
    return relpath


def rename_folder_and_sync(
    repo: MakuloreRepository,
    sync: MarkdownSyncManager,
    old_path: str,
    new_path: str,
    *,
    description: str | None = None,
    system_prompt: str | None = None,
    actor: str,
) -> FolderDetail:
    renamed, moved_titles = repo.rename_folder(
        old_path,
        new_path,
        description=description,
        system_prompt=system_prompt,
        actor=actor,
    )
    sync.sync_moved_titles(repo, moved_titles)
    return renamed


def update_record_and_sync(
    repo: MakuloreRepository,
    sync: MarkdownSyncManager,
    record_uuid: str,
    payload: RecordUpdate,
    *,
    actor: str,
    preserve_archived_links: bool = False,
) -> RecordWithTitle:
    updated, affected = repo.update_record(
        record_uuid,
        payload,
        actor=actor,
        preserve_archived_links=preserve_archived_links,
    )
    sync.sync_titles(repo, affected)
    return updated


def delete_record_and_sync(
    repo: MakuloreRepository,
    sync: MarkdownSyncManager,
    record_uuid: str,
    *,
    actor: str,
) -> set[str]:
    affected = repo.delete_record(record_uuid, actor=actor)
    sync.sync_titles(repo, affected)
    return affected


def rename_source_and_sync(
    repo: MakuloreRepository,
    sync: MarkdownSyncManager,
    source_uuid: str,
    title: str,
    *,
    actor: str,
) -> SourceSummary:
    updated, affected_titles = repo.rename_source(source_uuid, title, actor=actor)
    if affected_titles:
        sync.sync_titles(repo, affected_titles)
    return updated


def delete_source_and_sync(
    repo: MakuloreRepository,
    config: ServerConfig,
    sync: MarkdownSyncManager,
    source_uuid: str,
    *,
    actor: str,
) -> set[str]:
    affected_titles, stored_relpath = repo.delete_source(source_uuid, actor=actor)
    delete_stored_source_file(config, stored_relpath)
    if affected_titles:
        sync.sync_titles(repo, affected_titles)
    return affected_titles
