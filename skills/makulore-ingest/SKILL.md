---
name: makulore-ingest
description: Ingest local files (Outlook .msg/.eml, PDF, DOCX, XLSX, PPTX, TXT, MD, JSON, PNG/JPG/WEBP/GIF images, plus embedded PDF/PPTX/DOCX figures), currently open Classic Outlook emails (`outlook`), clipboard/Teams messages or screenshots (`clipboard`), raw text, and web/JIRA/Confluence pages into the shared Makulore knowledge base using the optimized two-stage pipeline, or search existing KB knowledge.
---

# Makulore Knowledge Base Ingestion & Query Workflow

You are driving **Makulore** on behalf of an engineer. **Prefer the `makulore` MCP tools when available for lowest latency; fall back to the `makulore` CLI if MCP tools are not connected.** The user should never need to run multiple manual ingestion commands — you orchestrate the pipeline behind the scenes and present **one clear preview** for approval before committing (or commit directly when the user explicitly requests hands-free / auto-commit ingestion).

## Two-Stage Ingestion Pipeline

### Step 1: Prepare & Chunk (`prepare_ingestion_tool` / `ingest prepare`)
Call MCP tool `prepare_ingestion_tool`:
- Local file or URL: `prepare_ingestion_tool(target="<file-or-url>")`
- Currently opened/selected Classic Outlook email on Windows: `prepare_ingestion_tool(target="outlook")`
- Copied Teams message / HTML / text from clipboard: `prepare_ingestion_tool(target="clipboard", url="https://teams.microsoft.com/l/message/...")` *(url optional)*
- Raw pasted text or pre-fetched authenticated web page (e.g. SSO JIRA/Confluence fetched via browser/MCP): `prepare_ingestion_tool(target="-", prefetched_content="<markdown-or-text>", title="<page-title>", url="<optional-canonical-url>")`

*(CLI fallback: `makulore ingest prepare "<file-or-url|outlook|clipboard>" --json`, or `makulore ingest prepare - --text "<passage>" --title "<title>" --json` / `< fetched_page.md`)*

Inspect the returned compact JSON:
- `source`: metadata, `original_filename` / `canonical_url`, and any extracted email `attachments` or document figures (`ref_id` such as `"att-1"` or `"img-1"`, with optional `metadata.inspect_path` / `metadata.locator`).
- `chunked` and `chunks`: structure-aware chunks (split along Page / Slide / Sheet / Heading boundaries when a source is large):
  - When `chunked` is `false` (small source), `chunks` contains `content_md` inline — no extra fetch needed.
  - When `chunked` is `true` (large source), `chunks` contains chunk metadata (`chunk_id`, `source_ref`, `locator`, `char_count`, `preview`). Call `get_ingestion_chunks(staging_dir="<staging_dir>", chunk_ids=[...])` *(or CLI: `makulore ingest chunks "<staging_dir>" --chunk-id "<id>" --json`)* on demand to read chunk content.
- **Images & Embedded Document Figures (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `clipboard` screenshots, PDF/PPTX/DOCX figures, email inline/attached images & attached-doc figures, and JIRA/Confluence images):**
  - Standalone images set `source.metadata.media_type = "image"`, and documents, emails (including inline `cid:` images and PDF/PPTX/DOCX attachments), and JIRA/Confluence pages with extracted figures inject `![...](asset://img-N)` or `![...](asset://att-N-img-M)` placeholders inside chunks alongside matching entries in `source.attachments`.
  - Call `get_ingestion_media(staging_dir="<staging_dir>", ref_ids=["primary"])` *(or `ref_ids=["img-1", ...]`, omit `ref_ids` to inspect the first 5 staged images)* or inspect the file at `metadata.inspect_path` directly before drafting records. Only images referenced via `asset://...` or `source_ref` are uploaded on commit.
- `duplicate`: if non-null, warn the user that this file (`sha256`), email (`Message-ID`), or URL (`canonical_url`) was already ingested (`duplicate.uuid`, `duplicate.record_count` records) and ask whether to `append`, `supersede_previous`, `replace_previous`, or skip.
- `catalog`: the full untruncated Stage 1 tree:
  - `folders`: folder paths (`""` for root) with shared `description` (`has_system_prompt` indicates inherited extraction rules loaded in Stage 2).
  - `titles`: all active Titles (`id`, `path`, `recs`, optional `desc`, and active `headings` with `id`, `path`, `recs`). Newly created empty Titles appear with `headings: []` so new headings can be proposed under them.
- **Optional Decision-Model Fast Path (`jev` / `google`):** If the client has a Stage 1 decision model configured, `prepare_ingestion_tool` may omit `catalog` (returning `catalog_summary` instead) and already include:
  - `decision_triage`: per-chunk matches (`chunk_matches`, `skipped_chunk_ids`, `matched_heading_ids`, `matched_title_ids`)
  - `extraction_context`: pre-fetched Stage 2 context for the matched headings/titles
  - Inline `content_md` on matched chunks (when total matched chars ≤ 24k)
  - When both `decision_triage` and `extraction_context` are already returned, **skip Step 2 and Step 3's `get_headings` call** and extract directly from the matched chunks using `extraction_context`!
- `staging_dir` and `plan_template_path`: path to a pre-populated `plan_template.json` holding the full unchunked `source` for validation and commit *(pass `out_dir` / `--out` for a persistent custom staging directory, or set `MAKULORE_TEMP_DIR` / `makulore config set --temp-dir` to customize where temporary `makulore_prep_*` folders live)*.

- **Confirm implicit captures (`clipboard` and `outlook`) BEFORE Stage 1 triage:** When ingesting from `clipboard` / `clip` or `outlook` / `outlook:current` *(unless the user explicitly requested hands-free ingestion)*, **stop and ask the user to confirm the captured content before running Stage 1 triage or calling `get_headings`** (pass `use_decision_model=False` / `--no-decision` if doing a preview check first):
  - **Outlook email (`outlook`):** Show the captured **Subject** (`source.title`), **Sender / Date** (from `source.metadata`), and any attachment count/names.
  - **Clipboard (`clipboard`):** Show the inferred **Title** (`source.title`) and/or `chunks[0].preview`.
  - Include any `duplicate` warning right away if `duplicate` is non-null.
  - Proceed to Step 2 and Step 3 **only after** the user confirms the captured content is what they want to ingest.

### Step 2: Stage 1 — Full-Heading Catalog Triage
Read `chunks` (and load chunk contents via `get_ingestion_chunks` when `chunked: true`) and match them against `catalog`:
- Select the relevant existing **`heading_ids`** across `catalog.titles` whose `path` and parent Title/Folder `description` match the chunk content.
- If a source fits an existing Title but needs a **`[NEW]`** heading path (no existing heading fits cleanly, or the Title has `headings: []`), note that Title's `title_ref` (`id` or `path`).
- Cross-title / multi-heading placement is allowed and encouraged when content spans multiple topics.
- If a source (or an unmatched chunk group) has no suitable existing Title, **propose a new Title in an existing non-root folder** from `catalog.folders` (root `""` is NOT allowed — only folders manually created by an admin; if `catalog` was omitted by the decision-model fast path and `skipped_chunk_ids` holds content worth filing, call `list_folders()` to inspect existing non-root folders):
  - Include it in `new_titles` (`{"folder_path": "<existing-folder>", "name": "<Title Name>", "description": "<1-2 sentence routing description>", "system_prompt": "<optional extraction rules>"}`, optional `slug`) when validating and committing — **do NOT call `create_title` ahead of human confirmation**, so Titles, Headings, and Records are reviewed and committed atomically together.
  - **Never invent a non-existent folder and never target root `""`** (folders are admin-governed). If no suitable existing non-root folder exists, stop without uploading or registering the Source and ask the user to have an admin create the folder first.

### Step 3: Stage 2 — Targeted Per-Heading Extraction (`get_headings` / `headings get`)
Batch-fetch extraction prompts (`effective_system_prompt`), `existing_heading_paths`, and **active records ONLY for the selected headings** (for existing Titles):
- Call MCP tool `get_headings(heading_ids=["<hid_1>", "<hid_2>"], title_refs=["<new_heading_title_ref>"])`
- *(CLI fallback: `makulore headings get --heading-id <hid_1> --heading-id <hid_2> --title <new_heading_title_ref> --json`)*
- When proposing a **`[NEW TITLE]`** in an existing non-root folder, call `list_folders()` to inspect inherited folder `system_prompt` values (root `""` -> parent folders -> target `folder_path`) and follow them alongside any proposed Title `system_prompt`. Reference the proposed Title in `entries` by its normalized `folder_path/slug`.

For each returned Title context (and only the chunks that matched it):
1. Follow `effective_system_prompt` (inherited folder prompts root -> nested subfolders + Title `system_prompt`) strictly when extracting facts.
2. Write short, precise, self-contained atomic Markdown `content_md` records:
   - Start each record with a short, descriptive name in bold on its own line, followed by a blank line and the record body. Use the name as a label inside `content_md`, not as a `heading path` segment.
   - Summarize key facts, decisions, conclusions, and exact identifiers/numbers/commands rather than copying long prose, raw logs, full tables, or boilerplate — the full original content is preserved in the linked Source, so leave verbose details there unless `effective_system_prompt` explicitly requires verbatim retention.
   - When the body covers multiple parallel factors, findings, or conditions about the same topic, use a Markdown bullet list with one point per item. Use a numbered list only when order matters. Keep a single point in short prose rather than forcing a list and keep unrelated facts in separate records.
   - Include a specific `locator` when applicable (e.g., `"Page 4"`, `"Slide 7"`, `"Sheet: Limits"`, `"Attachment: spec.pdf"` — or the chunk's `locator`) so readers can jump back to the underlying detail in the source.
3. Assign `heading_path` (e.g. `["Architecture", "Authentication"]` or `["Deployment"]`):
   - Use headings for shared topics. Keep distinct records as separate entries and give them the same `heading_path` when they belong to the same topic. For example, `**Canary rollout**` and `**Rollback procedure**` can be separate records under `["Deployment"]` within the same Title.
   - Prefer an **existing** heading path from `selected_headings` / `existing_heading_paths` whenever it fits cleanly.
   - Only propose a **new** heading path when no existing heading is suitable. Name it for the topic, not for the individual record, even if it starts with just one record.
4. If a new record directly updates or replaces an existing active record returned under `selected_headings`, set `supersedes_uuid` to the old record's UUID.
5. Set `source_ref` to `"primary"` (or the attachment's `ref_id` such as `"att-1"` if the fact came from an extracted email attachment).
6. For key diagrams, charts, or standalone screenshots worth showing inline in the Web UI, include `![descriptive caption](asset://primary)` or `![descriptive caption](asset://img-1)` inside `content_md` together with the synthesized text — Makulore uploads referenced image assets automatically on commit and rewrites `asset://...` to `/sources/<uuid>/raw`.
7. If a record meaningfully references another active Title (or a proposed Title in `new_titles`), attach its path in `linked_title_refs` (e.g. `["eng/auth-service"]`) instead of embedding raw `[[...]]` link syntax inside `content_md`. Never link a record to its own Title, and link selectively (concrete cross-references only).

### Step 4: Validate, Preview, Edit & Commit (`validate_ingestion_plan` + `commit_ingestion_plan`)
1. Validate your `entries` (and any proposed `new_titles`) directly with `plan_template_path` (which hydrates the full unchunked `source` without echoing `parsed_markdown`):
   - Call MCP tool `validate_ingestion_plan(plan_template_path="<plan_template_path>", reingest_mode="append", new_titles=[...], entries=[...])` *(omit `new_titles` when targeting only existing Titles, or pass `plan_json={...}` if constructing a custom plan)*
   - *(CLI fallback: update `new_titles` and `entries` in `plan_template_path` and run `makulore ingest validate "<plan_template_path>" --json`)*
2. Present a numbered preview in chat showing:
   - Source (and duplicate warning if applicable)
   - Any proposed **`[NEW TITLE]`** entries (target existing `folder_path`, `full_path`, `name`, `description`, and optional `system_prompt`)
   - Each entry's target **Title** (marked `[NEW TITLE]` if newly proposed), **Heading Path** marked `[EXISTING]` or `[NEW]`, **Record content** (preserving any lists), `locator`, any `linked_title_refs`, and any `supersedes_uuid`
   - Ask the user to confirm or request edits (renaming/retargeting/dropping proposed Titles, reassigning Title/Heading, editing/splitting/dropping records, or—if authenticated as an admin in token mode—updating an existing Title's `description`/`system_prompt` via `update_title` / `makulore titles update`, archiving, or restoring).
3. Apply any requested edits, re-validate if changed, and commit once confirmed (or immediately if the user explicitly requested hands-free batch ingestion):
   - Call MCP tool `commit_ingestion_plan(plan_template_path="<plan_template_path>", reingest_mode="append", new_titles=[...], entries=[...])` *(atomically creates any proposed Titles in existing folders + Headings + Records; or pass `plan_json={...}` / `plan_file_path="<plan_path>"`)*
   - *(CLI fallback: `makulore ingest commit "<plan_template_path>" --yes --json`)*

## Searching & Reading Existing Knowledge
When checking prior art or looking up specific items during ingestion *(for multi-step user Q&A with cited answers and tracing, use the `makulore-ask` skill instead)*:
- MCP: `search_kb(query=...)`, `list_titles(include_archived=True)`, `get_headings(heading_ids=[...], title_refs=[...])`, `get_titles(refs=[...])`, `get_source(source_uuid=...)`, `list_folders()`
- CLI fallback: `makulore search "<query>" --json`, `makulore titles list --include-archived --json`, `makulore headings get --heading-id ... --json`, `makulore titles get "<title_path>" --json`, `makulore sources show "<source_uuid>" --json`

## Complete MCP Tool Reference (`makulore mcp`)
- Ingestion: `prepare_ingestion_tool`, `get_ingestion_chunks`, `get_ingestion_media`, `get_headings`, `validate_ingestion_plan`, `commit_ingestion_plan`
- Folders, Titles & Records: `list_folders`, `set_folder_prompt`, `list_titles`, `get_titles`, `create_title`, `update_title`, `update_record`
- Heading-First Q&A & Lint (`makulore-ask`, `makulore-lint`): `ask_prepare`, `ask_retrieve`, `ask_save_answer`, `ask_set_feedback`, `lint_kb`
- Search & Sources: `search_kb`, `get_source`, `get_source_media`
