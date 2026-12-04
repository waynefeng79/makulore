"""Shared FastAPI dependency providers for Makulore."""

from __future__ import annotations

from fastapi import Request

from makulore.config import ServerConfig
from makulore.db.repository import MakuloreRepository
from makulore.markdown_sync.renderer import MarkdownSyncManager


def get_repo(request: Request) -> MakuloreRepository:
    return request.app.state.repo


def get_sync(request: Request) -> MarkdownSyncManager:
    return request.app.state.sync


def get_config(request: Request) -> ServerConfig:
    return request.app.state.config
