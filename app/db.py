from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.config import DB_PATH

UNTAGGED_ID = "__untagged__"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    password_hash TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    token_hash TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    ip TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    device_id TEXT,
    ip TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_active_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS passkeys (
    id TEXT PRIMARY KEY,
    credential_id TEXT UNIQUE NOT NULL,
    public_key BLOB NOT NULL,
    sign_count INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    rp_id TEXT NOT NULL,
    transports TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    last_used_at REAL
);

CREATE TABLE IF NOT EXISTS native_biometrics (
    id TEXT PRIMARY KEY,
    device_id TEXT UNIQUE NOT NULL,
    token_hash TEXT UNIQUE NOT NULL,
    created_at REAL NOT NULL,
    last_used_at REAL
);

CREATE TABLE IF NOT EXISTS login_attempts (
    client_key TEXT PRIMARY KEY,
    failures INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    last_attempt_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tags (
    id TEXT PRIMARY KEY,
    name TEXT UNIQUE NOT NULL COLLATE NOCASE,
    cover_mode TEXT NOT NULL DEFAULT 'auto',
    cover_media_id TEXT,
    cover_file TEXT,
    focal_x REAL NOT NULL DEFAULT 50.0,
    focal_y REAL NOT NULL DEFAULT 50.0,
    cover_version INTEGER NOT NULL DEFAULT 1,
    pinned INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    ai_enabled INTEGER NOT NULL DEFAULT 1,
    ai_skip_media INTEGER NOT NULL DEFAULT 0,
    ai_prompt TEXT NOT NULL DEFAULT '',
    ai_rule_include TEXT NOT NULL DEFAULT '',
    ai_rule_exclude TEXT NOT NULL DEFAULT '',
    ai_rule_notes TEXT NOT NULL DEFAULT '',
    ai_group TEXT NOT NULL DEFAULT '',
    ai_mutually_exclusive INTEGER NOT NULL DEFAULT 0,
    ai_profile TEXT NOT NULL DEFAULT '',
    ai_profile_sample_count INTEGER NOT NULL DEFAULT 0,
    ai_profile_updated_at REAL NOT NULL DEFAULT 0,
    ai_profile_locked INTEGER NOT NULL DEFAULT 0,
    ai_sample_pos_ids TEXT NOT NULL DEFAULT '[]',
    ai_sample_neg_ids TEXT NOT NULL DEFAULT '[]',
    ai_wd_anchor_json TEXT NOT NULL DEFAULT '{}',
    wd_rule_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS media_items (
    id TEXT PRIMARY KEY,
    rel_path TEXT UNIQUE NOT NULL,
    category_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    width INTEGER,
    height INTEGER,
    duration REAL,
    thumb_file TEXT,
    ai_scanned_at REAL,
    ai_last_status TEXT,
    manual_reviewed_at REAL,
    ai_caption_json TEXT,
    ai_caption_at REAL,
    ai_caption_model TEXT,
    wd_tags_json TEXT,
    wd_scanned_at REAL,
    source_url TEXT NOT NULL DEFAULT '',
    user_note TEXT NOT NULL DEFAULT '',
    content_hash TEXT,
    view_count INTEGER NOT NULL DEFAULT 0,
    last_viewed_at REAL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_media_mtime ON media_items(mtime DESC);
CREATE INDEX IF NOT EXISTS idx_media_kind_mtime ON media_items(kind, mtime DESC, id ASC);

CREATE TABLE IF NOT EXISTS media_tags (
    media_id TEXT NOT NULL,
    tag_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    confidence REAL,
    evidence TEXT NOT NULL DEFAULT '',
    assigned_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (media_id, tag_id),
    FOREIGN KEY (media_id) REFERENCES media_items(id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS media_tag_rejections (
    media_id TEXT NOT NULL,
    tag_id TEXT NOT NULL,
    rejected_at REAL NOT NULL,
    PRIMARY KEY (media_id, tag_id),
    FOREIGN KEY (media_id) REFERENCES media_items(id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tag_logic_rules (
    id TEXT PRIMARY KEY,
    rule_type TEXT NOT NULL,
    source_tag_ids TEXT NOT NULL,
    target_tag_id TEXT NOT NULL,
    spec_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    apply_to_manual INTEGER NOT NULL DEFAULT 1,
    apply_to_ai INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    FOREIGN KEY (target_tag_id) REFERENCES tags(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tag_collections (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    tag_ids_json TEXT NOT NULL DEFAULT '[]',
    exclude_tag_ids_json TEXT NOT NULL DEFAULT '[]',
    match_mode TEXT NOT NULL DEFAULT 'all',
    sort_mode TEXT NOT NULL DEFAULT 'hot',
    type_filter TEXT NOT NULL DEFAULT 'all',
    cover_mode TEXT NOT NULL DEFAULT 'auto',
    cover_media_id TEXT,
    cover_file TEXT,
    focal_x REAL NOT NULL DEFAULT 50.0,
    focal_y REAL NOT NULL DEFAULT 50.0,
    cover_version INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS media_expansions (
    media_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    sections_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL,
    PRIMARY KEY (media_id, mode),
    FOREIGN KEY (media_id) REFERENCES media_items(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS trash_items (
    id TEXT PRIMARY KEY,
    trash_file TEXT NOT NULL,
    original_rel_path TEXT NOT NULL,
    original_category_name TEXT NOT NULL DEFAULT '',
    original_tag_ids TEXT NOT NULL DEFAULT '[]',
    original_meta_json TEXT NOT NULL DEFAULT '{}',
    original_filename TEXT NOT NULL,
    kind TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    thumb_file TEXT,
    deleted_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS download_jobs (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    url_host TEXT NOT NULL,
    target_category_id TEXT NOT NULL DEFAULT '',
    target_category_name TEXT NOT NULL DEFAULT '無標籤',
    target_tag_ids TEXT NOT NULL DEFAULT '[]',
    target_tag_names TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL,
    engine TEXT,
    saved_count INTEGER NOT NULL DEFAULT 0,
    skipped_duplicates INTEGER NOT NULL DEFAULT 0,
    saved_media_ids TEXT NOT NULL DEFAULT '[]',
    error TEXT,
    created_at REAL NOT NULL,
    finished_at REAL
);
"""


def _configure_connection(conn: sqlite3.Connection, read_only: bool = False) -> None:
    conn.row_factory = sqlite3.Row
    # 降低 SSD 寫入放大：NORMAL 同步 + 記憶體暫存表 + 擴大 WAL checkpoint 間隔
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16000")
    conn.execute("PRAGMA mmap_size=67108864")
    if read_only:
        conn.execute("PRAGMA query_only=ON")
    else:
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint=3000")


class Database:
    """持久寫入連線 + Thread-Local 並行唯讀連線，兼顧 SSD 壽命與 WAL 讀寫併發。"""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._write_conn: sqlite3.Connection | None = None
        self._local = threading.local()
        self._read_conns_lock = threading.Lock()
        # Python 3.12 的 sqlite3.Connection 不支援 weakref，改以 (thread, conn) 追蹤存活狀態
        self._read_conns: list[tuple[threading.Thread, sqlite3.Connection]] = []
        self._last_prune_at = 0.0
        self._conn_gen = 0
        self._closed = False
        self._init_schema()

    def _open_raw(self, read_only: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        _configure_connection(conn, read_only=read_only)
        return conn

    def _get_write_conn(self) -> sqlite3.Connection:
        if self._write_conn is None or self._closed:
            self._closed = False
            self._write_conn = self._open_raw(read_only=False)
        return self._write_conn

    def _prune_dead_read_conns(self) -> None:
        dead_conns: list[sqlite3.Connection] = []
        with self._read_conns_lock:
            self._last_prune_at = time.monotonic()
            if not self._read_conns:
                return
            alive: list[tuple[threading.Thread, sqlite3.Connection]] = []
            for th, c in self._read_conns:
                if th.is_alive():
                    alive.append((th, c))
                else:
                    dead_conns.append(c)
            self._read_conns = alive
        for c in dead_conns:
            try:
                c.close()
            except Exception:
                pass

    def _get_read_conn(self) -> sqlite3.Connection:
        entry: tuple[sqlite3.Connection, int] | None = getattr(self._local, "conn_entry", None)
        if entry is not None and not self._closed and entry[1] == self._conn_gen:
            if len(self._read_conns) > 1 and (time.monotonic() - self._last_prune_at) >= 5.0:
                self._prune_dead_read_conns()
            return entry[0]
        cur_thread = threading.current_thread()
        gen = self._conn_gen
        conn = self._open_raw(read_only=True)
        self._local.conn_entry = (conn, gen)
        dead_conns: list[sqlite3.Connection] = []
        with self._read_conns_lock:
            self._last_prune_at = time.monotonic()
            alive: list[tuple[threading.Thread, sqlite3.Connection]] = []
            for th, c in self._read_conns:
                if th.is_alive():
                    alive.append((th, c))
                else:
                    dead_conns.append(c)
            alive.append((cur_thread, conn))
            self._read_conns = alive
        for c in dead_conns:
            try:
                c.close()
            except Exception:
                pass
        return conn

    def _ensure_columns(
        self,
        conn: sqlite3.Connection,
        table: str,
        columns: list[tuple[str, str]],
    ) -> None:
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col_name, col_def in columns:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._get_write_conn()
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA_SQL)
            now = time.time()

            self._ensure_columns(
                conn,
                "download_jobs",
                [
                    ("saved_media_ids", "TEXT NOT NULL DEFAULT '[]'"),
                    ("target_tag_ids", "TEXT NOT NULL DEFAULT '[]'"),
                    ("target_tag_names", "TEXT NOT NULL DEFAULT '[]'"),
                    ("skipped_duplicates", "INTEGER NOT NULL DEFAULT 0"),
                ],
            )
            self._ensure_columns(
                conn,
                "trash_items",
                [
                    ("original_tag_ids", "TEXT NOT NULL DEFAULT '[]'"),
                    ("original_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
                ],
            )
            self._ensure_columns(
                conn,
                "tags",
                [
                    ("pinned", "INTEGER NOT NULL DEFAULT 0"),
                    ("sort_order", "INTEGER NOT NULL DEFAULT 0"),
                    ("ai_enabled", "INTEGER NOT NULL DEFAULT 1"),
                    ("ai_skip_media", "INTEGER NOT NULL DEFAULT 0"),
                    ("ai_prompt", "TEXT NOT NULL DEFAULT ''"),
                    ("ai_rule_include", "TEXT NOT NULL DEFAULT ''"),
                    ("ai_rule_exclude", "TEXT NOT NULL DEFAULT ''"),
                    ("ai_rule_notes", "TEXT NOT NULL DEFAULT ''"),
                    ("ai_group", "TEXT NOT NULL DEFAULT ''"),
                    ("ai_mutually_exclusive", "INTEGER NOT NULL DEFAULT 0"),
                    ("ai_profile", "TEXT NOT NULL DEFAULT ''"),
                    ("ai_profile_sample_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("ai_profile_updated_at", "REAL NOT NULL DEFAULT 0"),
                    ("ai_profile_locked", "INTEGER NOT NULL DEFAULT 0"),
                    ("ai_sample_pos_ids", "TEXT NOT NULL DEFAULT '[]'"),
                    ("ai_sample_neg_ids", "TEXT NOT NULL DEFAULT '[]'"),
                    ("ai_wd_anchor_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("wd_rule_json", "TEXT NOT NULL DEFAULT '{}'"),
                ],
            )
            self._ensure_columns(
                conn,
                "media_items",
                [
                    ("ai_scanned_at", "REAL"),
                    ("ai_last_status", "TEXT"),
                    ("manual_reviewed_at", "REAL"),
                    ("ai_caption_json", "TEXT"),
                    ("ai_caption_at", "REAL"),
                    ("ai_caption_model", "TEXT"),
                    ("wd_tags_json", "TEXT"),
                    ("wd_scanned_at", "REAL"),
                    ("source_url", "TEXT NOT NULL DEFAULT ''"),
                    ("user_note", "TEXT NOT NULL DEFAULT ''"),
                    ("content_hash", "TEXT"),
                    ("view_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("last_viewed_at", "REAL"),
                ],
            )
            self._ensure_columns(
                conn,
                "media_tags",
                [
                    ("source", "TEXT NOT NULL DEFAULT 'manual'"),
                    ("confidence", "REAL"),
                    ("evidence", "TEXT NOT NULL DEFAULT ''"),
                    ("assigned_at", "REAL NOT NULL DEFAULT 0"),
                ],
            )
            self._ensure_columns(
                conn,
                "tag_collections",
                [
                    ("cover_mode", "TEXT NOT NULL DEFAULT 'auto'"),
                    ("cover_media_id", "TEXT"),
                    ("cover_file", "TEXT"),
                    ("focal_x", "REAL NOT NULL DEFAULT 50.0"),
                    ("focal_y", "REAL NOT NULL DEFAULT 50.0"),
                    ("cover_version", "INTEGER NOT NULL DEFAULT 1"),
                ],
            )

            self._ensure_columns(
                conn,
                "tag_logic_rules",
                [
                    ("spec_json", "TEXT NOT NULL DEFAULT '{}'"),
                ],
            )

            # 索引升級：移除冗餘索引，未掃 WD 圖一律查 wd_tags_json IS NULL
            conn.execute("DROP INDEX IF EXISTS idx_media_tags_media")
            conn.execute("DROP INDEX IF EXISTS idx_media_tags_tag")
            conn.execute("DROP INDEX IF EXISTS idx_media_wd_unscanned")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_tags_tag_media ON media_tags(tag_id, media_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_tags_source ON media_tags(source, tag_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_kind_mtime ON media_items(kind, mtime DESC, id ASC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_size_hash ON media_items(size, content_hash)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_ai_unscanned ON media_items(id) WHERE ai_scanned_at IS NULL"
            )

            conn.execute(
                """
                INSERT OR IGNORE INTO tags
                    (id, name, cover_mode, focal_x, focal_y, cover_version, created_at, updated_at)
                VALUES (?, '', 'auto', 50.0, 50.0, 1, ?, ?)
                """,
                (UNTAGGED_ID, now, now),
            )

            self._migrate_legacy_folders_to_tags(conn, now)
            self._backfill_media_tag_sources(conn)
            self._backfill_media_source_urls(conn)
            conn.commit()

    def _migrate_legacy_folders_to_tags(self, conn: sqlite3.Connection, now: float) -> None:
        """一次性將既有資料夾分類與其封面／焦點無痛遷移為初始標籤（原檔不動）。"""
        done = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'tag_migration_v1'"
        ).fetchone()
        if done:
            return

        has_legacy_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='categories'"
        ).fetchone()

        if has_legacy_table:
            legacy_cats = conn.execute("SELECT * FROM categories").fetchall()
            id_map: dict[str, str] = {}
            for cat in legacy_cats:
                old_id = cat["id"]
                if old_id == "__inbox__":
                    conn.execute(
                        """
                        UPDATE tags
                        SET cover_mode = ?, cover_media_id = ?, cover_file = ?,
                            focal_x = ?, focal_y = ?, cover_version = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            cat["cover_mode"],
                            cat["cover_media_id"],
                            cat["cover_file"],
                            cat["focal_x"],
                            cat["focal_y"],
                            cat["cover_version"],
                            cat["updated_at"],
                            UNTAGGED_ID,
                        ),
                    )
                    continue

                folder_name = (cat["folder_name"] or "").strip()
                if not folder_name:
                    continue
                new_id = f"tag_{old_id[4:]}" if old_id.startswith("cat_") else f"tag_{old_id}"
                id_map[old_id] = new_id
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tags
                        (id, name, cover_mode, cover_media_id, cover_file,
                         focal_x, focal_y, cover_version, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id,
                        folder_name,
                        cat["cover_mode"],
                        cat["cover_media_id"],
                        cat["cover_file"],
                        cat["focal_x"],
                        cat["focal_y"],
                        cat["cover_version"],
                        cat["created_at"],
                        cat["updated_at"],
                    ),
                )

            if id_map:
                media_rows = conn.execute("SELECT id, category_id FROM media_items").fetchall()
                for m in media_rows:
                    mapped_tag = id_map.get(m["category_id"])
                    if mapped_tag:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO media_tags
                                (media_id, tag_id, created_at, source, assigned_at)
                            VALUES (?, ?, ?, 'manual', ?)
                            """,
                            (m["id"], mapped_tag, now, now),
                        )

        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('tag_migration_v1', '1')"
        )

    def _backfill_media_tag_sources(self, conn: sqlite3.Connection) -> None:
        """一次性智慧回填舊資料的標籤來源，讓先前 AI 亂貼的項目能立刻被篩選與一鍵清理。"""
        done = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'ai_source_backfill_v1'"
        ).fetchone()
        if done:
            return

        conn.execute("UPDATE media_tags SET assigned_at = created_at WHERE assigned_at = 0")

        # 標記系統格式標籤（影片 / GIF）
        conn.execute(
            """
            UPDATE media_tags
            SET source = 'auto_format'
            WHERE tag_id IN (
                SELECT id FROM tags WHERE name IN ('影片', 'GIF') COLLATE NOCASE
            )
            """
        )

        # 透過與 ai_scanned_at 的時間戳吻合度（<5秒）辨識舊版 AI 貼上的標籤
        conn.execute(
            """
            UPDATE media_tags
            SET source = 'ai'
            WHERE source = 'manual'
              AND EXISTS (
                  SELECT 1 FROM media_items m
                  WHERE m.id = media_tags.media_id
                    AND m.ai_last_status = 'tagged'
                    AND m.ai_scanned_at IS NOT NULL
                    AND ABS(media_tags.created_at - m.ai_scanned_at) < 5.0
              )
            """
        )

        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('ai_source_backfill_v1', '1')"
        )

    def _backfill_media_source_urls(self, conn: sqlite3.Connection) -> None:
        """一次性將既有的下載紀錄網址回填至媒體項目，避免日後清除佇列紀錄後丟失來源。"""
        done = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'source_url_backfill_v1'"
        ).fetchone()
        if done:
            return
        rows = conn.execute(
            "SELECT url, saved_media_ids FROM download_jobs WHERE status = 'done' AND url != '' AND saved_media_ids != '[]'"
        ).fetchall()
        for row in rows:
            url = str(row["url"] or "").strip()
            if not url:
                continue
            try:
                mids = json.loads(row["saved_media_ids"] or "[]")
            except Exception:
                continue
            if not isinstance(mids, list):
                continue
            valid_ids = [str(x) for x in mids if x]
            if not valid_ids:
                continue
            for offset in range(0, len(valid_ids), 200):
                chunk = valid_ids[offset : offset + 200]
                ph = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE media_items SET source_url = ? WHERE id IN ({ph}) AND (source_url IS NULL OR source_url = '')",
                    (url, *chunk),
                )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('source_url_backfill_v1', '1')"
        )

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        """寫入交易（序列化鎖 + 自動 commit/rollback，復用持久連線免反覆開關 WAL）。"""
        with self._lock:
            if len(self._read_conns) > 1:
                self._prune_dead_read_conns()
            conn = self._get_write_conn()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """純唯讀查詢（WAL 並發、零寫入、零 commit、免排隊搶寫鎖）。"""
        conn = self._get_read_conn()
        yield conn

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._conn_gen += 1
            # 必須先關閉所有唯讀連線快照，WAL checkpoint(TRUNCATE) 才能徹底回收 -wal
            with self._read_conns_lock:
                conns_to_close = [c for _, c in self._read_conns]
                self._read_conns.clear()
            for c in conns_to_close:
                try:
                    c.close()
                except Exception:
                    pass
            if self._write_conn is not None:
                try:
                    self._write_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                try:
                    self._write_conn.close()
                except Exception:
                    pass
                self._write_conn = None
        if hasattr(self._local, "conn_entry"):
            try:
                delattr(self._local, "conn_entry")
            except Exception:
                pass
