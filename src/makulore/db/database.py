"""Thread-safe SQLite connection and schema initializer."""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def is_legacy_fts_schema(conn: sqlite3.Connection) -> bool:
    """Return True if search_index was created with UNINDEXED heading_path."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'search_index'"
    ).fetchone()
    fts_sql = str(row["sql"]) if row and row["sql"] else ""
    return bool(fts_sql and re.search(r"\bheading_path\s+unindexed\b", fts_sql, re.IGNORECASE))


_SEARCH_INDEX_FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
    entity_type UNINDEXED,
    entity_id UNINDEXED,
    title_id UNINDEXED,
    heading_path,
    body,
    metadata,
    tokenize = 'unicode61'
);
"""

CURRENT_SCHEMA_VERSION = 2


class Database:
    """SQLite database manager configured with WAL mode and foreign keys."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._initialized = False
        self.fts_needs_rebuild = False

    def initialize(self) -> None:
        with self._lock:
            if self._initialized:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            schema_path = Path(__file__).resolve().with_name("schema.sql")
            schema_sql = schema_path.read_text(encoding="utf-8")
            conn = self._connect(enable_wal=True)
            try:
                conn.executescript(schema_sql)
                user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if is_legacy_fts_schema(conn):
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        conn.execute("DROP TABLE search_index")
                        conn.execute("DELETE FROM search_index_map")
                        conn.execute(_SEARCH_INDEX_FTS_DDL)
                        conn.commit()
                    except Exception:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
                    self.fts_needs_rebuild = True
                else:
                    has_active_records = (
                        conn.execute(
                            """
                            SELECT 1 FROM records r
                            JOIN titles t ON t.id = r.title_id
                            WHERE r.status = 'active' AND t.status = 'active'
                            LIMIT 1
                            """
                        ).fetchone()
                        is not None
                    )
                    records_fts_empty = (
                        conn.execute("SELECT 1 FROM records_fts_map LIMIT 1").fetchone() is None
                    )
                    has_any_content = (
                        has_active_records
                        or conn.execute("SELECT 1 FROM titles LIMIT 1").fetchone() is not None
                        or conn.execute("SELECT 1 FROM sources LIMIT 1").fetchone() is not None
                    )
                    if user_version < CURRENT_SCHEMA_VERSION:
                        if has_any_content:
                            self.fts_needs_rebuild = True
                        else:
                            conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
                    elif has_active_records and records_fts_empty:
                        self.fts_needs_rebuild = True
                self._initialized = True
            finally:
                conn.close()

    def _connect(self, *, enable_wal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        if enable_wal:
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        if not self._initialized:
            self.initialize()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    @contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        if not self._initialized:
            self.initialize()
        conn = self._connect()
        try:
            conn.execute("PRAGMA query_only=ON;")
            conn.execute("BEGIN DEFERRED")
            yield conn
        finally:
            if conn.in_transaction:
                conn.rollback()
            conn.close()
