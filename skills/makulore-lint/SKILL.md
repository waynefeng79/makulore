---
name: makulore-lint
description: Audit and maintain the health of the Makulore knowledge base using deterministic Tier 1 checks (`lint_kb` / `makulore lint`) plus targeted LLM semantic inspection for contradictions, duplicates, missing wiki links, taxonomy cleanup, and Q&A knowledge gaps, applying fixes after human confirmation (or automatically when the user explicitly requests hands-free auto-apply).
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

### Step 2: Targeted Tier 2 Semantic Inspection
Do **NOT** scan the entire KB if `lint_kb` already pinpoints issues. Load **only** the affected Titles or Headings (or all headings of a single user-specified Title/folder):
- MCP: `get_headings(heading_ids=[...], title_refs=[...])` or `get_titles(refs=[...], include_inactive=True)` (plus `list_titles(include_archived=True)` when checking routing descriptions or cross-title links).
- *(CLI fallback: `makulore headings get --title <ref> --json` / `makulore titles get <ref> --json`)*

Check for:
1. **Contradictions & Stale Facts:** Compare active records under the same heading (or across `linked_titles`). Flag conflicting numbers, versions, dates, or policies — check `stale_record` hits and underlying `get_source(source_uuid=...)` when unsure which source is authoritative.
2. **Near-Duplicates & Redundant Facts:** Inspect `near_duplicate_records` pairs; decide whether one supersedes/merges cleanly into the other (`status="superseded", superseded_by_uuid=...`) or if both carry distinct facts worth keeping.
3. **Missing or Broken Wiki Links:** Verify `unlinked_title_mention` candidates (ignore incidental word matches) and `archived_target_link` hits; propose adding or removing entries via `linked_title_ids` (check `get_titles(..., include_inactive=True)` first so any preserved archived links are handled intentionally, since passing `linked_title_ids` replaces **all** links on that record!).
4. **Taxonomy & Headings:** For `missing_title_description`, draft a concise 1–2 sentence routing description from the Title's records (`admin` only for `update_title`). For `bloated_heading` / `deep_heading`, propose splitting or reorganizing headings.
5. **Q&A Knowledge Gaps (admin):** Group `ask_knowledge_gap` issues into concrete missing topics/documents the team should ingest next.

### Step 3: Present Numbered Fix Plan for Confirmation
Present a clear grouped summary to the user:
1. **Tier 1 & Tier 2 Findings** (ordered by impact: contradictions/dangling records first, then duplicates/archived links, then missing links/descriptions/gaps).
2. **Numbered Proposed Changes** (e.g. `#1 Supersede record a1b2c3d4 by e5f67890`, `#2 Link record 11223344 -> eng/auth-service`, `#3 Update description on eng/payments`), plus non-automated recommendations (e.g. sources to ingest for `ask_knowledge_gap`, or deleting unused `orphan_source`s in Web UI).
3. Ask the user to approve all or specific numbers (e.g. `apply 1, 2` or edits).

### Step 4: Apply Approved Fixes
Execute **only** the approved fixes (or the validated fix plan if the user explicitly requested hands-free auto-apply):
- Record edits, supersedes, archives, heading moves, and `linked_title_ids` updates: MCP `update_record(record_uuid=..., ...)` or CLI `makulore records update "<record_uuid>" [--content ...] [--heading <seg>] [--status active|superseded|archived] [--superseded-by <uuid>] [--link <title_ref> | --clear-links] --json` *(remember `linked_title_ids` / `--link` replaces **all** links on that record, including archived links; inspect `get_titles(..., include_inactive=True)` first before modifying links)*.
- Title descriptions / prompts / metadata (`admin` only): MCP `update_title(title_id=..., ...)` or CLI `makulore titles update "<title_ref>" [--description ...] [--system-prompt ...] --json`
- Re-run `lint_kb(...)` on the affected scope afterward to confirm the targeted issues are resolved.
