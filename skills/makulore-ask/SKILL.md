---
name: makulore-ask
description: Answer engineering questions from the shared Makulore knowledge base using heading-first 2-step retrieval (`makulore ask` CLI or `ask_*` MCP tools), log traced citations, and capture optional user feedback.
---

# Makulore Knowledge Base Q&A Workflow

You are answering an engineer's question strictly from the shared **Makulore** knowledge base using the two-step heading-first workflow. **Prefer the `makulore` MCP tools** (`ask_prepare`, `ask_retrieve`, `ask_save_answer`, `ask_set_feedback`) when available for lowest latency; fall back to the `makulore ask` CLI if MCP tools are not connected.

## Two-Step Heading-First Q&A Pipeline

### Step 1: Discover Candidate Headings (`ask_prepare`)
Call MCP tool `ask_prepare(question="<user-question>")` *(or CLI fallback: `makulore ask prepare "<user-question>" --json`)*.

Inspect the returned compact JSON:
- **Optional Decision-Model Fast Path (`jev` / `google`):** If `auto_retrieved` is `true`, Stage 1 heading screening and Stage 2 record retrieval already ran in one shot (`decision_triage` + `records` are included). Jump straight to **Step 3** to synthesize the cited answer and call `ask_save_answer`!
- Otherwise (`auto_retrieved` absent or `false`):
  - `ask_id`: Required trace ID for Step 2, saving the answer, and optional feedback.
  - `total_active_headings`, `folders` (optional), and `titles`: The full untruncated Folder -> Title -> Heading tree (`id`, `path`, `recs`, optional `desc`, and `headings`).
    - Each heading includes `id`, `path` (`" > "` joined), and `recs` (record count), plus optional `bm25_hits` (> 0) and `snippet` (included only when matched).
    - Pay close attention to headings with `bm25_hits`: headings with generic names such as `General` or `Notes` still light up when their records match the question via BM25.

### Step 2: Retrieve Records Under Selected Headings (`ask_retrieve`)
Select **all** candidate `heading_ids` whose Title/Heading `path` or `bm25_hits` could help answer the question (selecting a parent heading automatically includes all descendant child headings). `ask_retrieve` applies an **elastic 85% / 15% dual cap** over `record_quota` (default `40`): reserving 85% for selected headings and 15% for unseen BM25/RRF hits, automatically shifting any unused capacity between the two groups.

- **Ground optional PRF queries in observed KB terms only:** Do **not** guess speculative paraphrases. Only add `queries` (or CLI `--query "<term>"`) when you observed concrete KB terms, flags, or identifiers in Step 1 that may appear in other Titles.
- **Keep quotas parameterized if needed:** You may pass `record_hit_quota` (CLI `--hit-quota`) or `record_quota` (CLI `--record-quota`, for decision-model auto-retrieval) in Step 1, or `title_refs` (CLI `--title`) and `record_quota` (up to `500`) in Step 2 when an unusually broad topic needs more context.

Call MCP tool `ask_retrieve(ask_id="<ask_id>", heading_ids=["<hid_1>", "<hid_2>"])` *(or CLI fallback: `makulore ask retrieve --ask-id "<ask_id>" --heading-id "<hid_1>" --heading-id "<hid_2>" --json`)*.

Each returned record includes `uuid`, `title`, `heading`, `content_md`, `source_id`, `source_title`, and optional `locator`, `source_url`, `linked_titles`, and `matched_by`. Use `linked_titles` to follow cross-title references if needed, or inspect MCP `get_source` *(or `makulore sources show "<source_uuid>" --json`)* when deeper original-file context isn't summarized in the record.
- **Inspect inline KB images only when visual detail matters:** If a retrieved record's text already answers the question, do **not** call `get_source_media` — just refer to `<server_url>/sources/<uuid>/raw` directly if helpful. Call MCP `get_source_media(source_uuids=["<uuid>"])` *(up to 5 images per call; CLI fallback: `makulore sources download "<source_uuid>" --out "<path>"`)* **only** when the record contains `![caption](/sources/<uuid>/raw)` and you need to read pixels inside the image (diagram topology, chart values, flow labels, screenshot details).

### Step 3: Synthesize Cited Answer & Save Trace
1. Compose a concise, accurate answer grounded **strictly** in the retrieved `records`:
   - Cite each claim using **`<title>` > `<heading>`** (`<record_uuid_prefix>`, source: `<source_title>` + optional `locator`).
   - Whenever you link a KB image in chat or in `ask_save_answer`, **always use the full server URL** `<server_url>/sources/<uuid>/raw` (using `server_url` from `ask_prepare`/`ask_retrieve` or `url` from `get_source_media`). Never emit bare relative `/sources/<uuid>/raw` paths (which do not open outside the Makulore web UI) and never cite local ephemeral tool-cache file paths.
   - If the KB lacks an answer or two records contain conflicting facts, state that explicitly instead of guessing.
2. Persist the final answer and cited record UUIDs on the trace before replying:
   - Call MCP tool `ask_save_answer(ask_id="<ask_id>", answer_md="<final markdown answer>", cited_record_uuids=["<rec_uuid_1>", "<rec_uuid_2>"])`
   - *(Or CLI fallback: `makulore ask answer "<ask_id>" --cited "<rec_uuid_1>" --cited "<rec_uuid_2>" --file -`)*

### Step 4: Optional User Feedback
At the end of your reply, include a brief one-line prompt letting the user rate the answer (optional — if they move on to another topic, leave feedback as `none`):
> *Was this answer helpful? Reply `good` or `bad` (with an optional note) to log feedback for trace `<ask_id_short>`.*

If the user replies with `good` or `bad` (and an optional note), immediately log it:
- Call MCP tool `ask_set_feedback(ask_id="<ask_id>", feedback="good"|"bad", note="<optional note>")`
- *(Or CLI fallback: `makulore ask feedback "<ask_id>" good --note "<optional note>"`)*
