-- Makulore SQLite schema (WAL + FTS5)

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL CHECK (role IN ('reader', 'author', 'admin')),
    password_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_api_tokens_user_id ON api_tokens(user_id);

CREATE TABLE IF NOT EXISTS sources (
    uuid TEXT PRIMARY KEY,
    source_type TEXT NOT NULL CHECK (source_type IN ('file', 'url')),
    title TEXT NOT NULL,
    original_filename TEXT,
    stored_relpath TEXT,
    canonical_url TEXT,
    sha256 TEXT,
    mime_type TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    parent_source_uuid TEXT REFERENCES sources(uuid) ON DELETE SET NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    parsed_markdown TEXT NOT NULL DEFAULT '',
    ingested_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sources_sha256 ON sources(sha256);
CREATE INDEX IF NOT EXISTS idx_sources_canonical_url ON sources(canonical_url);
CREATE INDEX IF NOT EXISTS idx_sources_parent_uuid ON sources(parent_source_uuid);
CREATE INDEX IF NOT EXISTS idx_sources_created_at ON sources(created_at DESC);

CREATE TABLE IF NOT EXISTS folders (
    path TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS titles (
    id TEXT PRIMARY KEY,
    folder_path TEXT NOT NULL DEFAULT '',
    slug TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(folder_path, slug)
);

CREATE INDEX IF NOT EXISTS idx_titles_slug ON titles(slug);
CREATE INDEX IF NOT EXISTS idx_titles_status ON titles(status);

CREATE TABLE IF NOT EXISTS headings (
    id TEXT PRIMARY KEY,
    title_id TEXT NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
    parent_heading_id TEXT REFERENCES headings(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_headings_unique
    ON headings(title_id, COALESCE(parent_heading_id, ''), lower(name));

CREATE INDEX IF NOT EXISTS idx_headings_parent_id ON headings(parent_heading_id);

CREATE TABLE IF NOT EXISTS records (
    uuid TEXT PRIMARY KEY,
    title_id TEXT NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
    heading_id TEXT NOT NULL REFERENCES headings(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL REFERENCES sources(uuid) ON DELETE CASCADE,
    content_md TEXT NOT NULL,
    locator TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'archived')),
    superseded_by_uuid TEXT REFERENCES records(uuid) ON DELETE SET NULL,
    ingested_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_records_heading_id ON records(heading_id);
CREATE INDEX IF NOT EXISTS idx_records_source_id ON records(source_id);
CREATE INDEX IF NOT EXISTS idx_records_title_status_created ON records(title_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_records_status_title_id ON records(status, title_id);
CREATE INDEX IF NOT EXISTS idx_records_status_created ON records(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_records_superseded_by ON records(superseded_by_uuid) WHERE superseded_by_uuid IS NOT NULL;

CREATE TABLE IF NOT EXISTS record_links (
    record_uuid TEXT NOT NULL REFERENCES records(uuid) ON DELETE CASCADE,
    target_title_id TEXT NOT NULL REFERENCES titles(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (record_uuid, target_title_id)
);

CREATE INDEX IF NOT EXISTS idx_record_links_target_title ON record_links(target_title_id);

CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
    entity_type UNINDEXED,
    entity_id UNINDEXED,
    title_id UNINDEXED,
    heading_path,
    body,
    metadata,
    tokenize = 'unicode61'
);

CREATE TABLE IF NOT EXISTS search_index_map (
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    title_id TEXT NOT NULL DEFAULT '',
    fts_rowid INTEGER NOT NULL,
    PRIMARY KEY (entity_type, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_search_index_map_title_id ON search_index_map(title_id);

CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
    record_uuid UNINDEXED,
    title_id UNINDEXED,
    heading_path,
    body,
    metadata,
    tokenize = 'unicode61'
);

CREATE TABLE IF NOT EXISTS records_fts_map (
    record_uuid TEXT PRIMARY KEY,
    title_id TEXT NOT NULL,
    fts_rowid INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_records_fts_map_title ON records_fts_map(title_id);

CREATE TABLE IF NOT EXISTS curation_events (
    id TEXT PRIMARY KEY,
    title_id TEXT REFERENCES titles(id) ON DELETE CASCADE,
    record_uuid TEXT,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('record', 'heading', 'title', 'source')),
    entity_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    changes_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_curation_events_title_created
    ON curation_events(title_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_curation_events_record_created
    ON curation_events(record_uuid, created_at DESC);

CREATE TABLE IF NOT EXISTS ask_traces (
    id TEXT PRIMARY KEY,
    question TEXT NOT NULL,
    asked_by TEXT NOT NULL,
    step1_heading_quota INTEGER NOT NULL,
    step1_record_hit_quota INTEGER NOT NULL,
    step1_title_ids_json TEXT NOT NULL DEFAULT '[]',
    step1_heading_ids_json TEXT NOT NULL DEFAULT '[]',
    step1_bm25_record_uuids_json TEXT NOT NULL DEFAULT '[]',
    step2_selected_heading_ids_json TEXT NOT NULL DEFAULT '[]',
    step2_selected_title_ids_json TEXT NOT NULL DEFAULT '[]',
    step2_queries_json TEXT NOT NULL DEFAULT '[]',
    step2_record_quota INTEGER NOT NULL DEFAULT 0,
    step2_record_uuids_json TEXT NOT NULL DEFAULT '[]',
    answer_md TEXT NOT NULL DEFAULT '',
    cited_record_uuids_json TEXT NOT NULL DEFAULT '[]',
    feedback TEXT NOT NULL DEFAULT 'none' CHECK (feedback IN ('none', 'good', 'bad')),
    feedback_note TEXT NOT NULL DEFAULT '',
    feedback_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ask_traces_created_at ON ask_traces(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ask_traces_feedback ON ask_traces(feedback, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ask_traces_asked_by ON ask_traces(asked_by, created_at DESC);
