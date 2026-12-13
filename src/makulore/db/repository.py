"""Repository layer encapsulating all SQLite operations and FTS5 indexing."""

from __future__ import annotations

import difflib
import hashlib
import hmac
import html
import json
import re
import secrets
import sqlite3
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote

from makulore.db.database import (
    _SEARCH_INDEX_FTS_DDL,
    CURRENT_SCHEMA_VERSION,
    Database,
    is_legacy_fts_schema,
)
from makulore.models import (
    ALL_LINT_CHECKS,
    AskHydratedHeading,
    AskHydratedRecord,
    AskHydratedTitle,
    AskPrepareResponse,
    AskRetrievedRecord,
    AskRetrieveRequest,
    AskRetrieveResponse,
    AskTraceDetail,
    AskTraceSummary,
    AskTraceUpdate,
    BacklinkItem,
    CommitRequest,
    CommitResponse,
    CurationEntityType,
    CurationEvent,
    FolderCatalogItem,
    FolderDetail,
    FolderPromptItem,
    FolderTreeNode,
    FolderUpsert,
    HeadingCatalogItem,
    HeadingCatalogResponse,
    HeadingContextItem,
    HeadingContextRequest,
    HeadingNode,
    IngestionPlan,
    LinkedTitleItem,
    LintCategory,
    LintCheckCode,
    LintIssue,
    LintReport,
    LintSeverity,
    LintThresholds,
    RecordSummary,
    RecordUpdate,
    RecordWithTitle,
    SearchHit,
    SourceDetail,
    SourceSummary,
    TitleCatalogItem,
    TitleCreate,
    TitleDetail,
    TitleExtractionContext,
    TitleOutlineItem,
    TitleUpdate,
    TokenCreatedResponse,
    TokenInfo,
    UserPublic,
    ValidationEntryResult,
    ValidationReport,
    ValidationTitleResult,
)
from makulore.utils import (
    allocate_elastic_quota,
    extract_asset_refs,
    extract_local_image_uuids,
    truncate_text,
)

MAX_ASK_RECORDS = 500
ASK_HEADING_CAP_RATIO = 0.85


class ValidationError(ValueError):
    """Raised when input data or paths fail validation."""


class NotFoundError(LookupError):
    """Raised when a requested entity does not exist."""


class ConflictError(RuntimeError):
    """Raised on uniqueness or deduplication conflicts."""


class ForbiddenError(PermissionError):
    """Raised when the authenticated actor is not allowed to access or modify a resource."""


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _build_text_patch(
    old_text: str,
    new_text: str,
    *,
    context_lines: int = 2,
    max_chars: int = 4000,
) -> str:
    """Build a compact unified-diff patch (without file headers) between old_text and new_text."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile="",
            tofile="",
            lineterm="",
            n=context_lines,
        )
    )
    if len(diff_lines) >= 2 and diff_lines[0].startswith("---") and diff_lines[1].startswith("+++"):
        diff_lines = diff_lines[2:]
    patch = "\n".join(diff_lines)
    if not patch and old_text != new_text:
        patch = f"-{old_text}\n+{new_text}"
    if len(patch) > max_chars:
        patch = patch[:max_chars].rstrip() + "\n... (truncated)"
    return patch


def _preview_snippet(text: str, max_len: int = 180) -> str:
    """Return a compact single-line excerpt for creation snapshots."""
    return truncate_text(text or "", max_len)


_WINDOWS_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def normalize_folder_path(raw: str) -> str:
    """Normalize a title folder path to safe POSIX form without leading/trailing slashes."""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or cleaned == "/":
        return ""
    if ":" in cleaned:
        raise ValidationError(f"Invalid folder path (drive letters not allowed): {raw!r}")
    parts = [p.strip() for p in cleaned.split("/") if p.strip()]
    safe_parts: list[str] = []
    for part in parts:
        if part in {".", ".."} or part.startswith(".") or part.endswith("."):
            raise ValidationError(f"Invalid folder path segment {part!r} in {raw!r}")
        if part.lower().endswith(".md"):
            raise ValidationError(f"Folder segment cannot end with '.md': {part!r}")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", part):
            slug_part = re.sub(r"[^a-z0-9._-]+", "-", part.lower()).strip("-.")
            if not slug_part or slug_part in {".", ".."} or slug_part.endswith(".md"):
                raise ValidationError(f"Invalid folder path segment {part!r}")
            seg = slug_part
        else:
            seg = part.lower()
        if seg.split(".", 1)[0] in _WINDOWS_RESERVED_NAMES:
            raise ValidationError(f"Reserved folder name not allowed: {seg!r}")
        safe_parts.append(seg)
    if safe_parts == ["root"]:
        raise ValidationError("Folder name 'root' is reserved; leave path empty for Global / Root")
    return "/".join(safe_parts)


def normalize_slug(raw: str) -> str:
    """Normalize a title slug to lowercase kebab-case."""
    cleaned = raw.strip().lower().replace("_", "-")
    cleaned = re.sub(r"[^a-z0-9-]+", "-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if not cleaned:
        raise ValidationError(f"Slug cannot be empty (from {raw!r})")
    if cleaned in {".", ".."} or cleaned in _WINDOWS_RESERVED_NAMES:
        raise ValidationError(f"Invalid slug {raw!r}")
    return cleaned


def full_title_path(folder_path: str, slug: str) -> str:
    return f"{folder_path}/{slug}" if folder_path else slug


def title_markdown_relpath(folder_path: str, slug: str) -> str:
    return f"{full_title_path(folder_path, slug)}.md"


DEFAULT_PBKDF2_ITERATIONS = 310_000
LEGACY_PBKDF2_ITERATIONS = 120_000


def hash_password(password: str, *, iterations: int = DEFAULT_PBKDF2_ITERATIONS) -> str:
    if not password:
        return ""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations
    )
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or not password:
        return False
    parts = stored_hash.split("$")
    if parts[0] != "pbkdf2_sha256":
        return False
    if len(parts) == 3:
        _, salt, expected_hex = parts
        iterations = LEGACY_PBKDF2_ITERATIONS
    elif len(parts) == 4:
        _, raw_iters, salt, expected_hex = parts
        try:
            iterations = int(raw_iters)
        except ValueError:
            return False
        if iterations < 10_000:
            return False
    else:
        return False
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations
    )
    return hmac.compare_digest(dk.hex(), expected_hex)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _sanitize_fts_query(raw_query: str) -> str:
    tokens = [tok for tok in re.findall(r"\w+", raw_query)[:20] if tok]
    if not tokens:
        return ""
    return " ".join(f'"{tok}"*' if len(tok) >= 3 else f'"{tok}"' for tok in tokens)


def _fetch_in_chunks(
    conn: sqlite3.Connection,
    sql_template: str,
    ids: Sequence[str],
    *,
    prefix_params: tuple[Any, ...] = (),
    suffix_params: tuple[Any, ...] = (),
    chunk_size: int = 400,
) -> list[sqlite3.Row]:
    """Execute a `WHERE ... IN ({placeholders})` query safely in SQLite parameter chunks."""
    if not ids:
        return []
    rows: list[sqlite3.Row] = []
    for i in range(0, len(ids), chunk_size):
        chunk = ids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        sql = sql_template.format(placeholders=placeholders)
        rows.extend(conn.execute(sql, (*prefix_params, *chunk, *suffix_params)).fetchall())
    return rows


_ASK_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "after",
        "all",
        "also",
        "am",
        "an",
        "and",
        "any",
        "are",
        "aren",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "by",
        "can",
        "couldn",
        "could",
        "d",
        "did",
        "didn",
        "do",
        "does",
        "doesn",
        "doing",
        "don",
        "done",
        "during",
        "each",
        "for",
        "from",
        "get",
        "got",
        "had",
        "hadn",
        "has",
        "hasn",
        "have",
        "haven",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "isn",
        "it",
        "its",
        "just",
        "ll",
        "m",
        "me",
        "more",
        "most",
        "my",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "on",
        "only",
        "or",
        "other",
        "our",
        "ours",
        "out",
        "over",
        "re",
        "s",
        "she",
        "should",
        "shouldn",
        "so",
        "some",
        "such",
        "t",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "us",
        "ve",
        "very",
        "was",
        "wasn",
        "we",
        "were",
        "weren",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "won",
        "would",
        "wouldn",
        "you",
        "your",
        "yours",
    }
)


def _build_ask_fts_query(raw_query: str) -> str:
    """Build an exact-token OR FTS5 query for Q&A after stopword removal."""
    cleaned = re.sub(r"['’]s\b", "", raw_query, flags=re.IGNORECASE)
    raw_tokens = [tok.lower() for tok in re.findall(r"[^\W_]+", cleaned) if tok]
    if not raw_tokens:
        return ""
    filtered = [tok for tok in raw_tokens if tok not in _ASK_STOPWORDS]
    tokens = filtered or raw_tokens
    # Deduplicate preserving order before truncating to top 24 unique tokens
    unique_tokens = list(dict.fromkeys(tokens))[:24]
    return " OR ".join(f'"{tok}"' for tok in unique_tokens)


def _rrf_fuse(ranked_lists: list[list[str]], *, k: int = 60) -> dict[str, float]:
    """Combine ranked ID lists via Reciprocal Rank Fusion."""
    scores: dict[str, float] = {}
    for ranked in ranked_lists:
        for rank_idx, item_id in enumerate(ranked, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + (1.0 / (k + rank_idx))
    return scores


def _resolve_heading_paths(
    parent_and_name_by_id: dict[str, tuple[str | None, str]],
) -> dict[str, list[str]]:
    """Resolve full heading path segments for every heading ID in a map."""
    cache: dict[str, list[str]] = {}
    for hid in parent_and_name_by_id:
        chain: list[str] = []
        cur: str | None = hid
        visited: set[str] = set()
        while cur and cur in parent_and_name_by_id and cur not in visited:
            visited.add(cur)
            parent_id, name = parent_and_name_by_id[cur]
            chain.append(name)
            cur = parent_id
        chain.reverse()
        cache[hid] = chain
    return cache


def _collect_heading_ancestors(
    parent_by_id: dict[str, str | None], leaf_ids: Iterable[str]
) -> set[str]:
    """Collect leaf heading IDs and all their ancestor heading IDs."""
    ancestors: set[str] = set()
    for hid in leaf_ids:
        cur: str | None = hid
        visited: set[str] = set()
        while cur and cur in parent_by_id and cur not in visited:
            visited.add(cur)
            ancestors.add(cur)
            cur = parent_by_id[cur]
    return ancestors


def _expand_heading_subtrees(
    children_map: dict[str | None, list[str]], seed_ids: Sequence[str]
) -> set[str]:
    """Expand seed heading IDs downward to include all descendant heading IDs."""
    expanded: set[str] = set()
    stack = list(seed_ids)
    while stack:
        cur = stack.pop()
        if cur in expanded:
            continue
        expanded.add(cur)
        stack.extend(children_map.get(cur, []))
    return expanded


def _format_title_fts(
    folder_path: str, slug: str, name: str, description: str, system_prompt: str
) -> tuple[str, str]:
    """Return (body, metadata) strings for a title FTS entry."""
    t_path = full_title_path(folder_path, slug)
    return f"{name}\n{description}", f"{t_path} {system_prompt}"


def _format_record_fts_meta(row: sqlite3.Row) -> str:
    """Return metadata string for a record FTS entry."""
    return " ".join(
        filter(
            None,
            [
                row["uuid"],
                row["locator"],
                row["ingested_by"],
                row["source_title"],
                row["original_filename"],
                row["canonical_url"],
            ],
        )
    )


def _format_source_fts_meta(row: sqlite3.Row) -> str:
    """Return metadata string for a source FTS entry."""
    return " ".join(
        filter(
            None,
            [
                row["uuid"],
                row["original_filename"],
                row["canonical_url"],
                row["ingested_by"],
                row["metadata_json"],
            ],
        )
    )


def _folder_subtree_filter(col: str, folder_path: str) -> tuple[str, tuple[str, str, str]]:
    """Return an index-friendly SQL range predicate matching a folder and all nested subfolders."""
    return (
        f"({col} = ? OR ({col} >= ? AND {col} < ?))",
        (folder_path, f"{folder_path}/", f"{folder_path}0"),
    )


_TOKEN_WITH_USERNAME_SQL = """
    SELECT t.*, u.username
    FROM api_tokens t
    JOIN users u ON u.id = t.user_id
"""

_SOURCE_WITH_COUNT_SQL = """
    SELECT s.*, (SELECT COUNT(*) FROM records r WHERE r.source_id = s.uuid) AS rc
    FROM sources s
"""

_SOURCE_NO_CONTENT_SQL = """
    SELECT s.uuid, s.source_type, s.title, s.original_filename, s.stored_relpath,
           s.canonical_url, s.sha256, s.mime_type, s.size_bytes, s.parent_source_uuid,
           s.metadata_json, '' AS parsed_markdown, s.ingested_by, s.created_at,
           (SELECT COUNT(*) FROM records r WHERE r.source_id = s.uuid) AS rc
    FROM sources s
"""

_RECORD_WITH_TITLE_SQL = """
    SELECT r.*, t.name AS title_name, t.folder_path, t.slug,
           s.title AS source_title, s.source_type, s.canonical_url, s.original_filename
    FROM records r
    JOIN titles t ON t.id = r.title_id
    JOIN sources s ON s.uuid = r.source_id
"""


class MakuloreRepository:
    """High-level data access and transactional logic over SQLite."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Users & API Tokens
    # ------------------------------------------------------------------

    def count_users(self) -> int:
        with self.db.readonly() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()
            return int(row["c"])

    def create_user(
        self,
        username: str,
        display_name: str,
        email: str = "",
        role: str = "author",
        password: str = "",
    ) -> UserPublic:
        uname = username.strip().lower()
        if not re.fullmatch(r"[a-z0-9._-]{1,64}", uname):
            raise ValidationError(f"Invalid username: {username!r}")
        if role not in {"reader", "author", "admin"}:
            raise ValidationError(f"Invalid role: {role!r}")

        uid = str(uuid.uuid4())
        now = utc_now()
        pw_hash = hash_password(password)
        try:
            with self.db.connection() as conn:
                conn.execute(
                    """
                    INSERT INTO users (id, username, display_name, email, role, password_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (uid, uname, display_name.strip(), email.strip(), role, pw_hash, now),
                )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"Username {uname!r} already exists") from exc
        return UserPublic(
            id=uid,
            username=uname,
            display_name=display_name.strip(),
            email=email.strip(),
            role=role,  # type: ignore[arg-type]
            created_at=now,
        )

    def _row_to_user(self, row: sqlite3.Row) -> UserPublic:
        return UserPublic(
            id=row["id"],
            username=row["username"],
            display_name=row["display_name"],
            email=row["email"],
            role=row["role"],
            created_at=row["created_at"],
        )

    def get_user_by_id(self, user_id: str) -> UserPublic:
        with self.db.readonly() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"User {user_id!r} not found")
            return self._row_to_user(row)

    def get_user_with_password_fingerprint(self, user_id: str) -> tuple[UserPublic, str] | None:
        with self.db.readonly() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                return None
            pw_hash = str(row["password_hash"] or "")
            pfp = hashlib.sha256(pw_hash.encode("utf-8")).hexdigest()[:16]
            return self._row_to_user(row), pfp

    def get_user_password_fingerprint(self, user_id: str) -> str:
        with self.db.readonly() as conn:
            row = conn.execute(
                "SELECT password_hash FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"User {user_id!r} not found")
            pw_hash = str(row["password_hash"] or "")
            return hashlib.sha256(pw_hash.encode("utf-8")).hexdigest()[:16]

    def verify_user_credentials(self, username: str, password: str) -> UserPublic | None:
        with self.db.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username.strip().lower(),)
            ).fetchone()
            if row is None or not verify_password(password, row["password_hash"]):
                return None
            return self._row_to_user(row)

    def list_users(self) -> list[UserPublic]:
        with self.db.readonly() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY username ASC").fetchall()
            return [self._row_to_user(r) for r in rows]

    def update_user(
        self,
        user_id: str,
        *,
        display_name: str | None = None,
        email: str | None = None,
        role: str | None = None,
    ) -> UserPublic:
        if role is not None and role not in {"reader", "author", "admin"}:
            raise ValidationError(f"Invalid role: {role!r}")
        if display_name is not None and not display_name.strip():
            raise ValidationError("display_name cannot be empty")

        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"User {user_id!r} not found")

            new_display = display_name.strip() if display_name is not None else row["display_name"]
            new_email = email.strip() if email is not None else row["email"]
            new_role = role if role is not None else row["role"]

            if row["role"] == "admin" and new_role != "admin":
                self._ensure_not_last_admin(conn, "demote")

            conn.execute(
                "UPDATE users SET display_name = ?, email = ?, role = ? WHERE id = ?",
                (new_display, new_email, new_role, user_id),
            )
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            assert updated is not None
            return self._row_to_user(updated)

    def update_user_password(
        self,
        user_id: str,
        new_password: str,
        *,
        current_password: str = "",
        require_current: bool = False,
    ) -> None:
        if not new_password or not new_password.strip():
            raise ValidationError("Password cannot be empty")
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"User {user_id!r} not found")
            if require_current and row["password_hash"]:
                if not verify_password(current_password, row["password_hash"]):
                    raise ValidationError("Current password is incorrect")
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(new_password), user_id),
            )

    def _ensure_not_last_admin(self, conn: sqlite3.Connection, action: str) -> None:
        admin_count = int(
            conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0]
        )
        if admin_count <= 1:
            raise ValidationError(f"Cannot {action} the last remaining admin")

    def delete_user(self, user_id: str) -> bool:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"User {user_id!r} not found")
            if row["role"] == "admin":
                self._ensure_not_last_admin(conn, "delete")
            cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return cur.rowcount > 0

    def create_api_token(
        self,
        user_id: str,
        name: str = "cli-token",
        raw_token: str | None = None,
    ) -> TokenCreatedResponse:
        clean_name = name.strip()
        if not clean_name:
            raise ValidationError("Token name cannot be empty")
        token_value = raw_token or f"mk_{secrets.token_urlsafe(32)}"
        token_id = str(uuid.uuid4())
        now = utc_now()
        prefix = token_value[:10]
        t_hash = hash_token(token_value)
        with self.db.connection() as conn:
            user_row = conn.execute(
                "SELECT id, username FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if user_row is None:
                raise NotFoundError(f"User {user_id!r} not found")
            try:
                conn.execute(
                    """
                    INSERT INTO api_tokens (id, user_id, name, token_prefix, token_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (token_id, user_id, clean_name, prefix, t_hash, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError("API token already exists") from exc
        return TokenCreatedResponse(
            id=token_id,
            user_id=user_id,
            username=user_row["username"],
            name=clean_name,
            token_prefix=prefix,
            created_at=now,
            last_used_at=None,
            token=token_value,
        )

    def _row_to_token_info(self, row: sqlite3.Row) -> TokenInfo:
        return TokenInfo(
            id=row["id"],
            user_id=row["user_id"],
            username=row["username"],
            name=row["name"],
            token_prefix=row["token_prefix"],
            created_at=row["created_at"],
            last_used_at=row["last_used_at"],
        )

    def get_token(self, token_id: str) -> TokenInfo:
        with self.db.readonly() as conn:
            row = conn.execute(
                f"{_TOKEN_WITH_USERNAME_SQL} WHERE t.id = ?",
                (token_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Token {token_id!r} not found")
            return self._row_to_token_info(row)

    def list_tokens(self, user_id: str | None = None) -> list[TokenInfo]:
        with self.db.readonly() as conn:
            if user_id:
                rows = conn.execute(
                    f"{_TOKEN_WITH_USERNAME_SQL} WHERE t.user_id = ? ORDER BY t.created_at DESC",
                    (user_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"{_TOKEN_WITH_USERNAME_SQL} ORDER BY t.created_at DESC"
                ).fetchall()
            return [self._row_to_token_info(r) for r in rows]

    def count_tokens_by_user(self) -> dict[str, int]:
        with self.db.readonly() as conn:
            rows = conn.execute(
                "SELECT user_id, COUNT(*) AS c FROM api_tokens GROUP BY user_id"
            ).fetchall()
            return {str(r["user_id"]): int(r["c"]) for r in rows}

    def authenticate_token_with_id(self, raw_token: str) -> tuple[UserPublic, str] | None:
        if not raw_token:
            return None
        t_hash = hash_token(raw_token)
        with self.db.readonly() as conn:
            row = conn.execute(
                """
                SELECT u.*, t.id AS token_id, t.last_used_at
                FROM api_tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.token_hash = ?
                """,
                (t_hash,),
            ).fetchone()
            if row is None:
                return None
            user = self._row_to_user(row)
            token_id = str(row["token_id"])
            last_used = row["last_used_at"]

        should_touch = not last_used
        if last_used:
            try:
                prev_dt = datetime.fromisoformat(str(last_used).replace("Z", "+00:00"))
                should_touch = (datetime.now(UTC) - prev_dt).total_seconds() >= 60
            except ValueError:
                should_touch = True
        if should_touch:
            with self.db.connection() as conn:
                conn.execute(
                    "UPDATE api_tokens SET last_used_at = ? WHERE id = ?",
                    (utc_now(), token_id),
                )
        return user, token_id

    def authenticate_token(self, raw_token: str) -> UserPublic | None:
        res = self.authenticate_token_with_id(raw_token)
        return res[0] if res is not None else None

    def token_exists(self, token_id: str, user_id: str) -> bool:
        if not token_id or not user_id:
            return False
        with self.db.readonly() as conn:
            row = conn.execute(
                "SELECT 1 FROM api_tokens WHERE id = ? AND user_id = ?",
                (token_id, user_id),
            ).fetchone()
            return row is not None

    def delete_token(self, token_id: str) -> bool:
        with self.db.connection() as conn:
            cur = conn.execute("DELETE FROM api_tokens WHERE id = ?", (token_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Titles & Headings
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_title_ref(ref: str) -> tuple[str, str]:
        cleaned = re.sub(r"/+", "/", ref.strip().replace("\\", "/")).strip("/")
        cleaned = "/".join(part.strip() for part in cleaned.split("/") if part.strip())
        candidate = cleaned[:-3] if cleaned.lower().endswith(".md") else cleaned
        return cleaned, candidate

    def _resolve_title_row(self, conn: sqlite3.Connection, ref: str) -> sqlite3.Row | None:
        cleaned, candidate = self._clean_title_ref(ref)
        if not cleaned:
            return None
        row = conn.execute("SELECT * FROM titles WHERE id = ?", (cleaned,)).fetchone()
        if row is not None:
            return row

        # Try full path match (without trailing .md if passed)
        if "/" in candidate:
            folder_part, slug_part = candidate.rsplit("/", 1)
            row = conn.execute(
                "SELECT * FROM titles WHERE folder_path = ? AND slug = ?",
                (folder_part.lower(), slug_part.lower()),
            ).fetchone()
            if row is not None:
                return row
        else:
            slug_lower = candidate.lower()
            # 1. Active root title match first
            row = conn.execute(
                "SELECT * FROM titles WHERE folder_path = '' AND slug = ? AND status = 'active'",
                (slug_lower,),
            ).fetchone()
            if row is not None:
                return row
            # 2. Unique active bare slug across all folders
            active_rows = conn.execute(
                "SELECT * FROM titles WHERE slug = ? AND status = 'active'",
                (slug_lower,),
            ).fetchall()
            if len(active_rows) == 1:
                return active_rows[0]
            if len(active_rows) > 1:
                paths = [full_title_path(r["folder_path"], r["slug"]) for r in active_rows]
                raise ValidationError(
                    f"Ambiguous title reference {ref!r}; matches: {', '.join(paths)}"
                )
            # 3. Fallback to archived titles only when no active title matched
            row = conn.execute(
                "SELECT * FROM titles WHERE folder_path = '' AND slug = ?",
                (slug_lower,),
            ).fetchone()
            if row is not None:
                return row
            rows = conn.execute(
                "SELECT * FROM titles WHERE slug = ?",
                (slug_lower,),
            ).fetchall()
            if len(rows) == 1:
                return rows[0]
            if len(rows) > 1:
                paths = [full_title_path(r["folder_path"], r["slug"]) for r in rows]
                raise ValidationError(
                    f"Ambiguous title reference {ref!r}; matches: {', '.join(paths)}"
                )
        return None

    def _resolve_active_title(
        self, conn: sqlite3.Connection, ref: str, *, archived_error: str
    ) -> sqlite3.Row:
        row = self._resolve_title_row(conn, ref)
        if row is None:
            raise NotFoundError(f"Title {ref!r} not found")
        if row["status"] == "archived":
            raise ValidationError(archived_error)
        return row

    def _require_ask_trace(
        self,
        conn: sqlite3.Connection,
        ask_id: str,
        *,
        actor: str,
        is_admin: bool,
        action: str,
    ) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM ask_traces WHERE id = ?", (ask_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"Ask trace {ask_id!r} not found")
        if not is_admin and str(row["asked_by"]) != actor:
            raise ForbiddenError(f"You can only {action} your own ask trace")
        return row

    def _folder_exists(
        self,
        conn: sqlite3.Connection,
        norm_path: str,
        *,
        allow_root: bool = True,
        active_only: bool = False,
    ) -> bool:
        if not norm_path:
            return allow_root
        f_clause, f_params = _folder_subtree_filter("path", norm_path)
        if (
            conn.execute(
                f"SELECT 1 FROM folders WHERE {f_clause} LIMIT 1",
                f_params,
            ).fetchone()
            is not None
        ):
            return True
        return self._count_folder_titles(conn, norm_path, active_only=active_only) > 0

    def _validate_existing_non_root_folder(
        self, conn: sqlite3.Connection, norm_folder: str
    ) -> str | None:
        if not norm_folder:
            return "Root folder is not allowed; choose an existing folder created by an admin."
        if not self._folder_exists(conn, norm_folder, allow_root=False, active_only=True):
            return (
                f"Folder {norm_folder!r} does not exist. Choose an existing folder or ask an admin to create it."
            )
        return None

    def _create_title_in_conn(
        self,
        conn: sqlite3.Connection,
        data: TitleCreate,
        *,
        actor: str = "system",
        created_at: str | None = None,
        require_existing_folder: bool = False,
    ) -> tuple[str, str]:
        folder_path = normalize_folder_path(data.folder_path)
        slug = normalize_slug(data.slug or data.name)
        if folder_path == "" and slug == "batch":
            raise ValidationError(
                "Root-level slug 'batch' is reserved; choose a different slug or place it inside a folder"
            )
        if require_existing_folder:
            folder_err = self._validate_existing_non_root_folder(conn, folder_path)
            if folder_err is not None:
                raise ValidationError(folder_err)
        tid = str(uuid.uuid4())
        now = created_at or utc_now()
        clean_name = data.name.strip()
        fpath = full_title_path(folder_path, slug)
        try:
            conn.execute(
                """
                INSERT INTO titles (id, folder_path, slug, name, description, system_prompt, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    folder_path,
                    slug,
                    clean_name,
                    data.description.strip(),
                    data.system_prompt.strip(),
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"Title at path {fpath!r} already exists") from exc
        self._log_curation_event(
            conn,
            title_id=tid,
            record_uuid=None,
            entity_type="title",
            entity_id=tid,
            action="created",
            actor=actor,
            summary=f"Created Title {fpath}",
            changes={"full_path": fpath, "name": clean_name},
            created_at=now,
        )
        self._fts_upsert_title(conn, tid)
        return tid, fpath

    def create_title(
        self,
        data: TitleCreate,
        *,
        actor: str = "system",
        require_existing_folder: bool = False,
    ) -> TitleDetail:
        with self.db.connection() as conn:
            tid, _ = self._create_title_in_conn(
                conn,
                data,
                actor=actor,
                require_existing_folder=require_existing_folder,
            )
        return self.get_title_by_ref(tid)

    def get_title_by_ref(
        self,
        ref: str,
        include_inactive: bool = False,
        *,
        include_backlinks: bool = True,
    ) -> TitleDetail:
        with self.db.readonly() as conn:
            row = self._resolve_title_row(conn, ref)
            if row is None:
                raise NotFoundError(f"Title {ref!r} not found")
            return self._build_title_detail(
                conn,
                row,
                include_inactive=include_inactive,
                include_backlinks=include_backlinks,
            )

    def list_active_title_details(self) -> list[TitleDetail]:
        """Load full active TitleDetails for all active Titles in a single readonly snapshot."""
        with self.db.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM titles WHERE status = 'active' ORDER BY folder_path ASC, slug ASC"
            ).fetchall()
            return [
                self._build_title_detail(
                    conn, row, include_inactive=False, include_backlinks=False
                )
                for row in rows
            ]

    def get_navigation_data(self) -> tuple[list[TitleCatalogItem], list[FolderDetail]]:
        """Fetch active Title catalog and Folder list in one readonly transaction."""
        with self.db.readonly() as conn:
            catalog = self._list_titles_catalog_in_conn(conn, include_archived=False)
            folders = self._list_folders_in_conn(
                conn, counts=self._folder_counts_from_catalog(catalog)
            )
            return catalog, folders

    def get_titles_batch(
        self, refs: list[str], include_inactive: bool = False
    ) -> list[TitleDetail]:
        results: list[TitleDetail] = []
        seen_ids: set[str] = set()
        with self.db.readonly() as conn:
            for ref in refs:
                row = self._resolve_title_row(conn, ref)
                if row is None:
                    raise NotFoundError(f"Title {ref!r} not found")
                if row["id"] not in seen_ids:
                    seen_ids.add(row["id"])
                    results.append(
                        self._build_title_detail(conn, row, include_inactive=include_inactive)
                    )
        return results

    @staticmethod
    def _row_to_record_summary(
        rr: sqlite3.Row,
        heading_path: list[str],
        *,
        linked_titles: list[LinkedTitleItem] | None = None,
    ) -> RecordSummary:
        return RecordSummary(
            uuid=rr["uuid"],
            title_id=rr["title_id"],
            heading_id=rr["heading_id"],
            heading_path=heading_path,
            source_id=rr["source_id"],
            source_title=rr["source_title"],
            source_type=rr["source_type"],
            source_url=rr["canonical_url"],
            source_filename=rr["original_filename"],
            content_md=rr["content_md"],
            locator=rr["locator"],
            status=rr["status"],
            superseded_by_uuid=rr["superseded_by_uuid"],
            linked_titles=list(linked_titles) if linked_titles else [],
            ingested_by=rr["ingested_by"],
            created_at=rr["created_at"],
            updated_at=rr["updated_at"],
        )

    def _load_record_links_map(
        self,
        conn: sqlite3.Connection,
        record_uuids: Sequence[str],
        *,
        include_archived: bool = False,
    ) -> dict[str, list[LinkedTitleItem]]:
        if not record_uuids:
            return {}
        status_sql = "" if include_archived else "AND t.status = 'active'"
        rows = _fetch_in_chunks(
            conn,
            f"""
            SELECT rl.record_uuid, t.id, t.folder_path, t.slug, t.name, t.status
            FROM record_links rl
            JOIN titles t ON t.id = rl.target_title_id
            WHERE rl.record_uuid IN ({{placeholders}}) {status_sql}
            ORDER BY t.folder_path ASC, t.slug ASC
            """,
            sorted(set(record_uuids)),
        )
        by_rec: dict[str, list[LinkedTitleItem]] = {}
        for r in rows:
            by_rec.setdefault(str(r["record_uuid"]), []).append(
                LinkedTitleItem(
                    id=str(r["id"]),
                    full_path=full_title_path(r["folder_path"], r["slug"]),
                    name=str(r["name"]),
                    status=r["status"],
                )
            )
        return by_rec

    def _load_title_backlinks(
        self, conn: sqlite3.Connection, target_title_id: str
    ) -> list[BacklinkItem]:
        rows = conn.execute(
            """
            SELECT r.uuid, r.title_id, r.heading_id, r.content_md,
                   t.folder_path, t.slug, t.name AS title_name
            FROM record_links rl
            JOIN records r ON r.uuid = rl.record_uuid
            JOIN titles t ON t.id = r.title_id
            WHERE rl.target_title_id = ?
              AND r.status = 'active'
              AND t.status = 'active'
            ORDER BY t.folder_path ASC, t.slug ASC, r.created_at ASC
            """,
            (target_title_id,),
        ).fetchall()
        if not rows:
            return []
        hpath_map = self._batch_heading_paths_for_rows(conn, rows)
        return [
            BacklinkItem(
                record_uuid=str(r["uuid"]),
                source_title_id=str(r["title_id"]),
                source_title_full_path=full_title_path(r["folder_path"], r["slug"]),
                source_title_name=str(r["title_name"]),
                heading_path=list(hpath_map.get(str(r["heading_id"]), [])),
                snippet=_preview_snippet(str(r["content_md"]), max_len=140),
            )
            for r in rows
        ]

    def list_referencing_title_ids(self, target_title_refs: Sequence[str]) -> set[str]:
        """Return active Title IDs that have active records linking to any of target_title_refs."""
        if not target_title_refs:
            return set()
        with self.db.readonly() as conn:
            target_ids: list[str] = []
            for ref in target_title_refs:
                row = self._resolve_title_row(conn, ref)
                if row is not None:
                    target_ids.append(str(row["id"]))
            if not target_ids:
                return set()
            rows = _fetch_in_chunks(
                conn,
                """
                SELECT DISTINCT r.title_id
                FROM record_links rl
                JOIN records r ON r.uuid = rl.record_uuid
                JOIN titles t ON t.id = r.title_id
                WHERE rl.target_title_id IN ({placeholders})
                  AND r.status = 'active'
                  AND t.status = 'active'
                """,
                sorted(set(target_ids)),
            )
            return {str(r["title_id"]) for r in rows}

    def _build_title_detail(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        include_inactive: bool = False,
        *,
        include_backlinks: bool = True,
    ) -> TitleDetail:
        title_id = row["id"]
        h_rows = conn.execute(
            "SELECT * FROM headings WHERE title_id = ? ORDER BY sort_order ASC, created_at ASC",
            (title_id,),
        ).fetchall()

        status_clause = "" if include_inactive else "AND r.status = 'active'"
        r_rows = conn.execute(
            f"""
            SELECT r.*, s.title AS source_title, s.source_type, s.canonical_url, s.original_filename
            FROM records r
            JOIN sources s ON s.uuid = r.source_id
            WHERE r.title_id = ? {status_clause}
            ORDER BY r.created_at ASC
            """,
            (title_id,),
        ).fetchall()

        records_by_heading: dict[str, list[RecordSummary]] = {}
        heading_map = {
            str(h["id"]): (
                str(h["parent_heading_id"]) if h["parent_heading_id"] else None,
                str(h["name"]),
            )
            for h in h_rows
        }
        hpath_cache = _resolve_heading_paths(heading_map)
        links_map = self._load_record_links_map(
            conn, [str(rr["uuid"]) for rr in r_rows], include_archived=include_inactive
        )

        for rr in r_rows:
            hid = str(rr["heading_id"])
            rec = self._row_to_record_summary(
                rr,
                list(hpath_cache.get(hid, [])),
                linked_titles=links_map.get(str(rr["uuid"]), []),
            )
            records_by_heading.setdefault(hid, []).append(rec)

        children_map: dict[str | None, list[sqlite3.Row]] = {}
        for hr in h_rows:
            children_map.setdefault(hr["parent_heading_id"], []).append(hr)

        def build_nodes(parent_id: str | None, level: int, prefix_path: list[str]) -> list[HeadingNode]:
            nodes: list[HeadingNode] = []
            for hr in children_map.get(parent_id, []):
                cur_path = [*prefix_path, hr["name"]]
                children = build_nodes(hr["id"], level + 1, cur_path)
                recs = records_by_heading.get(hr["id"], [])
                if not include_inactive and not recs and not children:
                    continue
                node = HeadingNode(
                    id=hr["id"],
                    title_id=hr["title_id"],
                    parent_heading_id=hr["parent_heading_id"],
                    name=hr["name"],
                    path=cur_path,
                    level=min(level, 6),
                    sort_order=hr["sort_order"],
                    created_at=hr["created_at"],
                    children=children,
                    records=recs,
                )
                nodes.append(node)
            return nodes

        folder_path = row["folder_path"]
        slug = row["slug"]
        inherited = self._get_inherited_folder_prompts(conn, folder_path)
        effective_prompt = self._compose_effective_prompt(
            inherited, row["name"], row["system_prompt"]
        )
        return TitleDetail(
            id=title_id,
            folder_path=folder_path,
            slug=slug,
            full_path=full_title_path(folder_path, slug),
            name=row["name"],
            description=row["description"],
            system_prompt=row["system_prompt"],
            inherited_prompts=inherited,
            effective_system_prompt=effective_prompt,
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            headings=build_nodes(None, 2, []),
            backlinks=(
                self._load_title_backlinks(conn, title_id) if include_backlinks else []
            ),
            markdown_relpath=title_markdown_relpath(folder_path, slug),
        )

    @staticmethod
    def _folder_ancestors(folder_path: str) -> list[str]:
        """Return folder paths from root ('') down to folder_path inclusive."""
        paths = [""]
        if not folder_path:
            return paths
        acc = ""
        for part in folder_path.split("/"):
            acc = f"{acc}/{part}" if acc else part
            paths.append(acc)
        return paths

    def _get_inherited_folder_prompts(
        self, conn: sqlite3.Connection, folder_path: str
    ) -> list[FolderPromptItem]:
        ancestors = self._folder_ancestors(folder_path)
        placeholders = ",".join("?" for _ in ancestors)
        rows = conn.execute(
            f"SELECT path, description, system_prompt FROM folders WHERE path IN ({placeholders})",
            tuple(ancestors),
        ).fetchall()
        by_path = {r["path"]: r for r in rows}
        items: list[FolderPromptItem] = []
        for p in ancestors:
            r = by_path.get(p)
            if r is not None and (r["system_prompt"].strip() or r["description"].strip()):
                items.append(
                    FolderPromptItem(
                        path=p,
                        description=r["description"],
                        system_prompt=r["system_prompt"],
                    )
                )
        return items

    @staticmethod
    def _compose_effective_prompt(
        inherited: list[FolderPromptItem], title_name: str, title_prompt: str
    ) -> str:
        prompt_layers: list[str] = []
        for item in inherited:
            if not item.system_prompt.strip():
                continue
            label = (
                "[Global Folder Prompt]"
                if item.path == ""
                else f"[Folder Prompt: {item.path}]"
            )
            prompt_layers.append(f"{label}\n{item.system_prompt.strip()}")
        if not prompt_layers:
            return title_prompt.strip()
        if title_prompt.strip():
            prompt_layers.append(f"[Title Prompt: {title_name}]\n{title_prompt.strip()}")
        return "\n\n".join(prompt_layers)

    @classmethod
    def _folder_counts_from_catalog(cls, catalog: Sequence[TitleCatalogItem]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in catalog:
            if item.status != "active":
                continue
            for anc in cls._folder_ancestors(item.folder_path):
                counts[anc] = counts.get(anc, 0) + 1
        return counts

    @staticmethod
    def _count_folder_titles(
        conn: sqlite3.Connection, norm_path: str, *, active_only: bool = True
    ) -> int:
        status_sql = "status = 'active'" if active_only else "1 = 1"
        if norm_path:
            w_clause, w_params = _folder_subtree_filter("folder_path", norm_path)
            return int(
                conn.execute(
                    f"SELECT COUNT(*) FROM titles WHERE {status_sql} AND {w_clause}",
                    w_params,
                ).fetchone()[0]
            )
        return int(
            conn.execute(f"SELECT COUNT(*) FROM titles WHERE {status_sql}").fetchone()[0]
        )

    def _compute_folder_title_counts(
        self, conn: sqlite3.Connection, *, include_archived: bool = False
    ) -> dict[str, int]:
        counts: dict[str, int] = {}
        sql = (
            "SELECT folder_path FROM titles"
            if include_archived
            else "SELECT folder_path FROM titles WHERE status = 'active'"
        )
        rows = conn.execute(sql).fetchall()
        for r in rows:
            for anc in self._folder_ancestors(r["folder_path"]):
                counts[anc] = counts.get(anc, 0) + 1
        return counts

    def upsert_folder(self, data: FolderUpsert) -> FolderDetail:
        norm_path = normalize_folder_path(data.path)
        now = utc_now()
        with self.db.connection() as conn:
            existing = conn.execute(
                "SELECT description, system_prompt FROM folders WHERE path = ?",
                (norm_path,),
            ).fetchone()
            desc = (
                data.description.strip()
                if data.description is not None
                else (str(existing["description"]) if existing else "")
            )
            prompt = (
                data.system_prompt.strip()
                if data.system_prompt is not None
                else (str(existing["system_prompt"]) if existing else "")
            )
            conn.execute(
                """
                INSERT INTO folders (path, description, system_prompt, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    description = excluded.description,
                    system_prompt = excluded.system_prompt,
                    updated_at = excluded.updated_at
                """,
                (norm_path, desc, prompt, now, now),
            )
            t_count = self._count_folder_titles(conn, norm_path, active_only=True)
            row = conn.execute(
                "SELECT * FROM folders WHERE path = ?", (norm_path,)
            ).fetchone()
            assert row is not None
            return FolderDetail(
                path=row["path"],
                description=row["description"],
                system_prompt=row["system_prompt"],
                title_count=t_count,
                updated_at=row["updated_at"],
            )

    def rename_folder(
        self,
        old_path: str,
        new_path: str,
        *,
        description: str | None = None,
        system_prompt: str | None = None,
        actor: str = "system",
    ) -> tuple[FolderDetail, list[tuple[str, str]]]:
        """Rename or move a non-root folder, relocating nested subfolders and Titles."""
        old_norm = normalize_folder_path(old_path)
        if not old_norm:
            raise ValidationError("Cannot rename the root folder")
        new_norm = normalize_folder_path(new_path)
        if not new_norm:
            raise ValidationError("Target folder path cannot be empty (root)")
        if new_norm.startswith(f"{old_norm}/"):
            raise ValidationError("Cannot move a folder inside itself")

        now = utc_now()
        old_f_sql, old_f_params = _folder_subtree_filter("path", old_norm)
        old_t_sql, old_t_params = _folder_subtree_filter("folder_path", old_norm)
        new_f_sql, new_f_params = _folder_subtree_filter("path", new_norm)
        new_t_sql, new_t_params = _folder_subtree_filter("folder_path", new_norm)

        def _remap(p: str) -> str:
            return new_norm if p == old_norm else f"{new_norm}{p[len(old_norm):]}"

        moved_titles: list[tuple[str, str]] = []
        with self.db.connection() as conn:
            folder_rows = conn.execute(
                f"SELECT * FROM folders WHERE {old_f_sql}",
                old_f_params,
            ).fetchall()
            title_rows = conn.execute(
                f"SELECT * FROM titles WHERE {old_t_sql}",
                old_t_params,
            ).fetchall()

            if not folder_rows and not title_rows:
                raise NotFoundError(f"Folder {old_norm!r} not found")

            if old_norm == new_norm:
                root_row = next((r for r in folder_rows if r["path"] == old_norm), None)
                if description is not None or system_prompt is not None:
                    desc_val = (
                        description.strip()
                        if description is not None
                        else (root_row["description"] if root_row else "")
                    )
                    prompt_val = (
                        system_prompt.strip()
                        if system_prompt is not None
                        else (root_row["system_prompt"] if root_row else "")
                    )
                    conn.execute(
                        """
                        INSERT INTO folders (path, description, system_prompt, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(path) DO UPDATE SET
                            description = excluded.description,
                            system_prompt = excluded.system_prompt,
                            updated_at = excluded.updated_at
                        """,
                        (old_norm, desc_val, prompt_val, now, now),
                    )
                updated_row = conn.execute(
                    "SELECT * FROM folders WHERE path = ?", (old_norm,)
                ).fetchone()
                return (
                    FolderDetail(
                        path=old_norm,
                        description=updated_row["description"] if updated_row else "",
                        system_prompt=updated_row["system_prompt"] if updated_row else "",
                        title_count=sum(1 for tr in title_rows if tr["status"] == "active"),
                        updated_at=updated_row["updated_at"] if updated_row else "",
                    ),
                    [],
                )

            conflict_folder = conn.execute(
                f"SELECT path FROM folders WHERE {new_f_sql} AND NOT {old_f_sql} LIMIT 1",
                (*new_f_params, *old_f_params),
            ).fetchone()
            if conflict_folder is not None:
                raise ConflictError(f"Target folder {new_norm!r} already exists")

            conflict_title = conn.execute(
                f"SELECT folder_path, slug FROM titles WHERE {new_t_sql} AND NOT {old_t_sql} LIMIT 1",
                (*new_t_params, *old_t_params),
            ).fetchone()
            if conflict_title is not None:
                raise ConflictError(f"Target folder {new_norm!r} already exists")

            conn.execute(f"DELETE FROM folders WHERE {old_f_sql}", old_f_params)
            has_root_folder_row = any(r["path"] == old_norm for r in folder_rows)
            for fr in folder_rows:
                dest_fp = _remap(str(fr["path"]))
                is_target_root = fr["path"] == old_norm
                desc_val = (
                    description.strip()
                    if (is_target_root and description is not None)
                    else fr["description"]
                )
                prompt_val = (
                    system_prompt.strip()
                    if (is_target_root and system_prompt is not None)
                    else fr["system_prompt"]
                )
                conn.execute(
                    """
                    INSERT INTO folders (path, description, system_prompt, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (dest_fp, desc_val, prompt_val, fr["created_at"], now),
                )
            if not has_root_folder_row and (description is not None or system_prompt is not None):
                conn.execute(
                    """
                    INSERT INTO folders (path, description, system_prompt, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        new_norm,
                        description.strip() if description is not None else "",
                        system_prompt.strip() if system_prompt is not None else "",
                        now,
                        now,
                    ),
                )

            for tr in title_rows:
                tid = str(tr["id"])
                old_fp = str(tr["folder_path"])
                new_fp = _remap(old_fp)
                old_relpath = title_markdown_relpath(old_fp, str(tr["slug"]))
                conn.execute(
                    "UPDATE titles SET folder_path = ?, updated_at = ? WHERE id = ?",
                    (new_fp, now, tid),
                )
                self._log_curation_event(
                    conn,
                    title_id=tid,
                    record_uuid=None,
                    entity_type="title",
                    entity_id=tid,
                    action="updated",
                    actor=actor,
                    summary=f"Moved folder ({old_norm} -> {new_norm})",
                    changes={"folder_path": {"old": old_fp, "new": new_fp}},
                    created_at=now,
                )
                self._fts_upsert_title(conn, tid)
                moved_titles.append((tid, old_relpath))

            new_row = conn.execute(
                "SELECT * FROM folders WHERE path = ?", (new_norm,)
            ).fetchone()
            return (
                FolderDetail(
                    path=new_norm,
                    description=new_row["description"] if new_row else "",
                    system_prompt=new_row["system_prompt"] if new_row else "",
                    title_count=sum(1 for tr in title_rows if tr["status"] == "active"),
                    updated_at=new_row["updated_at"] if new_row else "",
                ),
                moved_titles,
            )

    def get_folder(self, folder_path: str) -> FolderDetail:
        norm_path = normalize_folder_path(folder_path)
        with self.db.readonly() as conn:
            t_count = self._count_folder_titles(conn, norm_path, active_only=True)
            row = conn.execute(
                "SELECT * FROM folders WHERE path = ?", (norm_path,)
            ).fetchone()
            if row is not None:
                return FolderDetail(
                    path=row["path"],
                    description=row["description"],
                    system_prompt=row["system_prompt"],
                    title_count=t_count,
                    updated_at=row["updated_at"],
                )
            if self._folder_exists(conn, norm_path):
                return FolderDetail(
                    path=norm_path,
                    description="",
                    system_prompt="",
                    title_count=t_count,
                    updated_at="",
                )
            raise NotFoundError(f"Folder {norm_path!r} not found")

    def _list_folders_in_conn(
        self, conn: sqlite3.Connection, counts: dict[str, int] | None = None
    ) -> list[FolderDetail]:
        resolved_counts = counts if counts is not None else self._compute_folder_title_counts(conn)
        explicit_rows = {
            r["path"]: r
            for r in conn.execute("SELECT * FROM folders ORDER BY path ASC").fetchall()
        }
        explicit_ancestors: set[str] = set()
        for p in explicit_rows:
            explicit_ancestors.update(self._folder_ancestors(p))
        all_paths = sorted(set(resolved_counts.keys()) | explicit_ancestors | {""})
        result: list[FolderDetail] = []
        for p in all_paths:
            r = explicit_rows.get(p)
            result.append(
                FolderDetail(
                    path=p,
                    description=r["description"] if r else "",
                    system_prompt=r["system_prompt"] if r else "",
                    title_count=resolved_counts.get(p, 0),
                    updated_at=r["updated_at"] if r else "",
                )
            )
        return result

    def list_folders(self) -> list[FolderDetail]:
        with self.db.readonly() as conn:
            return self._list_folders_in_conn(conn)

    def delete_folder_metadata(self, folder_path: str) -> bool:
        norm_path = normalize_folder_path(folder_path)
        with self.db.connection() as conn:
            cur = conn.execute("DELETE FROM folders WHERE path = ?", (norm_path,))
            return cur.rowcount > 0

    def delete_empty_folder(self, folder_path: str) -> bool:
        norm_path = normalize_folder_path(folder_path)
        if not norm_path:
            raise ValidationError("Cannot delete root folder")
        with self.db.connection() as conn:
            t_sql, t_params = _folder_subtree_filter("folder_path", norm_path)
            t_count = int(
                conn.execute(f"SELECT COUNT(*) FROM titles WHERE {t_sql}", t_params).fetchone()[0]
            )
            if t_count > 0:
                raise ValidationError("Cannot delete a folder that still contains titles")
            f_sql, f_params = _folder_subtree_filter("path", norm_path)
            cur = conn.execute(f"DELETE FROM folders WHERE {f_sql}", f_params)
            return cur.rowcount > 0

    def _list_titles_catalog_in_conn(
        self, conn: sqlite3.Connection, *, include_archived: bool = False
    ) -> list[TitleCatalogItem]:
        where_sql = "" if include_archived else "WHERE t.status = 'active'"
        rows = conn.execute(
            f"""
            SELECT t.*, COALESCE(rc_agg.rc, 0) AS record_count
            FROM titles t
            LEFT JOIN (
                SELECT title_id, COUNT(*) AS rc
                FROM records
                WHERE status = 'active'
                GROUP BY title_id
            ) rc_agg ON rc_agg.title_id = t.id
            {where_sql}
            ORDER BY t.folder_path ASC, t.slug ASC
            """
        ).fetchall()
        return [
            TitleCatalogItem(
                id=r["id"],
                folder_path=r["folder_path"],
                slug=r["slug"],
                full_path=full_title_path(r["folder_path"], r["slug"]),
                name=r["name"],
                description=r["description"],
                updated_at=r["updated_at"],
                record_count=int(r["record_count"]),
                status=r["status"],
            )
            for r in rows
        ]

    def list_titles_catalog(self, *, include_archived: bool = False) -> list[TitleCatalogItem]:
        with self.db.readonly() as conn:
            return self._list_titles_catalog_in_conn(conn, include_archived=include_archived)

    def build_folder_tree(
        self,
        *,
        catalog: list[TitleCatalogItem] | None = None,
        folders: list[FolderDetail] | None = None,
    ) -> list[FolderTreeNode]:
        if catalog is None or folders is None:
            with self.db.readonly() as conn:
                if catalog is None:
                    catalog = self._list_titles_catalog_in_conn(conn, include_archived=False)
                if folders is None:
                    counts = self._folder_counts_from_catalog(catalog)
                    folders = self._list_folders_in_conn(conn, counts=counts)
        folder_meta = {f.path: f for f in folders}
        root_children: list[FolderTreeNode] = []
        folder_nodes: dict[str, FolderTreeNode] = {}

        def get_or_create_folder(folder_path: str) -> list[FolderTreeNode]:
            if not folder_path:
                return root_children
            parts = folder_path.split("/")
            cur_list = root_children
            acc = ""
            for part in parts:
                acc = f"{acc}/{part}" if acc else part
                node = folder_nodes.get(acc)
                if node is None:
                    f_info = folder_meta.get(acc)
                    node = FolderTreeNode(
                        name=part,
                        kind="folder",
                        path=acc,
                        folder_path=acc.rsplit("/", 1)[0] if "/" in acc else "",
                        description=f_info.description if f_info else "",
                        has_system_prompt=bool(f_info and f_info.system_prompt.strip()),
                        title_count=f_info.title_count if f_info else 0,
                        children=[],
                    )
                    folder_nodes[acc] = node
                    cur_list.append(node)
                cur_list = node.children
            return cur_list

        for f_path in folder_meta:
            if f_path:
                get_or_create_folder(f_path)

        for item in catalog:
            if item.status != "active":
                continue
            target_list = get_or_create_folder(item.folder_path)
            target_list.append(
                FolderTreeNode(
                    name=item.name,
                    kind="title",
                    path=item.full_path,
                    folder_path=item.folder_path,
                    title_id=item.id,
                    description=item.description,
                    record_count=item.record_count,
                )
            )

        def sort_tree(nodes: list[FolderTreeNode]) -> None:
            nodes.sort(key=lambda n: (0 if n.kind == "folder" else 1, n.name.lower()))
            for n in nodes:
                if n.children:
                    sort_tree(n.children)

        sort_tree(root_children)
        return root_children

    def update_title(
        self, title_id: str, data: TitleUpdate, *, actor: str = "system"
    ) -> tuple[TitleDetail, str]:
        with self.db.connection() as conn:
            row = self._resolve_title_row(conn, title_id)
            if row is None:
                raise NotFoundError(f"Title {title_id!r} not found")

            old_relpath = title_markdown_relpath(row["folder_path"], row["slug"])
            new_folder = (
                normalize_folder_path(data.folder_path)
                if data.folder_path is not None
                else row["folder_path"]
            )
            new_slug = normalize_slug(data.slug) if data.slug is not None else row["slug"]
            if new_folder == "" and new_slug == "batch":
                raise ValidationError(
                    "Root-level slug 'batch' is reserved; choose a different slug or place it inside a folder"
                )
            new_name = data.name.strip() if data.name is not None else row["name"]
            new_desc = data.description.strip() if data.description is not None else row["description"]
            new_prompt = (
                data.system_prompt.strip()
                if data.system_prompt is not None
                else row["system_prompt"]
            )
            new_status = data.status if data.status is not None else row["status"]
            now = utc_now()

            changes: dict[str, Any] = {}
            if new_name != row["name"]:
                changes["name"] = {"old": row["name"], "new": new_name}
            if new_folder != row["folder_path"]:
                changes["folder_path"] = {
                    "old": row["folder_path"] or "(root)",
                    "new": new_folder or "(root)",
                }
            if new_slug != row["slug"]:
                changes["slug"] = {"old": row["slug"], "new": new_slug}
            if new_desc != row["description"]:
                changes["description"] = {
                    "diff": _build_text_patch(row["description"], new_desc)
                }
            if new_prompt != row["system_prompt"]:
                changes["system_prompt"] = {
                    "diff": _build_text_patch(row["system_prompt"], new_prompt)
                }
            if new_status != row["status"]:
                changes["status"] = {"old": row["status"], "new": new_status}

            if not changes:
                return self._build_title_detail(conn, row), ""

            try:
                conn.execute(
                    """
                    UPDATE titles
                    SET folder_path = ?, slug = ?, name = ?, description = ?, system_prompt = ?, status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_folder,
                        new_slug,
                        new_name,
                        new_desc,
                        new_prompt,
                        new_status,
                        now,
                        row["id"],
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    f"Another title already exists at {full_title_path(new_folder, new_slug)!r}"
                ) from exc

            if set(changes.keys()) == {"status"}:
                action = "archived" if new_status == "archived" else "restored"
                summary = "Archived title" if action == "archived" else "Restored title"
            else:
                action = "updated"
                summary = f"Updated title ({', '.join(changes.keys())})"
            self._log_curation_event(
                conn,
                title_id=str(row["id"]),
                record_uuid=None,
                entity_type="title",
                entity_id=str(row["id"]),
                action=action,
                actor=actor,
                summary=summary,
                changes=changes,
                created_at=now,
            )

            if new_status == "archived":
                self._fts_delete_title(conn, row["id"])
            elif row["status"] == "archived" and new_status == "active":
                self._fts_upsert_title(conn, row["id"])
                active_recs = conn.execute(
                    "SELECT uuid FROM records WHERE title_id = ? AND status = 'active'",
                    (row["id"],),
                ).fetchall()
                for rec_r in active_recs:
                    self._fts_upsert_record(conn, str(rec_r["uuid"]))
                self._fts_sync_title_headings(conn, row["id"])
            else:
                self._fts_upsert_title(conn, row["id"])
                if new_name != row["name"]:
                    self._fts_sync_title_headings(conn, row["id"])
            updated_row = conn.execute("SELECT * FROM titles WHERE id = ?", (row["id"],)).fetchone()
            assert updated_row is not None
            return self._build_title_detail(conn, updated_row), old_relpath

    def delete_title_with_refs(self, title_id: str) -> tuple[str, set[str]]:
        """Delete a title atomically and return `(markdown_relpath, referencing_title_ids)`."""
        with self.db.connection() as conn:
            row = self._resolve_title_row(conn, title_id)
            if row is None:
                raise NotFoundError(f"Title {title_id!r} not found")
            tid = str(row["id"])
            relpath = title_markdown_relpath(row["folder_path"], row["slug"])
            ref_rows = conn.execute(
                """
                SELECT DISTINCT r.title_id
                FROM record_links rl
                JOIN records r ON r.uuid = rl.record_uuid
                JOIN titles t ON t.id = r.title_id
                WHERE rl.target_title_id = ?
                  AND r.status = 'active'
                  AND t.status = 'active'
                  AND r.title_id != ?
                """,
                (tid, tid),
            ).fetchall()
            referencing_title_ids = {str(r["title_id"]) for r in ref_rows}
            # Preserve historical curation events for records that were previously moved to other titles
            conn.execute(
                """
                UPDATE curation_events
                SET title_id = NULL
                WHERE title_id = ?
                  AND record_uuid IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM records r
                      WHERE r.uuid = curation_events.record_uuid AND r.title_id != ?
                  )
                """,
                (tid, tid),
            )
            self._fts_delete_title(conn, tid)
            conn.execute("DELETE FROM titles WHERE id = ?", (tid,))
            return relpath, referencing_title_ids

    def delete_title(self, title_id: str) -> str:
        relpath, _ = self.delete_title_with_refs(title_id)
        return relpath

    def _find_heading_child(
        self,
        conn: sqlite3.Connection,
        title_id: str,
        parent_id: str | None,
        name: str,
    ) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT id FROM headings
            WHERE title_id = ?
              AND COALESCE(parent_heading_id, '') = COALESCE(?, '')
              AND lower(name) = lower(?)
            """,
            (title_id, parent_id, name),
        ).fetchone()

    def ensure_heading_path(
        self,
        conn: sqlite3.Connection,
        title_id: str,
        heading_path: list[str],
        *,
        actor: str | None = None,
        created_at: str | None = None,
    ) -> tuple[str, list[str]]:
        if not heading_path:
            raise ValidationError("heading_path must contain at least one heading")
        parent_id: str | None = None
        created_names: list[str] = []
        path_so_far: list[str] = []
        now = created_at or utc_now()

        for raw_segment in heading_path:
            seg = raw_segment.strip()
            if not seg:
                raise ValidationError("Heading segment cannot be blank")
            path_so_far.append(seg)
            row = self._find_heading_child(conn, title_id, parent_id, seg)
            if row is not None:
                parent_id = row["id"]
            else:
                hid = str(uuid.uuid4())
                max_row = conn.execute(
                    """
                    SELECT COALESCE(MAX(sort_order), -1) AS m
                    FROM headings
                    WHERE title_id = ? AND COALESCE(parent_heading_id, '') = COALESCE(?, '')
                    """,
                    (title_id, parent_id),
                ).fetchone()
                next_order = int(max_row["m"]) + 1 if max_row else 0
                conn.execute(
                    """
                    INSERT INTO headings (id, title_id, parent_heading_id, name, sort_order, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (hid, title_id, parent_id, seg, next_order, now),
                )
                created_names.append(seg)
                if actor is not None:
                    full_hpath = " / ".join(path_so_far)
                    self._log_curation_event(
                        conn,
                        title_id=title_id,
                        record_uuid=None,
                        entity_type="heading",
                        entity_id=hid,
                        action="created",
                        actor=actor,
                        summary=f"Created heading '{full_hpath}'",
                        changes={"heading": full_hpath},
                        created_at=now,
                    )
                parent_id = hid

        assert parent_id is not None
        return parent_id, created_names

    def _prune_empty_headings(
        self,
        conn: sqlite3.Connection,
        title_id: str,
        *,
        actor: str | None = None,
        created_at: str | None = None,
    ) -> list[str]:
        """Recursively remove headings under title_id that have no records and no child headings."""
        removed: list[str] = []
        while True:
            rows = conn.execute(
                """
                SELECT h.id
                FROM headings h
                WHERE h.title_id = ?
                  AND NOT EXISTS (SELECT 1 FROM records r WHERE r.heading_id = h.id)
                  AND NOT EXISTS (SELECT 1 FROM headings c WHERE c.parent_heading_id = h.id)
                """,
                (title_id,),
            ).fetchall()
            if not rows:
                break
            for r in rows:
                hid = str(r["id"])
                full_hpath = (
                    " / ".join(self._compute_heading_path(conn, hid))
                    if actor is not None
                    else ""
                )
                conn.execute("DELETE FROM headings WHERE id = ?", (hid,))
                self._fts_delete_entity(conn, "heading", hid)
                if actor is not None:
                    self._log_curation_event(
                        conn,
                        title_id=title_id,
                        record_uuid=None,
                        entity_type="heading",
                        entity_id=hid,
                        action="deleted",
                        actor=actor,
                        summary=f"Auto-removed empty heading '{full_hpath}'",
                        changes={"heading": full_hpath, "reason": "empty_heading"},
                        created_at=created_at,
                    )
                removed.append(hid)
        return removed

    def reorder_headings(
        self,
        title_id: str,
        parent_heading_id: str | None,
        heading_ids: list[str],
        *,
        actor: str = "system",
    ) -> str:
        """Persist a new sibling heading sort_order under a Title and optional parent heading."""
        if not heading_ids:
            raise ValidationError("heading_ids cannot be empty")
        if len(heading_ids) != len(set(heading_ids)):
            raise ValidationError("heading_ids must not contain duplicates")

        clean_parent = parent_heading_id.strip() if parent_heading_id else None
        if clean_parent == "":
            clean_parent = None

        now = utc_now()
        with self.db.connection() as conn:
            t_row = self._resolve_active_title(
                conn,
                title_id,
                archived_error=f"Title {title_id!r} is archived and its headings cannot be modified",
            )
            resolved_title_id = str(t_row["id"])

            sibling_rows = conn.execute(
                """
                SELECT id, name FROM headings
                WHERE title_id = ?
                  AND COALESCE(parent_heading_id, '') = COALESCE(?, '')
                ORDER BY sort_order ASC, created_at ASC
                """,
                (resolved_title_id, clean_parent),
            ).fetchall()
            existing_ids = [str(r["id"]) for r in sibling_rows]
            name_by_id = {str(r["id"]): str(r["name"]) for r in sibling_rows}
            existing_set = set(existing_ids)

            unknown = [hid for hid in heading_ids if hid not in existing_set]
            if unknown:
                raise ValidationError(
                    f"Heading(s) not found under this parent in title {resolved_title_id!r}: {', '.join(unknown)}"
                )

            seen = set(heading_ids)
            final_order = [*heading_ids, *(hid for hid in existing_ids if hid not in seen)]
            for idx, hid in enumerate(final_order):
                conn.execute("UPDATE headings SET sort_order = ? WHERE id = ?", (idx, hid))
            if final_order != existing_ids:
                parent_label = (
                    " / ".join(self._compute_heading_path(conn, clean_parent))
                    if clean_parent
                    else "(root)"
                )
                self._log_curation_event(
                    conn,
                    title_id=resolved_title_id,
                    record_uuid=None,
                    entity_type="heading",
                    entity_id=clean_parent or resolved_title_id,
                    action="reordered",
                    actor=actor,
                    summary=f"Reordered headings under {parent_label}",
                    changes={
                        "parent": parent_label,
                        "order": {
                            "old": [name_by_id[hid] for hid in existing_ids],
                            "new": [name_by_id[hid] for hid in final_order],
                        },
                    },
                    created_at=now,
                )
                conn.execute("UPDATE titles SET updated_at = ? WHERE id = ?", (now, resolved_title_id))
            return resolved_title_id

    def move_heading(
        self,
        title_id: str,
        heading_id: str,
        new_parent_heading_id: str | None,
        position: int | None = None,
        *,
        before_heading_id: str | None = None,
        after_heading_id: str | None = None,
        actor: str = "system",
    ) -> str:
        """Move a heading to a new parent (or root) and position, preserving subtree records."""
        clean_heading = heading_id.strip()
        if not clean_heading:
            raise ValidationError("heading_id cannot be empty")

        clean_parent = new_parent_heading_id.strip() if new_parent_heading_id else None
        if clean_parent == "":
            clean_parent = None

        clean_before = before_heading_id.strip() if before_heading_id else ""
        clean_after = after_heading_id.strip() if after_heading_id else ""
        if clean_before and clean_after:
            raise ValidationError("Specify at most one of before_heading_id or after_heading_id")

        now = utc_now()
        with self.db.connection() as conn:
            t_row = self._resolve_active_title(
                conn,
                title_id,
                archived_error=f"Title {title_id!r} is archived and its headings cannot be modified",
            )
            resolved_title_id = str(t_row["id"])

            h_row = conn.execute(
                "SELECT id, parent_heading_id, name FROM headings WHERE id = ? AND title_id = ?",
                (clean_heading, resolved_title_id),
            ).fetchone()
            if h_row is None:
                raise NotFoundError(
                    f"Heading {clean_heading!r} not found in title {resolved_title_id!r}"
                )
            old_parent_id: str | None = h_row["parent_heading_id"]
            heading_name = str(h_row["name"])
            old_parent_label = (
                " / ".join(self._compute_heading_path(conn, old_parent_id))
                if old_parent_id
                else "(root)"
            )
            old_siblings = conn.execute(
                """
                SELECT id FROM headings
                WHERE title_id = ?
                  AND COALESCE(parent_heading_id, '') = COALESCE(?, '')
                ORDER BY sort_order ASC, created_at ASC
                """,
                (resolved_title_id, old_parent_id),
            ).fetchall()
            old_sibling_ids = [str(r["id"]) for r in old_siblings]
            old_index = (
                old_sibling_ids.index(clean_heading) if clean_heading in old_sibling_ids else 0
            )

            if clean_parent is not None:
                p_row = conn.execute(
                    "SELECT id, parent_heading_id FROM headings WHERE id = ? AND title_id = ?",
                    (clean_parent, resolved_title_id),
                ).fetchone()
                if p_row is None:
                    raise NotFoundError(
                        f"Target parent heading {clean_parent!r} not found in title {resolved_title_id!r}"
                    )
                cur: str | None = clean_parent
                visited: set[str] = set()
                while cur and cur not in visited:
                    if cur == clean_heading:
                        raise ValidationError(
                            "Cannot move a heading inside itself or one of its descendants"
                        )
                    visited.add(cur)
                    anc = conn.execute(
                        "SELECT parent_heading_id FROM headings WHERE id = ? AND title_id = ?",
                        (cur, resolved_title_id),
                    ).fetchone()
                    cur = anc["parent_heading_id"] if anc else None

            if clean_parent != old_parent_id:
                dup = self._find_heading_child(
                    conn, resolved_title_id, clean_parent, heading_name
                )
                if dup is not None:
                    raise ConflictError(
                        f"A heading named {heading_name!r} already exists under the target parent"
                    )

            dest_rows = conn.execute(
                """
                SELECT id FROM headings
                WHERE title_id = ?
                  AND COALESCE(parent_heading_id, '') = COALESCE(?, '')
                  AND id != ?
                ORDER BY sort_order ASC, created_at ASC
                """,
                (resolved_title_id, clean_parent, clean_heading),
            ).fetchall()
            dest_ids = [str(r["id"]) for r in dest_rows]

            if clean_before and clean_before not in dest_ids:
                raise ValidationError(
                    f"before_heading_id {clean_before!r} is not a valid sibling under the target parent"
                )
            if clean_after and clean_after not in dest_ids:
                raise ValidationError(
                    f"after_heading_id {clean_after!r} is not a valid sibling under the target parent"
                )

            conn.execute(
                "UPDATE headings SET parent_heading_id = ? WHERE id = ?",
                (clean_parent, clean_heading),
            )

            if clean_before:
                insert_idx = dest_ids.index(clean_before)
            elif clean_after:
                insert_idx = dest_ids.index(clean_after) + 1
            elif position is not None:
                insert_idx = max(0, min(position, len(dest_ids)))
            else:
                insert_idx = len(dest_ids)
            dest_ids.insert(insert_idx, clean_heading)
            for idx, hid in enumerate(dest_ids):
                conn.execute("UPDATE headings SET sort_order = ? WHERE id = ?", (idx, hid))

            if old_parent_id != clean_parent:
                old_rows = conn.execute(
                    """
                    SELECT id FROM headings
                    WHERE title_id = ?
                      AND COALESCE(parent_heading_id, '') = COALESCE(?, '')
                    ORDER BY sort_order ASC, created_at ASC
                    """,
                    (resolved_title_id, old_parent_id),
                ).fetchall()
                for idx, r in enumerate(old_rows):
                    conn.execute(
                        "UPDATE headings SET sort_order = ? WHERE id = ?",
                        (idx, str(r["id"])),
                    )

                # Refresh FTS5 heading_path for the moved heading subtree and its active records
                title_headings = conn.execute(
                    "SELECT id, parent_heading_id FROM headings WHERE title_id = ?",
                    (resolved_title_id,),
                ).fetchall()
                children_map: dict[str | None, list[str]] = {}
                for th in title_headings:
                    pid = str(th["parent_heading_id"]) if th["parent_heading_id"] else None
                    children_map.setdefault(pid, []).append(str(th["id"]))
                subtree_ids = sorted(_expand_heading_subtrees(children_map, [clean_heading]))

                rec_rows = _fetch_in_chunks(
                    conn,
                    "SELECT uuid FROM records WHERE heading_id IN ({placeholders}) AND status = 'active'",
                    subtree_ids,
                )
                for rr in rec_rows:
                    self._fts_upsert_record(conn, str(rr["uuid"]))

                self._prune_empty_headings(
                    conn, resolved_title_id, actor=actor, created_at=now
                )
                self._fts_sync_title_headings(conn, resolved_title_id)

            if old_parent_id != clean_parent or old_index != insert_idx:
                new_parent_label = (
                    " / ".join(self._compute_heading_path(conn, clean_parent))
                    if clean_parent
                    else "(root)"
                )
                move_changes: dict[str, Any] = {"heading": heading_name}
                if old_parent_id != clean_parent:
                    move_changes["parent"] = {"old": old_parent_label, "new": new_parent_label}
                if old_index != insert_idx or old_parent_id == clean_parent:
                    move_changes["position"] = {"old": old_index + 1, "new": insert_idx + 1}
                move_summary = (
                    f"Moved heading '{heading_name}' from {old_parent_label} to {new_parent_label}"
                    if old_parent_id != clean_parent
                    else f"Reordered heading '{heading_name}' under {new_parent_label}"
                )
                self._log_curation_event(
                    conn,
                    title_id=resolved_title_id,
                    record_uuid=None,
                    entity_type="heading",
                    entity_id=clean_heading,
                    action="moved",
                    actor=actor,
                    summary=move_summary,
                    changes=move_changes,
                    created_at=now,
                )
                conn.execute("UPDATE titles SET updated_at = ? WHERE id = ?", (now, resolved_title_id))

            return resolved_title_id

    # ------------------------------------------------------------------
    # Sources
    # ------------------------------------------------------------------

    def _row_to_source_summary(self, row: sqlite3.Row, record_count: int = 0) -> SourceSummary:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        return SourceSummary(
            uuid=row["uuid"],
            source_type=row["source_type"],
            title=row["title"],
            original_filename=row["original_filename"],
            stored_relpath=row["stored_relpath"],
            canonical_url=row["canonical_url"],
            sha256=row["sha256"],
            mime_type=row["mime_type"],
            size_bytes=int(row["size_bytes"]),
            parent_source_uuid=row["parent_source_uuid"],
            metadata=meta,
            parsed_markdown=row["parsed_markdown"],
            ingested_by=row["ingested_by"],
            created_at=row["created_at"],
            record_count=record_count,
        )

    def _row_to_source_summary_rc(self, row: sqlite3.Row) -> SourceSummary:
        return self._row_to_source_summary(row, int(row["rc"]))

    def find_source_by_sha256(self, sha256: str) -> SourceSummary | None:
        if not sha256:
            return None
        with self.db.readonly() as conn:
            row = conn.execute(
                f"{_SOURCE_NO_CONTENT_SQL} WHERE s.sha256 = ? ORDER BY s.created_at DESC LIMIT 1",
                (sha256,),
            ).fetchone()
            return self._row_to_source_summary_rc(row) if row is not None else None

    def find_source_by_url(self, canonical_url: str) -> SourceSummary | None:
        if not canonical_url:
            return None
        with self.db.readonly() as conn:
            row = conn.execute(
                f"{_SOURCE_NO_CONTENT_SQL} WHERE s.canonical_url = ? ORDER BY s.created_at DESC LIMIT 1",
                (canonical_url,),
            ).fetchone()
            return self._row_to_source_summary_rc(row) if row is not None else None

    def create_source(
        self,
        *,
        source_uuid: str | None = None,
        source_type: str,
        title: str,
        original_filename: str | None = None,
        stored_relpath: str | None = None,
        canonical_url: str | None = None,
        sha256: str | None = None,
        mime_type: str = "",
        size_bytes: int = 0,
        parent_source_uuid: str | None = None,
        metadata: dict[str, Any] | None = None,
        parsed_markdown: str = "",
        ingested_by: str,
    ) -> SourceSummary:
        sid = source_uuid or str(uuid.uuid4())
        now = utc_now()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)
        with self.db.connection() as conn:
            if parent_source_uuid:
                parent_row = conn.execute(
                    "SELECT uuid FROM sources WHERE uuid = ?", (parent_source_uuid,)
                ).fetchone()
                if parent_row is None:
                    raise NotFoundError(f"Parent source {parent_source_uuid!r} not found")
            conn.execute(
                """
                INSERT INTO sources (
                    uuid, source_type, title, original_filename, stored_relpath,
                    canonical_url, sha256, mime_type, size_bytes, parent_source_uuid,
                    metadata_json, parsed_markdown, ingested_by, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    source_type,
                    title.strip() or (original_filename or canonical_url or sid),
                    original_filename,
                    stored_relpath,
                    canonical_url,
                    sha256,
                    mime_type,
                    size_bytes,
                    parent_source_uuid,
                    meta_json,
                    parsed_markdown,
                    ingested_by,
                    now,
                ),
            )
            self._fts_upsert_source(conn, sid)
            row = conn.execute("SELECT * FROM sources WHERE uuid = ?", (sid,)).fetchone()
            assert row is not None
            return self._row_to_source_summary(row, 0)

    def _propagate_source_change(
        self, conn: sqlite3.Connection, source_uuid: str, now: str
    ) -> set[str]:
        rec_rows = conn.execute(
            "SELECT uuid, title_id, status FROM records WHERE source_id = ?",
            (source_uuid,),
        ).fetchall()
        affected_title_ids = {str(r["title_id"]) for r in rec_rows}
        for rr in rec_rows:
            if rr["status"] == "active":
                self._fts_upsert_record(conn, str(rr["uuid"]))
        for tid in affected_title_ids:
            conn.execute("UPDATE titles SET updated_at = ? WHERE id = ?", (now, tid))
        return affected_title_ids

    def update_source_content(
        self,
        source_uuid: str,
        *,
        source_type: str | None = None,
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
        parsed_markdown: str | None = None,
        original_filename: str | None = None,
        stored_relpath: str | None = None,
        sha256: str | None = None,
        mime_type: str | None = None,
        size_bytes: int | None = None,
    ) -> tuple[SourceSummary, str | None, set[str]]:
        now = utc_now()
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM sources WHERE uuid = ?", (source_uuid,)).fetchone()
            if row is None:
                raise NotFoundError(f"Source {source_uuid!r} not found")
            old_title = str(row["title"])
            new_source_type = source_type if source_type is not None else str(row["source_type"])
            new_title = title.strip() if (title and title.strip()) else old_title
            new_meta = (
                json.dumps(metadata, ensure_ascii=False)
                if metadata is not None
                else row["metadata_json"]
            )
            new_md = parsed_markdown if parsed_markdown is not None else row["parsed_markdown"]
            old_stored_relpath: str | None = row["stored_relpath"]
            replaced_old_relpath: str | None = None
            new_orig_filename = (
                original_filename if original_filename is not None else row["original_filename"]
            )
            new_stored_relpath = (
                stored_relpath if stored_relpath is not None else row["stored_relpath"]
            )
            if (
                stored_relpath is not None
                and old_stored_relpath
                and old_stored_relpath != stored_relpath
            ):
                replaced_old_relpath = old_stored_relpath
            new_sha256 = sha256 if sha256 is not None else row["sha256"]
            new_mime = mime_type if mime_type is not None else row["mime_type"]
            new_size = size_bytes if size_bytes is not None else int(row["size_bytes"])

            conn.execute(
                """
                UPDATE sources
                SET source_type = ?, title = ?, metadata_json = ?, parsed_markdown = ?,
                    original_filename = ?, stored_relpath = ?, sha256 = ?,
                    mime_type = ?, size_bytes = ?
                WHERE uuid = ?
                """,
                (
                    new_source_type,
                    new_title,
                    new_meta,
                    new_md,
                    new_orig_filename,
                    new_stored_relpath,
                    new_sha256,
                    new_mime,
                    new_size,
                    source_uuid,
                ),
            )
            self._fts_upsert_source(conn, source_uuid)
            affected_title_ids: set[str] = set()
            if (
                new_title != old_title
                or new_orig_filename != row["original_filename"]
                or new_source_type != str(row["source_type"])
            ):
                affected_title_ids = self._propagate_source_change(conn, source_uuid, now)

            updated = conn.execute(
                f"{_SOURCE_WITH_COUNT_SQL} WHERE s.uuid = ?",
                (source_uuid,),
            ).fetchone()
            assert updated is not None
            return self._row_to_source_summary_rc(updated), replaced_old_relpath, affected_title_ids

    def get_source_file_meta(self, source_uuid: str) -> dict[str, Any]:
        with self.db.readonly() as conn:
            row = conn.execute(
                "SELECT uuid, source_type, original_filename, stored_relpath, mime_type FROM sources WHERE uuid = ?",
                (source_uuid,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Source {source_uuid!r} not found")
            return {
                "uuid": str(row["uuid"]),
                "source_type": str(row["source_type"]),
                "original_filename": row["original_filename"],
                "stored_relpath": row["stored_relpath"],
                "mime_type": str(row["mime_type"] or ""),
            }

    def get_source(self, source_uuid: str, *, include_inactive: bool = False) -> SourceDetail:
        with self.db.readonly() as conn:
            row = conn.execute(
                f"{_SOURCE_WITH_COUNT_SQL} WHERE s.uuid = ?",
                (source_uuid,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Source {source_uuid!r} not found")

            summary = self._row_to_source_summary_rc(row)

            child_rows = conn.execute(
                f"{_SOURCE_NO_CONTENT_SQL} WHERE s.parent_source_uuid = ? ORDER BY s.created_at ASC",
                (source_uuid,),
            ).fetchall()
            children = [self._row_to_source_summary_rc(c) for c in child_rows]

            active_filter = "" if include_inactive else "AND r.status = 'active' AND t.status = 'active'"
            rec_rows = conn.execute(
                f"{_RECORD_WITH_TITLE_SQL} WHERE r.source_id = ? {active_filter} ORDER BY r.created_at DESC",
                (source_uuid,),
            ).fetchall()
            hpath_map = self._batch_heading_paths_for_rows(conn, rec_rows)
            links_map = self._load_record_links_map(
                conn,
                [str(rr["uuid"]) for rr in rec_rows],
                include_archived=include_inactive,
            )
            records = [
                self._row_to_record_with_title(
                    conn, rr, heading_path_map=hpath_map, linked_titles_map=links_map
                )
                for rr in rec_rows
            ]

            return SourceDetail(**summary.model_dump(), children=children, records=records)

    def list_sources(
        self, limit: int = 500, *, include_content: bool = True
    ) -> list[SourceSummary]:
        sql_prefix = _SOURCE_WITH_COUNT_SQL if include_content else _SOURCE_NO_CONTENT_SQL
        with self.db.readonly() as conn:
            rows = conn.execute(
                f"{sql_prefix} ORDER BY s.created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_source_summary_rc(r) for r in rows]

    def rename_source(
        self, source_uuid: str, title: str, *, actor: str = "system"
    ) -> tuple[SourceSummary, set[str]]:
        cleaned = title.strip()
        if not cleaned:
            raise ValidationError("Source title cannot be empty")
        now = utc_now()
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT uuid, title FROM sources WHERE uuid = ?", (source_uuid,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Source {source_uuid!r} not found")
            old_title = str(row["title"])
            affected_title_ids: set[str] = set()
            if cleaned != old_title:
                conn.execute(
                    "UPDATE sources SET title = ? WHERE uuid = ?",
                    (cleaned, source_uuid),
                )
                self._fts_upsert_source(conn, source_uuid)
                affected_title_ids = self._propagate_source_change(conn, source_uuid, now)
                for tid in affected_title_ids:
                    self._log_curation_event(
                        conn,
                        title_id=tid,
                        record_uuid=None,
                        entity_type="source",
                        entity_id=source_uuid,
                        action="renamed",
                        actor=actor,
                        summary=f"Renamed source '{old_title}' to '{cleaned}'",
                        changes={"source_title": {"old": old_title, "new": cleaned}},
                        created_at=now,
                    )
            updated = conn.execute(
                f"{_SOURCE_WITH_COUNT_SQL} WHERE s.uuid = ?",
                (source_uuid,),
            ).fetchone()
            assert updated is not None
            return self._row_to_source_summary_rc(updated), affected_title_ids

    def delete_source(
        self, source_uuid: str, *, actor: str = "system"
    ) -> tuple[set[str], str | None]:
        now = utc_now()
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT uuid, title, stored_relpath FROM sources WHERE uuid = ?",
                (source_uuid,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Source {source_uuid!r} not found")
            src_title = str(row["title"])
            stored_relpath: str | None = row["stored_relpath"]

            rec_rows = conn.execute(
                "SELECT uuid, title_id, heading_id, status, content_md FROM records WHERE source_id = ?",
                (source_uuid,),
            ).fetchall()
            affected_title_ids = {str(r["title_id"]) for r in rec_rows}
            hpath_map = self._batch_heading_paths_for_rows(conn, rec_rows)
            rec_snapshots = [
                {
                    "uuid": str(r["uuid"]),
                    "title_id": str(r["title_id"]),
                    "heading": " / ".join(hpath_map.get(str(r["heading_id"]), [])),
                    "status": str(r["status"]),
                    "content_md": str(r["content_md"]),
                }
                for r in rec_rows
            ]

            conn.execute("DELETE FROM sources WHERE uuid = ?", (source_uuid,))
            self._fts_delete_entity(conn, "source", source_uuid)
            for snap in rec_snapshots:
                self._fts_delete_entity(conn, "record", snap["uuid"])
                self._log_curation_event(
                    conn,
                    title_id=snap["title_id"],
                    record_uuid=snap["uuid"],
                    entity_type="record",
                    entity_id=snap["uuid"],
                    action="deleted",
                    actor=actor,
                    summary=f"Deleted with source '{src_title}'",
                    changes={
                        "reason": "source_deleted",
                        "source_title": src_title,
                        "heading": snap["heading"],
                        "status": snap["status"],
                        "content_md": {"diff": _build_text_patch(snap["content_md"], "")},
                    },
                    created_at=now,
                )

            for tid in affected_title_ids:
                conn.execute("UPDATE titles SET updated_at = ? WHERE id = ?", (now, tid))
                self._prune_empty_headings(conn, tid, actor=actor, created_at=now)
                self._fts_sync_title_headings(conn, tid)

            return affected_title_ids, stored_relpath

    # ------------------------------------------------------------------
    # Records & Ingestion Plan Validation / Commit
    # ------------------------------------------------------------------

    def _compute_heading_path(self, conn: sqlite3.Connection, heading_id: str) -> list[str]:
        chain: list[str] = []
        cur: str | None = heading_id
        visited: set[str] = set()
        while cur and cur not in visited:
            visited.add(cur)
            row = conn.execute(
                "SELECT name, parent_heading_id FROM headings WHERE id = ?", (cur,)
            ).fetchone()
            if row is None:
                break
            chain.append(row["name"])
            cur = row["parent_heading_id"]
        chain.reverse()
        return chain

    def _batch_heading_paths_for_rows(
        self, conn: sqlite3.Connection, rec_rows: list[sqlite3.Row]
    ) -> dict[str, list[str]]:
        title_ids = sorted({str(r["title_id"]) for r in rec_rows})
        if not title_ids:
            return {}
        h_rows = _fetch_in_chunks(
            conn,
            "SELECT id, parent_heading_id, name FROM headings WHERE title_id IN ({placeholders})",
            title_ids,
        )
        by_id = {
            str(h["id"]): (
                str(h["parent_heading_id"]) if h["parent_heading_id"] else None,
                str(h["name"]),
            )
            for h in h_rows
        }
        return _resolve_heading_paths(by_id)

    def _row_to_record_with_title(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        heading_path_map: dict[str, list[str]] | None = None,
        linked_titles_map: dict[str, list[LinkedTitleItem]] | None = None,
        include_archived_links: bool = False,
    ) -> RecordWithTitle:
        hid = str(row["heading_id"])
        rec_uuid = str(row["uuid"])
        hpath = (
            heading_path_map[hid]
            if heading_path_map is not None and hid in heading_path_map
            else self._compute_heading_path(conn, hid)
        )
        if linked_titles_map is not None:
            links = list(linked_titles_map.get(rec_uuid, []))
        else:
            links = self._load_record_links_map(
                conn, [rec_uuid], include_archived=include_archived_links
            ).get(rec_uuid, [])
        return RecordWithTitle(
            uuid=rec_uuid,
            title_id=row["title_id"],
            heading_id=hid,
            heading_path=hpath,
            source_id=row["source_id"],
            source_title=row["source_title"],
            source_type=row["source_type"],
            source_url=row["canonical_url"],
            source_filename=row["original_filename"],
            content_md=row["content_md"],
            locator=row["locator"],
            status=row["status"],
            superseded_by_uuid=row["superseded_by_uuid"],
            linked_titles=links,
            ingested_by=row["ingested_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            title_name=row["title_name"],
            title_full_path=full_title_path(row["folder_path"], row["slug"]),
        )

    def _resolve_plan_title(
        self,
        conn: sqlite3.Connection,
        ref: str,
        *,
        proposed_by_path: dict[str, ValidationTitleResult],
        proposed_by_slug: dict[str, list[ValidationTitleResult]],
        invalid_proposed_paths: set[str],
        invalid_proposed_slugs: dict[str, list[str]],
    ) -> tuple[sqlite3.Row | None, ValidationTitleResult | None, str | None]:
        """Resolve an ingestion entry title_ref against existing DB titles and proposed new_titles."""
        cleaned, candidate = self._clean_title_ref(ref)
        if not cleaned:
            return None, None, f"Title {ref!r} does not exist"

        def _check_row(
            row: sqlite3.Row,
        ) -> tuple[sqlite3.Row | None, ValidationTitleResult | None, str | None]:
            if row["status"] == "archived":
                return (
                    None,
                    None,
                    f"Title {ref!r} is archived and cannot accept new records",
                )
            return row, None, None

        if "/" in candidate:
            row = self._resolve_title_row(conn, ref)
            if row is not None:
                return _check_row(row)
            folder_part, slug_part = candidate.rsplit("/", 1)
            norm_key = f"{folder_part.lower()}/{slug_part.lower()}"
            if norm_key in proposed_by_path:
                return None, proposed_by_path[norm_key], None
            if norm_key in invalid_proposed_paths:
                return None, None, f"Proposed title {norm_key!r} failed validation"
            return None, None, f"Title {ref!r} does not exist"

        # 1. Exact UUID match against existing DB titles
        by_id = conn.execute("SELECT * FROM titles WHERE id = ?", (cleaned,)).fetchone()
        if by_id is not None:
            return _check_row(by_id)

        slug_lower = candidate.lower()
        # 2. Active root match in existing DB titles
        root_row = conn.execute(
            "SELECT * FROM titles WHERE folder_path = '' AND slug = ? AND status = 'active'",
            (slug_lower,),
        ).fetchone()
        if root_row is not None:
            return root_row, None, None

        # 3. Bare slug across active existing + proposed titles
        active_rows = conn.execute(
            "SELECT * FROM titles WHERE slug = ? AND status = 'active'",
            (slug_lower,),
        ).fetchall()
        prop_matches = proposed_by_slug.get(slug_lower, [])
        total_active = len(active_rows) + len(prop_matches)
        if total_active == 1:
            if active_rows:
                return active_rows[0], None, None
            return None, prop_matches[0], None
        if total_active > 1:
            paths = [
                full_title_path(r["folder_path"], r["slug"]) for r in active_rows
            ] + [p.full_path for p in prop_matches]
            return (
                None,
                None,
                f"Ambiguous title reference {ref!r}; matches: {', '.join(paths)}",
            )

        # 4. Fallback to archived titles in DB (matching _resolve_title_row)
        try:
            fallback_row = self._resolve_title_row(conn, ref)
        except ValidationError as exc:
            return None, None, str(exc)
        if fallback_row is not None:
            return _check_row(fallback_row)

        if slug_lower in invalid_proposed_slugs:
            bad_paths = ", ".join(invalid_proposed_slugs[slug_lower])
            return None, None, f"Proposed title {bad_paths!r} failed validation"

        return None, None, f"Title {ref!r} does not exist"

    def validate_plan(self, plan: IngestionPlan) -> ValidationReport:
        errors: list[str] = []
        warnings: list[str] = []
        new_title_results: list[ValidationTitleResult] = []
        results: list[ValidationEntryResult] = []
        valid_source_refs = {"primary", *(a.ref_id for a in plan.source.attachments)}

        with self.db.readonly() as conn:
            proposed_by_path: dict[str, ValidationTitleResult] = {}
            proposed_by_slug: dict[str, list[ValidationTitleResult]] = {}
            invalid_proposed_paths: set[str] = set()
            invalid_proposed_slugs: dict[str, list[str]] = {}
            seen_proposed_paths: set[str] = set()

            for nt_idx, nt in enumerate(plan.new_titles):
                nt_error: str | None = None
                norm_folder = nt.folder_path.strip()
                norm_slug = (nt.slug or nt.name).strip()
                fpath = ""
                try:
                    norm_folder = normalize_folder_path(nt.folder_path)
                    norm_slug = normalize_slug(nt.slug or nt.name)
                    fpath = full_title_path(norm_folder, norm_slug)
                except ValidationError as exc:
                    nt_error = str(exc)

                if nt_error is None:
                    folder_err = self._validate_existing_non_root_folder(conn, norm_folder)
                    if folder_err is not None:
                        nt_error = folder_err
                    elif fpath in seen_proposed_paths:
                        nt_error = f"Duplicate proposed title path {fpath!r} within the same plan"
                    else:
                        existing_row = conn.execute(
                            "SELECT status FROM titles WHERE folder_path = ? AND slug = ?",
                            (norm_folder, norm_slug),
                        ).fetchone()
                        if existing_row is not None:
                            if str(existing_row["status"]) == "archived":
                                nt_error = (
                                    f"Title at path {fpath!r} already exists (archived); restore it or choose a different path"
                                )
                            else:
                                nt_error = f"Title at path {fpath!r} already exists"

                if nt_error is not None:
                    errors.append(f"New Title #{nt_idx + 1}: {nt_error}")
                    if fpath:
                        invalid_proposed_paths.add(fpath)
                        invalid_proposed_slugs.setdefault(norm_slug, []).append(fpath)
                    new_title_results.append(
                        ValidationTitleResult(
                            index=nt_idx,
                            folder_path=norm_folder,
                            slug=norm_slug,
                            full_path=fpath or norm_slug,
                            name=nt.name.strip(),
                            description=nt.description.strip(),
                            system_prompt=nt.system_prompt.strip(),
                            status="ERROR",
                            error=nt_error,
                        )
                    )
                    continue

                seen_proposed_paths.add(fpath)
                nt_res = ValidationTitleResult(
                    index=nt_idx,
                    folder_path=norm_folder,
                    slug=norm_slug,
                    full_path=fpath,
                    name=nt.name.strip(),
                    description=nt.description.strip(),
                    system_prompt=nt.system_prompt.strip(),
                    status="NEW",
                )
                new_title_results.append(nt_res)
                proposed_by_path[fpath] = nt_res
                proposed_by_slug.setdefault(norm_slug, []).append(nt_res)

            if not plan.entries:
                errors.append("Ingestion plan must contain at least 1 entry.")

            seen_supersedes: set[str] = set()
            referenced_proposed_paths: set[str] = set()
            for idx, entry in enumerate(plan.entries):
                entry_error: str | None = None
                title_row, proposed_title, title_err = self._resolve_plan_title(
                    conn,
                    entry.title_ref,
                    proposed_by_path=proposed_by_path,
                    proposed_by_slug=proposed_by_slug,
                    invalid_proposed_paths=invalid_proposed_paths,
                    invalid_proposed_slugs=invalid_proposed_slugs,
                )
                if title_err is not None:
                    entry_error = title_err

                res_title_id: str | None = None
                res_title_path: str | None = None
                res_title_name: str | None = None
                res_title_status: Literal["EXISTING", "NEW", "ERROR"] = "ERROR"
                if proposed_title is not None:
                    referenced_proposed_paths.add(proposed_title.full_path)
                    res_title_path = proposed_title.full_path
                    res_title_name = proposed_title.name
                    res_title_status = "NEW"
                elif title_row is not None:
                    res_title_id = title_row["id"]
                    res_title_path = full_title_path(
                        title_row["folder_path"], title_row["slug"]
                    )
                    res_title_name = title_row["name"]
                    res_title_status = "EXISTING"

                if entry.source_ref not in valid_source_refs:
                    msg = f"Unknown source_ref {entry.source_ref!r}"
                    entry_error = f"{entry_error}; {msg}" if entry_error else msg

                bad_assets = sorted(extract_asset_refs(entry.content_md) - valid_source_refs)
                if bad_assets:
                    msg = f"Unknown asset reference(s) in content_md: {', '.join(bad_assets)}"
                    entry_error = f"{entry_error}; {msg}" if entry_error else msg

                resolved_linked_paths: list[str] = []
                seen_linked_paths: set[str] = set()
                for lref in entry.linked_title_refs:
                    l_row, l_prop, l_err = self._resolve_plan_title(
                        conn,
                        lref,
                        proposed_by_path=proposed_by_path,
                        proposed_by_slug=proposed_by_slug,
                        invalid_proposed_paths=invalid_proposed_paths,
                        invalid_proposed_slugs=invalid_proposed_slugs,
                    )
                    if l_err is not None:
                        msg = f"Linked title {lref!r}: {l_err}"
                        entry_error = f"{entry_error}; {msg}" if entry_error else msg
                        continue
                    if l_prop is not None:
                        l_path = l_prop.full_path
                    else:
                        assert l_row is not None
                        l_path = full_title_path(l_row["folder_path"], l_row["slug"])
                    if res_title_path and l_path == res_title_path:
                        msg = f"Cannot link a record to its own Title ({l_path!r})"
                        entry_error = f"{entry_error}; {msg}" if entry_error else msg
                        continue
                    if l_path not in seen_linked_paths:
                        seen_linked_paths.add(l_path)
                        resolved_linked_paths.append(l_path)

                if entry.supersedes_uuid:
                    if entry.supersedes_uuid in seen_supersedes:
                        msg = f"Duplicate supersedes_uuid target {entry.supersedes_uuid!r} within the same plan"
                        entry_error = f"{entry_error}; {msg}" if entry_error else msg
                    else:
                        seen_supersedes.add(entry.supersedes_uuid)
                    sup_row = conn.execute(
                        """
                        SELECT r.uuid, r.status, t.status AS title_status
                        FROM records r
                        JOIN titles t ON t.id = r.title_id
                        WHERE r.uuid = ?
                        """,
                        (entry.supersedes_uuid,),
                    ).fetchone()
                    if sup_row is None:
                        msg = f"supersedes_uuid {entry.supersedes_uuid!r} not found"
                        entry_error = f"{entry_error}; {msg}" if entry_error else msg
                    elif str(sup_row["title_status"]) != "active":
                        msg = f"supersedes_uuid {entry.supersedes_uuid!r} belongs to an archived Title"
                        entry_error = f"{entry_error}; {msg}" if entry_error else msg
                    elif str(sup_row["status"]) != "active":
                        msg = f"supersedes_uuid {entry.supersedes_uuid!r} is not active (status={str(sup_row['status'])!r})"
                        entry_error = f"{entry_error}; {msg}" if entry_error else msg

                res_heading_path = entry.heading_path
                res_heading_status: Literal["EXISTING", "NEW", "ERROR"] = "ERROR"
                existing_depth = 0
                new_segments: list[str] = []
                final_error = entry_error

                if final_error or (title_row is None and proposed_title is None):
                    errors.append(f"Entry #{idx + 1}: {final_error}")
                else:
                    # Check heading path existence
                    parent_id: str | None = None
                    blank_segment = False
                    for seg in entry.heading_path:
                        cleaned = seg.strip()
                        if not cleaned:
                            blank_segment = True
                            break
                        if proposed_title is not None or new_segments:
                            new_segments.append(cleaned)
                            continue
                        assert title_row is not None
                        h_row = self._find_heading_child(
                            conn, title_row["id"], parent_id, cleaned
                        )
                        if h_row is not None:
                            parent_id = h_row["id"]
                            existing_depth += 1
                        else:
                            new_segments.append(cleaned)

                    if blank_segment or (not existing_depth and not new_segments):
                        final_error = "Heading segment cannot be blank"
                        errors.append(f"Entry #{idx + 1}: {final_error}")
                        existing_depth = 0
                        new_segments = []
                    else:
                        res_heading_path = [s.strip() for s in entry.heading_path]
                        res_heading_status = "NEW" if new_segments else "EXISTING"

                results.append(
                    ValidationEntryResult(
                        index=idx,
                        title_id=res_title_id,
                        title_full_path=res_title_path,
                        title_name=res_title_name,
                        title_status=res_title_status,
                        heading_path=res_heading_path,
                        heading_status=res_heading_status,
                        existing_depth=existing_depth,
                        new_segments=new_segments,
                        content_md=entry.content_md,
                        locator=entry.locator,
                        supersedes_uuid=entry.supersedes_uuid,
                        source_ref=entry.source_ref,
                        linked_title_paths=resolved_linked_paths,
                        error=final_error,
                    )
                )

            for nt_res in new_title_results:
                if nt_res.status == "NEW" and nt_res.full_path not in referenced_proposed_paths:
                    warnings.append(
                        f"Proposed new title {nt_res.full_path!r} is not targeted by any entry."
                    )

        return ValidationReport(
            valid=len(errors) == 0,
            errors=errors,
            warnings=warnings,
            new_titles=new_title_results,
            entries=results,
        )

    def commit_ingestion(
        self, req: CommitRequest, ingested_by: str
    ) -> tuple[CommitResponse, set[str]]:
        if not req.entries:
            raise ValidationError("Commit request must contain at least 1 entry.")

        affected_title_ids: set[str] = set()
        created_titles: list[str] = []
        created_headings: list[str] = []
        created_records: list[RecordWithTitle] = []
        superseded_uuids: list[str] = []
        replaced_uuids: list[str] = []

        with self.db.connection() as conn:
            primary_row = conn.execute(
                "SELECT uuid FROM sources WHERE uuid = ?", (req.primary_source_uuid,)
            ).fetchone()
            if primary_row is None:
                raise NotFoundError(f"Primary source {req.primary_source_uuid!r} not found")

            # Collect re-ingest target sources (primary + direct child attachments of primary),
            # separately from all entry source UUIDs (which may include shared attachments).
            reingest_source_ids = {req.primary_source_uuid}
            for cr in conn.execute(
                "SELECT uuid FROM sources WHERE parent_source_uuid = ?",
                (req.primary_source_uuid,),
            ).fetchall():
                reingest_source_ids.add(str(cr["uuid"]))
            all_source_ids = set(reingest_source_ids)
            for entry in req.entries:
                all_source_ids.add(entry.source_uuid)

            # Verify every referenced source exists and cache source titles safely in chunks
            src_rows = _fetch_in_chunks(
                conn,
                "SELECT uuid, title FROM sources WHERE uuid IN ({placeholders})",
                sorted(all_source_ids),
            )
            source_titles = {str(r["uuid"]): str(r["title"]) for r in src_rows}
            for sid in all_source_ids:
                if sid not in source_titles:
                    raise NotFoundError(f"Source {sid!r} not found")

            sup_targets = [e.supersedes_uuid for e in req.entries if e.supersedes_uuid]
            if len(sup_targets) != len(set(sup_targets)):
                raise ValidationError("Duplicate supersedes_uuid target within the same commit")
            explicit_sup_set = set(sup_targets)

            now = utc_now()

            # Atomically create any proposed new Titles (must belong to existing folders)
            for nt in req.new_titles:
                tid, fpath = self._create_title_in_conn(
                    conn,
                    nt,
                    actor=ingested_by,
                    created_at=now,
                    require_existing_folder=True,
                )
                created_titles.append(fpath)
                affected_title_ids.add(tid)

            # Apply re-ingestion policy before inserting new records (active Titles only)
            if req.reingest_mode in {"supersede_previous", "replace_previous"}:
                prev_rows = _fetch_in_chunks(
                    conn,
                    """
                    SELECT r.uuid, r.title_id, r.heading_id, r.status, r.content_md
                    FROM records r
                    JOIN titles t ON t.id = r.title_id
                    WHERE r.source_id IN ({placeholders})
                      AND r.status = 'active'
                      AND t.status = 'active'
                    """,
                    sorted(reingest_source_ids),
                )
                for pr in prev_rows:
                    if str(pr["uuid"]) in explicit_sup_set:
                        continue
                    affected_title_ids.add(pr["title_id"])
                    if req.reingest_mode == "supersede_previous":
                        conn.execute(
                            "UPDATE records SET status = 'superseded', updated_at = ? WHERE uuid = ?",
                            (now, pr["uuid"]),
                        )
                        self._fts_delete_entity(conn, "record", pr["uuid"])
                        superseded_uuids.append(pr["uuid"])
                        self._log_curation_event(
                            conn,
                            title_id=str(pr["title_id"]),
                            record_uuid=str(pr["uuid"]),
                            entity_type="record",
                            entity_id=str(pr["uuid"]),
                            action="superseded",
                            actor=ingested_by,
                            summary="Superseded during re-ingestion",
                            changes={"status": {"old": "active", "new": "superseded"}},
                            created_at=now,
                        )
                    else:
                        prev_hpath = " / ".join(
                            self._compute_heading_path(conn, str(pr["heading_id"]))
                        )
                        conn.execute("DELETE FROM records WHERE uuid = ?", (pr["uuid"],))
                        self._fts_delete_entity(conn, "record", pr["uuid"])
                        replaced_uuids.append(pr["uuid"])
                        self._log_curation_event(
                            conn,
                            title_id=str(pr["title_id"]),
                            record_uuid=str(pr["uuid"]),
                            entity_type="record",
                            entity_id=str(pr["uuid"]),
                            action="deleted",
                            actor=ingested_by,
                            summary="Replaced during re-ingestion",
                            changes={
                                "reason": "replace_previous",
                                "heading": prev_hpath,
                                "status": str(pr["status"]),
                                "content_md": {
                                    "diff": _build_text_patch(str(pr["content_md"]), "")
                                },
                            },
                            created_at=now,
                        )

            for entry in req.entries:
                title_row = self._resolve_active_title(
                    conn,
                    entry.title_ref,
                    archived_error=f"Title {entry.title_ref!r} is archived and cannot accept new records",
                )
                title_id = title_row["id"]
                affected_title_ids.add(title_id)

                heading_id, new_h_names = self.ensure_heading_path(
                    conn,
                    title_id,
                    entry.heading_path,
                    actor=ingested_by,
                    created_at=now,
                )
                for nh in new_h_names:
                    created_headings.append(
                        f"{full_title_path(title_row['folder_path'], title_row['slug'])} :: {nh}"
                    )

                rec_uuid = str(uuid.uuid4())
                clean_content = entry.content_md.strip()
                clean_locator = entry.locator.strip()
                conn.execute(
                    """
                    INSERT INTO records (
                        uuid, title_id, heading_id, source_id, content_md, locator,
                        status, superseded_by_uuid, ingested_by, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?, ?)
                    """,
                    (
                        rec_uuid,
                        title_id,
                        heading_id,
                        entry.source_uuid,
                        clean_content,
                        clean_locator,
                        ingested_by,
                        now,
                        now,
                    ),
                )
                linked_paths: list[str] = []
                seen_link_ids: set[str] = set()
                for lref in entry.linked_title_refs:
                    lt_row = self._resolve_active_title(
                        conn,
                        lref,
                        archived_error=f"Linked title {lref!r} is archived and cannot be linked",
                    )
                    lt_id = str(lt_row["id"])
                    lt_path = full_title_path(lt_row["folder_path"], lt_row["slug"])
                    if lt_id == title_id:
                        raise ValidationError(
                            f"Cannot link a record to its own Title ({lt_path!r})"
                        )
                    if lt_id not in seen_link_ids:
                        seen_link_ids.add(lt_id)
                        linked_paths.append(lt_path)
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO record_links (record_uuid, target_title_id, created_at)
                            VALUES (?, ?, ?)
                            """,
                            (rec_uuid, lt_id, now),
                        )

                src_title = source_titles.get(entry.source_uuid, entry.source_uuid[:8])
                heading_label = " / ".join(entry.heading_path)
                ingest_changes: dict[str, Any] = {
                    "heading": heading_label,
                    "source_title": src_title,
                    "preview": _preview_snippet(clean_content),
                }
                if clean_locator:
                    ingest_changes["locator"] = clean_locator
                if linked_paths:
                    ingest_changes["linked_titles"] = linked_paths
                self._log_curation_event(
                    conn,
                    title_id=str(title_id),
                    record_uuid=rec_uuid,
                    entity_type="record",
                    entity_id=rec_uuid,
                    action="ingested",
                    actor=ingested_by,
                    summary=f"Ingested under {heading_label} from {src_title}",
                    changes=ingest_changes,
                    created_at=now,
                )

                if entry.supersedes_uuid:
                    sup_row = conn.execute(
                        """
                        SELECT r.uuid, r.title_id, r.status, r.superseded_by_uuid,
                               t.status AS title_status
                        FROM records r
                        JOIN titles t ON t.id = r.title_id
                        WHERE r.uuid = ?
                        """,
                        (entry.supersedes_uuid,),
                    ).fetchone()
                    if sup_row is None:
                        raise NotFoundError(
                            f"Target record to supersede {entry.supersedes_uuid!r} not found"
                        )
                    if str(sup_row["title_status"]) != "active":
                        raise ConflictError(
                            f"Target record {entry.supersedes_uuid!r} belongs to an archived Title"
                        )
                    if str(sup_row["status"]) != "active":
                        raise ConflictError(
                            f"Target record {entry.supersedes_uuid!r} is not active (status={str(sup_row['status'])!r})"
                        )
                    conn.execute(
                        """
                        UPDATE records
                        SET status = 'superseded', superseded_by_uuid = ?, updated_at = ?
                        WHERE uuid = ?
                        """,
                        (rec_uuid, now, entry.supersedes_uuid),
                    )
                    affected_title_ids.add(sup_row["title_id"])
                    self._fts_delete_entity(conn, "record", entry.supersedes_uuid)
                    superseded_uuids.append(entry.supersedes_uuid)
                    self._log_curation_event(
                        conn,
                        title_id=str(sup_row["title_id"]),
                        record_uuid=entry.supersedes_uuid,
                        entity_type="record",
                        entity_id=entry.supersedes_uuid,
                        action="superseded",
                        actor=ingested_by,
                        summary=f"Superseded by {rec_uuid[:8]}",
                        changes={
                            "status": {"old": str(sup_row["status"]), "new": "superseded"},
                            "superseded_by_uuid": {
                                "old": sup_row["superseded_by_uuid"],
                                "new": rec_uuid,
                            },
                        },
                        created_at=now,
                    )

                self._fts_upsert_record(conn, rec_uuid)
                created_records.append(self._fetch_record_with_title(conn, rec_uuid))

            for tid in affected_title_ids:
                conn.execute("UPDATE titles SET updated_at = ? WHERE id = ?", (now, tid))
                if replaced_uuids:
                    self._prune_empty_headings(conn, tid, actor=ingested_by, created_at=now)
                self._fts_sync_title_headings(conn, tid)

        return (
            CommitResponse(
                primary_source_uuid=req.primary_source_uuid,
                created_titles=created_titles,
                created_headings=created_headings,
                created_records=created_records,
                affected_titles=sorted(affected_title_ids),
                superseded_record_uuids=superseded_uuids,
                replaced_record_uuids=replaced_uuids,
            ),
            affected_title_ids,
        )

    def _fetch_record_with_title(
        self,
        conn: sqlite3.Connection,
        record_uuid: str,
        *,
        include_archived_links: bool = False,
    ) -> RecordWithTitle:
        row = conn.execute(
            f"{_RECORD_WITH_TITLE_SQL} WHERE r.uuid = ?",
            (record_uuid,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"Record {record_uuid!r} not found")
        return self._row_to_record_with_title(
            conn, row, include_archived_links=include_archived_links
        )

    def update_record(
        self,
        record_uuid: str,
        data: RecordUpdate,
        *,
        actor: str = "system",
        preserve_archived_links: bool = False,
        include_archived_links: bool = False,
    ) -> tuple[RecordWithTitle, set[str]]:
        affected_title_ids: set[str] = set()
        with self.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM records WHERE uuid = ?", (record_uuid,)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"Record {record_uuid!r} not found")

            old_title_id = existing["title_id"]
            old_title_row = conn.execute(
                "SELECT folder_path, slug, status FROM titles WHERE id = ?",
                (old_title_id,),
            ).fetchone()
            old_title_path = (
                full_title_path(old_title_row["folder_path"], old_title_row["slug"])
                if old_title_row
                else str(old_title_id)
            )
            if old_title_row is not None and str(old_title_row["status"]) == "archived":
                raise ValidationError(
                    f"Cannot modify record in archived title {old_title_path!r}"
                )
            old_heading_segments = self._compute_heading_path(conn, str(existing["heading_id"]))
            old_heading_path = " / ".join(old_heading_segments)
            affected_title_ids.add(old_title_id)

            new_title_id = old_title_id
            new_title_path = old_title_path
            if data.title_id is not None:
                t_row = self._resolve_title_row(conn, data.title_id)
                if t_row is None:
                    raise NotFoundError(f"Title {data.title_id!r} not found")
                new_title_id = t_row["id"]
                new_title_path = full_title_path(t_row["folder_path"], t_row["slug"])
                if new_title_id != old_title_id and t_row["status"] == "archived":
                    raise ValidationError(
                        f"Cannot move record into archived title {new_title_path!r}"
                    )
                affected_title_ids.add(new_title_id)

            now = utc_now()
            new_heading_id = existing["heading_id"]
            if data.heading_path is not None:
                new_heading_id, _ = self.ensure_heading_path(
                    conn, new_title_id, data.heading_path, actor=actor, created_at=now
                )
            elif data.heading_id is not None:
                h_row = conn.execute(
                    "SELECT id FROM headings WHERE id = ? AND title_id = ?",
                    (data.heading_id, new_title_id),
                ).fetchone()
                if h_row is None:
                    raise NotFoundError(
                        f"Heading {data.heading_id!r} not found under title {new_title_id!r}"
                    )
                new_heading_id = h_row["id"]
            elif new_title_id != old_title_id:
                # Moving to a new title without specifying heading: preserve current heading path
                cur_path = self._compute_heading_path(conn, existing["heading_id"])
                new_heading_id, _ = self.ensure_heading_path(
                    conn, new_title_id, cur_path or ["General"], actor=actor, created_at=now
                )

            new_heading_segments = self._compute_heading_path(conn, str(new_heading_id))
            new_heading_path = " / ".join(new_heading_segments)

            new_content = (
                data.content_md.strip() if data.content_md is not None else existing["content_md"]
            )
            new_locator = (
                data.locator.strip() if data.locator is not None else existing["locator"]
            )
            new_status = data.status if data.status is not None else existing["status"]
            if new_status != "superseded":
                new_sup_by: str | None = None
            elif "superseded_by_uuid" in data.model_fields_set:
                new_sup_by = (data.superseded_by_uuid or "").strip() or None
            else:
                new_sup_by = existing["superseded_by_uuid"]
            if new_sup_by is not None:
                if new_sup_by == record_uuid:
                    raise ValidationError("A record cannot supersede itself")
                sup_row = conn.execute(
                    "SELECT uuid FROM records WHERE uuid = ?", (new_sup_by,)
                ).fetchone()
                if sup_row is None:
                    raise NotFoundError(f"Superseding record {new_sup_by!r} not found")

            old_link_rows = conn.execute(
                """
                SELECT rl.target_title_id, t.folder_path, t.slug, t.status
                FROM record_links rl
                JOIN titles t ON t.id = rl.target_title_id
                WHERE rl.record_uuid = ?
                ORDER BY t.folder_path ASC, t.slug ASC
                """,
                (record_uuid,),
            ).fetchall()
            old_link_ids = [str(r["target_title_id"]) for r in old_link_rows]
            old_link_paths = [
                full_title_path(r["folder_path"], r["slug"]) for r in old_link_rows
            ]
            old_archived_links: dict[str, str] = {
                str(r["target_title_id"]): full_title_path(r["folder_path"], r["slug"])
                for r in old_link_rows
                if str(r["status"]) == "archived"
            }

            links_changed = False
            new_link_id_to_path: dict[str, str] = {}
            if data.linked_title_ids is not None:
                for raw_ref in data.linked_title_ids:
                    cleaned_ref = raw_ref.strip()
                    if not cleaned_ref:
                        raise ValidationError("Linked title reference cannot be blank")
                    lt_row = self._resolve_title_row(conn, cleaned_ref)
                    if lt_row is None:
                        raise NotFoundError(f"Linked title {cleaned_ref!r} not found")
                    lt_id = str(lt_row["id"])
                    lt_path = full_title_path(lt_row["folder_path"], lt_row["slug"])
                    if lt_id == new_title_id:
                        raise ValidationError(
                            f"Cannot link a record to its own Title ({lt_path!r})"
                        )
                    if (
                        str(lt_row["status"]) == "archived"
                        and lt_id not in old_archived_links
                    ):
                        raise ValidationError(
                            f"Cannot link record to archived title {lt_path!r}"
                        )
                    new_link_id_to_path[lt_id] = lt_path
                if preserve_archived_links:
                    for arch_id, arch_path in old_archived_links.items():
                        if arch_id != new_title_id and arch_id not in new_link_id_to_path:
                            new_link_id_to_path[arch_id] = arch_path
                links_changed = set(new_link_id_to_path.keys()) != set(old_link_ids)
            elif new_title_id != old_title_id and new_title_id in old_link_ids:
                # Moving a record onto a Title it previously linked to drops the now-self link
                new_link_id_to_path = {
                    str(r["target_title_id"]): full_title_path(
                        r["folder_path"], r["slug"]
                    )
                    for r in old_link_rows
                    if str(r["target_title_id"]) != new_title_id
                }
                links_changed = True

            changes: dict[str, Any] = {}
            summary_parts: list[str] = []
            heading_changed = (
                new_heading_id != existing["heading_id"]
                if new_title_id == old_title_id
                else new_heading_segments != old_heading_segments
            )
            if new_title_id != old_title_id:
                changes["title"] = {"old": old_title_path, "new": new_title_path}
                summary_parts.append(f"title ({old_title_path} -> {new_title_path})")
            if heading_changed:
                changes["heading"] = {"old": old_heading_path, "new": new_heading_path}
                summary_parts.append("heading")
            if new_content != existing["content_md"]:
                changes["content_md"] = {
                    "diff": _build_text_patch(existing["content_md"], new_content)
                }
                summary_parts.append("content")
            if new_locator != existing["locator"]:
                changes["locator"] = {"old": existing["locator"], "new": new_locator}
                summary_parts.append("locator")
            if new_status != existing["status"]:
                changes["status"] = {"old": existing["status"], "new": new_status}
                summary_parts.append(f"status ({existing['status']} -> {new_status})")
            if new_sup_by != existing["superseded_by_uuid"]:
                changes["superseded_by_uuid"] = {
                    "old": existing["superseded_by_uuid"],
                    "new": new_sup_by,
                }
                summary_parts.append("superseded_by")
            if links_changed:
                new_link_paths = sorted(new_link_id_to_path.values())
                changes["linked_titles"] = {
                    "old": old_link_paths,
                    "new": new_link_paths,
                }
                summary_parts.append("links")

            if not changes:
                return (
                    self._fetch_record_with_title(
                        conn, record_uuid, include_archived_links=include_archived_links
                    ),
                    set(),
                )

            conn.execute(
                """
                UPDATE records
                SET title_id = ?, heading_id = ?, content_md = ?, locator = ?,
                    status = ?, superseded_by_uuid = ?, updated_at = ?
                WHERE uuid = ?
                """,
                (
                    new_title_id,
                    new_heading_id,
                    new_content,
                    new_locator,
                    new_status,
                    new_sup_by,
                    now,
                    record_uuid,
                ),
            )
            if links_changed:
                conn.execute(
                    "DELETE FROM record_links WHERE record_uuid = ?", (record_uuid,)
                )
                for target_tid in sorted(new_link_id_to_path.keys()):
                    conn.execute(
                        """
                        INSERT INTO record_links (record_uuid, target_title_id, created_at)
                        VALUES (?, ?, ?)
                        """,
                        (record_uuid, target_tid, now),
                    )
            for tid in affected_title_ids:
                conn.execute("UPDATE titles SET updated_at = ? WHERE id = ?", (now, tid))

            self._log_curation_event(
                conn,
                title_id=str(new_title_id),
                record_uuid=record_uuid,
                entity_type="record",
                entity_id=record_uuid,
                action="edited",
                actor=actor,
                summary="Edited " + ", ".join(summary_parts),
                changes=changes,
                created_at=now,
            )
            if new_title_id != old_title_id:
                self._log_curation_event(
                    conn,
                    title_id=str(old_title_id),
                    record_uuid=None,
                    entity_type="record",
                    entity_id=record_uuid,
                    action="moved_out",
                    actor=actor,
                    summary=f"Moved record to {new_title_path} ({new_heading_path})",
                    changes={
                        "title": {"old": old_title_path, "new": new_title_path},
                        "heading": {"old": old_heading_path, "new": new_heading_path},
                    },
                    created_at=now,
                )

            if new_heading_id != existing["heading_id"] or new_title_id != old_title_id:
                self._prune_empty_headings(conn, old_title_id, actor=actor, created_at=now)

            if new_status == "active":
                self._fts_upsert_record(conn, record_uuid)
            else:
                self._fts_delete_entity(conn, "record", record_uuid)

            for tid in affected_title_ids:
                self._fts_sync_title_headings(conn, tid)

            return (
                self._fetch_record_with_title(
                    conn, record_uuid, include_archived_links=include_archived_links
                ),
                affected_title_ids,
            )

    def delete_record(self, record_uuid: str, *, actor: str = "system") -> set[str]:
        now = utc_now()
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT r.title_id, r.heading_id, r.status, r.locator, r.content_md,
                       t.status AS title_status, t.folder_path, t.slug
                FROM records r
                JOIN titles t ON t.id = r.title_id
                WHERE r.uuid = ?
                """,
                (record_uuid,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Record {record_uuid!r} not found")
            if str(row["title_status"]) == "archived":
                archived_path = full_title_path(row["folder_path"], row["slug"])
                raise ValidationError(
                    f"Cannot delete record in archived title {archived_path!r}"
                )
            title_id = str(row["title_id"])
            hpath = " / ".join(self._compute_heading_path(conn, str(row["heading_id"])))
            del_changes: dict[str, Any] = {
                "heading": hpath,
                "status": str(row["status"]),
                "content_md": {"diff": _build_text_patch(str(row["content_md"]), "")},
            }
            if row["locator"]:
                del_changes["locator"] = str(row["locator"])
            conn.execute("DELETE FROM records WHERE uuid = ?", (record_uuid,))
            self._log_curation_event(
                conn,
                title_id=title_id,
                record_uuid=record_uuid,
                entity_type="record",
                entity_id=record_uuid,
                action="deleted",
                actor=actor,
                summary=f"Deleted record from {hpath}",
                changes=del_changes,
                created_at=now,
            )
            self._prune_empty_headings(conn, title_id, actor=actor, created_at=now)
            conn.execute("UPDATE titles SET updated_at = ? WHERE id = ?", (now, title_id))
            self._fts_delete_entity(conn, "record", record_uuid)
            self._fts_sync_title_headings(conn, title_id)
            return {title_id}

    def list_recent_records(self, limit: int = 20) -> list[RecordWithTitle]:
        with self.db.readonly() as conn:
            rows = conn.execute(
                f"""
                {_RECORD_WITH_TITLE_SQL}
                WHERE r.status = 'active' AND t.status = 'active'
                ORDER BY r.created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            hpath_map = self._batch_heading_paths_for_rows(conn, rows)
            links_map = self._load_record_links_map(
                conn, [str(r["uuid"]) for r in rows], include_archived=False
            )
            return [
                self._row_to_record_with_title(
                    conn, r, heading_path_map=hpath_map, linked_titles_map=links_map
                )
                for r in rows
            ]

    # ------------------------------------------------------------------
    # FTS5 Maintenance & Search
    # ------------------------------------------------------------------

    def _fts_insert_mapped(
        self,
        conn: sqlite3.Connection,
        *,
        entity_type: str,
        entity_id: str,
        title_id: str,
        heading_path: str,
        body: str,
        metadata: str,
    ) -> None:
        cur = conn.execute(
            """
            INSERT INTO search_index (entity_type, entity_id, title_id, heading_path, body, metadata)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (entity_type, entity_id, title_id, heading_path, body, metadata),
        )
        conn.execute(
            """
            INSERT INTO search_index_map (entity_type, entity_id, title_id, fts_rowid)
            VALUES (?, ?, ?, ?)
            """,
            (entity_type, entity_id, title_id, int(cur.lastrowid)),
        )

    def _fts_insert_record_only(
        self,
        conn: sqlite3.Connection,
        *,
        record_uuid: str,
        title_id: str,
        heading_path: str,
        body: str,
        metadata: str,
    ) -> None:
        cur = conn.execute(
            """
            INSERT INTO records_fts (record_uuid, title_id, heading_path, body, metadata)
            VALUES (?, ?, ?, ?, ?)
            """,
            (record_uuid, title_id, heading_path, body, metadata),
        )
        conn.execute(
            """
            INSERT INTO records_fts_map (record_uuid, title_id, fts_rowid)
            VALUES (?, ?, ?)
            """,
            (record_uuid, title_id, int(cur.lastrowid)),
        )

    def _fts_delete_record_only(self, conn: sqlite3.Connection, record_uuid: str) -> None:
        rec_row = conn.execute(
            "SELECT fts_rowid FROM records_fts_map WHERE record_uuid = ?",
            (record_uuid,),
        ).fetchone()
        if rec_row is not None:
            conn.execute("DELETE FROM records_fts WHERE rowid = ?", (int(rec_row["fts_rowid"]),))
            conn.execute("DELETE FROM records_fts_map WHERE record_uuid = ?", (record_uuid,))

    def _fts_delete_entity(self, conn: sqlite3.Connection, entity_type: str, entity_id: str) -> None:
        row = conn.execute(
            "SELECT fts_rowid FROM search_index_map WHERE entity_type = ? AND entity_id = ?",
            (entity_type, entity_id),
        ).fetchone()
        if row is not None:
            conn.execute("DELETE FROM search_index WHERE rowid = ?", (int(row["fts_rowid"]),))
            conn.execute(
                "DELETE FROM search_index_map WHERE entity_type = ? AND entity_id = ?",
                (entity_type, entity_id),
            )
        if entity_type == "record":
            self._fts_delete_record_only(conn, entity_id)

    def _fts_delete_title(self, conn: sqlite3.Connection, title_id: str) -> None:
        rows = conn.execute(
            "SELECT fts_rowid FROM search_index_map WHERE title_id = ?",
            (title_id,),
        ).fetchall()
        if rows:
            conn.executemany(
                "DELETE FROM search_index WHERE rowid = ?",
                [(int(r["fts_rowid"]),) for r in rows],
            )
            conn.execute("DELETE FROM search_index_map WHERE title_id = ?", (title_id,))
        rec_rows = conn.execute(
            "SELECT fts_rowid FROM records_fts_map WHERE title_id = ?",
            (title_id,),
        ).fetchall()
        if rec_rows:
            conn.executemany(
                "DELETE FROM records_fts WHERE rowid = ?",
                [(int(r["fts_rowid"]),) for r in rec_rows],
            )
            conn.execute("DELETE FROM records_fts_map WHERE title_id = ?", (title_id,))

    def _fts_upsert_title(self, conn: sqlite3.Connection, title_id: str) -> None:
        self._fts_delete_entity(conn, "title", title_id)
        row = conn.execute("SELECT * FROM titles WHERE id = ?", (title_id,)).fetchone()
        if row is None or row["status"] != "active":
            return
        body, meta = _format_title_fts(
            row["folder_path"],
            row["slug"],
            row["name"],
            row["description"],
            row["system_prompt"],
        )
        self._fts_insert_mapped(
            conn,
            entity_type="title",
            entity_id=title_id,
            title_id=title_id,
            heading_path="",
            body=body,
            metadata=meta,
        )

    def _fts_upsert_record(self, conn: sqlite3.Connection, record_uuid: str) -> None:
        self._fts_delete_entity(conn, "record", record_uuid)
        row = conn.execute(
            """
            SELECT r.*, s.title AS source_title, s.original_filename, s.canonical_url
            FROM records r
            JOIN sources s ON s.uuid = r.source_id
            JOIN titles t ON t.id = r.title_id
            WHERE r.uuid = ? AND r.status = 'active' AND t.status = 'active'
            """,
            (record_uuid,),
        ).fetchone()
        if row is None:
            return
        h_path = " > ".join(self._compute_heading_path(conn, row["heading_id"]))
        tid = str(row["title_id"])
        body = str(row["content_md"])
        meta = _format_record_fts_meta(row)
        self._fts_insert_mapped(
            conn,
            entity_type="record",
            entity_id=record_uuid,
            title_id=tid,
            heading_path=h_path,
            body=body,
            metadata=meta,
        )
        self._fts_insert_record_only(
            conn,
            record_uuid=record_uuid,
            title_id=tid,
            heading_path=h_path,
            body=body,
            metadata=meta,
        )

    def _fts_upsert_source(self, conn: sqlite3.Connection, source_uuid: str) -> None:
        self._fts_delete_entity(conn, "source", source_uuid)
        row = conn.execute("SELECT * FROM sources WHERE uuid = ?", (source_uuid,)).fetchone()
        if row is None:
            return
        self._fts_insert_mapped(
            conn,
            entity_type="source",
            entity_id=source_uuid,
            title_id="",
            heading_path="",
            body=f"{row['title']}\n{row['parsed_markdown']}",
            metadata=_format_source_fts_meta(row),
        )

    def _fts_sync_title_headings(self, conn: sqlite3.Connection, title_id: str) -> None:
        """Keep heading FTS rows strictly aligned with headings that have >=1 active subtree record."""
        t_row = conn.execute("SELECT name, status FROM titles WHERE id = ?", (title_id,)).fetchone()
        if t_row is None:
            return
        title_name = str(t_row["name"])
        h_rows = conn.execute(
            "SELECT id, parent_heading_id, name FROM headings WHERE title_id = ?",
            (title_id,),
        ).fetchall()
        existing_fts = {
            str(r["entity_id"]): (str(r["body"]), str(r["metadata"]))
            for r in conn.execute(
                """
                SELECT m.entity_id, s.body, s.metadata
                FROM search_index_map m
                JOIN search_index s ON s.rowid = m.fts_rowid
                WHERE m.entity_type = 'heading' AND m.title_id = ?
                """,
                (title_id,),
            ).fetchall()
        }
        if t_row["status"] != "active" or not h_rows:
            for hid in existing_fts:
                self._fts_delete_entity(conn, "heading", hid)
            return

        by_id = {
            str(r["id"]): (
                str(r["parent_heading_id"]) if r["parent_heading_id"] else None,
                str(r["name"]),
            )
            for r in h_rows
        }
        leaf_active = {
            str(r["heading_id"])
            for r in conn.execute(
                "SELECT DISTINCT heading_id FROM records WHERE title_id = ? AND status = 'active'",
                (title_id,),
            ).fetchall()
        }
        active_headings = _collect_heading_ancestors(
            {hid: pid for hid, (pid, _) in by_id.items()}, leaf_active
        )

        for hid in set(existing_fts) - active_headings:
            self._fts_delete_entity(conn, "heading", hid)

        hpath_map = _resolve_heading_paths(by_id)
        for hid in active_headings:
            body = " > ".join(hpath_map.get(hid, []))
            if existing_fts.get(hid) == (body, title_name):
                continue
            if hid in existing_fts:
                self._fts_delete_entity(conn, "heading", hid)
            self._fts_insert_mapped(
                conn,
                entity_type="heading",
                entity_id=hid,
                title_id=title_id,
                heading_path="",
                body=body,
                metadata=title_name,
            )

    def rebuild_fts(self) -> None:
        with self.db.connection() as conn:
            if is_legacy_fts_schema(conn):
                conn.execute("DROP TABLE search_index")
                conn.execute(_SEARCH_INDEX_FTS_DDL)
            else:
                conn.execute("DELETE FROM search_index")
            conn.execute("DELETE FROM search_index_map")
            conn.execute("DELETE FROM records_fts")
            conn.execute("DELETE FROM records_fts_map")
            map_rows: list[tuple[str, str, str, int]] = []
            rec_map_rows: list[tuple[str, str, int]] = []

            def insert_fts(
                entity_type: str,
                entity_id: str,
                title_id: str,
                heading_path: str,
                body: str,
                metadata: str,
            ) -> None:
                cur = conn.execute(
                    """
                    INSERT INTO search_index (entity_type, entity_id, title_id, heading_path, body, metadata)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (entity_type, entity_id, title_id, heading_path, body, metadata),
                )
                map_rows.append((entity_type, entity_id, title_id, int(cur.lastrowid)))

            title_names: dict[str, str] = {}
            for t in conn.execute(
                "SELECT id, folder_path, slug, name, description, system_prompt FROM titles WHERE status = 'active'"
            ):
                tid = str(t["id"])
                title_names[tid] = str(t["name"])
                body, meta = _format_title_fts(
                    t["folder_path"], t["slug"], t["name"], t["description"], t["system_prompt"]
                )
                insert_fts("title", tid, tid, "", body, meta)

            heading_title_by_id: dict[str, str] = {}
            heading_parent_name: dict[str, tuple[str | None, str]] = {}
            for h in conn.execute(
                "SELECT id, title_id, parent_heading_id, name FROM headings"
            ):
                hid = str(h["id"])
                heading_title_by_id[hid] = str(h["title_id"])
                heading_parent_name[hid] = (
                    str(h["parent_heading_id"]) if h["parent_heading_id"] else None,
                    str(h["name"]),
                )
            hpath_joined = {
                hid: " > ".join(parts)
                for hid, parts in _resolve_heading_paths(heading_parent_name).items()
            }

            leaf_hids: set[str] = set()
            for rr in conn.execute(
                """
                SELECT r.uuid, r.title_id, r.heading_id, r.content_md, r.locator, r.ingested_by,
                       s.title AS source_title, s.original_filename, s.canonical_url
                FROM records r
                JOIN sources s ON s.uuid = r.source_id
                JOIN titles t ON t.id = r.title_id
                WHERE r.status = 'active' AND t.status = 'active'
                """
            ):
                ruuid = str(rr["uuid"])
                rtid = str(rr["title_id"])
                hid = str(rr["heading_id"])
                hpath = hpath_joined.get(hid, "")
                body = str(rr["content_md"])
                meta = _format_record_fts_meta(rr)
                leaf_hids.add(hid)
                insert_fts("record", ruuid, rtid, hpath, body, meta)
                rec_cur = conn.execute(
                    """
                    INSERT INTO records_fts (record_uuid, title_id, heading_path, body, metadata)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (ruuid, rtid, hpath, body, meta),
                )
                rec_map_rows.append((ruuid, rtid, int(rec_cur.lastrowid)))

            active_heading_ids = _collect_heading_ancestors(
                {hid: pid for hid, (pid, _) in heading_parent_name.items()},
                leaf_hids,
            )
            for hid in active_heading_ids:
                tid = heading_title_by_id[hid]
                insert_fts(
                    "heading",
                    hid,
                    tid,
                    "",
                    hpath_joined.get(hid, ""),
                    title_names.get(tid, ""),
                )

            for sr in conn.execute(
                """
                SELECT uuid, title, original_filename, canonical_url, ingested_by, metadata_json, parsed_markdown
                FROM sources
                """
            ):
                insert_fts(
                    "source",
                    str(sr["uuid"]),
                    "",
                    "",
                    f"{sr['title']}\n{sr['parsed_markdown']}",
                    _format_source_fts_meta(sr),
                )

            if map_rows:
                conn.executemany(
                    """
                    INSERT INTO search_index_map (entity_type, entity_id, title_id, fts_rowid)
                    VALUES (?, ?, ?, ?)
                    """,
                    map_rows,
                )
            if rec_map_rows:
                conn.executemany(
                    """
                    INSERT INTO records_fts_map (record_uuid, title_id, fts_rowid)
                    VALUES (?, ?, ?)
                    """,
                    rec_map_rows,
                )
            conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
        self.db.fts_needs_rebuild = False

    def search(
        self,
        query: str,
        entity_type: str | None = None,
        title_id: str | None = None,
        limit: int = 30,
    ) -> list[SearchHit]:
        fts_query = _sanitize_fts_query(query)
        if not fts_query:
            return []

        clauses = ["search_index MATCH ?"]
        params: list[Any] = [fts_query]
        if entity_type:
            clauses.append("entity_type = ?")
            params.append(entity_type)

        start_marker = "\ue001MK_START\ue001"
        end_marker = "\ue002MK_END\ue002"
        with self.db.readonly() as conn:
            if title_id:
                t_row = self._resolve_title_row(conn, title_id)
                if t_row is None:
                    return []
                clauses.append("title_id = ?")
                params.append(str(t_row["id"]))
            params.append(limit)
            where_sql = " AND ".join(clauses)
            try:
                rows = conn.execute(
                    f"""
                    SELECT entity_type, entity_id, title_id, heading_path, body,
                           snippet(search_index, -1, ?, ?, '...', 24) AS snip,
                           bm25(search_index) AS rank
                    FROM search_index
                    WHERE {where_sql}
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (start_marker, end_marker, *params),
                ).fetchall()
            except sqlite3.OperationalError:
                return []

            title_ids = sorted({str(r["title_id"]) for r in rows if r["title_id"]})
            live_title_paths: dict[str, str] = {}
            if title_ids:
                for tr in _fetch_in_chunks(
                    conn,
                    "SELECT id, folder_path, slug FROM titles WHERE id IN ({placeholders})",
                    title_ids,
                ):
                    live_title_paths[str(tr["id"])] = full_title_path(
                        tr["folder_path"], tr["slug"]
                    )

        hits: list[SearchHit] = []
        for r in rows:
            etype = r["entity_type"]
            eid = r["entity_id"]
            tid = str(r["title_id"]) if r["title_id"] else ""
            tpath = live_title_paths.get(tid, "") if tid else ""
            if etype == "source":
                url = f"/sources/{eid}"
            elif etype == "record" and tpath:
                url = f"/kb/{tpath}#rec-{eid}"
            elif tpath:
                url = f"/kb/{tpath}"
            else:
                url = "/"
            raw_snip = r["snip"] or ""
            safe_snip = html.escape(raw_snip).replace(start_marker, "<mark>").replace(
                end_marker, "</mark>"
            )
            hpath = r["body"] if etype == "heading" else r["heading_path"]
            hits.append(
                SearchHit(
                    entity_type=etype,
                    entity_id=eid,
                    title_id=r["title_id"] or None,
                    title_path=tpath,
                    heading_path=hpath,
                    snippet=safe_snip,
                    score=abs(float(r["rank"])),
                    url=url,
                )
            )
        return hits

    def get_stats(self) -> dict[str, int]:
        with self.db.readonly() as conn:
            titles = int(
                conn.execute("SELECT COUNT(*) FROM titles WHERE status = 'active'").fetchone()[0]
            )
            headings = int(
                conn.execute(
                    "SELECT COUNT(*) FROM headings h JOIN titles t ON t.id = h.title_id WHERE t.status = 'active'"
                ).fetchone()[0]
            )
            records = int(
                conn.execute(
                    "SELECT COUNT(*) FROM records r JOIN titles t ON t.id = r.title_id WHERE r.status = 'active' AND t.status = 'active'"
                ).fetchone()[0]
            )
            sources = int(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
        return {
            "titles": titles,
            "headings": headings,
            "records": records,
            "sources": sources,
        }

    # ------------------------------------------------------------------
    # Curation History (Audit Log)
    # ------------------------------------------------------------------

    def _log_curation_event(
        self,
        conn: sqlite3.Connection,
        *,
        title_id: str | None,
        record_uuid: str | None,
        entity_type: CurationEntityType,
        entity_id: str,
        action: str,
        actor: str,
        summary: str,
        changes: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> str:
        eid = str(uuid.uuid4())
        ts = created_at or utc_now()
        payload = json.dumps(changes or {}, ensure_ascii=False)
        conn.execute(
            """
            INSERT INTO curation_events (
                id, title_id, record_uuid, entity_type, entity_id,
                action, actor, summary, changes_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid,
                title_id,
                record_uuid,
                entity_type,
                entity_id,
                action,
                actor or "system",
                summary,
                payload,
                ts,
            ),
        )
        return eid

    def count_curation_events(self, title_id: str) -> int:
        with self.db.readonly() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM curation_events WHERE title_id = ?",
                (title_id,),
            ).fetchone()
            return int(row[0]) if row else 0

    def _row_to_curation_event(self, r: sqlite3.Row) -> CurationEvent:
        try:
            parsed_changes = json.loads(r["changes_json"] or "{}")
        except json.JSONDecodeError:
            parsed_changes = {}
        return CurationEvent(
            id=str(r["id"]),
            title_id=r["title_id"],
            record_uuid=r["record_uuid"],
            entity_type=r["entity_type"],
            entity_id=str(r["entity_id"]),
            action=str(r["action"]),
            actor=str(r["actor"]),
            summary=str(r["summary"]),
            changes=parsed_changes if isinstance(parsed_changes, dict) else {},
            created_at=str(r["created_at"]),
        )

    def list_curation_events(
        self,
        *,
        title_id: str | None = None,
        record_uuid: str | None = None,
        limit: int = 200,
    ) -> list[CurationEvent]:
        clauses: list[str] = []
        params: list[Any] = []
        with self.db.readonly() as conn:
            if title_id is not None:
                t_row = self._resolve_title_row(conn, title_id)
                if t_row is None:
                    raise NotFoundError(f"Title {title_id!r} not found")
                clauses.append("title_id = ?")
                params.append(str(t_row["id"]))
            if record_uuid is not None:
                clauses.append("record_uuid = ?")
                params.append(record_uuid)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(limit)
            rows = conn.execute(
                f"""
                SELECT * FROM curation_events
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [self._row_to_curation_event(r) for r in rows]

    def list_curation_events_for_records(
        self,
        record_uuids: list[str],
        *,
        limit: int = 1000,
    ) -> list[CurationEvent]:
        unique_ids = list(dict.fromkeys(u for u in record_uuids if u))
        if not unique_ids:
            return []
        collected: list[tuple[str, int, sqlite3.Row]] = []
        with self.db.readonly() as conn:
            rows = _fetch_in_chunks(
                conn,
                """
                SELECT rowid AS _rowid, * FROM curation_events
                WHERE record_uuid IN ({placeholders})
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                unique_ids,
                suffix_params=(limit,),
            )
            for row in rows:
                collected.append((str(row["created_at"]), int(row["_rowid"]), row))
        collected.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [self._row_to_curation_event(row) for _, _, row in collected[:limit]]

    # ------------------------------------------------------------------
    # Heading-First Q&A Retrieval & Trace Management (makulore ask)
    # ------------------------------------------------------------------

    def _run_ask_fts_query(
        self,
        conn: sqlite3.Connection,
        raw_query: str,
        *,
        limit: int,
        include_snippet: bool = False,
    ) -> list[tuple[str, str]]:
        """Run exact-token single-pass OR BM25 record search for Q&A on dedicated records_fts."""
        fts_expr = _build_ask_fts_query(raw_query)
        if not fts_expr:
            return []
        snip_expr = (
            "snippet(records_fts, 3, '', '', '...', 18) AS snip,"
            if include_snippet
            else "'' AS snip,"
        )
        try:
            rows = conn.execute(
                f"""
                SELECT record_uuid,
                       {snip_expr}
                       bm25(records_fts, 0.0, 0.0, 1.5, 1.0, 0.5) AS rank
                FROM records_fts
                WHERE records_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?
                """,
                (fts_expr, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [
            (
                str(r["record_uuid"]),
                _preview_snippet(str(r["snip"] or ""), max_len=140)
                if include_snippet
                else "",
            )
            for r in rows
        ]

    @staticmethod
    def _parse_json_str_list(raw: str | None) -> list[str]:
        if not raw:
            return []
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(loaded, list):
            return []
        return [str(x) for x in loaded if isinstance(x, str) or x is not None]

    def _row_to_ask_trace_summary(self, row: sqlite3.Row) -> AskTraceSummary:
        s1_titles = self._parse_json_str_list(row["step1_title_ids_json"])
        s1_headings = self._parse_json_str_list(row["step1_heading_ids_json"])
        s1_bm25 = self._parse_json_str_list(row["step1_bm25_record_uuids_json"])
        s2_sel_h = self._parse_json_str_list(row["step2_selected_heading_ids_json"])
        s2_sel_t = self._parse_json_str_list(row["step2_selected_title_ids_json"])
        s2_q = self._parse_json_str_list(row["step2_queries_json"])
        s2_recs = self._parse_json_str_list(row["step2_record_uuids_json"])
        cited = self._parse_json_str_list(row["cited_record_uuids_json"])
        answer_md = str(row["answer_md"] or "")
        return AskTraceSummary(
            id=str(row["id"]),
            question=str(row["question"]),
            asked_by=str(row["asked_by"]),
            step1_heading_quota=int(row["step1_heading_quota"]),
            step1_record_hit_quota=int(row["step1_record_hit_quota"]),
            step1_title_count=len(s1_titles),
            step1_heading_count=len(s1_headings),
            step1_bm25_hit_count=len(s1_bm25),
            step2_selected_heading_count=len(s2_sel_h),
            step2_selected_title_count=len(s2_sel_t),
            step2_query_count=len(s2_q),
            step2_record_quota=int(row["step2_record_quota"]),
            step2_record_count=len(s2_recs),
            has_answer=bool(answer_md.strip()),
            cited_record_count=len(cited),
            feedback=row["feedback"],
            feedback_note=str(row["feedback_note"] or ""),
            feedback_at=row["feedback_at"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_ask_trace_summary_projected(row: sqlite3.Row) -> AskTraceSummary:
        return AskTraceSummary(
            id=str(row["id"]),
            question=str(row["question"]),
            asked_by=str(row["asked_by"]),
            step1_heading_quota=int(row["step1_heading_quota"]),
            step1_record_hit_quota=int(row["step1_record_hit_quota"]),
            step1_title_count=int(row["step1_title_count"] or 0),
            step1_heading_count=int(row["step1_heading_count"] or 0),
            step1_bm25_hit_count=int(row["step1_bm25_hit_count"] or 0),
            step2_selected_heading_count=int(row["step2_selected_heading_count"] or 0),
            step2_selected_title_count=int(row["step2_selected_title_count"] or 0),
            step2_query_count=int(row["step2_query_count"] or 0),
            step2_record_quota=int(row["step2_record_quota"]),
            step2_record_count=int(row["step2_record_count"] or 0),
            has_answer=bool(row["has_answer"]),
            cited_record_count=int(row["cited_record_count"] or 0),
            feedback=row["feedback"],
            feedback_note=str(row["feedback_note"] or ""),
            feedback_at=row["feedback_at"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _build_heading_catalog(
        self,
        conn: sqlite3.Connection,
        *,
        include_empty_titles: bool,
        heading_bm25_counts: dict[str, int] | None = None,
        heading_snippets: dict[str, str] | None = None,
    ) -> HeadingCatalogResponse:
        """Build full untruncated Folder -> Title -> Heading catalog within an open connection."""
        bm25_counts = heading_bm25_counts or {}
        snippets = heading_snippets or {}

        catalog = self._list_titles_catalog_in_conn(conn, include_archived=False)
        folders_raw = self._list_folders_in_conn(
            conn, counts=self._folder_counts_from_catalog(catalog)
        )
        folders_catalog = [
            FolderCatalogItem(
                path=f.path,
                description=f.description,
                title_count=f.title_count,
                has_system_prompt=bool(f.system_prompt.strip()),
            )
            for f in folders_raw
        ]
        active_heading_rows: list[sqlite3.Row] = []
        direct_rec_counts: dict[str, int] = {}
        if catalog:
            active_heading_rows = conn.execute(
                """
                SELECT h.id, h.title_id, h.parent_heading_id, h.name, h.sort_order, h.created_at
                FROM headings h
                JOIN titles t ON t.id = h.title_id
                WHERE t.status = 'active'
                ORDER BY h.sort_order ASC, h.created_at ASC
                """
            ).fetchall()
            for rc_row in conn.execute(
                """
                SELECT r.heading_id, COUNT(*) AS cnt
                FROM records r
                JOIN titles t ON t.id = r.title_id
                WHERE t.status = 'active' AND r.status = 'active'
                GROUP BY r.heading_id
                """
            ).fetchall():
                direct_rec_counts[str(rc_row["heading_id"])] = int(rc_row["cnt"])

        children_by_title_parent: dict[tuple[str, str | None], list[sqlite3.Row]] = {}
        for hr in active_heading_rows:
            tid = str(hr["title_id"])
            pid = str(hr["parent_heading_id"]) if hr["parent_heading_id"] else None
            children_by_title_parent.setdefault((tid, pid), []).append(hr)

        def collect_headings(
            tid: str,
            parent_id: str | None,
            level: int,
            prefix_path: list[str],
        ) -> list[HeadingCatalogItem]:
            items: list[HeadingCatalogItem] = []
            for hr in children_by_title_parent.get((tid, parent_id), []):
                hid = str(hr["id"])
                hname = str(hr["name"])
                cur_path = [*prefix_path, hname]
                child_items = collect_headings(tid, hid, level + 1, cur_path)
                rec_cnt = direct_rec_counts.get(hid, 0)
                if rec_cnt == 0 and not child_items:
                    continue
                items.append(
                    HeadingCatalogItem(
                        id=hid,
                        title_id=tid,
                        parent_heading_id=parent_id,
                        name=hname,
                        path=cur_path,
                        level=min(level, 6),
                        record_count=rec_cnt,
                        bm25_hits=bm25_counts.get(hid, 0),
                        sample_snippet=snippets.get(hid, ""),
                    )
                )
                items.extend(child_items)
            return items

        outlines: list[TitleOutlineItem] = []
        total_active_headings = 0
        for cat in catalog:
            kept = collect_headings(cat.id, None, 2, [])
            if not include_empty_titles and not kept:
                continue
            total_active_headings += len(kept)
            outlines.append(
                TitleOutlineItem(
                    id=cat.id,
                    folder_path=cat.folder_path,
                    slug=cat.slug,
                    full_path=cat.full_path,
                    name=cat.name,
                    description=cat.description,
                    record_count=cat.record_count,
                    headings=kept,
                )
            )

        return HeadingCatalogResponse(
            total_active_headings=total_active_headings,
            folders_catalog=folders_catalog,
            titles=outlines,
        )

    def get_heading_catalog(
        self, *, include_empty_titles: bool = True
    ) -> HeadingCatalogResponse:
        """Return full untruncated Stage 1 Folder -> Title -> Heading catalog."""
        with self.db.readonly() as conn:
            return self._build_heading_catalog(
                conn, include_empty_titles=include_empty_titles
            )

    def get_headings_context(
        self, req: HeadingContextRequest
    ) -> list[TitleExtractionContext]:
        """Stage 2 of ingest: return prompt, outline paths, and records ONLY for selected headings/titles."""
        clean_heading_ids = list(
            dict.fromkeys(h.strip() for h in req.heading_ids if h.strip())
        )
        clean_title_refs = list(
            dict.fromkeys(t.strip() for t in req.title_refs if t.strip())
        )
        if not clean_heading_ids and not clean_title_refs:
            raise ValidationError("Provide at least one heading_id or title_ref")

        with self.db.readonly() as conn:
            title_rows_by_id: dict[str, sqlite3.Row] = {}
            ordered_title_ids: list[str] = []

            for ref in clean_title_refs:
                t_row = self._resolve_title_row(conn, ref)
                if t_row is None or (
                    not req.include_inactive and t_row["status"] != "active"
                ):
                    raise NotFoundError(f"Title {ref!r} not found")
                tid = str(t_row["id"])
                if tid not in title_rows_by_id:
                    title_rows_by_id[tid] = t_row
                    ordered_title_ids.append(tid)

            requested_hids_by_title: dict[str, list[str]] = {}
            if clean_heading_ids:
                status_filter = "" if req.include_inactive else "AND t.status = 'active'"
                h_rows = _fetch_in_chunks(
                    conn,
                    f"""
                    SELECT h.id, h.title_id
                    FROM headings h
                    JOIN titles t ON t.id = h.title_id
                    WHERE h.id IN ({{placeholders}}) {status_filter}
                    """,
                    clean_heading_ids,
                )
                hid_to_tid = {str(r["id"]): str(r["title_id"]) for r in h_rows}
                missing_tids: list[str] = []
                for hid in clean_heading_ids:
                    tid = hid_to_tid.get(hid)
                    if not tid:
                        continue
                    requested_hids_by_title.setdefault(tid, []).append(hid)
                    if tid not in title_rows_by_id:
                        missing_tids.append(tid)
                        if tid not in ordered_title_ids:
                            ordered_title_ids.append(tid)
                if missing_tids:
                    for t_row in _fetch_in_chunks(
                        conn,
                        "SELECT * FROM titles WHERE id IN ({placeholders})",
                        list(dict.fromkeys(missing_tids)),
                    ):
                        title_rows_by_id[str(t_row["id"])] = t_row

            results: list[TitleExtractionContext] = []
            rec_status_clause = "" if req.include_inactive else "AND r.status = 'active'"

            for tid in ordered_title_ids:
                t_row = title_rows_by_id[tid]
                all_h_rows = conn.execute(
                    "SELECT * FROM headings WHERE title_id = ? ORDER BY sort_order ASC, created_at ASC",
                    (tid,),
                ).fetchall()

                children_by_parent: dict[str | None, list[sqlite3.Row]] = {}
                for hr in all_h_rows:
                    pid = str(hr["parent_heading_id"]) if hr["parent_heading_id"] else None
                    children_by_parent.setdefault(pid, []).append(hr)

                direct_rec_counts: dict[str, int] = {}
                if not req.include_inactive and all_h_rows:
                    for rc_row in conn.execute(
                        "SELECT heading_id, COUNT(*) AS cnt FROM records WHERE title_id = ? AND status = 'active' GROUP BY heading_id",
                        (tid,),
                    ).fetchall():
                        direct_rec_counts[str(rc_row["heading_id"])] = int(rc_row["cnt"])

                # Build pre-order paths & prune inactive-empty headings when include_inactive=False
                hpath_by_id: dict[str, list[str]] = {}
                preorder_active_hids: list[str] = []
                preorder_all_hids: list[str] = []

                def walk_headings(
                    parent_id: str | None,
                    prefix: list[str],
                    *,
                    children: dict[str | None, list[sqlite3.Row]] = children_by_parent,
                    paths: dict[str, list[str]] = hpath_by_id,
                    rec_counts: dict[str, int] = direct_rec_counts,
                    all_list: list[str] = preorder_all_hids,
                    active_list: list[str] = preorder_active_hids,
                ) -> bool:
                    has_any = False
                    for hr in children.get(parent_id, []):
                        hid = str(hr["id"])
                        cur_path = [*prefix, str(hr["name"])]
                        paths[hid] = cur_path
                        all_list.append(hid)
                        idx = len(active_list)
                        active_list.append(hid)
                        child_has = walk_headings(hid, cur_path)
                        keep = req.include_inactive or rec_counts.get(hid, 0) > 0 or child_has
                        if not keep:
                            active_list.pop(idx)
                        else:
                            has_any = True
                    return has_any

                walk_headings(None, [])
                existing_heading_paths = [
                    hpath_by_id[hid] for hid in preorder_active_hids
                ]

                # Expand requested headings for this Title downward to child subtrees
                direct_req = set(requested_hids_by_title.get(tid, []))
                title_children_ids = {
                    pid: [str(ch["id"]) for ch in rows]
                    for pid, rows in children_by_parent.items()
                }
                expanded_set = _expand_heading_subtrees(
                    title_children_ids, list(direct_req)
                )

                ordered_selected = [
                    hid for hid in preorder_all_hids if hid in expanded_set
                ]
                records_by_h: dict[str, list[RecordSummary]] = {}
                if ordered_selected:
                    r_rows = _fetch_in_chunks(
                        conn,
                        f"""
                        SELECT r.*, s.title AS source_title, s.source_type, s.canonical_url, s.original_filename
                        FROM records r
                        JOIN sources s ON s.uuid = r.source_id
                        WHERE r.heading_id IN ({{placeholders}}) {rec_status_clause}
                        ORDER BY r.created_at ASC
                        """,
                        ordered_selected,
                    )
                    links_map = self._load_record_links_map(
                        conn,
                        [str(rr["uuid"]) for rr in r_rows],
                        include_archived=req.include_inactive,
                    )
                    for rr in r_rows:
                        hid = str(rr["heading_id"])
                        records_by_h.setdefault(hid, []).append(
                            self._row_to_record_summary(
                                rr,
                                hpath_by_id.get(hid, []),
                                linked_titles=links_map.get(str(rr["uuid"]), []),
                            )
                        )

                selected_headings = [
                    HeadingContextItem(
                        id=hid,
                        path=hpath_by_id[hid],
                        records=records_by_h.get(hid, []),
                    )
                    for hid in ordered_selected
                    if hid in direct_req or records_by_h.get(hid)
                ]

                folder_path = str(t_row["folder_path"])
                slug = str(t_row["slug"])
                name = str(t_row["name"])
                inherited = self._get_inherited_folder_prompts(conn, folder_path)
                effective_prompt = self._compose_effective_prompt(
                    inherited, name, str(t_row["system_prompt"])
                )
                results.append(
                    TitleExtractionContext(
                        id=tid,
                        folder_path=folder_path,
                        slug=slug,
                        full_path=full_title_path(folder_path, slug),
                        name=name,
                        description=str(t_row["description"]),
                        system_prompt=str(t_row["system_prompt"]),
                        inherited_prompts=inherited,
                        effective_system_prompt=effective_prompt,
                        existing_heading_paths=existing_heading_paths,
                        selected_headings=selected_headings,
                    )
                )
            return results

    def ask_prepare(
        self,
        question: str,
        *,
        asked_by: str,
        record_hit_quota: int = 20,
        record_trace: bool = True,
    ) -> AskPrepareResponse:
        """Step 1 of makulore ask: return full Folder->Title->Heading map + BM25 hit hints."""
        clean_question = question.strip()
        if not clean_question:
            raise ValidationError("Question cannot be blank")

        ask_id = str(uuid.uuid4())
        now = utc_now()

        with self.db.readonly() as conn:
            rec_hits = self._run_ask_fts_query(
                conn, clean_question, limit=record_hit_quota, include_snippet=True
            )
            raw_bm25_ids = [hit[0] for hit in rec_hits]
            bm25_record_uuids: list[str] = []
            heading_bm25_counts: dict[str, int] = {}
            heading_snippets: dict[str, str] = {}
            if raw_bm25_ids:
                rec_h_rows = {
                    str(rr["uuid"]): str(rr["heading_id"])
                    for rr in _fetch_in_chunks(
                        conn,
                        """
                        SELECT r.uuid, r.heading_id
                        FROM records r
                        JOIN titles t ON t.id = r.title_id
                        WHERE r.uuid IN ({placeholders})
                          AND r.status = 'active'
                          AND t.status = 'active'
                        """,
                        raw_bm25_ids,
                    )
                }
                bm25_record_uuids = [u for u in raw_bm25_ids if u in rec_h_rows]
                for rec_uuid, snip in rec_hits:
                    hid = rec_h_rows.get(rec_uuid)
                    if not hid:
                        continue
                    heading_bm25_counts[hid] = heading_bm25_counts.get(hid, 0) + 1
                    if hid not in heading_snippets and snip:
                        heading_snippets[hid] = snip

            catalog_resp = self._build_heading_catalog(
                conn,
                include_empty_titles=False,
                heading_bm25_counts=heading_bm25_counts,
                heading_snippets=heading_snippets,
            )

        step1_title_ids = [t.id for t in catalog_resp.titles]
        step1_heading_ids = [h.id for t in catalog_resp.titles for h in t.headings]

        if record_trace:
            with self.db.connection() as conn:
                conn.execute(
                    """
                    INSERT INTO ask_traces (
                        id, question, asked_by,
                        step1_heading_quota, step1_record_hit_quota,
                        step1_title_ids_json, step1_heading_ids_json, step1_bm25_record_uuids_json,
                        feedback, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'none', ?, ?)
                    """,
                    (
                        ask_id,
                        clean_question,
                        asked_by,
                        0,
                        record_hit_quota,
                        json.dumps(step1_title_ids),
                        json.dumps(step1_heading_ids),
                        json.dumps(bm25_record_uuids),
                        now,
                        now,
                    ),
                )

        return AskPrepareResponse(
            ask_id=ask_id if record_trace else "",
            question=clean_question,
            record_hit_quota=record_hit_quota,
            total_active_headings=catalog_resp.total_active_headings,
            folders_catalog=catalog_resp.folders_catalog,
            titles=catalog_resp.titles,
            bm25_record_uuids=bm25_record_uuids,
        )

    def ask_retrieve(
        self,
        req: AskRetrieveRequest,
        *,
        actor: str,
        is_admin: bool = False,
        default_record_quota: int = 40,
    ) -> AskRetrieveResponse:
        """Step 2 of makulore ask: fetch records under candidate headings/titles + unseen BM25/RRF hits."""
        record_quota = max(
            1,
            min(
                req.record_quota if req.record_quota is not None else default_record_quota,
                MAX_ASK_RECORDS,
            ),
        )
        clean_heading_ids = list(dict.fromkeys(h.strip() for h in req.heading_ids if h.strip()))
        clean_title_refs = list(dict.fromkeys(t.strip() for t in req.title_refs if t.strip()))
        clean_queries = list(dict.fromkeys(q.strip() for q in req.queries if q.strip()))
        if not clean_heading_ids and not clean_title_refs and not clean_queries:
            raise ValidationError("Provide at least one heading_id, title_ref, or query")

        now = utc_now()
        with self.db.readonly() as conn:
            trace_row = self._require_ask_trace(
                conn, req.ask_id, actor=actor, is_admin=is_admin, action="retrieve"
            )

            question_text = str(trace_row["question"])

            # Resolve selected Title refs to active Title IDs
            resolved_title_ids: list[str] = []
            title_path_by_id: dict[str, str] = {}
            for ref in clean_title_refs:
                t_row = self._resolve_title_row(conn, ref)
                if t_row is not None and t_row["status"] == "active":
                    tid = str(t_row["id"])
                    if tid not in title_path_by_id:
                        resolved_title_ids.append(tid)
                        title_path_by_id[tid] = full_title_path(t_row["folder_path"], t_row["slug"])

            # Expand requested heading_ids across descendant subtrees (active Titles only)
            expanded_heading_ids: set[str] = set()
            valid_selected_heading_ids: list[str] = []
            matched_reason_by_record: dict[str, list[str]] = {}
            candidate_rows_by_uuid: dict[str, sqlite3.Row] = {}
            structural_tier: dict[str, int] = {}

            if clean_heading_ids:
                req_h_rows = _fetch_in_chunks(
                    conn,
                    """
                    SELECT h.id, h.title_id
                    FROM headings h
                    JOIN titles t ON t.id = h.title_id
                    WHERE h.id IN ({placeholders}) AND t.status = 'active'
                    """,
                    clean_heading_ids,
                )
                affected_tids = sorted({str(r["title_id"]) for r in req_h_rows})
                children_map: dict[str | None, list[str]] = {}
                if affected_tids:
                    for cr in _fetch_in_chunks(
                        conn,
                        "SELECT id, parent_heading_id FROM headings WHERE title_id IN ({placeholders})",
                        affected_tids,
                    ):
                        pid = str(cr["parent_heading_id"]) if cr["parent_heading_id"] else None
                        children_map.setdefault(pid, []).append(str(cr["id"]))
                valid_set = {str(r["id"]) for r in req_h_rows}
                valid_selected_heading_ids = [
                    hid for hid in clean_heading_ids if hid in valid_set
                ]
                expanded_heading_ids = _expand_heading_subtrees(
                    children_map, valid_selected_heading_ids
                )

            if expanded_heading_ids:
                eh_list = sorted(expanded_heading_ids)
                rows = _fetch_in_chunks(
                    conn,
                    f"""
                    {_RECORD_WITH_TITLE_SQL}
                    WHERE r.heading_id IN ({{placeholders}})
                      AND r.status = 'active'
                      AND t.status = 'active'
                    ORDER BY r.created_at ASC
                    """,
                    eh_list,
                )
                for rr in rows:
                    ruuid = str(rr["uuid"])
                    candidate_rows_by_uuid[ruuid] = rr
                    structural_tier[ruuid] = max(structural_tier.get(ruuid, 0), 2)
                    matched_reason_by_record.setdefault(ruuid, [])
                    tag = f"heading:{rr['heading_id']}"
                    if tag not in matched_reason_by_record[ruuid]:
                        matched_reason_by_record[ruuid].append(tag)

            if resolved_title_ids:
                rows = _fetch_in_chunks(
                    conn,
                    f"""
                    {_RECORD_WITH_TITLE_SQL}
                    WHERE r.title_id IN ({{placeholders}})
                      AND r.status = 'active'
                      AND t.status = 'active'
                    ORDER BY r.created_at ASC
                    """,
                    resolved_title_ids,
                )
                for rr in rows:
                    ruuid = str(rr["uuid"])
                    candidate_rows_by_uuid[ruuid] = rr
                    structural_tier[ruuid] = max(structural_tier.get(ruuid, 0), 1)
                    matched_reason_by_record.setdefault(ruuid, [])
                    tag = f"title:{title_path_by_id[str(rr['title_id'])]}"
                    if tag not in matched_reason_by_record[ruuid]:
                        matched_reason_by_record[ruuid].append(tag)

            # Optional grounded PRF queries + question BM25 via RRF for ranking and unseen extras
            prf_ranked_lists: list[list[str]] = []
            query_fetched_ids: set[str] = set()
            for q in clean_queries:
                q_hits = self._run_ask_fts_query(
                    conn, q, limit=max(record_quota * 2, 60)
                )
                q_ids = [hit[0] for hit in q_hits]
                if q_ids:
                    prf_ranked_lists.append(q_ids)
                    query_fetched_ids.update(q_ids)
                for qid in q_ids:
                    matched_reason_by_record.setdefault(qid, [])
                    tag = f"query:{q}"
                    if tag not in matched_reason_by_record[qid]:
                        matched_reason_by_record[qid].append(tag)

            q_question_hits = self._run_ask_fts_query(
                conn,
                question_text,
                limit=max(record_quota * 4, 200),
            )
            q_question_ids = [hit[0] for hit in q_question_hits]
            for qid in q_question_ids:
                if qid not in candidate_rows_by_uuid:
                    matched_reason_by_record.setdefault(qid, [])
                    if "bm25" not in matched_reason_by_record[qid]:
                        matched_reason_by_record[qid].append("bm25")

            ranked_lists = [*prf_ranked_lists]
            if q_question_ids:
                ranked_lists.append(q_question_ids)
            rrf_scores = _rrf_fuse(ranked_lists) if ranked_lists else {}

            unseen_ids = sorted(
                (query_fetched_ids | set(q_question_ids)) - set(candidate_rows_by_uuid),
                key=lambda uid: rrf_scores.get(uid, 0.0),
                reverse=True,
            )
            if unseen_ids:
                for rr in _fetch_in_chunks(
                    conn,
                    f"""
                    {_RECORD_WITH_TITLE_SQL}
                    WHERE r.uuid IN ({{placeholders}})
                      AND r.status = 'active'
                      AND t.status = 'active'
                    """,
                    unseen_ids,
                ):
                    candidate_rows_by_uuid[str(rr["uuid"])] = rr

            candidate_uuids = list(candidate_rows_by_uuid.keys())
            structural_uuids = [
                uid for uid in candidate_uuids if structural_tier.get(uid, 0) > 0
            ]
            bm25_extra_uuids = [
                uid for uid in candidate_uuids if structural_tier.get(uid, 0) == 0
            ]

            # Elastic 85% / 15% dual cap: unused capacity shifts automatically between groups
            take_s, take_b = allocate_elastic_quota(
                len(structural_uuids),
                len(bm25_extra_uuids),
                record_quota,
                primary_ratio=ASK_HEADING_CAP_RATIO,
            )

            if len(structural_uuids) > take_s or prf_ranked_lists:
                ordered_structural = sorted(
                    structural_uuids,
                    key=lambda uid: (
                        structural_tier.get(uid, 0),
                        rrf_scores.get(uid, 0.0),
                        str(candidate_rows_by_uuid[uid]["updated_at"]),
                    ),
                    reverse=True,
                )
            else:
                ordered_structural = sorted(
                    structural_uuids,
                    key=lambda uid: (
                        full_title_path(
                            candidate_rows_by_uuid[uid]["folder_path"],
                            candidate_rows_by_uuid[uid]["slug"],
                        ),
                        str(candidate_rows_by_uuid[uid]["created_at"]),
                    ),
                )

            ordered_bm25 = sorted(
                bm25_extra_uuids,
                key=lambda uid: (
                    rrf_scores.get(uid, 0.0),
                    str(candidate_rows_by_uuid[uid]["updated_at"]),
                ),
                reverse=True,
            )

            selected_uuids = [*ordered_structural[:take_s], *ordered_bm25[:take_b]]
            total_matching = len(structural_uuids) + len(bm25_extra_uuids)
            records_truncated = len(selected_uuids) < total_matching
            selected_rows = [candidate_rows_by_uuid[uid] for uid in selected_uuids]
            hpath_map = self._batch_heading_paths_for_rows(conn, selected_rows)
            links_map = self._load_record_links_map(
                conn, selected_uuids, include_archived=False
            )
            out_records: list[AskRetrievedRecord] = []
            for rr in selected_rows:
                base_rec = self._row_to_record_with_title(
                    conn, rr, heading_path_map=hpath_map, linked_titles_map=links_map
                )
                out_records.append(
                    AskRetrievedRecord(
                        **base_rec.model_dump(),
                        matched_by=matched_reason_by_record.get(base_rec.uuid, []),
                    )
                )

        # Short write transaction only for updating the ask trace
        with self.db.connection() as conn:
            trace_row = self._require_ask_trace(
                conn, req.ask_id, actor=actor, is_admin=is_admin, action="retrieve"
            )

            # Merge into trace IDs cleanly (supports multiple retrieve passes on the same ask_id, capped for safety)
            prev_sel_h = self._parse_json_str_list(trace_row["step2_selected_heading_ids_json"])
            prev_sel_t = self._parse_json_str_list(trace_row["step2_selected_title_ids_json"])
            prev_q = self._parse_json_str_list(trace_row["step2_queries_json"])
            prev_recs = self._parse_json_str_list(trace_row["step2_record_uuids_json"])

            merged_sel_h = list(dict.fromkeys([*prev_sel_h, *valid_selected_heading_ids]))[:500]
            merged_sel_t = list(dict.fromkeys([*prev_sel_t, *resolved_title_ids]))[:200]
            merged_q = list(dict.fromkeys([*prev_q, *clean_queries]))[:100]
            merged_recs = list(dict.fromkeys([*prev_recs, *selected_uuids]))[:500]

            conn.execute(
                """
                UPDATE ask_traces
                SET step2_selected_heading_ids_json = ?,
                    step2_selected_title_ids_json = ?,
                    step2_queries_json = ?,
                    step2_record_quota = ?,
                    step2_record_uuids_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(merged_sel_h),
                    json.dumps(merged_sel_t),
                    json.dumps(merged_q),
                    record_quota,
                    json.dumps(merged_recs),
                    now,
                    req.ask_id,
                ),
            )

        return AskRetrieveResponse(
            ask_id=req.ask_id,
            record_quota=record_quota,
            total_matching_records=total_matching,
            records_truncated=records_truncated,
            records=out_records,
        )

    def update_ask_trace(
        self,
        ask_id: str,
        data: AskTraceUpdate,
        *,
        actor: str,
        is_admin: bool = False,
    ) -> AskTraceSummary:
        """Save the final answer/citations and/or feedback on an ask_traces row."""
        now = utc_now()
        with self.db.connection() as conn:
            row = self._require_ask_trace(
                conn, ask_id, actor=actor, is_admin=is_admin, action="update"
            )

            new_answer = (
                data.answer_md if data.answer_md is not None else str(row["answer_md"] or "")
            )
            if data.cited_record_uuids is not None:
                clean_cited = list(
                    dict.fromkeys(u.strip() for u in data.cited_record_uuids if u.strip())
                )
                new_cited_json = json.dumps(clean_cited)
            else:
                new_cited_json = str(row["cited_record_uuids_json"] or "[]")

            new_feedback = data.feedback if data.feedback is not None else str(row["feedback"])
            new_fb_note = (
                data.feedback_note.strip()
                if data.feedback_note is not None
                else str(row["feedback_note"] or "")
            )
            if data.feedback is not None:
                new_fb_at = None if new_feedback == "none" else now
            else:
                new_fb_at = row["feedback_at"]

            conn.execute(
                """
                UPDATE ask_traces
                SET answer_md = ?,
                    cited_record_uuids_json = ?,
                    feedback = ?,
                    feedback_note = ?,
                    feedback_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    new_answer,
                    new_cited_json,
                    new_feedback,
                    new_fb_note,
                    new_fb_at,
                    now,
                    ask_id,
                ),
            )
            updated = conn.execute("SELECT * FROM ask_traces WHERE id = ?", (ask_id,)).fetchone()
            assert updated is not None
            return self._row_to_ask_trace_summary(updated)

    def list_ask_traces(
        self,
        *,
        feedback: str | None = None,
        asked_by: str | None = None,
        q: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> list[AskTraceSummary]:
        clauses: list[str] = []
        params: list[Any] = []
        if feedback and feedback in {"none", "good", "bad"}:
            clauses.append("feedback = ?")
            params.append(feedback)
        if asked_by and asked_by.strip():
            clauses.append("asked_by = ?")
            params.append(asked_by.strip())
        if q.strip():
            escaped_q = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            needle = f"%{escaped_q}%"
            clauses.append(
                "(question LIKE ? ESCAPE '\\' OR asked_by LIKE ? ESCAPE '\\' OR answer_md LIKE ? ESCAPE '\\' OR feedback_note LIKE ? ESCAPE '\\')"
            )
            params.extend([needle, needle, needle, needle])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, max(0, offset)])
        with self.db.readonly() as conn:
            rows = conn.execute(
                f"""
                SELECT id,
                       question,
                       asked_by,
                       step1_heading_quota,
                       step1_record_hit_quota,
                       CASE WHEN json_valid(step1_title_ids_json) AND json_type(step1_title_ids_json) = 'array'
                            THEN json_array_length(step1_title_ids_json) ELSE 0 END AS step1_title_count,
                       CASE WHEN json_valid(step1_heading_ids_json) AND json_type(step1_heading_ids_json) = 'array'
                            THEN json_array_length(step1_heading_ids_json) ELSE 0 END AS step1_heading_count,
                       CASE WHEN json_valid(step1_bm25_record_uuids_json) AND json_type(step1_bm25_record_uuids_json) = 'array'
                            THEN json_array_length(step1_bm25_record_uuids_json) ELSE 0 END AS step1_bm25_hit_count,
                       CASE WHEN json_valid(step2_selected_heading_ids_json) AND json_type(step2_selected_heading_ids_json) = 'array'
                            THEN json_array_length(step2_selected_heading_ids_json) ELSE 0 END AS step2_selected_heading_count,
                       CASE WHEN json_valid(step2_selected_title_ids_json) AND json_type(step2_selected_title_ids_json) = 'array'
                            THEN json_array_length(step2_selected_title_ids_json) ELSE 0 END AS step2_selected_title_count,
                       CASE WHEN json_valid(step2_queries_json) AND json_type(step2_queries_json) = 'array'
                            THEN json_array_length(step2_queries_json) ELSE 0 END AS step2_query_count,
                       step2_record_quota,
                       CASE WHEN json_valid(step2_record_uuids_json) AND json_type(step2_record_uuids_json) = 'array'
                            THEN json_array_length(step2_record_uuids_json) ELSE 0 END AS step2_record_count,
                       CASE WHEN TRIM(COALESCE(answer_md, '')) != '' THEN 1 ELSE 0 END AS has_answer,
                       CASE WHEN json_valid(cited_record_uuids_json) AND json_type(cited_record_uuids_json) = 'array'
                            THEN json_array_length(cited_record_uuids_json) ELSE 0 END AS cited_record_count,
                       feedback,
                       feedback_note,
                       feedback_at,
                       created_at,
                       updated_at
                FROM ask_traces
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ? OFFSET ?
                """,
                tuple(params),
            ).fetchall()
        return [self._row_to_ask_trace_summary_projected(r) for r in rows]

    def get_ask_trace(self, ask_id: str) -> AskTraceDetail:
        """Return an AskTraceDetail with live-hydrated Title, Heading, and Record details."""
        with self.db.readonly() as conn:
            row = conn.execute("SELECT * FROM ask_traces WHERE id = ?", (ask_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Ask trace {ask_id!r} not found")

            summary = self._row_to_ask_trace_summary(row)
            s1_title_ids = self._parse_json_str_list(row["step1_title_ids_json"])
            s1_heading_ids = self._parse_json_str_list(row["step1_heading_ids_json"])
            s1_bm25_ids = self._parse_json_str_list(row["step1_bm25_record_uuids_json"])
            s2_sel_heading_ids = self._parse_json_str_list(row["step2_selected_heading_ids_json"])
            s2_sel_title_ids = self._parse_json_str_list(row["step2_selected_title_ids_json"])
            s2_queries = self._parse_json_str_list(row["step2_queries_json"])
            s2_record_ids = self._parse_json_str_list(row["step2_record_uuids_json"])
            cited_ids = self._parse_json_str_list(row["cited_record_uuids_json"])

            all_tids = list(dict.fromkeys([*s1_title_ids, *s2_sel_title_ids]))
            title_map: dict[str, AskHydratedTitle] = {}
            if all_tids:
                for tr in _fetch_in_chunks(
                    conn,
                    "SELECT id, folder_path, slug, name, status FROM titles WHERE id IN ({placeholders})",
                    all_tids,
                ):
                    tid = str(tr["id"])
                    title_map[tid] = AskHydratedTitle(
                        id=tid,
                        full_path=full_title_path(tr["folder_path"], tr["slug"]),
                        name=str(tr["name"]),
                        status="archived" if tr["status"] == "archived" else "active",
                    )

            all_hids = list(dict.fromkeys([*s1_heading_ids, *s2_sel_heading_ids]))
            h_rows = _fetch_in_chunks(
                conn,
                """
                SELECT h.id, h.title_id, t.folder_path, t.slug, t.name AS title_name, t.status AS title_status
                FROM headings h
                JOIN titles t ON t.id = h.title_id
                WHERE h.id IN ({placeholders})
                """,
                all_hids,
            )

            all_rids = list(dict.fromkeys([*s1_bm25_ids, *s2_record_ids, *cited_ids]))
            rec_rows = _fetch_in_chunks(
                conn,
                """
                SELECT r.uuid, r.title_id, r.heading_id, r.content_md, r.source_id,
                       r.locator, r.status,
                       t.folder_path, t.slug, t.name AS title_name, t.status AS title_status,
                       s.title AS source_title
                FROM records r
                JOIN titles t ON t.id = r.title_id
                JOIN sources s ON s.uuid = r.source_id
                WHERE r.uuid IN ({placeholders})
                """,
                all_rids,
            )

            hpath_cache = self._batch_heading_paths_for_rows(conn, [*h_rows, *rec_rows])

            heading_map: dict[str, AskHydratedHeading] = {}
            for hr in h_rows:
                hid = str(hr["id"])
                heading_map[hid] = AskHydratedHeading(
                    id=hid,
                    title_id=str(hr["title_id"]),
                    title_full_path=full_title_path(hr["folder_path"], hr["slug"]),
                    title_name=str(hr["title_name"]),
                    path=hpath_cache.get(hid, []),
                    status="archived" if hr["title_status"] == "archived" else "active",
                )

            record_map: dict[str, AskHydratedRecord] = {}
            for rr in rec_rows:
                ruuid = str(rr["uuid"])
                r_status = str(rr["status"])
                if r_status == "active" and str(rr["title_status"]) == "archived":
                    effective_status: Any = "archived"
                else:
                    effective_status = r_status
                record_map[ruuid] = AskHydratedRecord(
                    uuid=ruuid,
                    title_id=str(rr["title_id"]),
                    title_full_path=full_title_path(rr["folder_path"], rr["slug"]),
                    title_name=str(rr["title_name"]),
                    heading_path=hpath_cache.get(str(rr["heading_id"]), []),
                    content_md=str(rr["content_md"]),
                    source_id=str(rr["source_id"]),
                    source_title=str(rr["source_title"]),
                    locator=str(rr["locator"]),
                    status=effective_status,
                )

        def hydrate_titles(ids: list[str]) -> list[AskHydratedTitle]:
            return [
                title_map.get(tid, AskHydratedTitle(id=tid, name="(deleted)", status="deleted"))
                for tid in ids
            ]

        def hydrate_headings(ids: list[str]) -> list[AskHydratedHeading]:
            return [
                heading_map.get(hid, AskHydratedHeading(id=hid, path=["(deleted)"], status="deleted"))
                for hid in ids
            ]

        def hydrate_records(ids: list[str]) -> list[AskHydratedRecord]:
            return [
                record_map.get(rid, AskHydratedRecord(uuid=rid, status="deleted"))
                for rid in ids
            ]

        return AskTraceDetail(
            **summary.model_dump(),
            step1_title_ids=s1_title_ids,
            step1_heading_ids=s1_heading_ids,
            step1_bm25_record_uuids=s1_bm25_ids,
            step2_selected_heading_ids=s2_sel_heading_ids,
            step2_selected_title_ids=s2_sel_title_ids,
            step2_queries=s2_queries,
            step2_record_uuids=s2_record_ids,
            answer_md=str(row["answer_md"] or ""),
            cited_record_uuids=cited_ids,
            step1_titles=hydrate_titles(s1_title_ids),
            step1_headings=hydrate_headings(s1_heading_ids),
            step1_bm25_records=hydrate_records(s1_bm25_ids),
            step2_selected_headings=hydrate_headings(s2_sel_heading_ids),
            step2_selected_titles=hydrate_titles(s2_sel_title_ids),
            step2_records=hydrate_records(s2_record_ids),
            cited_records=hydrate_records(cited_ids),
        )

    def delete_ask_trace(self, ask_id: str) -> bool:
        with self.db.connection() as conn:
            cur = conn.execute("DELETE FROM ask_traces WHERE id = ?", (ask_id,))
            if cur.rowcount == 0:
                raise NotFoundError(f"Ask trace {ask_id!r} not found")
            return True

    # ------------------------------------------------------------------
    # Deterministic Knowledge Base Lint
    # ------------------------------------------------------------------

    @staticmethod
    def _lint_tokens(text: str) -> set[str]:
        return set(re.findall(r"[^\W_]{3,}", (text or "").lower()))

    @staticmethod
    def _parse_iso_utc(raw: str | None) -> datetime | None:
        cleaned = (raw or "").strip()
        if not cleaned:
            return None
        try:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    def lint_kb(
        self,
        *,
        folder_path: str | None = None,
        title_ref: str | None = None,
        severity: LintSeverity | None = None,
        checks: Sequence[str] | None = None,
        include_ask_gaps: bool = False,
        bloated_heading: int = 15,
        bloated_title: int = 40,
        stale_days: int = 180,
        duplicate_similarity: float = 0.65,
        limit: int = 200,
    ) -> LintReport:
        """Run deterministic structural, link, record, and Q&A gap checks over the KB."""
        clean_severity: LintSeverity | None = None
        if severity is not None and severity.strip():
            sev_val = severity.strip()
            if sev_val not in {"warning", "info"}:
                raise ValidationError(f"Unknown lint severity: {severity!r}")
            clean_severity = sev_val  # type: ignore[assignment]

        if (folder_path is not None and folder_path.strip()) and (
            title_ref is not None and title_ref.strip()
        ):
            raise ValidationError("Specify either folder or title, not both")

        valid_check_set = set(ALL_LINT_CHECKS)
        if checks is not None:
            cleaned_checks = [c.strip() for c in checks if c and c.strip()]
            unknown = [c for c in cleaned_checks if c not in valid_check_set]
            if unknown:
                raise ValidationError(
                    f"Unknown lint check(s): {', '.join(sorted(set(unknown)))}"
                )
            enabled_checks: set[str] = (
                set(cleaned_checks) if cleaned_checks else set(ALL_LINT_CHECKS)
            )
        else:
            enabled_checks = set(ALL_LINT_CHECKS)

        thresholds = LintThresholds(
            bloated_heading=bloated_heading,
            bloated_title=bloated_title,
            stale_days=stale_days,
            duplicate_similarity=duplicate_similarity,
        )
        scoped_folder: str | None = None
        scoped_title: str | None = None

        with self.db.readonly() as conn:
            all_active_title_rows = conn.execute(
                "SELECT id, folder_path, slug, name, description FROM titles WHERE status = 'active' ORDER BY folder_path ASC, slug ASC"
            ).fetchall()
            total_active_titles_in_kb = len(all_active_title_rows)

            if title_ref and title_ref.strip():
                t_row = self._resolve_title_row(conn, title_ref)
                if t_row is None:
                    raise NotFoundError(f"Title {title_ref!r} not found")
                if str(t_row["status"]) == "archived":
                    raise ValidationError(
                        f"Title {full_title_path(t_row['folder_path'], t_row['slug'])!r} is archived"
                    )
                scoped_title = full_title_path(t_row["folder_path"], t_row["slug"])
                scoped_titles = [t_row]
            elif folder_path is not None and folder_path.strip():
                norm_folder = normalize_folder_path(folder_path)
                if norm_folder:
                    if not self._folder_exists(
                        conn, norm_folder, allow_root=False, active_only=True
                    ):
                        raise NotFoundError(f"Folder {norm_folder!r} not found")
                    scoped_folder = norm_folder
                    f_sql, f_params = _folder_subtree_filter("folder_path", norm_folder)
                    scoped_titles = conn.execute(
                        f"SELECT id, folder_path, slug, name, description FROM titles WHERE status = 'active' AND {f_sql} ORDER BY folder_path ASC, slug ASC",
                        f_params,
                    ).fetchall()
                else:
                    scoped_titles = list(all_active_title_rows)
            else:
                scoped_titles = list(all_active_title_rows)

            scoped_title_ids = [str(r["id"]) for r in scoped_titles]
            scoped_title_meta: dict[str, tuple[str, str, str, str]] = {
                str(r["id"]): (
                    str(r["folder_path"]),
                    full_title_path(r["folder_path"], r["slug"]),
                    str(r["name"]),
                    str(r["description"] or ""),
                )
                for r in scoped_titles
            }

            issues: list[LintIssue] = []

            def add_issue(
                code: LintCheckCode,
                category: LintCategory,
                severity: LintSeverity,
                message: str,
                *,
                suggestion: str = "",
                url: str = "",
                folder_path_val: str | None = None,
                title_id: str | None = None,
                title_full_path: str | None = None,
                heading_id: str | None = None,
                heading_path: list[str] | None = None,
                record_uuid: str | None = None,
                source_uuid: str | None = None,
                ask_id: str | None = None,
                metadata: dict[str, Any] | None = None,
            ) -> None:
                issues.append(
                    LintIssue(
                        code=code,
                        category=category,
                        severity=severity,
                        message=message,
                        suggestion=suggestion,
                        url=url,
                        folder_path=folder_path_val,
                        title_id=title_id,
                        title_full_path=title_full_path,
                        heading_id=heading_id,
                        heading_path=heading_path or [],
                        record_uuid=record_uuid,
                        source_uuid=source_uuid,
                        ask_id=ask_id,
                        metadata=metadata or {},
                    )
                )

            # Batch-load headings and records for scoped titles
            h_rows = (
                _fetch_in_chunks(
                    conn,
                    "SELECT id, title_id, parent_heading_id, name, sort_order FROM headings WHERE title_id IN ({placeholders}) ORDER BY sort_order ASC, created_at ASC",
                    scoped_title_ids,
                )
                if scoped_title_ids
                else []
            )
            headings_by_title: dict[str, list[sqlite3.Row]] = {}
            h_parent_name_by_title: dict[str, dict[str, tuple[str | None, str]]] = {}
            h_children_map: dict[str, dict[str | None, list[str]]] = {}
            for hr in h_rows:
                tid = str(hr["title_id"])
                hid = str(hr["id"])
                pid = str(hr["parent_heading_id"]) if hr["parent_heading_id"] else None
                headings_by_title.setdefault(tid, []).append(hr)
                h_parent_name_by_title.setdefault(tid, {})[hid] = (pid, str(hr["name"]))
                h_children_map.setdefault(tid, {}).setdefault(pid, []).append(hid)
            hpath_cache: dict[str, list[str]] = {}
            for mapping in h_parent_name_by_title.values():
                hpath_cache.update(_resolve_heading_paths(mapping))

            active_rec_rows = (
                _fetch_in_chunks(
                    conn,
                    "SELECT uuid, title_id, heading_id, source_id, content_md, updated_at FROM records WHERE status = 'active' AND title_id IN ({placeholders}) ORDER BY created_at ASC",
                    scoped_title_ids,
                )
                if scoped_title_ids
                else []
            )
            scanned_records = len(active_rec_rows)

            active_recs_by_title: dict[str, list[sqlite3.Row]] = {}
            active_recs_by_heading: dict[str, list[sqlite3.Row]] = {}
            active_rec_by_uuid: dict[str, sqlite3.Row] = {}
            for rr in active_rec_rows:
                tid = str(rr["title_id"])
                hid = str(rr["heading_id"])
                ruuid = str(rr["uuid"])
                active_recs_by_title.setdefault(tid, []).append(rr)
                active_recs_by_heading.setdefault(hid, []).append(rr)
                active_rec_by_uuid[ruuid] = rr

            # Track active heading subtree membership (so empty headings aren't flagged as deep_heading)
            headings_with_active_subtree: set[str] = set()
            for tid in h_children_map:
                parent_of = {
                    hid: pid for hid, (pid, _) in h_parent_name_by_title.get(tid, {}).items()
                }
                leaf_hids = [
                    str(hr["id"])
                    for hr in headings_by_title.get(tid, [])
                    if active_recs_by_heading.get(str(hr["id"]))
                ]
                headings_with_active_subtree.update(
                    _collect_heading_ancestors(parent_of, leaf_hids)
                )

            # Precompute active link counts & archived-target links for scoped titles/records
            outgoing_active_by_title: dict[str, int] = {}
            incoming_active_by_title: dict[str, int] = {}
            linked_targets_by_record: dict[str, set[str]] = {}
            archived_link_rows: list[sqlite3.Row] = []

            if scoped_title_ids and ({"orphan_title", "unlinked_title_mention", "archived_target_link"} & enabled_checks):
                for lr in _fetch_in_chunks(
                    conn,
                    """
                    SELECT rl.record_uuid, r.title_id AS source_title_id,
                           t.id AS target_title_id, t.folder_path AS target_folder,
                           t.slug AS target_slug, t.name AS target_name,
                           t.status AS target_status
                    FROM record_links rl
                    JOIN records r ON r.uuid = rl.record_uuid
                    JOIN titles t ON t.id = rl.target_title_id
                    WHERE r.status = 'active' AND r.title_id IN ({placeholders})
                    """,
                    scoped_title_ids,
                ):
                    src_tid = str(lr["source_title_id"])
                    tgt_tid = str(lr["target_title_id"])
                    ruuid = str(lr["record_uuid"])
                    if str(lr["target_status"]) == "active":
                        outgoing_active_by_title[src_tid] = (
                            outgoing_active_by_title.get(src_tid, 0) + 1
                        )
                        linked_targets_by_record.setdefault(ruuid, set()).add(tgt_tid)
                    else:
                        archived_link_rows.append(lr)

                if "orphan_title" in enabled_checks:
                    for ir in _fetch_in_chunks(
                        conn,
                        """
                        SELECT rl.target_title_id, COUNT(*) AS c
                        FROM record_links rl
                        JOIN records r ON r.uuid = rl.record_uuid
                        JOIN titles st ON st.id = r.title_id
                        WHERE r.status = 'active'
                          AND st.status = 'active'
                          AND rl.target_title_id IN ({placeholders})
                        GROUP BY rl.target_title_id
                        """,
                        scoped_title_ids,
                    ):
                        incoming_active_by_title[str(ir["target_title_id"])] = int(ir["c"])

            # 1-6. Title & Heading structure checks + orphan_title
            for tid in scoped_title_ids:
                fp, fpath, tname, tdesc = scoped_title_meta[tid]
                t_recs = active_recs_by_title.get(tid, [])
                rec_count = len(t_recs)

                if "missing_title_description" in enabled_checks and not tdesc.strip():
                    add_issue(
                        "missing_title_description",
                        "structure",
                        "warning",
                        f"Title {fpath!r} has no routing description.",
                        suggestion="Add a 1-2 sentence description so Stage 1 triage can route content accurately.",
                        url=f"/manage/titles/{tid}/edit",
                        folder_path_val=fp,
                        title_id=tid,
                        title_full_path=fpath,
                    )
                if "empty_title" in enabled_checks and rec_count == 0:
                    add_issue(
                        "empty_title",
                        "structure",
                        "info",
                        f"Title {fpath!r} has no active records.",
                        suggestion="Ingest content into this Title, or archive/delete it if no longer needed.",
                        url=f"/kb/{fpath}",
                        folder_path_val=fp,
                        title_id=tid,
                        title_full_path=fpath,
                    )
                if "bloated_title" in enabled_checks and rec_count > bloated_title:
                    add_issue(
                        "bloated_title",
                        "structure",
                        "info",
                        f"Title {fpath!r} has {rec_count} active records (threshold: {bloated_title}).",
                        suggestion="Consider splitting distinct subtopics into sibling Titles inside the same folder.",
                        url=f"/kb/{fpath}?mode=manage",
                        folder_path_val=fp,
                        title_id=tid,
                        title_full_path=fpath,
                        metadata={"record_count": rec_count, "threshold": bloated_title},
                    )
                if (
                    "orphan_title" in enabled_checks
                    and rec_count > 0
                    and total_active_titles_in_kb > 1
                    and outgoing_active_by_title.get(tid, 0) == 0
                    and incoming_active_by_title.get(tid, 0) == 0
                ):
                    add_issue(
                        "orphan_title",
                        "links",
                        "info",
                        f"Title {fpath!r} has no incoming or outgoing wiki links.",
                        suggestion="Link related records to or from neighboring Titles to connect the knowledge graph.",
                        url=f"/kb/{fpath}?mode=manage",
                        folder_path_val=fp,
                        title_id=tid,
                        title_full_path=fpath,
                    )

                for hr in headings_by_title.get(tid, []):
                    hid = str(hr["id"])
                    hpath = hpath_cache.get(hid, [str(hr["name"])])
                    h_recs = active_recs_by_heading.get(hid, [])
                    h_count = len(h_recs)
                    if "bloated_heading" in enabled_checks and h_count > bloated_heading:
                        add_issue(
                            "bloated_heading",
                            "structure",
                            "warning",
                            f"Heading {' > '.join(hpath)!r} in {fpath!r} has {h_count} active records (threshold: {bloated_heading}).",
                            suggestion="Split this heading into nested subheadings or move unrelated records to dedicated headings.",
                            url=f"/kb/{fpath}?mode=manage#h-{hid}",
                            folder_path_val=fp,
                            title_id=tid,
                            title_full_path=fpath,
                            heading_id=hid,
                            heading_path=hpath,
                            metadata={"record_count": h_count, "threshold": bloated_heading},
                        )
                    if (
                        "deep_heading" in enabled_checks
                        and len(hpath) >= 4
                        and hid in headings_with_active_subtree
                    ):
                        add_issue(
                            "deep_heading",
                            "structure",
                            "info",
                            f"Heading {' > '.join(hpath)!r} in {fpath!r} is nested {len(hpath)} levels deep.",
                            suggestion="Flatten deep subheadings or promote large branches into their own Title.",
                            url=f"/kb/{fpath}?mode=manage#h-{hid}",
                            folder_path_val=fp,
                            title_id=tid,
                            title_full_path=fpath,
                            heading_id=hid,
                            heading_path=hpath,
                            metadata={"depth": len(hpath)},
                        )

            # 3. empty_folder
            if "empty_folder" in enabled_checks and scoped_title is None:
                non_empty_folders: set[str] = set()
                for tr in all_active_title_rows:
                    fp_raw = str(tr["folder_path"]).strip("/")
                    if not fp_raw:
                        continue
                    parts = fp_raw.split("/")
                    for idx in range(1, len(parts) + 1):
                        non_empty_folders.add("/".join(parts[:idx]))
                folder_rows = conn.execute(
                    "SELECT path FROM folders WHERE path != '' ORDER BY path ASC"
                ).fetchall()
                for fr in folder_rows:
                    fp = str(fr["path"])
                    if scoped_folder is not None and not (
                        fp == scoped_folder or fp.startswith(f"{scoped_folder}/")
                    ):
                        continue
                    if fp not in non_empty_folders:
                        add_issue(
                            "empty_folder",
                            "structure",
                            "info",
                            f"Folder {fp!r} contains no active Titles.",
                            suggestion="Create a Title in this folder or delete the unused folder.",
                            url=f"/manage/folders/edit?path={quote(fp, safe='')}",
                            folder_path_val=fp,
                        )

            # 8. archived_target_link
            if "archived_target_link" in enabled_checks and archived_link_rows:
                for lr in archived_link_rows:
                    ruuid = str(lr["record_uuid"])
                    src_tid = str(lr["source_title_id"])
                    src_fp, src_fpath, _, _ = scoped_title_meta[src_tid]
                    rr = active_rec_by_uuid[ruuid]
                    hid = str(rr["heading_id"])
                    tgt_fpath = full_title_path(lr["target_folder"], lr["target_slug"])
                    add_issue(
                        "archived_target_link",
                        "links",
                        "warning",
                        f"Record {ruuid[:8]} in {src_fpath!r} links to archived Title {tgt_fpath!r}.",
                        suggestion="Review in Curate (Show active only off) and remove or retarget the link if the target stays archived.",
                        url=f"/kb/{src_fpath}?mode=manage&active_only=0#rec-{ruuid}",
                        folder_path_val=src_fp,
                        title_id=src_tid,
                        title_full_path=src_fpath,
                        heading_id=hid,
                        heading_path=hpath_cache.get(hid, []),
                        record_uuid=ruuid,
                        metadata={
                            "target_title_id": str(lr["target_title_id"]),
                            "target_title_path": tgt_fpath,
                        },
                    )

            # 9. unlinked_title_mention
            if (
                "unlinked_title_mention" in enabled_checks
                and active_rec_rows
                and total_active_titles_in_kb > 1
            ):
                mention_targets: list[
                    tuple[str, str, str, str, re.Pattern[str] | None, re.Pattern[str] | None]
                ] = []
                for tr in all_active_title_rows:
                    t_tid = str(tr["id"])
                    t_fpath = full_title_path(tr["folder_path"], tr["slug"])
                    t_name = str(tr["name"]).strip()
                    fpath_lower = t_fpath.lower()
                    name_lower = t_name.lower()
                    path_re = (
                        re.compile(
                            rf"(?<![a-z0-9_/-]){re.escape(t_fpath)}(?![a-z0-9_/-])",
                            re.IGNORECASE,
                        )
                        if ("/" in t_fpath or len(t_fpath) >= 4)
                        else None
                    )
                    name_re = (
                        re.compile(rf"(?<!\w){re.escape(t_name)}(?!\w)", re.IGNORECASE)
                        if len(t_name) >= 4
                        else None
                    )
                    if path_re is None and name_re is None:
                        continue
                    mention_targets.append(
                        (t_tid, t_fpath, fpath_lower, name_lower, path_re, name_re)
                    )

                for rr in active_rec_rows:
                    ruuid = str(rr["uuid"])
                    src_tid = str(rr["title_id"])
                    src_fp, src_fpath, _, _ = scoped_title_meta[src_tid]
                    hid = str(rr["heading_id"])
                    body = str(rr["content_md"] or "")
                    body_lower = body.lower()
                    already_linked = linked_targets_by_record.get(ruuid, set())
                    for (
                        t_tid,
                        t_fpath,
                        fpath_lower,
                        name_lower,
                        path_re,
                        name_re,
                    ) in mention_targets:
                        if t_tid == src_tid or t_tid in already_linked:
                            continue
                        matched_text = ""
                        if path_re is not None and fpath_lower in body_lower:
                            m_path = path_re.search(body)
                            if m_path:
                                matched_text = m_path.group(0)
                        if not matched_text and name_re is not None and name_lower in body_lower:
                            m_name = name_re.search(body)
                            if m_name:
                                matched_text = m_name.group(0)
                        if matched_text:
                            add_issue(
                                "unlinked_title_mention",
                                "links",
                                "info",
                                f"Record {ruuid[:8]} in {src_fpath!r} mentions {t_fpath!r} ({matched_text!r}) without a wiki link.",
                                suggestion=f"Confirm if relevant and add {t_fpath!r} to Linked Titles.",
                                url=f"/kb/{src_fpath}?mode=manage#rec-{ruuid}",
                                folder_path_val=src_fp,
                                title_id=src_tid,
                                title_full_path=src_fpath,
                                heading_id=hid,
                                heading_path=hpath_cache.get(hid, []),
                                record_uuid=ruuid,
                                metadata={
                                    "target_title_id": t_tid,
                                    "target_title_path": t_fpath,
                                    "matched_text": matched_text,
                                },
                            )

            # 10. dangling_superseded
            if "dangling_superseded" in enabled_checks and scoped_title_ids:
                sup_rows = _fetch_in_chunks(
                    conn,
                    """
                    SELECT uuid, title_id, heading_id, superseded_by_uuid
                    FROM records
                    WHERE status = 'superseded' AND title_id IN ({placeholders})
                    """,
                    scoped_title_ids,
                )
                seed_targets = sorted(
                    {
                        str(sr["superseded_by_uuid"])
                        for sr in sup_rows
                        if sr["superseded_by_uuid"]
                    }
                )
                rec_cache: dict[str, tuple[str, str | None, str | None] | None] = {}
                if seed_targets:
                    target_rows = _fetch_in_chunks(
                        conn,
                        """
                        SELECT r.uuid, r.status, r.superseded_by_uuid, t.status AS title_status
                        FROM records r
                        LEFT JOIN titles t ON t.id = r.title_id
                        WHERE r.uuid IN ({placeholders})
                        """,
                        seed_targets,
                    )
                    for tr in target_rows:
                        rec_cache[str(tr["uuid"])] = (
                            str(tr["status"]),
                            tr["superseded_by_uuid"],
                            str(tr["title_status"])
                            if tr["title_status"] is not None
                            else None,
                        )
                    for tgt_uuid in seed_targets:
                        rec_cache.setdefault(tgt_uuid, None)

                for sr in sup_rows:
                    ruuid = str(sr["uuid"])
                    tid = str(sr["title_id"])
                    fp, fpath, _, _ = scoped_title_meta[tid]
                    hid = str(sr["heading_id"])
                    sup_target = sr["superseded_by_uuid"]
                    reason = ""
                    if not sup_target:
                        reason = "has no superseded_by_uuid target"
                    else:
                        curr = str(sup_target)
                        visited = {ruuid}
                        while True:
                            if curr in visited:
                                reason = f"forms a superseded_by_uuid cycle at {curr[:8]}"
                                break
                            visited.add(curr)
                            if curr not in rec_cache:
                                hop_row = conn.execute(
                                    """
                                    SELECT r.status, r.superseded_by_uuid, t.status AS title_status
                                    FROM records r
                                    LEFT JOIN titles t ON t.id = r.title_id
                                    WHERE r.uuid = ?
                                    """,
                                    (curr,),
                                ).fetchone()
                                rec_cache[curr] = (
                                    (
                                        str(hop_row["status"]),
                                        hop_row["superseded_by_uuid"],
                                        str(hop_row["title_status"])
                                        if hop_row["title_status"] is not None
                                        else None,
                                    )
                                    if hop_row is not None
                                    else None
                                )
                            entry = rec_cache[curr]
                            if entry is None:
                                reason = f"points to deleted record {curr[:8]}"
                                break
                            t_status, next_target, t_title_status = entry
                            if t_status == "active":
                                if t_title_status == "active":
                                    break
                                reason = (
                                    f"points to record {curr[:8]} in non-active title"
                                )
                                break
                            if t_status == "superseded":
                                if not next_target:
                                    reason = (
                                        f"chain ends at superseded record {curr[:8]} "
                                        "with no target"
                                    )
                                    break
                                curr = str(next_target)
                                continue
                            reason = f"points to non-active record {curr[:8]}"
                            break
                    if reason:
                        add_issue(
                            "dangling_superseded",
                            "records",
                            "warning",
                            f"Superseded record {ruuid[:8]} in {fpath!r} {reason}.",
                            suggestion="Point superseded_by_uuid to the current active record or archive this superseded record.",
                            url=f"/kb/{fpath}?mode=manage&active_only=0#rec-{ruuid}",
                            folder_path_val=fp,
                            title_id=tid,
                            title_full_path=fpath,
                            heading_id=hid,
                            heading_path=hpath_cache.get(hid, []),
                            record_uuid=ruuid,
                            metadata={"superseded_by_uuid": sup_target},
                        )

            # 11. near_duplicate_records
            if "near_duplicate_records" in enabled_checks and active_recs_by_heading:
                for hid, h_recs in active_recs_by_heading.items():
                    if len(h_recs) < 2:
                        continue
                    sample = h_recs[:60]
                    tokenized = [
                        (str(r["uuid"]), str(r["title_id"]), self._lint_tokens(str(r["content_md"])))
                        for r in sample
                    ]
                    hpath = hpath_cache.get(hid, [])
                    for i in range(len(tokenized)):
                        u1, tid, tok1 = tokenized[i]
                        if len(tok1) < 4:
                            continue
                        fp, fpath, _, _ = scoped_title_meta[tid]
                        for j in range(i + 1, len(tokenized)):
                            u2, _, tok2 = tokenized[j]
                            if len(tok2) < 4:
                                continue
                            union_len = len(tok1 | tok2)
                            if not union_len:
                                continue
                            sim = len(tok1 & tok2) / union_len
                            if sim >= duplicate_similarity:
                                rounded = round(sim, 3)
                                add_issue(
                                    "near_duplicate_records",
                                    "records",
                                    "warning",
                                    f"Records {u1[:8]} and {u2[:8]} under {' > '.join(hpath)!r} in {fpath!r} have {int(round(sim * 100))}% token similarity.",
                                    suggestion="Compare both records and merge or supersede the redundant one.",
                                    url=f"/kb/{fpath}?mode=manage#rec-{u1}",
                                    folder_path_val=fp,
                                    title_id=tid,
                                    title_full_path=fpath,
                                    heading_id=hid,
                                    heading_path=hpath,
                                    record_uuid=u1,
                                    metadata={
                                        "other_record_uuid": u2,
                                        "similarity": rounded,
                                    },
                                )

            # 12. orphan_source
            if "orphan_source" in enabled_checks and scoped_folder is None and scoped_title is None:
                inline_referenced_source_uuids: set[str] = set()
                for rr in active_rec_rows:
                    inline_referenced_source_uuids.update(
                        extract_local_image_uuids(str(rr["content_md"]))
                    )
                orphan_src_rows = conn.execute(
                    """
                    SELECT s.uuid, s.title, s.source_type, s.created_at
                    FROM sources s
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM records r
                        JOIN titles t ON t.id = r.title_id
                        WHERE r.source_id = s.uuid
                          AND r.status = 'active'
                          AND t.status = 'active'
                    )
                    AND NOT EXISTS (
                        SELECT 1
                        FROM sources child
                        JOIN records cr ON cr.source_id = child.uuid
                        JOIN titles ct ON ct.id = cr.title_id
                        WHERE child.parent_source_uuid = s.uuid
                          AND cr.status = 'active'
                          AND ct.status = 'active'
                    )
                    ORDER BY s.created_at DESC
                    """
                ).fetchall()
                for sr in orphan_src_rows:
                    suuid = str(sr["uuid"])
                    if suuid in inline_referenced_source_uuids:
                        continue
                    stitle = str(sr["title"] or suuid[:8])
                    add_issue(
                        "orphan_source",
                        "records",
                        "info",
                        f"Source {stitle!r} ({suuid[:8]}) has no active linked records.",
                        suggestion="Re-ingest useful knowledge or delete the unused source from Manage Sources.",
                        url=f"/sources/{suuid}",
                        source_uuid=suuid,
                        metadata={"source_title": stitle, "source_type": str(sr["source_type"])},
                    )

            # 13. stale_record
            if "stale_record" in enabled_checks and active_rec_rows:
                now_dt = datetime.now(UTC)
                stale_cutoff = now_dt - timedelta(days=stale_days)
                for rr in active_rec_rows:
                    raw_ts = str(rr["updated_at"] or "")
                    dt = self._parse_iso_utc(raw_ts)
                    if dt is not None and dt < stale_cutoff:
                        ruuid = str(rr["uuid"])
                        tid = str(rr["title_id"])
                        fp, fpath, _, _ = scoped_title_meta[tid]
                        hid = str(rr["heading_id"])
                        age_days = (now_dt - dt).days
                        add_issue(
                            "stale_record",
                            "records",
                            "info",
                            f"Record {ruuid[:8]} in {fpath!r} has not been updated in {age_days} days (threshold: {stale_days}).",
                            suggestion="Verify this fact is still current or supersede it with newer documentation.",
                            url=f"/kb/{fpath}?mode=manage#rec-{ruuid}",
                            folder_path_val=fp,
                            title_id=tid,
                            title_full_path=fpath,
                            heading_id=hid,
                            heading_path=hpath_cache.get(hid, []),
                            record_uuid=ruuid,
                            metadata={"updated_at": raw_ts, "age_days": age_days},
                        )

            # 14. ask_knowledge_gap (admin only, unscoped)
            if (
                "ask_knowledge_gap" in enabled_checks
                and include_ask_gaps
                and scoped_folder is None
                and scoped_title is None
            ):
                gap_rows = conn.execute(
                    """
                    SELECT id, question, feedback, step2_record_uuids_json, step2_record_quota, created_at
                    FROM ask_traces
                    WHERE feedback = 'bad'
                       OR (step2_record_quota > 0 AND (step2_record_uuids_json = '[]' OR step2_record_uuids_json = ''))
                    ORDER BY created_at DESC
                    LIMIT 50
                    """
                ).fetchall()
                for gr in gap_rows:
                    aid = str(gr["id"])
                    q_text = str(gr["question"])
                    fb = str(gr["feedback"])
                    rec_cnt = len(self._parse_json_str_list(gr["step2_record_uuids_json"]))
                    if fb != "bad" and rec_cnt > 0:
                        continue
                    reason_lbl = (
                        "bad feedback"
                        if fb == "bad"
                        else "0 retrieved records"
                    )
                    add_issue(
                        "ask_knowledge_gap",
                        "ask",
                        "warning",
                        f"Ask trace {aid[:8]} ({reason_lbl}): {truncate_text(q_text, 90)}",
                        suggestion="Review the ask trace and ingest or clarify documentation covering this question.",
                        url=f"/manage/asks/{aid}",
                        ask_id=aid,
                        metadata={
                            "question": q_text,
                            "feedback": fb,
                            "step2_record_count": rec_cnt,
                        },
                    )

        issues.sort(
            key=lambda i: (
                0 if i.severity == "warning" else 1,
                i.category,
                i.code,
                i.folder_path or "",
                i.title_full_path or "",
                i.record_uuid or "",
                i.source_uuid or "",
                i.ask_id or "",
            )
        )
        counts_by_severity: dict[str, int] = {"warning": 0, "info": 0}
        for iss in issues:
            counts_by_severity[iss.severity] = counts_by_severity.get(iss.severity, 0) + 1

        filtered_issues = (
            [i for i in issues if i.severity == clean_severity]
            if clean_severity is not None
            else issues
        )
        counts_by_code: dict[str, int] = {}
        for iss in filtered_issues:
            counts_by_code[iss.code] = counts_by_code.get(iss.code, 0) + 1

        total_issues = len(filtered_issues)
        truncated = total_issues > limit
        return LintReport(
            scoped_folder=scoped_folder,
            scoped_title=scoped_title,
            scanned_titles=len(scoped_titles),
            scanned_records=scanned_records,
            total_issues=total_issues,
            truncated=truncated,
            counts_by_severity=counts_by_severity,
            counts_by_code=counts_by_code,
            thresholds=thresholds,
            issues=filtered_issues[:limit],
        )
