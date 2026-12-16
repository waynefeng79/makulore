---
name: makulore-lint
description: Audit and maintain the health of the Makulore knowledge base using deterministic Tier 1 checks (`lint_kb` / `makulore lint`) plus proactive Tier 2 LLM semantic inspection for contradictions, semantic duplicates, misfiled records, missing wiki links, taxonomy cleanup, and Q&A knowledge gaps, applying fixes after human confirmation (or automatically when the user explicitly requests hands-free auto-apply).
---

# Makulore Knowledge Base Lint & Curation Workflow

You are auditing and improving the **Makulore** knowledge base on behalf of an engineer (`author` or `admin`). **Prefer the `makulore` MCP tools when available; fall back to the `makulore` CLI if MCP tools are not connected.** **Never mutate KB Titles, Records, or Links silently** — present a numbered fix plan and apply changes after human confirmation (or apply automatically and report the exact changes when the user explicitly requests hands-free auto-apply).

## Two-Tier Lint Pipeline

### Step 1: Deterministic Tier 1 Scan (`lint_kb` / `makulore lint`)
Start with a zero-token structural scan across the whole KB, a folder, or a specific Title:
- MCP: `lint_kb(folder="<optional-folder>", title="<optional-title-ref>", severity="<warning|info>", checks=[...], bloated_heading=..., bloated_title=..., stale_days=..., duplicate_similarity=..., limit=200)`
- *(CLI fallback: `makulore lint [--folder <folder>] [--title <title>] [--severity <warning|info>] [--check <code>] [--bloated-heading <n>] [--bloated-title <n>] [--stale-days <n>] [--duplicate-similarity <f>] [--limit <n>] [--json]`)*

Inspect `counts_by_severity`, `counts_by_code`, `thresholds`, and `issues`. Common check codes:
- **Structure:** `missing_title_description`, `empty_title`, `empty_folder`, `bloated_heading`, `bloated_title`, `deep_heading`
- **Wiki Links:** `orphan_title`, `archived_target_link`, `unlinked_title_mention`
- **Records & Sources:** `dangling_superseded`, `near_duplicate_records`, `orphan_source`, `stale_record`
- **Q&A Gaps (admin):** `ask_knowledge_gap`

### Step 2: Proactive Tier 2 Semantic Inspection
Tier 1 (`lint_kb`) only catches deterministic structural, lexical-similarity, and staleness signals — it **cannot** catch pure semantic contradictions between fresh records, paraphrased duplicates, or records filed under the wrong Title/Heading. **Always run Tier 2 semantic inspection beyond Tier 1 hits:**

First call `list_folders()` and `list_titles(include_archived=True)` *(or CLI `makulore folders list --json` and `makulore titles list --include-archived --json`)* to inspect all folders and Titles in scope, their `record_count` (`recs`), `updated_at`, and routing descriptions:
- **Scoped lint (`folder` / `title` specified) or small/medium KB (<= ~30 active Titles or <= ~300 active records):** Batch-load **all** active Titles in scope via `get_titles(refs=[...])` *(5–10 Titles per batch; or `get_headings` when targeting specific multi-record headings)* — even when Tier 1 returned zero warnings on those Titles.
- **Large KB:** Cover Tier 2 systematically without exhausting context by inspecting: (a) all Tier 1 flagged Titles/Headings, (b) multi-record headings (`recs >= 2`) and recently updated Titles (`updated_at`) where new facts are most likely to conflict with older ones, and (c) linked / same-folder Title clusters. Note which folders remain unaudited so the user can follow up folder-by-folder (`folder="<name>"`).
- *(CLI fallback: `makulore titles get <ref> --json` / `makulore headings get --title <ref> --json`)*

Check for:
1. **Contradictions & Stale Facts (Intra-Heading & Cross-Title):** Compare active records within each multi-record heading AND across `linked_titles` / same-folder Titles. Flag conflicting numbers, versions, dates, owners, or policies — inspect `stale_record` hits and underlying `get_source(source_uuid=...)` / `get_source_media(source_uuids=[...])` when unsure which source is authoritative.
2. **Near-Duplicates, Paraphrased Duplicates & Misfiled Records:** Inspect both Tier 1 `near_duplicate_records` pairs and semantically overlapping records written with different wording (`get_titles`); decide whether one supersedes/merges cleanly into the other (`status="superseded", superseded_by_uuid=...`), belongs in a different Title and/or Heading (`update_record(record_uuid=..., title_id="<target-title>", heading_path=[...])`), or carries distinct facts worth keeping.
3. **Missing or Broken Wiki Links:** Verify `unlinked_title_mention` candidates (ignore incidental word matches), spot implicit cross-title references discovered while reading records, and fix `archived_target_link` hits; propose adding or removing entries via `linked_title_ids` (check `get_titles(..., include_inactive=True)` first so any preserved archived links are handled intentionally, since passing `linked_title_ids` replaces **all** links on that record!).
4. **Taxonomy, Folder Placement & Headings:** Check whether any Title is placed in the wrong folder compared to `list_folders()` descriptions (`admin` only to move via `update_title(title_id=..., folder_path="<target-folder>")` into an existing non-root folder; warn if `author`-scoped and note an admin must move it). For `bloated_heading` / `deep_heading`, propose splitting or reorganizing headings.
5. **Q&A Knowledge Gaps (admin):** Group `ask_knowledge_gap` issues into concrete missing topics/documents the team should ingest next.

### Step 3: Present Numbered Fix Plan for Confirmation
Present a clear grouped summary to the user:
1. **Semantic Audit Coverage** (e.g. `Inspected 18/18 active Titles across all folders`, or exact folders covered / remaining on large KBs).
2. **Tier 1 & Tier 2 Findings** (ordered by impact: contradictions/dangling records first, then duplicates/archived links, then misfiled Titles/records, missing links/descriptions/gaps).
3. **Numbered Proposed Changes** (e.g. `#1 Supersede record a1b2c3d4 by e5f67890`, `#2 Move record 11223344 -> eng/auth-service > Tokens`, `#3 Move title eng/deploy-notes -> folder ops`, `#4 Link record 55667788 -> eng/payments`), plus non-automated recommendations (e.g. sources to ingest for `ask_knowledge_gap`, or deleting unused `orphan_source`s in Web UI).
4. Ask the user to approve all or specific numbers (e.g. `apply 1, 2` or edits).

### Step 4: Apply Approved Fixes
Execute **only** the approved fixes (or the validated fix plan if the user explicitly requested hands-free auto-apply):
- Record edits, supersedes, archives, Title/Heading moves, and `linked_title_ids` updates: MCP `update_record(record_uuid=..., title_id=..., heading_path=[...], ...)` or CLI `makulore records update "<record_uuid>" [--content ...] [--title-id <title_ref>] [--heading <seg>] [--heading-id <hid>] [--status active|superseded|archived] [--superseded-by <uuid>] [--link <title_ref> | --clear-links] --json` *(remember `linked_title_ids` / `--link` replaces **all** links on that record, including archived links; inspect `get_titles(..., include_inactive=True)` first before modifying links)*.
- Title folder moves, descriptions, prompts, or metadata (`admin` only): MCP `update_title(title_id=..., folder_path=..., ...)` or CLI `makulore titles update "<title_ref>" [--folder <target-folder>] [--description ...] [--system-prompt ...] --json`
- Re-run `lint_kb(...)` on the affected scope afterward to confirm the targeted issues are resolved.
