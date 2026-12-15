"""HTTP REST client for communicating with the Makulore server."""

from __future__ import annotations

import json
import ssl
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from makulore.config import ClientConfig, build_ca_ssl_context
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
    FolderDetail,
    FolderUpsert,
    HeadingCatalogResponse,
    HeadingContextRequest,
    IngestionPlan,
    LintReport,
    PasswordUpdate,
    RecordUpdate,
    RecordWithTitle,
    SearchHit,
    SourceCheckResponse,
    SourceDetail,
    SourceSummary,
    SourceUrlCreate,
    TitleCatalogItem,
    TitleCreate,
    TitleDetail,
    TitleExtractionContext,
    TitleUpdate,
    TokenCreatedResponse,
    TokenInfo,
    UserPublic,
    UserUpdate,
    ValidationReport,
)
from makulore.utils import atomic_temp_path

ModelT = TypeVar("ModelT", bound=BaseModel)


class MakuloreAPIError(RuntimeError):
    """Raised when the Makulore server returns a non-2xx response."""

    def __init__(self, status_code: int, detail: Any) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"HTTP {status_code}: {detail}")


class MakuloreClient:
    """Typed HTTP client for Makulore's /api/v1 endpoints."""

    def __init__(
        self,
        server_url: str = "http://127.0.0.1:8000",
        token: str = "",
        user_name: str = "",
        ca_cert: str | Path | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.token = token
        self.user_name = user_name
        raw_ca = str(ca_cert or "").strip()
        verify: bool | ssl.SSLContext = True
        if raw_ca:
            ca_path = Path(raw_ca).expanduser().resolve()
            self.ca_cert = str(ca_path)
            verify = build_ca_ssl_context(ca_path)
        else:
            self.ca_cert = ""
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if user_name:
            headers["X-Makulore-User"] = user_name
        self._client = httpx.Client(
            base_url=self.server_url,
            headers=headers,
            verify=verify,
            transport=transport,
            timeout=timeout,
        )

    @classmethod
    def from_config(cls, config: ClientConfig | None = None) -> MakuloreClient:
        cfg = config or ClientConfig.load()
        return cls(
            server_url=cfg.server_url,
            token=cfg.token,
            user_name=cfg.user_name,
            ca_cert=cfg.resolved_ca_cert(),
        )

    def __enter__(self) -> MakuloreClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _raise_for_response(self, resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            try:
                body = resp.json()
                detail = body.get("detail", body) if isinstance(body, dict) else body
            except ValueError:
                detail = resp.text
            raise MakuloreAPIError(resp.status_code, detail)

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise MakuloreAPIError(0, str(exc)) from exc
        self._raise_for_response(resp)
        return resp

    def _request_model(
        self, method: str, path: str, model: type[ModelT], **kwargs: Any
    ) -> ModelT:
        resp = self._request(method, path, **kwargs)
        try:
            return model.model_validate(resp.json())
        except (ValueError, PydanticValidationError) as exc:
            raise MakuloreAPIError(resp.status_code, f"Invalid server response: {exc}") from exc

    def _request_model_list(
        self, method: str, path: str, model: type[ModelT], **kwargs: Any
    ) -> list[ModelT]:
        resp = self._request(method, path, **kwargs)
        try:
            data = resp.json()
            if not isinstance(data, list):
                raise ValueError("Expected JSON list response")
            return [model.model_validate(item) for item in data]
        except (ValueError, PydanticValidationError) as exc:
            raise MakuloreAPIError(resp.status_code, f"Invalid server response: {exc}") from exc

    def _request_json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        resp = self._request(method, path, **kwargs)
        try:
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("Expected JSON object response")
            return data
        except ValueError as exc:
            raise MakuloreAPIError(resp.status_code, f"Invalid server response: {exc}") from exc

    @staticmethod
    def _encode_single_id(value: str, label: str = "ID") -> str:
        cleaned = value.strip()
        if not cleaned or cleaned in {".", ".."} or "/" in cleaned or "\\" in cleaned:
            raise ValueError(f"Invalid {label}: {value!r}")
        return quote(cleaned, safe="")

    @staticmethod
    def _encode_path_ref(value: str, label: str = "path") -> str:
        cleaned = value.strip().strip("/")
        if (
            not cleaned
            or "\\" in cleaned
            or any(seg in {"", ".", ".."} for seg in cleaned.split("/"))
        ):
            raise ValueError(f"Invalid {label}: {value!r}")
        return quote(cleaned, safe="/")

    @classmethod
    def _folder_api_path(cls, folder_path: str) -> str:
        cleaned = folder_path.strip().strip("/")
        if not cleaned:
            return "/api/v1/folders/root"
        return f"/api/v1/folders/{cls._encode_path_ref(cleaned, label='folder path')}"

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/v1/health")

    def list_folders(self) -> list[FolderDetail]:
        return self._request_model_list("GET", "/api/v1/folders", FolderDetail)

    def get_folder(self, folder_path: str = "") -> FolderDetail:
        return self._request_model("GET", self._folder_api_path(folder_path), FolderDetail)

    def upsert_folder(self, payload: FolderUpsert) -> FolderDetail:
        return self._request_model(
            "PUT", "/api/v1/folders", FolderDetail, json=payload.model_dump(exclude_none=True)
        )

    def delete_folder_metadata(self, folder_path: str = "") -> dict[str, Any]:
        return self._request_json("DELETE", self._folder_api_path(folder_path))

    def list_titles(self, *, include_archived: bool = False) -> list[TitleCatalogItem]:
        params = {"include_archived": "true"} if include_archived else None
        return self._request_model_list(
            "GET", "/api/v1/titles", TitleCatalogItem, params=params
        )

    def get_heading_catalog(
        self, *, include_empty_titles: bool = True
    ) -> HeadingCatalogResponse:
        return self._request_model(
            "GET",
            "/api/v1/catalog/headings",
            HeadingCatalogResponse,
            params={"include_empty_titles": str(include_empty_titles).lower()},
        )

    def get_headings_context(
        self,
        *,
        heading_ids: list[str] | None = None,
        title_refs: list[str] | None = None,
        include_inactive: bool = False,
    ) -> list[TitleExtractionContext]:
        payload = HeadingContextRequest(
            heading_ids=heading_ids or [],
            title_refs=title_refs or [],
            include_inactive=include_inactive,
        )
        return self._request_model_list(
            "POST",
            "/api/v1/headings/context",
            TitleExtractionContext,
            json=payload.model_dump(),
        )

    def get_title(self, ref: str, include_inactive: bool = False) -> TitleDetail:
        encoded = self._encode_path_ref(ref, "title reference")
        return self._request_model(
            "GET",
            f"/api/v1/titles/{encoded}",
            TitleDetail,
            params={"include_inactive": str(include_inactive).lower()},
        )

    def get_titles_batch(
        self, refs: list[str], include_inactive: bool = False
    ) -> list[TitleDetail]:
        if not refs:
            return []
        return self._request_model_list(
            "GET",
            "/api/v1/titles/batch",
            TitleDetail,
            params={
                "refs": ",".join(refs),
                "include_inactive": str(include_inactive).lower(),
            },
        )

    def create_title(self, payload: TitleCreate) -> TitleDetail:
        return self._request_model("POST", "/api/v1/titles", TitleDetail, json=payload.model_dump())

    def update_title(self, title_id: str, payload: TitleUpdate) -> TitleDetail:
        encoded = self._encode_path_ref(title_id, "title reference")
        return self._request_model(
            "PATCH",
            f"/api/v1/titles/{encoded}",
            TitleDetail,
            json=payload.model_dump(exclude_none=True),
        )

    def delete_title(self, title_id: str) -> dict[str, Any]:
        encoded = self._encode_path_ref(title_id, "title reference")
        return self._request_json("DELETE", f"/api/v1/titles/{encoded}")

    def check_source(
        self, *, sha256: str | None = None, url: str | None = None
    ) -> SourceCheckResponse:
        params: dict[str, str] = {}
        if sha256:
            params["sha256"] = sha256
        if url:
            params["url"] = url
        return self._request_model("GET", "/api/v1/sources/check", SourceCheckResponse, params=params)

    def upload_source(
        self,
        local_path: Path,
        *,
        title: str = "",
        metadata: dict[str, Any] | None = None,
        parsed_markdown: str = "",
        canonical_url: str | None = None,
        parent_source_uuid: str | None = None,
        force: bool = False,
    ) -> SourceSummary:
        with local_path.open("rb") as f:
            files = {"file": (local_path.name, f)}
            form_data: dict[str, str] = {
                "title": title,
                "metadata_json": json.dumps(metadata or {}, ensure_ascii=False),
                "parsed_markdown": parsed_markdown,
                "force": "true" if force else "false",
            }
            if canonical_url:
                form_data["canonical_url"] = canonical_url
            if parent_source_uuid:
                form_data["parent_source_uuid"] = parent_source_uuid
            return self._request_model(
                "POST",
                "/api/v1/sources/upload",
                SourceSummary,
                files=files,
                data=form_data,
            )

    def register_url_source(self, payload: SourceUrlCreate) -> SourceSummary:
        return self._request_model(
            "POST", "/api/v1/sources/url", SourceSummary, json=payload.model_dump()
        )

    def get_source(self, source_uuid: str) -> SourceDetail:
        encoded = self._encode_single_id(source_uuid, "source UUID")
        return self._request_model(
            "GET", f"/api/v1/sources/{encoded}", SourceDetail
        )

    def download_source(self, source_uuid: str, dest_path: Path) -> Path:
        encoded = self._encode_single_id(source_uuid, "source UUID")
        try:
            with (
                atomic_temp_path(dest_path, prefix=".dl_", suffix=".tmp") as tmp_path,
                tmp_path.open("wb") as handle,
                self._client.stream(
                    "GET",
                    f"/api/v1/sources/{encoded}/raw",
                    params={"download": "true"},
                ) as resp,
            ):
                if resp.status_code >= 400:
                    resp.read()
                    self._raise_for_response(resp)
                for chunk in resp.iter_bytes(65536):
                    handle.write(chunk)
        except httpx.HTTPError as exc:
            raise MakuloreAPIError(0, str(exc)) from exc
        return dest_path

    def fetch_source_bytes(
        self,
        source_uuid: str,
        *,
        max_bytes: int = 100 * 1024 * 1024,
    ) -> tuple[bytes, str]:
        encoded = self._encode_single_id(source_uuid, "source UUID")
        chunks: list[bytes] = []
        total = 0
        ctype = ""
        try:
            with self._client.stream("GET", f"/api/v1/sources/{encoded}/raw") as resp:
                if resp.status_code >= 400:
                    resp.read()
                    self._raise_for_response(resp)
                ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                raw_len = (resp.headers.get("content-length") or "").strip()
                if raw_len:
                    try:
                        if int(raw_len) > max_bytes:
                            raise ValueError(
                                f"Source {source_uuid} exceeds maximum allowed size of {max_bytes} bytes"
                            )
                    except ValueError as len_exc:
                        if "exceeds maximum allowed size" in str(len_exc):
                            raise
                for chunk in resp.iter_bytes(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(
                            f"Source {source_uuid} exceeds maximum allowed size of {max_bytes} bytes"
                        )
                    chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise MakuloreAPIError(0, str(exc)) from exc
        return b"".join(chunks), ctype

    def validate_plan(self, plan: IngestionPlan) -> ValidationReport:
        return self._request_model(
            "POST", "/api/v1/ingest/validate", ValidationReport, json=plan.model_dump()
        )

    def commit_ingestion(self, payload: CommitRequest) -> CommitResponse:
        return self._request_model(
            "POST", "/api/v1/ingest/commit", CommitResponse, json=payload.model_dump()
        )

    def update_record(self, record_uuid: str, payload: RecordUpdate) -> RecordWithTitle:
        encoded = self._encode_single_id(record_uuid, "record UUID")
        return self._request_model(
            "PATCH",
            f"/api/v1/records/{encoded}",
            RecordWithTitle,
            json=payload.model_dump(exclude_none=True),
        )

    def search(
        self,
        q: str,
        *,
        entity_type: str | None = None,
        title_id: str | None = None,
        limit: int = 30,
    ) -> list[SearchHit]:
        params: dict[str, Any] = {"q": q, "limit": limit}
        if entity_type:
            params["type"] = entity_type
        if title_id:
            params["title_id"] = title_id
        return self._request_model_list("GET", "/api/v1/search", SearchHit, params=params)

    def get_me(self) -> UserPublic:
        return self._request_model("GET", "/api/v1/me", UserPublic)

    def update_me(self, payload: UserUpdate) -> UserPublic:
        return self._request_model(
            "PATCH", "/api/v1/me", UserPublic, json=payload.model_dump(exclude_none=True)
        )

    def change_my_password(self, payload: PasswordUpdate) -> dict[str, Any]:
        return self._request_json("PUT", "/api/v1/me/password", json=payload.model_dump())

    def list_my_tokens(self) -> list[TokenInfo]:
        return self._request_model_list("GET", "/api/v1/me/tokens", TokenInfo)

    def create_my_token(self, name: str = "cli-token") -> TokenCreatedResponse:
        return self._request_model(
            "POST", "/api/v1/me/tokens", TokenCreatedResponse, json={"name": name}
        )

    def revoke_my_token(self, token_id: str) -> dict[str, Any]:
        encoded = self._encode_single_id(token_id, "token ID")
        return self._request_json("DELETE", f"/api/v1/me/tokens/{encoded}")

    def list_users(self) -> list[UserPublic]:
        return self._request_model_list("GET", "/api/v1/users", UserPublic)

    def create_user(
        self,
        username: str,
        display_name: str,
        email: str = "",
        role: str = "author",
        password: str = "",
    ) -> UserPublic:
        return self._request_model(
            "POST",
            "/api/v1/users",
            UserPublic,
            json={
                "username": username,
                "display_name": display_name,
                "email": email,
                "role": role,
                "password": password,
            },
        )

    def update_user(self, user_id: str, payload: UserUpdate) -> UserPublic:
        encoded = self._encode_single_id(user_id, "user ID")
        return self._request_model(
            "PATCH",
            f"/api/v1/users/{encoded}",
            UserPublic,
            json=payload.model_dump(exclude_none=True),
        )

    def set_user_password(self, user_id: str, payload: PasswordUpdate) -> dict[str, Any]:
        encoded = self._encode_single_id(user_id, "user ID")
        return self._request_json(
            "PUT",
            f"/api/v1/users/{encoded}/password",
            json=payload.model_dump(),
        )

    def delete_user(self, user_id: str) -> dict[str, Any]:
        encoded = self._encode_single_id(user_id, "user ID")
        return self._request_json("DELETE", f"/api/v1/users/{encoded}")

    def list_user_tokens(self, user_id: str) -> list[TokenInfo]:
        encoded = self._encode_single_id(user_id, "user ID")
        return self._request_model_list(
            "GET", f"/api/v1/users/{encoded}/tokens", TokenInfo
        )

    def create_token(self, user_id: str, name: str = "cli-token") -> TokenCreatedResponse:
        encoded = self._encode_single_id(user_id, "user ID")
        return self._request_model(
            "POST",
            f"/api/v1/users/{encoded}/tokens",
            TokenCreatedResponse,
            json={"name": name},
        )

    def revoke_token(self, token_id: str) -> dict[str, Any]:
        encoded = self._encode_single_id(token_id, "token ID")
        return self._request_json("DELETE", f"/api/v1/tokens/{encoded}")

    # ------------------------------------------------------------------
    # Heading-First Q&A (makulore ask)
    # ------------------------------------------------------------------

    def ask_prepare(
        self,
        question: str,
        *,
        record_hit_quota: int | None = None,
    ) -> AskPrepareResponse:
        payload = AskPrepareRequest(
            question=question,
            record_hit_quota=record_hit_quota,
        )
        return self._request_model(
            "POST",
            "/api/v1/ask/prepare",
            AskPrepareResponse,
            json=payload.model_dump(exclude_none=True),
        )

    def ask_retrieve(
        self,
        ask_id: str,
        *,
        heading_ids: list[str] | None = None,
        title_refs: list[str] | None = None,
        queries: list[str] | None = None,
        record_quota: int | None = None,
    ) -> AskRetrieveResponse:
        payload = AskRetrieveRequest(
            ask_id=ask_id,
            heading_ids=heading_ids or [],
            title_refs=title_refs or [],
            queries=queries or [],
            record_quota=record_quota,
        )
        return self._request_model(
            "POST",
            "/api/v1/ask/retrieve",
            AskRetrieveResponse,
            json=payload.model_dump(exclude_none=True),
        )

    def update_ask_trace(
        self,
        ask_id: str,
        payload: AskTraceUpdate,
    ) -> AskTraceSummary:
        encoded = self._encode_single_id(ask_id, "ask ID")
        return self._request_model(
            "PATCH",
            f"/api/v1/ask/{encoded}",
            AskTraceSummary,
            json=payload.model_dump(exclude_none=True),
        )

    def list_ask_traces(
        self,
        *,
        feedback: AskFeedback | None = None,
        asked_by: str | None = None,
        q: str = "",
        limit: int = 100,
    ) -> list[AskTraceSummary]:
        params: dict[str, Any] = {"limit": limit}
        if feedback:
            params["feedback"] = feedback
        if asked_by:
            params["asked_by"] = asked_by
        if q:
            params["q"] = q
        return self._request_model_list("GET", "/api/v1/asks", AskTraceSummary, params=params)

    def get_ask_trace(self, ask_id: str) -> AskTraceDetail:
        encoded = self._encode_single_id(ask_id, "ask ID")
        return self._request_model(
            "GET", f"/api/v1/asks/{encoded}", AskTraceDetail
        )

    def delete_ask_trace(self, ask_id: str) -> dict[str, Any]:
        encoded = self._encode_single_id(ask_id, "ask ID")
        return self._request_json("DELETE", f"/api/v1/asks/{encoded}")

    def lint_kb(
        self,
        *,
        folder: str | None = None,
        title: str | None = None,
        severity: str | None = None,
        checks: Sequence[str] | None = None,
        bloated_heading: int | None = None,
        bloated_title: int | None = None,
        stale_days: int | None = None,
        duplicate_similarity: float | None = None,
        limit: int = 200,
    ) -> LintReport:
        params: dict[str, Any] = {"limit": limit}
        if folder is not None and folder.strip():
            params["folder"] = folder.strip()
        if title is not None and title.strip():
            params["title"] = title.strip()
        if severity is not None and severity.strip():
            params["severity"] = severity.strip()
        if checks:
            cleaned = [c.strip() for c in checks if c and c.strip()]
            if cleaned:
                params["checks"] = cleaned
        if bloated_heading is not None:
            params["bloated_heading"] = bloated_heading
        if bloated_title is not None:
            params["bloated_title"] = bloated_title
        if stale_days is not None:
            params["stale_days"] = stale_days
        if duplicate_similarity is not None:
            params["duplicate_similarity"] = duplicate_similarity
        return self._request_model("GET", "/api/v1/lint", LintReport, params=params)
