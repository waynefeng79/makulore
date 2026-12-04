"""FastAPI application factory for Makulore."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from makulore.config import ServerConfig
from makulore.db.database import Database
from makulore.db.repository import (
    ConflictError,
    ForbiddenError,
    MakuloreRepository,
    NotFoundError,
    ValidationError,
)
from makulore.markdown_sync.renderer import MarkdownSyncManager
from makulore.server.auth import AuthService
from makulore.server.routes_api import router as api_router
from makulore.server.routes_web import router as web_router

STATIC_DIR = Path(__file__).resolve().parent / "static"
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _normalize_origin(scheme: str, netloc: str) -> str:
    clean_scheme = scheme.strip().lower()
    clean_netloc = netloc.strip().lower()
    if ":" in clean_netloc and not clean_netloc.endswith("]"):
        host_part, port_part = clean_netloc.rsplit(":", 1)
        if (clean_scheme == "http" and port_part == "80") or (
            clean_scheme == "https" and port_part == "443"
        ):
            clean_netloc = host_part
    return f"{clean_scheme}://{clean_netloc}"


class _CsrfOriginGuardMiddleware:
    """Pure ASGI middleware verifying Origin / Sec-Fetch-Site / Referer on unsafe browser requests."""

    def __init__(self, app: ASGIApp, *, trust_proxy_headers: bool = False) -> None:
        self.app = app
        self.trust_proxy_headers = trust_proxy_headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("method", "GET") in _UNSAFE_METHODS:
            headers = Headers(scope=scope)
            auth_header = headers.get("authorization", "")
            if not auth_header.lower().startswith("bearer "):
                raw_proto = (
                    (headers.get("x-forwarded-proto") if self.trust_proxy_headers else None)
                    or scope.get("scheme")
                    or "http"
                )
                proto = str(raw_proto).split(",", 1)[0].strip().lower()
                raw_host = (
                    (headers.get("x-forwarded-host") if self.trust_proxy_headers else None)
                    or headers.get("host")
                    or ""
                )
                host = str(raw_host).split(",", 1)[0].strip().lower()
                if not host and scope.get("server"):
                    srv_host, srv_port = scope["server"]
                    host = f"{srv_host}:{srv_port}"
                expected_origin = _normalize_origin(proto, host)

                reject_detail: str | None = None
                sec_fetch_site = (headers.get("sec-fetch-site") or "").strip().lower()
                origin = (headers.get("origin") or "").strip()
                referer = (headers.get("referer") or "").strip()

                if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
                    reject_detail = "Cross-site request rejected"
                elif origin:
                    norm_origin = origin.rstrip("/").lower()
                    if norm_origin == "null":
                        reject_detail = "Cross-origin request rejected"
                    else:
                        orig_parts = urlsplit(norm_origin)
                        parsed_origin = (
                            _normalize_origin(orig_parts.scheme, orig_parts.netloc)
                            if orig_parts.scheme and orig_parts.netloc
                            else norm_origin
                        )
                        if parsed_origin != expected_origin:
                            reject_detail = "Cross-origin request rejected"
                elif referer:
                    ref_parts = urlsplit(referer)
                    ref_origin = (
                        _normalize_origin(ref_parts.scheme, ref_parts.netloc)
                        if ref_parts.scheme and ref_parts.netloc
                        else ""
                    )
                    if ref_origin != expected_origin:
                        reject_detail = "Cross-origin referer rejected"
                elif sec_fetch_site != "same-origin":
                    ua = (headers.get("user-agent") or "").lower()
                    if "mozilla/" in ua or "sec-ch-ua" in headers:
                        reject_detail = "Missing origin verification headers"

                if reject_detail is not None:
                    resp = JSONResponse(
                        status_code=status.HTTP_403_FORBIDDEN,
                        content={"detail": reject_detail},
                    )
                    await resp(scope, receive, send)
                    return

        await self.app(scope, receive, send)


def create_app(config: ServerConfig | None = None) -> FastAPI:
    cfg = config or ServerConfig.from_env()
    cfg.ensure_directories()

    db = Database(cfg.db_path)
    db.initialize()
    repo = MakuloreRepository(db)
    if db.fts_needs_rebuild:
        repo.rebuild_fts()
    sync = MarkdownSyncManager(cfg.kb_dir)
    auth = AuthService(cfg, repo)
    auth.bootstrap_admin_if_needed()

    fastapi_kwargs: dict[str, Any] = {"title": "Makulore", "version": "0.1.0"}
    if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
        fastapi_kwargs["telemetry"] = {"tracing": False, "metrics": False, "logs": False}

    app = FastAPI(**fastapi_kwargs)
    app.state.config = cfg
    app.state.db = db
    app.state.repo = repo
    app.state.sync = sync
    app.state.auth = auth

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.add_middleware(_CsrfOriginGuardMiddleware, trust_proxy_headers=cfg.trust_proxy_headers)

    @app.exception_handler(NotFoundError)
    def _not_found_handler(_request: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    def _conflict_handler(_request: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})

    @app.exception_handler(ValidationError)
    def _validation_handler(_request: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ForbiddenError)
    def _forbidden_handler(_request: Request, exc: ForbiddenError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": str(exc)})

    app.include_router(api_router)
    app.include_router(web_router)
    return app
