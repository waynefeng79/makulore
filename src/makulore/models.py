"""Pydantic models for Makulore entities, API payloads, and ingestion plans."""

from __future__ import annotations

from typing import Annotated, Any, Literal, get_args
from urllib.parse import urlparse

from pydantic import BaseModel, Field, StringConstraints, field_validator

NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
BoundedItemStr = Annotated[str, StringConstraints(max_length=500)]


def _reject_control_chars(value: str, field_name: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{field_name} cannot contain control characters or newlines")
    return value


def _validate_non_blank_segments(segments: list[str]) -> list[str]:
    cleaned = [seg.strip() for seg in segments]
    if not cleaned or any(not seg for seg in cleaned):
        raise ValueError("Heading segment cannot be blank")
    for seg in cleaned:
        _reject_control_chars(seg, "Heading segment")
    return cleaned

RecordStatus = Literal["active", "superseded", "archived"]
TitleStatus = Literal["active", "archived"]
UserRole = Literal["reader", "author", "admin"]
SourceType = Literal["file", "url"]
ReingestMode = Literal["append", "supersede_previous", "replace_previous"]
CurationEntityType = Literal["record", "heading", "title", "source"]
AskFeedback = Literal["none", "good", "bad"]


class UserPublic(BaseModel):
    id: str
    username: str
    display_name: str
    email: str = ""
    role: UserRole = "author"
    created_at: str


class UserCreate(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    email: str = ""
    role: UserRole = "author"
    password: str = ""


class UserUpdate(BaseModel):
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] | None = None
    email: str | None = None
    role: UserRole | None = None


class PasswordUpdate(BaseModel):
    new_password: str = Field(min_length=1, max_length=256)
    current_password: str = ""

    @field_validator("new_password")
    @classmethod
    def _reject_blank_password(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("new_password cannot be blank")
        return value


class TokenCreate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] = "cli-token"


class TokenInfo(BaseModel):
    id: str
    user_id: str
    username: str = ""
    name: str
    token_prefix: str
    created_at: str
    last_used_at: str | None = None


class TokenCreatedResponse(TokenInfo):
    token: str


class TitleCreate(BaseModel):
    folder_path: str = ""
    slug: str = ""
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    description: str = ""
    system_prompt: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _reject_control_chars(value, "Title name")


class TitleUpdate(BaseModel):
    folder_path: str | None = None
    slug: str | None = None
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)] | None = None
    description: str | None = None
    system_prompt: str | None = None
    status: TitleStatus | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str | None) -> str | None:
        return None if value is None else _reject_control_chars(value, "Title name")


class TitleCatalogItem(BaseModel):
    id: str
    folder_path: str
    slug: str
    full_path: str
    name: str
    description: str
    updated_at: str
    record_count: int = 0
    status: TitleStatus = "active"


class HeadingNode(BaseModel):
    id: str
    title_id: str
    parent_heading_id: str | None = None
    name: str
    path: list[str]
    level: int
    sort_order: int = 0
    created_at: str
    children: list[HeadingNode] = Field(default_factory=list)
    records: list[RecordSummary] = Field(default_factory=list)


class LinkedTitleItem(BaseModel):
    id: str
    full_path: str
    name: str
    status: TitleStatus = "active"


class BacklinkItem(BaseModel):
    record_uuid: str
    source_title_id: str
    source_title_full_path: str
    source_title_name: str
    heading_path: list[str] = Field(default_factory=list)
    snippet: str = ""


class RecordSummary(BaseModel):
    uuid: str
    title_id: str
    heading_id: str
    heading_path: list[str] = Field(default_factory=list)
    source_id: str
    source_title: str = ""
    source_type: SourceType = "file"
    source_url: str | None = None
    source_filename: str | None = None
    content_md: str
    locator: str = ""
    status: RecordStatus = "active"
    superseded_by_uuid: str | None = None
    linked_titles: list[LinkedTitleItem] = Field(default_factory=list)
    ingested_by: str
    created_at: str
    updated_at: str


class FolderPromptItem(BaseModel):
    path: str
    description: str = ""
    system_prompt: str = ""


class FolderCatalogItem(BaseModel):
    path: str
    description: str = ""
    title_count: int = 0
    has_system_prompt: bool = False


class FolderDetail(BaseModel):
    path: str
    description: str = ""
    system_prompt: str = ""
    title_count: int = 0
    updated_at: str = ""


class FolderUpsert(BaseModel):
    path: str = ""
    description: str | None = None
    system_prompt: str | None = None


class FolderRenameRequest(BaseModel):
    old_path: NonBlankStr
    new_path: NonBlankStr
    description: str | None = None
    system_prompt: str | None = None


class TitleDetail(BaseModel):
    id: str
    folder_path: str
    slug: str
    full_path: str
    name: str
    description: str
    system_prompt: str
    inherited_prompts: list[FolderPromptItem] = Field(default_factory=list)
    effective_system_prompt: str = ""
    status: TitleStatus = "active"
    created_at: str
    updated_at: str
    headings: list[HeadingNode] = Field(default_factory=list)
    backlinks: list[BacklinkItem] = Field(default_factory=list)
    markdown_relpath: str = ""


class HeadingReorderRequest(BaseModel):
    parent_heading_id: str | None = None
    heading_ids: list[str] = Field(min_length=1)


class HeadingMoveRequest(BaseModel):
    heading_id: str = Field(min_length=1)
    new_parent_heading_id: str | None = None
    position: int | None = Field(default=None, ge=0)
    before_heading_id: str | None = None
    after_heading_id: str | None = None


class FolderTreeNode(BaseModel):
    name: str
    kind: Literal["folder", "title"]
    path: str
    folder_path: str = ""
    title_id: str | None = None
    description: str = ""
    has_system_prompt: bool = False
    title_count: int = 0
    record_count: int = 0
    children: list[FolderTreeNode] = Field(default_factory=list)


class SourceSummary(BaseModel):
    uuid: str
    source_type: SourceType
    title: str
    original_filename: str | None = None
    stored_relpath: str | None = None
    canonical_url: str | None = None
    sha256: str | None = None
    mime_type: str = ""
    size_bytes: int = 0
    parent_source_uuid: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    parsed_markdown: str = ""
    ingested_by: str
    created_at: str
    record_count: int = 0


class SourceDetail(SourceSummary):
    children: list[SourceSummary] = Field(default_factory=list)
    records: list[RecordWithTitle] = Field(default_factory=list)


class RecordWithTitle(RecordSummary):
    title_name: str = ""
    title_full_path: str = ""


class SourceUrlCreate(BaseModel):
    canonical_url: str
    title: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    parsed_markdown: str = ""
    parent_source_uuid: str | None = None
    force: bool = False

    @field_validator("canonical_url")
    @classmethod
    def _validate_http_url(cls, value: str) -> str:
        cleaned = value.strip()
        _reject_control_chars(cleaned, "canonical_url")
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("canonical_url must be a valid http:// or https:// URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("canonical_url cannot contain embedded credentials")
        return cleaned


class SourceCheckResponse(BaseModel):
    exists: bool
    source: SourceSummary | None = None


class SourceUpdate(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        return _reject_control_chars(value, "Source title")


class RecordUpdate(BaseModel):
    content_md: NonBlankStr | None = None
    locator: str | None = None
    title_id: str | None = None
    heading_id: str | None = None
    heading_path: list[str] | None = None
    status: RecordStatus | None = None
    superseded_by_uuid: str | None = None
    linked_title_ids: list[BoundedItemStr] | None = Field(default=None, max_length=50)

    @field_validator("locator")
    @classmethod
    def _validate_locator(cls, value: str | None) -> str | None:
        return None if value is None else _reject_control_chars(value, "locator")

    @field_validator("heading_path")
    @classmethod
    def _validate_heading_path(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _validate_non_blank_segments(value)


class IngestionPlanEntry(BaseModel):
    title_ref: str = Field(
        description="Title ID or 'folder_path/slug' (or bare 'slug') matching an existing or proposed Title."
    )
    heading_path: list[str] = Field(
        min_length=1,
        description="Nested heading path segments, e.g. ['Deployment'] or ['Architecture', 'Auth'].",
    )
    content_md: NonBlankStr
    locator: str = ""
    supersedes_uuid: str | None = None
    source_ref: str = "primary"
    linked_title_refs: list[BoundedItemStr] = Field(default_factory=list, max_length=50)

    @field_validator("locator")
    @classmethod
    def _validate_entry_locator(cls, value: str) -> str:
        return _reject_control_chars(value, "locator")

    @field_validator("heading_path")
    @classmethod
    def _validate_entry_heading_path(cls, value: list[str]) -> list[str]:
        return _validate_non_blank_segments(value)


class IngestionAttachmentSpec(BaseModel):
    ref_id: str
    local_path: str
    original_filename: str
    sha256: str = ""
    mime_type: str = ""
    title: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    parsed_markdown: str = ""


class IngestionSourceSpec(BaseModel):
    source_type: SourceType
    title: str = ""
    local_path: str | None = None
    original_filename: str | None = None
    canonical_url: str | None = None
    sha256: str | None = None
    mime_type: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    parsed_markdown: str = ""
    attachments: list[IngestionAttachmentSpec] = Field(default_factory=list)


class IngestionPlan(BaseModel):
    source: IngestionSourceSpec
    reingest_mode: ReingestMode = "append"
    new_titles: list[TitleCreate] = Field(default_factory=list)
    entries: list[IngestionPlanEntry] = Field(default_factory=list)


class CommitEntryPayload(BaseModel):
    title_ref: str
    heading_path: list[str] = Field(min_length=1)
    content_md: NonBlankStr
    locator: str = ""
    supersedes_uuid: str | None = None
    source_uuid: str
    linked_title_refs: list[BoundedItemStr] = Field(default_factory=list, max_length=50)

    @field_validator("locator")
    @classmethod
    def _validate_commit_locator(cls, value: str) -> str:
        return _reject_control_chars(value, "locator")

    @field_validator("heading_path")
    @classmethod
    def _validate_commit_heading_path(cls, value: list[str]) -> list[str]:
        return _validate_non_blank_segments(value)


class CommitRequest(BaseModel):
    primary_source_uuid: str
    reingest_mode: ReingestMode = "append"
    new_titles: list[TitleCreate] = Field(default_factory=list)
    entries: list[CommitEntryPayload] = Field(min_length=1)


class ValidationTitleResult(BaseModel):
    index: int
    folder_path: str
    slug: str
    full_path: str
    name: str
    description: str = ""
    system_prompt: str = ""
    status: Literal["NEW", "ERROR"]
    error: str | None = None


class ValidationEntryResult(BaseModel):
    index: int
    title_id: str | None = None
    title_full_path: str | None = None
    title_name: str | None = None
    title_status: Literal["EXISTING", "NEW", "ERROR"] = "EXISTING"
    heading_path: list[str]
    heading_status: Literal["EXISTING", "NEW", "ERROR"]
    existing_depth: int = 0
    new_segments: list[str] = Field(default_factory=list)
    content_md: str
    locator: str = ""
    supersedes_uuid: str | None = None
    source_ref: str = "primary"
    linked_title_paths: list[str] = Field(default_factory=list)
    error: str | None = None


class ValidationReport(BaseModel):
    valid: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    new_titles: list[ValidationTitleResult] = Field(default_factory=list)
    entries: list[ValidationEntryResult] = Field(default_factory=list)


class CommitResponse(BaseModel):
    primary_source_uuid: str
    created_titles: list[str] = Field(default_factory=list)
    created_headings: list[str] = Field(default_factory=list)
    created_records: list[RecordWithTitle] = Field(default_factory=list)
    affected_titles: list[str] = Field(default_factory=list)
    superseded_record_uuids: list[str] = Field(default_factory=list)
    replaced_record_uuids: list[str] = Field(default_factory=list)


class SearchHit(BaseModel):
    entity_type: Literal["title", "heading", "record", "source"]
    entity_id: str
    title_id: str | None = None
    title_path: str = ""
    heading_path: str = ""
    snippet: str = ""
    score: float = 0.0
    url: str = ""


class ParsedAttachment(BaseModel):
    ref_id: str
    original_filename: str
    local_path: str
    sha256: str
    mime_type: str
    size_bytes: int
    metadata: dict[str, Any] = Field(default_factory=dict)
    parsed_markdown: str = ""


class ParsedDocument(BaseModel):
    source_type: SourceType
    title: str
    original_filename: str | None = None
    local_path: str | None = None
    canonical_url: str | None = None
    sha256: str | None = None
    mime_type: str = ""
    size_bytes: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    parsed_markdown: str
    attachments: list[ParsedAttachment] = Field(default_factory=list)


class SourceChunk(BaseModel):
    chunk_id: str
    source_ref: str = "primary"
    locator: str = ""
    char_count: int = 0
    preview: str = ""
    content_md: str = ""
    chunk_path: str | None = None


class HeadingCatalogItem(BaseModel):
    id: str
    title_id: str
    parent_heading_id: str | None = None
    name: str
    path: list[str]
    level: int
    record_count: int = 0
    bm25_hits: int = 0
    sample_snippet: str = ""


class TitleOutlineItem(BaseModel):
    id: str
    folder_path: str
    slug: str
    full_path: str
    name: str
    description: str = ""
    record_count: int = 0
    headings: list[HeadingCatalogItem] = Field(default_factory=list)


class HeadingCatalogResponse(BaseModel):
    total_active_headings: int = 0
    folders_catalog: list[FolderCatalogItem] = Field(default_factory=list)
    titles: list[TitleOutlineItem] = Field(default_factory=list)

    def to_compact_dict(self) -> dict[str, Any]:
        """Return a token-efficient Folder -> Title -> Heading outline for CLI/MCP agents."""
        folders: list[dict[str, Any]] = []
        for f in self.folders_catalog:
            if not f.path and not f.description and not f.has_system_prompt:
                continue
            item: dict[str, Any] = {"path": f.path, "title_count": f.title_count}
            if f.description:
                item["description"] = f.description
            if f.has_system_prompt:
                item["has_system_prompt"] = True
            folders.append(item)

        titles: list[dict[str, Any]] = []
        for t in self.titles:
            headings: list[dict[str, Any]] = []
            for h in t.headings:
                h_item: dict[str, Any] = {
                    "id": h.id,
                    "path": " > ".join(h.path),
                    "recs": h.record_count,
                }
                if h.bm25_hits > 0:
                    h_item["bm25_hits"] = h.bm25_hits
                if h.sample_snippet:
                    h_item["snippet"] = h.sample_snippet
                headings.append(h_item)

            t_item: dict[str, Any] = {
                "id": t.id,
                "path": t.full_path,
                "recs": t.record_count,
                "headings": headings,
            }
            if t.description:
                t_item["desc"] = t.description
            titles.append(t_item)

        payload: dict[str, Any] = {
            "total_active_headings": self.total_active_headings,
            "titles": titles,
        }
        if folders:
            payload["folders"] = folders
        return payload


class HeadingContextRequest(BaseModel):
    heading_ids: list[BoundedItemStr] = Field(default_factory=list, max_length=200)
    title_refs: list[BoundedItemStr] = Field(default_factory=list, max_length=50)
    include_inactive: bool = False


class HeadingContextItem(BaseModel):
    id: str
    path: list[str]
    records: list[RecordSummary] = Field(default_factory=list)


class TitleExtractionContext(BaseModel):
    id: str
    folder_path: str
    slug: str
    full_path: str
    name: str
    description: str = ""
    system_prompt: str = ""
    inherited_prompts: list[FolderPromptItem] = Field(default_factory=list)
    effective_system_prompt: str = ""
    existing_heading_paths: list[list[str]] = Field(default_factory=list)
    selected_headings: list[HeadingContextItem] = Field(default_factory=list)


class DecisionHeadingScore(BaseModel):
    id: str
    title_path: str
    path: str
    score: float
    channel: Literal["decision", "bm25"] = "decision"


class DecisionAskTriageResult(BaseModel):
    provider: str
    model: str
    threshold: float
    selected_headings: list[DecisionHeadingScore] = Field(default_factory=list)
    top_candidates: list[DecisionHeadingScore] = Field(default_factory=list)


class ChunkTriageMatch(BaseModel):
    chunk_id: str
    source_ref: str = "primary"
    locator: str = ""
    heading_ids: list[str] = Field(default_factory=list)
    new_heading_title_ids: list[str] = Field(default_factory=list)
    scores: dict[str, float] = Field(default_factory=dict)


class DecisionIngestTriageResult(BaseModel):
    provider: str
    model: str
    threshold: float
    chunk_matches: list[ChunkTriageMatch] = Field(default_factory=list)
    skipped_chunk_ids: list[str] = Field(default_factory=list)
    matched_heading_ids: list[str] = Field(default_factory=list)
    matched_title_ids: list[str] = Field(default_factory=list)


class PrepareOutput(BaseModel):
    source: ParsedDocument
    duplicate: SourceSummary | None = None
    catalog: HeadingCatalogResponse = Field(default_factory=HeadingCatalogResponse)
    chunked: bool = False
    chunks: list[SourceChunk] = Field(default_factory=list)
    staging_dir: str | None = None
    plan_template_path: str | None = None
    decision_triage: DecisionIngestTriageResult | None = None
    extraction_context: list[TitleExtractionContext] = Field(default_factory=list)
    decision_triage_error: str | None = None

    def to_compact_dict(self) -> dict[str, Any]:
        """Return a token-efficient Stage 1 payload for CLI/MCP ingestion agents."""
        compact_source: dict[str, Any] = {
            "source_type": self.source.source_type,
            "title": self.source.title,
            "original_filename": self.source.original_filename,
            "canonical_url": self.source.canonical_url,
            "sha256": self.source.sha256,
            "mime_type": self.source.mime_type,
            "size_bytes": self.source.size_bytes,
            "metadata": self.source.metadata,
            "attachments": [
                {
                    "ref_id": a.ref_id,
                    "original_filename": a.original_filename,
                    "mime_type": a.mime_type,
                    "size_bytes": a.size_bytes,
                    "metadata": a.metadata,
                }
                for a in self.source.attachments
            ],
        }
        compact_dup: dict[str, Any] | None = None
        if self.duplicate is not None:
            compact_dup = {
                "uuid": self.duplicate.uuid,
                "title": self.duplicate.title,
                "source_type": self.duplicate.source_type,
                "record_count": self.duplicate.record_count,
                "created_at": self.duplicate.created_at,
            }

        has_decision_matches = bool(
            self.decision_triage is not None
            and (
                self.decision_triage.matched_heading_ids
                or self.decision_triage.matched_title_ids
            )
        )
        matched_chunk_ids = (
            {m.chunk_id for m in self.decision_triage.chunk_matches}
            if has_decision_matches and self.decision_triage is not None
            else set()
        )
        inline_matched = has_decision_matches and (
            sum(c.char_count for c in self.chunks if c.chunk_id in matched_chunk_ids)
            <= 24_000
        )

        compact_chunks: list[dict[str, Any]] = []
        for c in self.chunks:
            c_item: dict[str, Any] = {
                "chunk_id": c.chunk_id,
                "source_ref": c.source_ref,
                "locator": c.locator,
                "char_count": c.char_count,
                "preview": c.preview,
            }
            if has_decision_matches:
                if inline_matched and c.chunk_id in matched_chunk_ids:
                    c_item["content_md"] = c.content_md
            elif not self.chunked:
                c_item["content_md"] = c.content_md
            compact_chunks.append(c_item)

        payload: dict[str, Any] = {
            "source": compact_source,
            "duplicate": compact_dup,
            "chunked": self.chunked,
            "chunks": compact_chunks,
            "staging_dir": self.staging_dir,
            "plan_template_path": self.plan_template_path,
        }
        if has_decision_matches and self.decision_triage is not None:
            payload["catalog_summary"] = {
                "title_count": len(self.catalog.titles),
                "total_active_headings": self.catalog.total_active_headings,
            }
            payload["decision_triage"] = self.decision_triage.model_dump()
            payload["extraction_context"] = [
                ctx.model_dump() for ctx in self.extraction_context
            ]
        else:
            payload["catalog"] = self.catalog.to_compact_dict()
            if self.decision_triage is not None:
                payload["decision_triage"] = self.decision_triage.model_dump()
        if self.decision_triage_error is not None:
            payload["decision_triage_error"] = self.decision_triage_error
        return payload


class CurationEvent(BaseModel):
    id: str
    title_id: str | None = None
    record_uuid: str | None = None
    entity_type: CurationEntityType
    entity_id: str
    action: str
    actor: str
    summary: str = ""
    changes: dict[str, Any] = Field(default_factory=dict)
    created_at: str


# ------------------------------------------------------------------
# Q&A (makulore ask) Models
# ------------------------------------------------------------------


class AskPrepareRequest(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    record_hit_quota: int | None = Field(default=None, ge=1, le=100)


class AskPrepareResponse(BaseModel):
    ask_id: str
    question: str
    record_hit_quota: int
    total_active_headings: int
    folders_catalog: list[FolderCatalogItem] = Field(default_factory=list)
    titles: list[TitleOutlineItem] = Field(default_factory=list)
    bm25_record_uuids: list[str] = Field(default_factory=list)

    def to_compact_dict(self) -> dict[str, Any]:
        """Return a token-efficient outline representation for CLI/MCP agents."""
        payload = HeadingCatalogResponse(
            total_active_headings=self.total_active_headings,
            folders_catalog=self.folders_catalog,
            titles=self.titles,
        ).to_compact_dict()
        payload["ask_id"] = self.ask_id
        return payload


class AskRetrieveRequest(BaseModel):
    ask_id: NonBlankStr
    heading_ids: list[BoundedItemStr] = Field(default_factory=list, max_length=200)
    title_refs: list[BoundedItemStr] = Field(default_factory=list, max_length=50)
    queries: list[BoundedItemStr] = Field(default_factory=list, max_length=20)
    record_quota: int | None = Field(default=None, ge=1, le=500)


class AskRetrievedRecord(RecordWithTitle):
    matched_by: list[str] = Field(default_factory=list)


class AskRetrieveResponse(BaseModel):
    ask_id: str
    record_quota: int
    total_matching_records: int
    records_truncated: bool
    records: list[AskRetrievedRecord] = Field(default_factory=list)

    def to_compact_dict(self) -> dict[str, Any]:
        """Return a token-efficient retrieved-records payload for CLI/MCP agents."""
        records: list[dict[str, Any]] = []
        for r in self.records:
            item: dict[str, Any] = {
                "uuid": r.uuid,
                "title": r.title_full_path,
                "heading": " > ".join(r.heading_path),
                "content_md": r.content_md,
                "source_id": r.source_id,
                "source_title": r.source_title,
            }
            if r.locator:
                item["locator"] = r.locator
            if r.source_url:
                item["source_url"] = r.source_url
            if r.linked_titles:
                item["linked_titles"] = [lt.full_path for lt in r.linked_titles]
            if r.matched_by:
                item["matched_by"] = r.matched_by
            records.append(item)

        return {
            "ask_id": self.ask_id,
            "total_matching_records": self.total_matching_records,
            "records_truncated": self.records_truncated,
            "records": records,
        }


class AskTraceUpdate(BaseModel):
    answer_md: str | None = Field(default=None, max_length=200_000)
    cited_record_uuids: list[str] | None = Field(default=None, max_length=500)
    feedback: AskFeedback | None = None
    feedback_note: str | None = Field(default=None, max_length=4000)


class AskTraceSummary(BaseModel):
    id: str
    question: str
    asked_by: str
    step1_heading_quota: int
    step1_record_hit_quota: int
    step1_title_count: int = 0
    step1_heading_count: int = 0
    step1_bm25_hit_count: int = 0
    step2_selected_heading_count: int = 0
    step2_selected_title_count: int = 0
    step2_query_count: int = 0
    step2_record_quota: int = 0
    step2_record_count: int = 0
    has_answer: bool = False
    cited_record_count: int = 0
    feedback: AskFeedback = "none"
    feedback_note: str = ""
    feedback_at: str | None = None
    created_at: str
    updated_at: str


class AskHydratedTitle(BaseModel):
    id: str
    full_path: str = ""
    name: str = ""
    status: Literal["active", "archived", "deleted"] = "active"


class AskHydratedHeading(BaseModel):
    id: str
    title_id: str = ""
    title_full_path: str = ""
    title_name: str = ""
    path: list[str] = Field(default_factory=list)
    status: Literal["active", "archived", "deleted"] = "active"


class AskHydratedRecord(BaseModel):
    uuid: str
    title_id: str = ""
    title_full_path: str = ""
    title_name: str = ""
    heading_path: list[str] = Field(default_factory=list)
    content_md: str = ""
    source_id: str = ""
    source_title: str = ""
    locator: str = ""
    status: Literal["active", "superseded", "archived", "deleted"] = "active"


class AskTraceDetail(AskTraceSummary):
    step1_title_ids: list[str] = Field(default_factory=list)
    step1_heading_ids: list[str] = Field(default_factory=list)
    step1_bm25_record_uuids: list[str] = Field(default_factory=list)
    step2_selected_heading_ids: list[str] = Field(default_factory=list)
    step2_selected_title_ids: list[str] = Field(default_factory=list)
    step2_queries: list[str] = Field(default_factory=list)
    step2_record_uuids: list[str] = Field(default_factory=list)
    answer_md: str = ""
    cited_record_uuids: list[str] = Field(default_factory=list)
    step1_titles: list[AskHydratedTitle] = Field(default_factory=list)
    step1_headings: list[AskHydratedHeading] = Field(default_factory=list)
    step1_bm25_records: list[AskHydratedRecord] = Field(default_factory=list)
    step2_selected_headings: list[AskHydratedHeading] = Field(default_factory=list)
    step2_selected_titles: list[AskHydratedTitle] = Field(default_factory=list)
    step2_records: list[AskHydratedRecord] = Field(default_factory=list)
    cited_records: list[AskHydratedRecord] = Field(default_factory=list)


LintSeverity = Literal["warning", "info"]
LintCategory = Literal["structure", "links", "records", "ask"]
LintCheckCode = Literal[
    "missing_title_description",
    "empty_title",
    "empty_folder",
    "bloated_heading",
    "bloated_title",
    "deep_heading",
    "orphan_title",
    "archived_target_link",
    "unlinked_title_mention",
    "dangling_superseded",
    "near_duplicate_records",
    "orphan_source",
    "stale_record",
    "ask_knowledge_gap",
]

ALL_LINT_CHECKS: tuple[LintCheckCode, ...] = get_args(LintCheckCode)


class LintThresholds(BaseModel):
    bloated_heading: int = 15
    bloated_title: int = 40
    stale_days: int = 180
    duplicate_similarity: float = 0.65


class LintIssue(BaseModel):
    code: LintCheckCode
    category: LintCategory
    severity: LintSeverity
    message: str
    suggestion: str = ""
    url: str = ""
    folder_path: str | None = None
    title_id: str | None = None
    title_full_path: str | None = None
    heading_id: str | None = None
    heading_path: list[str] = Field(default_factory=list)
    record_uuid: str | None = None
    source_uuid: str | None = None
    ask_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class LintReport(BaseModel):
    scoped_folder: str | None = None
    scoped_title: str | None = None
    scanned_titles: int = 0
    scanned_records: int = 0
    total_issues: int = 0
    truncated: bool = False
    counts_by_severity: dict[str, int] = Field(default_factory=dict)
    counts_by_code: dict[str, int] = Field(default_factory=dict)
    thresholds: LintThresholds
    issues: list[LintIssue] = Field(default_factory=list)

    def to_compact_dict(self) -> dict[str, Any]:
        """Return a token-efficient lint summary and issue list for CLI/MCP agents."""
        compact_issues: list[dict[str, Any]] = []
        for iss in self.issues:
            item: dict[str, Any] = {
                "code": iss.code,
                "category": iss.category,
                "severity": iss.severity,
                "message": iss.message,
            }
            if iss.suggestion:
                item["suggestion"] = iss.suggestion
            if iss.folder_path is not None:
                item["folder_path"] = iss.folder_path
            if iss.title_id:
                item["title_id"] = iss.title_id
            if iss.title_full_path:
                item["title_full_path"] = iss.title_full_path
            if iss.heading_id:
                item["heading_id"] = iss.heading_id
            if iss.heading_path:
                item["heading_path"] = " > ".join(iss.heading_path)
            if iss.record_uuid:
                item["record_uuid"] = iss.record_uuid
            if iss.source_uuid:
                item["source_uuid"] = iss.source_uuid
            if iss.ask_id:
                item["ask_id"] = iss.ask_id
            if iss.metadata:
                item["metadata"] = iss.metadata
            compact_issues.append(item)

        payload: dict[str, Any] = {
            "scanned_titles": self.scanned_titles,
            "scanned_records": self.scanned_records,
            "total_issues": self.total_issues,
            "truncated": self.truncated,
            "counts_by_severity": self.counts_by_severity,
            "counts_by_code": self.counts_by_code,
            "thresholds": self.thresholds.model_dump(),
            "issues": compact_issues,
        }
        if self.scoped_folder is not None:
            payload["scoped_folder"] = self.scoped_folder
        if self.scoped_title is not None:
            payload["scoped_title"] = self.scoped_title
        return payload
