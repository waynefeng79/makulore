# Makulore Design Specification

## 1. Overview

**Makulore** is a shared engineering knowledge base designed for multi-engineer collaboration and coding-agent-driven ingestion. Engineers can ingest unstructured knowledge from local files (`.msg`, `.eml`, `.pdf`, `.docx`, `.xlsx`, `.pptx`, `.txt`, `.md`, `.json`), Classic Outlook emails (`outlook`), Teams/rich-HTML clipboard (`clipboard`), raw text (`- --text`), and web pages (JIRA, Confluence, and general HTTP/HTTPS URLs) into a structured, Wikipedia-style hierarchy of **Titles**, **Headings**, and UUID-tracked **Records**.

---

## 2. Architecture

Makulore uses a **thin server + coding-agent-driven client** split packaged as a single Python distribution (`makulore`) with Docker support and zero Node.js build step.

```text
+-------------------------------------------------------------------+
| Engineer / Coding Agent (Claude Code, Antigravity, Codex, Cursor) |
|  - Uses bundled SKILL.md + `makulore` CLI or `makulore mcp`       |
|  - Client parses files/URLs & drives the client's own LLM         |
+---------------------------------+---------------------------------+
                                  | HTTPS / REST (/api/v1)
                                  v
+-------------------------------------------------------------------+
| Makulore Server (FastAPI + Uvicorn)                               |
|  - Auth: Bearer API tokens / Session cookies / Trusted LAN mode   |
|  - SQLite (WAL + FTS5): Single source of truth                    |
|  - File Store: <data_dir>/uploads/<source_uuid>/<filename>        |
|  - Markdown Tree: <data_dir>/kb/<folder_path>/<slug>.md           |
|  - Web UI: Jinja2 + vanilla JS wiki browser, curator, source viewer, admin UI |
+-------------------------------------------------------------------+
```

### Design Principles
1. **Zero LLM dependency required (optional System-1 decision offload)**: By default, extraction and routing are performed entirely by the engineer's coding agent using `makulore` CLI primitives or `makulore mcp` tools with no extra API keys. Engineers can optionally enable a low-cost binary decision model (`jev` or `google`) via `ClientConfig` to offload Stage 1 chunk/heading screening with automatic fallback.
2. **SQLite is the single source of truth**: All metadata, hierarchy, record statuses, and search indexes live in SQLite (`WAL` mode + `FTS5`).
3. **One-way deterministic Markdown sync**: Every Title maps 1:1 to `<data_dir>/kb/<folder_path>/<slug>.md`. Whenever a Title, Heading, or Record changes in SQLite, the server atomically regenerates the affected `.md` file(s) and cleans up obsolete paths/empty folders.
4. **Full provenance**: Every Record carries a UUID and links back to its Source UUID (and optional locator such as page/slide/sheet/section) as well as the ingesting engineer.

---

## 3. Core Data Model

| Entity | Key Fields | Behavior |
| --- | --- | --- |
| **Users & API Tokens** | `id`, `username`, `display_name`, `email`, `role` (`reader`/`author`/`admin`), `password_hash`, `api_tokens` | Supports `token` mode (API tokens for CLI/agents + signed session cookies for Web UI) and `trusted` mode (local/LAN use with `X-Makulore-User` attribution). `reader` can browse/search/read active content and run authenticated `makulore ask` queries (always requires a logged-in user/token even when `allow_anon_read=true`); `author` can ingest, create Titles in existing non-root folders (standalone or via human-confirmed ingestion plans), curate records/headings, and view history & inactive records; `admin` additionally governs Folders, Title edits/archiving/deletion, Sources, Ask Logs (`ask_traces`), and Users. |
| **Sources** | `uuid`, `source_type` (`file`/`url`), `title`, `original_filename`, `stored_relpath`, `canonical_url`, `sha256`, `mime_type`, `size_bytes`, `parent_source_uuid`, `metadata_json`, `parsed_markdown`, `ingested_by`, `created_at` | Local files are uploaded and stored by UUID. Web URLs store `canonical_url` plus parsed preview text. Email attachments may be stored as linked child Sources (`parent_source_uuid`). Deduplicated by `sha256` (files), email `Message-ID` / fallback hash (`mid:...` / `email-sha256:...`), or `canonical_url` (URLs); `append` automatically reuses an existing Source, while `supersede_previous`/`replace_previous` and `--force` update content in place. |
| **Folders** | `path`, `description`, `system_prompt`, `created_at`, `updated_at` | Optional metadata attached to folder tree nodes (including global root `""`). Folder `description` guides Stage 1 routing; `system_prompt` is inherited in order (`root -> parent -> subfolder -> Title`) into `TitleDetail.effective_system_prompt`. |
| **Titles** | `id`, `folder_path`, `slug`, `name`, `description`, `system_prompt`, `status` (`active`/`archived`), `created_at`, `updated_at` | Organized in a folder tree (`UNIQUE(folder_path, slug)`). Each Title carries a `description` (for Stage 1 routing) and `system_prompt` (for Stage 2 extraction, layered on top of inherited folder prompts). Archiving hides a Title from the sidebar tree, FTS5 search, and ingestion catalog and deletes its `.md` file while preserving records losslessly until restored. |
| **Headings** | `id`, `title_id`, `parent_heading_id`, `name`, `sort_order`, `created_at` | Wikipedia-style nested sections (`##`, `###`, `####`, ..., `######`), defaulting to flat `##` when `parent_heading_id` is null. Missing heading paths are created automatically during commit. |
| **Records** | `uuid`, `title_id`, `heading_id`, `source_id`, `content_md`, `locator`, `status` (`active`/`superseded`/`archived`), `superseded_by_uuid`, `ingested_by`, `created_at`, `updated_at` | UUID-tracked atomic facts. One Source can produce multiple Records across different Titles and Headings (cross-title duplication is allowed). Records can be edited, moved, archived, marked `superseded`, or linked to other active Titles via `record_links` while preserving an audit trail in `curation_events`. |
| **Record Links** | `record_uuid`, `target_title_id`, `created_at` | Pure relational wiki links from a Record to related active Titles (never embedded in `content_md`). Rename/move-safe by UUID FK, auto-cleaned on Title deletion (`ON DELETE CASCADE`), hidden from Wiki HTML/Markdown when a target Title is archived and automatically restored when unarchived (visible in Curate when "Show active only" is off), and surfaced as Backlinks (`Linked From`) on target Title pages. |
| **Curation Events** | `id`, `title_id`, `record_uuid`, `entity_type`, `entity_id`, `action`, `actor`, `summary`, `changes_json`, `created_at` | Audit log capturing ingestion, edits (compact unified text diffs), moves, heading reorders, archive/restore actions, and deletions for authors/admins. |
| **Ask Traces** | `id`, `question`, `asked_by`, `step1_*`, `step2_*`, `answer_md`, `cited_record_uuids_json`, `feedback` (`none`/`good`/`bad`), `feedback_note`, `created_at` | ID-only Q&A trace log for `makulore ask` (no duplicated Title/Heading/Record text). Hydrated live in `/manage/asks` for admin diagnostics and feedback review. |

---

## 4. Optimized Two-Stage Ingestion Workflow

Rather than running an LLM call for every Title sequentially:

1. **Prepare & Chunk (`makulore ingest prepare <target>`)**:
   - Parses the local file (or captures the active Classic Outlook email via `outlook`, clipboard via `clipboard`, raw text via `- --text`, HTTP/JIRA/Confluence URLs, or pre-fetched content via stdin with `--url`), and splits large content cleanly along Page / Slide / Sheet / Heading boundaries into staged chunks (`<staging_dir>/chunks/`).
   - Optionally extracts Outlook `.msg`/`.eml` attachments into a local staging bundle for linked child-source upload (and chunks non-empty attachments).
   - Checks `/api/v1/sources/check` for existing `sha256` or `canonical_url`.
   - Fetches the unified full Folder -> Title -> Heading `catalog` (`/api/v1/catalog/headings`, including active Titles with 0 headings).
2. **Stage 1 — Full-Heading Catalog Triage (Agent or Optional Decision Model)**:
   - By default, the coding agent inspects the chunks (reading staged chunk files on demand via `get_ingestion_chunks` / `makulore ingest chunks` when `chunked: true`) and selects relevant existing `heading_ids` and/or `title_refs` for `[NEW]` headings across `catalog`. If no existing Title fits, the agent can propose a new Title inside an **existing non-root folder** via `new_titles` for human confirmation.
   - When `decision_provider` (`jev` or `google`) is enabled, `prepare_ingestion` scores all chunks against headings/Titles in parallel via `noul` probabilities (`DecisionClient`) and automatically pre-fetches `extraction_context` for matched chunks.
3. **Stage 2 — Targeted Per-Heading Extraction (`makulore headings get` / `get_headings`)**:
   - The agent batch-fetches `effective_system_prompt` (inherited folder prompts + Title `system_prompt`), `existing_heading_paths`, and active Records **only for the selected heading subtrees** (`/api/v1/headings/context`), or reads inherited folder prompts (`list_folders`) when proposing a new Title, extracts concise Records from the matching chunks, and assigns existing or new Heading paths.
4. **Preview, Edit & Commit (`makulore ingest commit <plan.json>`)**:
   - Validates `new_titles` and `entries` against `/api/v1/ingest/validate` (using `plan_template_path` to hydrate the full unchunked `source`, verifying proposed Titles land in existing folders and annotating `[NEW TITLE]` + `[EXISTING]` vs `[NEW]` Headings).
   - Displays a structured preview. In interactive terminal mode, the user chooses `[y] Commit`, `[e] Edit` (opens `$EDITOR` to modify proposed Titles, target Titles, Headings, Records, or drop entries and re-validates), or `[n] Cancel`. In coding-agent chat, the agent presents the numbered preview, applies any requested edits, and commits.
   - Uploads local files (primary + referenced attachments) or registers the URL Source, atomically commits any proposed Titles, Headings, and Records, updates SQLite FTS5, and regenerates affected `.md` files.

---

## 5. Web UI, Markdown Rendering & Search

- **Wiki Browser (`/kb/<folder_path>/<slug>`)**: Collapsible folder tree sidebar, rendered HTML from the Title's Markdown (via `markdown-it-py`), auto-generated Table of Contents (with drag-and-drop heading reordering/nesting for authors/admins on active Titles), four views (`Wiki Page`, `Curate Records`, `Raw .md`, and author/admin `History`), Record UUID anchor badges (`#rec-<uuid>`), clickable Source links, inline Record edit/move/supersede/archive/delete actions with a "Show active only" toggle, and an archived-Title banner with one-click Restore.
- **Source Viewer (`/sources/<uuid>`)**: Displays file/URL metadata, inline preview (embedded PDF iframe or rendered `parsed_markdown`), child attachments, a one-click raw download button (`/sources/<uuid>/raw?download=1`), and reverse links to derived Records (active records for readers; inactive history for authors/admins).
- **Management & Account UI (`/manage/titles`, `/manage/folders`, `/manage/sources`, `/manage/lint`, `/manage/users`, `/manage/asks`, `/account`)**: Create/edit/archive/restore/delete Titles, manage shared Folder prompts and move/rename folder subtrees, rename/delete Sources, run Knowledge Base Lint (`/manage/lint`), manage engineer accounts and personal API tokens, and inspect/delete `ask_traces` diagnostics and feedback (`POST /api/v1/admin/sync-md` triggers full FTS5 + Markdown re-sync via the API).
- **Heading-First Q&A (`makulore ask` / `makulore-ask`)**: Logged-in users run Step 1 (`ask prepare` -> full untruncated Folder/Title/Heading tree + relaxed BM25 hints parameterized via `hit_quota` default `20`) and Step 2 (`ask retrieve` -> elastic 85%/15% dual cap over `record_quota` default `40`, max `500`: 85% reserved for selected heading subtrees and 15% for unseen question-BM25/PRF RRF hits, automatically shifting unused capacity between groups), save cited answers, and optionally record `good`/`bad` feedback. Q&A retrieval uses indexed `heading_path`, query-time stopword removal, and exact-token single-pass `OR` BM25 without altering `/search`. Agent outputs (`makulore mcp` and `makulore ask --json`) return compact payloads.
- **Knowledge Base Lint (`GET /api/v1/lint`, `/manage/lint`, `makulore lint`, `makulore-lint`)**: Two-tier KB auditing for authors/admins. Tier 1 runs deterministic SQLite checks (`missing_title_description`, `empty_title`, `empty_folder`, `bloated_heading`, `bloated_title`, `deep_heading`, `orphan_title`, `archived_target_link`, `unlinked_title_mention`, `dangling_superseded`, `near_duplicate_records`, `orphan_source`, `stale_record`, plus admin-only `ask_knowledge_gap`) with server config overrides (`MAKULORE_LINT_BLOATED_HEADING=15`, `MAKULORE_LINT_BLOATED_TITLE=40`, `MAKULORE_LINT_STALE_DAYS=180`, `MAKULORE_LINT_DUPLICATE_SIMILARITY=0.65`) and query/CLI threshold overrides. Tier 2 uses `makulore-lint` + `lint_kb` / `get_headings` / `update_record` to verify contradictions and propose human-confirmed fixes.
- **Open Knowledge Format Export (`makulore export okf`)**: Client-side CLI exporter bundling active KB pages (or a `--folder` subtree, optionally with `--include-archived`) into a portable OKF `0.3` `.zip` archive with YAML frontmatter (`type` from top folder below root, `tags` from folder path segments, `resource` and clickable `sources` URLs), directional relative `.md` links, and root + subfolder `index.md` navigation files.
- **MCP Integration (`makulore mcp`)**: Local stdio MCP server exposing ingestion, Folder/Title/Record (`update_record`), search, source, `lint_kb`, and `ask_*` tools. `makulore mcp install` / `uninstall` merges or removes the `makulore` entry across Antigravity, GitHub Copilot, Claude Code, Cursor, and Codex by default (plus VS Code via `--agent vscode`) without overwriting sibling servers.
- **Search (`/search`, `/api/v1/search`, `makulore search`, `makulore mcp`)**: SQLite FTS5 (`unicode61` tokenizer, `bm25` ranking, snippets) across Titles, Headings, Records, and Sources, with safe query escaping for punctuation such as `PROJ-123` or `foo/bar`.
