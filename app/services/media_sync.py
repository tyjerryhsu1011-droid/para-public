from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from app.config import ConfigManager
from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import (
    _RESERVED_TAG_NAMES,
    detect_auto_format_tag_name,
    is_hidden_dir,
    is_within,
    media_kind,
    safe_unlink,
)
from app.services.media_dedup import compute_file_sha256

logger = logging.getLogger(__name__)

# 目錄 mtime 簽章不變時長週期兜底一次（30 分鐘），徹底消除 300s 輪詢對 SSD 的空轉掃描
_FALLBACK_FULL_SYNC_SECONDS = 1800.0
_ORPHAN_CLEANUP_INTERVAL = 1800.0
# 自動內嵌 SHA-256 的單檔上限，避免超大影片拖慢同步
_AUTO_HASH_MAX_BYTES = 200 * 1024 * 1024
# 同步時自動刪除的熔斷門檻：既有紀錄達 5 筆且消失比例達 50% 以上時拒刪，防外接碟斷線／改資料夾名清空全庫
_MASS_DELETE_MIN_ITEMS = 5
_MASS_DELETE_RATIO = 0.5


class MediaSyncService:
    def __init__(self, config: ConfigManager, db: Database, sync_lock: threading.RLock) -> None:
        self.config = config
        self.db = db
        self.sync_lock = sync_lock
        self._last_sync_at: float = 0.0
        self._last_dir_sig: tuple[tuple[str, int], ...] = ()
        self._last_orphan_cleanup_at: float = 0.0
        self._initial_folder_import_done: bool = False
        self._format_backfill_done: bool = False
        self.last_sync_warning: str = ""

    def _safe_sha256(self, file_path: Path, size: int) -> str | None:
        if size <= 0 or size > _AUTO_HASH_MAX_BYTES:
            return None
        try:
            return compute_file_sha256(file_path)
        except OSError:
            return None

    def invalidate_cache(self) -> None:
        self._last_sync_at = 0.0
        self._last_dir_sig = ()

    def _compute_dir_signature(self, media_root: Path) -> tuple[tuple[str, int], ...]:
        """遞迴僅 stat 目錄層級（不碰任何檔案），有新增刪改立刻察覺、無變動 0 磁碟寫入。"""
        sig: list[tuple[str, int]] = []
        try:
            root_st = media_root.stat()
            sig.append((".", root_st.st_mtime_ns))
            stack: list[tuple[Path, str, int]] = [(media_root, "", 0)]
            while stack:
                cur_dir, rel_prefix, depth = stack.pop()
                if depth >= 4:
                    continue
                try:
                    with os.scandir(cur_dir) as it:
                        for entry in it:
                            if entry.is_dir(follow_symlinks=False) and not is_hidden_dir(entry.name):
                                try:
                                    sub_rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                                    sig.append((sub_rel, entry.stat(follow_symlinks=False).st_mtime_ns))
                                    stack.append((Path(entry.path), sub_rel, depth + 1))
                                except OSError:
                                    continue
                except OSError:
                    continue
        except OSError:
            return ()
        sig.sort()
        return tuple(sig)

    def _ensure_named_tag_in_conn(
        self,
        conn: Any,
        tag_name: str,
        now: float,
        cache: dict[str, str],
    ) -> str:
        key = tag_name.casefold()
        if key in cache:
            return cache[key]
        row = conn.execute(
            "SELECT id FROM tags WHERE name = ? COLLATE NOCASE AND id != ?",
            (tag_name, UNTAGGED_ID),
        ).fetchone()
        if row:
            tid = str(row["id"])
        else:
            tid = f"tag_{secrets.token_hex(4)}"
            conn.execute(
                """
                INSERT INTO tags
                    (id, name, cover_mode, focal_x, focal_y, cover_version, ai_enabled, created_at, updated_at)
                VALUES (?, ?, 'auto', 50.0, 50.0, 1, 0, ?, ?)
                """,
                (tid, tag_name, now, now),
            )
        cache[key] = tid
        return tid

    def _maybe_import_existing_folders_once(
        self,
        conn: Any,
        scanned_files: dict[str, tuple[str, str, int, float]],
        now: float,
    ) -> None:
        flag = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'initial_disk_folders_imported'"
        ).fetchone()
        if flag:
            self._initial_folder_import_done = True
            return

        existing_tag_count = conn.execute(
            "SELECT COUNT(*) FROM tags WHERE id != ?", (UNTAGGED_ID,)
        ).fetchone()[0]
        if existing_tag_count == 0:
            folder_names: set[str] = set()
            for rel_path in scanned_files:
                if "/" in rel_path:
                    top = rel_path.split("/", 1)[0].strip()
                    if top and top not in _RESERVED_TAG_NAMES:
                        folder_names.add(top)
            folder_to_tag: dict[str, str] = {}
            for fname in sorted(folder_names):
                tag_id = f"tag_{secrets.token_hex(4)}"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tags
                        (id, name, cover_mode, focal_x, focal_y, cover_version, created_at, updated_at)
                    VALUES (?, ?, 'auto', 50.0, 50.0, 1, ?, ?)
                    """,
                    (tag_id, fname[:60], now, now),
                )
                row = conn.execute("SELECT id FROM tags WHERE name = ?", (fname[:60],)).fetchone()
                if row:
                    folder_to_tag[fname] = row["id"]

            if folder_to_tag:
                media_rows = conn.execute("SELECT id, rel_path FROM media_items").fetchall()
                for m in media_rows:
                    rel = m["rel_path"]
                    if "/" in rel:
                        top = rel.split("/", 1)[0].strip()
                        tid = folder_to_tag.get(top)
                        if tid:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO media_tags
                                    (media_id, tag_id, created_at, source, assigned_at)
                                VALUES (?, ?, ?, 'manual', ?)
                                """,
                                (m["id"], tid, now, now),
                            )

        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('initial_disk_folders_imported', '1')"
        )
        self._initial_folder_import_done = True

    def _maybe_backfill_format_tags_once(
        self,
        conn: Any,
        media_root: Path,
        now: float,
        tag_cache: dict[str, str],
        touched_tags: set[str],
    ) -> None:
        flag = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'auto_format_tags_backfilled'"
        ).fetchone()
        if flag:
            self._format_backfill_done = True
            return

        rows = conn.execute("SELECT id, rel_path, kind, ext FROM media_items").fetchall()
        for row in rows:
            abs_path = (media_root / row["rel_path"]).resolve()
            auto_name = detect_auto_format_tag_name(abs_path, row["kind"], row["ext"])
            if not auto_name:
                continue
            tid = self._ensure_named_tag_in_conn(conn, auto_name, now, tag_cache)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO media_tags
                    (media_id, tag_id, created_at, source, assigned_at)
                VALUES (?, ?, ?, 'auto_format', ?)
                """,
                (row["id"], tid, now, now),
            )
            if cur.rowcount > 0:
                touched_tags.add(tid)

        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('auto_format_tags_backfilled', '1')"
        )
        self._format_backfill_done = True

    def ingest_single_files(self, rel_paths: list[str]) -> list[str]:
        """針對剛上傳或剛下載的單批檔案做 O(k) 增量入庫，免全樹重掃保護 SSD。"""
        if not rel_paths:
            return []
        media_root = self.config.media_root
        now = time.time()
        ingested_ids: list[str] = []

        with self.sync_lock:
            to_process: list[tuple[str, Path, str, str, int, float]] = []
            for rel in dict.fromkeys(rel_paths):
                abs_path = (media_root / rel).resolve()
                if not is_within(abs_path, media_root) or not abs_path.is_file():
                    continue
                ext = abs_path.suffix.lower()
                kind = media_kind(ext)
                if not kind:
                    continue
                try:
                    st = abs_path.stat()
                except OSError:
                    continue
                norm_rel = abs_path.relative_to(media_root).as_posix()
                to_process.append((norm_rel, abs_path, kind, ext, int(st.st_size), float(st.st_mtime)))

            if not to_process:
                return []

            with self.db.session() as conn:
                format_tag_cache: dict[str, str] = {}
                touched_tags: set[str] = set()
                for norm_rel, abs_path, kind, ext, size, mtime in to_process:
                    existing = conn.execute(
                        "SELECT id, size, mtime FROM media_items WHERE rel_path = ?",
                        (norm_rel,),
                    ).fetchone()
                    if existing:
                        mid = str(existing["id"])
                        if existing["size"] != size or abs(float(existing["mtime"]) - mtime) >= 1e-6:
                            conn.execute(
                                """
                                UPDATE media_items
                                SET kind = ?, ext = ?, size = ?, mtime = ?,
                                    width = NULL, height = NULL, duration = NULL,
                                    thumb_file = NULL, content_hash = NULL
                                WHERE id = ?
                                """,
                                (kind, ext, size, mtime, mid),
                            )
                    else:
                        mid = f"m_{secrets.token_hex(6)}"
                        conn.execute(
                            """
                            INSERT INTO media_items
                                (id, rel_path, category_id, kind, ext, size, mtime, created_at)
                            VALUES (?, ?, '', ?, ?, ?, ?, ?)
                            """,
                            (mid, norm_rel, kind, ext, size, mtime, now),
                        )
                    ingested_ids.append(mid)

                    auto_name = detect_auto_format_tag_name(abs_path, kind, ext)
                    if auto_name:
                        tid = self._ensure_named_tag_in_conn(conn, auto_name, now, format_tag_cache)
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO media_tags
                                (media_id, tag_id, created_at, source, assigned_at)
                            VALUES (?, ?, ?, 'auto_format', ?)
                            """,
                            (mid, tid, now, now),
                        )
                        if cur.rowcount > 0:
                            touched_tags.add(tid)

                if touched_tags:
                    ph = ",".join("?" for _ in touched_tags)
                    conn.execute(f"UPDATE tags SET updated_at = ? WHERE id IN ({ph})", (now, *touched_tags))

            self._last_dir_sig = self._compute_dir_signature(media_root)
            self._last_sync_at = time.monotonic()

        return ingested_ids

    def sync_library(self, force: bool = True, *, allow_mass_delete: bool = False) -> None:
        """統一索引 media_root 下所有圖影（目錄無變動直接零寫入跳過，斷線／大量消失自動熔斷防清庫）。"""
        with self.sync_lock:
            now_mono = time.monotonic()
            media_root = self.config.media_root
            if not media_root.exists() or not media_root.is_dir():
                with self.db.read() as rconn:
                    db_count = int(rconn.execute("SELECT COUNT(*) FROM media_items").fetchone()[0])
                if db_count > 0:
                    self.last_sync_warning = f"圖庫資料夾不存在或未掛載（{media_root}），已中止同步以保護 {db_count} 筆紀錄。"
                    logger.warning(self.last_sync_warning)
                    return
                media_root.mkdir(parents=True, exist_ok=True)
            dir_sig = self._compute_dir_signature(media_root)

            if (
                not force
                and self._last_sync_at > 0
                and dir_sig
                and dir_sig == self._last_dir_sig
                and (now_mono - self._last_sync_at) < _FALLBACK_FULL_SYNC_SECONDS
            ):
                return

            scanned_files: dict[str, tuple[str, str, int, float]] = {}
            for dirpath, dirnames, filenames in os.walk(media_root):
                dirnames[:] = [d for d in dirnames if not is_hidden_dir(d)]
                base_path = Path(dirpath)
                for fname in filenames:
                    fpath = base_path / fname
                    ext = fpath.suffix.lower()
                    kind = media_kind(ext)
                    if not kind:
                        continue
                    try:
                        if not is_within(fpath, media_root):
                            continue
                        st = fpath.stat()
                        rel = fpath.relative_to(media_root).as_posix()
                        scanned_files[rel] = (kind, ext, int(st.st_size), float(st.st_mtime))
                    except OSError:
                        continue

            # 先做純唯讀 Diff：零異動且初始化旗標已完成時，完全不開寫入交易（保護 SSD）
            with self.db.read() as rconn:
                existing_media_rows = [dict(r) for r in rconn.execute("SELECT * FROM media_items").fetchall()]
                if not self._initial_folder_import_done:
                    self._initial_folder_import_done = (
                        rconn.execute(
                            "SELECT 1 FROM schema_meta WHERE key = 'initial_disk_folders_imported'"
                        ).fetchone()
                        is not None
                    )
                if not self._format_backfill_done:
                    self._format_backfill_done = (
                        rconn.execute(
                            "SELECT 1 FROM schema_meta WHERE key = 'auto_format_tags_backfilled'"
                        ).fetchone()
                        is not None
                    )

            existing_by_rel = {row["rel_path"]: row for row in existing_media_rows}
            stale_by_lower: dict[str, dict[str, Any]] = {
                rel.lower(): row for rel, row in existing_by_rel.items() if rel not in scanned_files
            }

            matched_media_ids: set[str] = set()
            to_rename: list[tuple[str, str, str, float, str | None, str]] = []
            to_update: list[tuple[str, str, str, int, float, str | None, str]] = []
            to_insert: list[tuple[str, str, str, str, int, float, str | None]] = []
            unmatched_new: list[tuple[str, str, str, int, float]] = []
            auto_tag_candidates: list[tuple[str, str, str, str]] = []
            thumbs_to_delete: list[str] = []

            for rel_path, (kind, ext, size, mtime) in scanned_files.items():
                old = existing_by_rel.get(rel_path)
                if old is None:
                    old = stale_by_lower.pop(rel_path.lower(), None)

                if old is not None:
                    matched_media_ids.add(old["id"])
                    same_stat = old["size"] == size and abs(float(old["mtime"]) - mtime) < 1e-6
                    if same_stat:
                        if old["rel_path"] != rel_path:
                            to_rename.append((rel_path, kind, ext, mtime, old.get("content_hash"), old["id"]))
                    else:
                        if old["thumb_file"]:
                            thumbs_to_delete.append(old["thumb_file"])
                        to_update.append((rel_path, kind, ext, size, mtime, None, old["id"]))
                        auto_tag_candidates.append((old["id"], rel_path, kind, ext))
                else:
                    unmatched_new.append((rel_path, kind, ext, size, mtime))

            # 外部改檔名／搬移保留原 ID、標籤與備註：優先以 (size, sha256) 精準配對，其次以唯一 (kind, ext, size, mtime) 兜底
            if unmatched_new:
                missing_rows = [row for row in existing_media_rows if row["id"] not in matched_media_ids]
                if missing_rows:
                    missing_by_size_hash: dict[tuple[int, str], list[dict[str, Any]]] = {}
                    missing_sizes_with_hash: set[int] = set()
                    missing_legacy_key: dict[tuple[str, str, int, int], list[dict[str, Any]]] = {}

                    for row in missing_rows:
                        rsz = int(row["size"] or 0)
                        rh = str(row.get("content_hash") or "").strip()
                        if rsz > 0 and rh:
                            missing_by_size_hash.setdefault((rsz, rh), []).append(row)
                            missing_sizes_with_hash.add(rsz)
                        elif rsz > 0:
                            lkey = (str(row["kind"]), str(row["ext"]), rsz, int(round(float(row["mtime"] or 0.0) * 1000)))
                            missing_legacy_key.setdefault(lkey, []).append(row)

                    still_unmatched: list[tuple[str, str, str, int, float]] = []
                    new_hash_cache: dict[str, str | None] = {}
                    for entry in unmatched_new:
                        rel_path, kind, ext, size, mtime = entry
                        if size in missing_sizes_with_hash:
                            digest = self._safe_sha256(media_root / rel_path, size)
                            new_hash_cache[rel_path] = digest
                            if digest:
                                cands = missing_by_size_hash.get((size, digest))
                                if cands:
                                    matched_row = cands.pop(0)
                                    matched_media_ids.add(matched_row["id"])
                                    to_rename.append((rel_path, kind, ext, mtime, digest, matched_row["id"]))
                                    continue
                        still_unmatched.append(entry)

                    # 第二輪：舊紀錄尚無 content_hash 時，僅接受一對一唯一的 (kind, ext, size, mtime_ms)
                    new_legacy_buckets: dict[tuple[str, str, int, int], list[tuple[str, str, str, int, float]]] = {}
                    for entry in still_unmatched:
                        rel_path, kind, ext, size, mtime = entry
                        lkey = (kind, ext, size, int(round(mtime * 1000)))
                        new_legacy_buckets.setdefault(lkey, []).append(entry)

                    unmatched_new = []
                    for entry in still_unmatched:
                        rel_path, kind, ext, size, mtime = entry
                        lkey = (kind, ext, size, int(round(mtime * 1000)))
                        mcands = missing_legacy_key.get(lkey)
                        ncands = new_legacy_buckets.get(lkey)
                        if mcands and ncands and len(mcands) == 1 and len(ncands) == 1 and mcands[0]["id"] not in matched_media_ids:
                            matched_row = mcands.pop(0)
                            matched_media_ids.add(matched_row["id"])
                            digest = new_hash_cache.get(rel_path)
                            if rel_path not in new_hash_cache:
                                digest = self._safe_sha256(media_root / rel_path, size)
                            to_rename.append((rel_path, kind, ext, mtime, digest, matched_row["id"]))
                            continue
                        unmatched_new.append(entry)

                for rel_path, kind, ext, size, mtime in unmatched_new:
                    media_id = f"m_{secrets.token_hex(6)}"
                    to_insert.append((media_id, rel_path, kind, ext, size, mtime, None))
                    auto_tag_candidates.append((media_id, rel_path, kind, ext))

            deleted_media_ids: list[str] = []
            deleted_thumbs: list[str] = []
            for row in existing_media_rows:
                if row["id"] not in matched_media_ids:
                    deleted_media_ids.append(row["id"])
                    if row["thumb_file"]:
                        deleted_thumbs.append(row["thumb_file"])

            # 斷線／大量消失熔斷：避免圖庫未掛載或改資料夾名時把標籤與備註一次清光
            skip_delete = False
            if deleted_media_ids and not allow_mass_delete:
                total_existing = len(existing_media_rows)
                if len(scanned_files) == 0 and total_existing > 0:
                    skip_delete = True
                elif total_existing >= _MASS_DELETE_MIN_ITEMS and (len(deleted_media_ids) / total_existing) >= _MASS_DELETE_RATIO:
                    skip_delete = True
            if skip_delete:
                self.last_sync_warning = (
                    f"偵測到 {len(deleted_media_ids)}/{len(existing_media_rows)} 筆檔案同時消失，"
                    "已暫停自動清除以保護標籤與備註（請確認圖庫資料夾是否已掛載或改名）。"
                )
                logger.warning(self.last_sync_warning)
                deleted_media_ids = []
            else:
                self.last_sync_warning = ""
                thumbs_to_delete.extend(deleted_thumbs)

            has_db_changes = bool(
                to_rename
                or to_update
                or to_insert
                or deleted_media_ids
                or not self._initial_folder_import_done
                or not self._format_backfill_done
            )

            now = time.time()
            referenced_thumbs: set[str] | None = None

            if has_db_changes:
                with self.db.session() as conn:
                    if to_rename:
                        conn.executemany(
                            "UPDATE media_items SET rel_path = ?, kind = ?, ext = ?, mtime = ?, content_hash = COALESCE(?, content_hash) WHERE id = ?",
                            to_rename,
                        )
                    if to_update:
                        conn.executemany(
                            """
                            UPDATE media_items
                            SET rel_path = ?, kind = ?, ext = ?, size = ?, mtime = ?,
                                content_hash = ?, width = NULL, height = NULL, duration = NULL, thumb_file = NULL
                            WHERE id = ?
                            """,
                            to_update,
                        )
                    if to_insert:
                        conn.executemany(
                            """
                            INSERT INTO media_items
                                (id, rel_path, category_id, kind, ext, size, mtime, content_hash, created_at)
                            VALUES (?, ?, '', ?, ?, ?, ?, ?, ?)
                            """,
                            [(mid, rel, k, e, sz, mt, ch, now) for mid, rel, k, e, sz, mt, ch in to_insert],
                        )
                    if deleted_media_ids:
                        ph_del = ",".join("?" for _ in deleted_media_ids)
                        conn.execute(f"DELETE FROM media_items WHERE id IN ({ph_del})", tuple(deleted_media_ids))
                        conn.execute(
                            f"""
                            UPDATE tags
                            SET cover_mode = 'auto', cover_media_id = NULL,
                                cover_version = cover_version + 1, updated_at = ?
                            WHERE cover_media_id IN ({ph_del})
                            """,
                            (now, *deleted_media_ids),
                        )

                    if not self._initial_folder_import_done:
                        self._maybe_import_existing_folders_once(conn, scanned_files, now)

                    format_tag_cache: dict[str, str] = {}
                    touched_format_tags: set[str] = set()
                    for mid, rel_path, kind, ext in auto_tag_candidates:
                        abs_path = (media_root / rel_path).resolve()
                        auto_name = detect_auto_format_tag_name(abs_path, kind, ext)
                        if not auto_name:
                            continue
                        tid = self._ensure_named_tag_in_conn(conn, auto_name, now, format_tag_cache)
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO media_tags
                                (media_id, tag_id, created_at, source, assigned_at)
                            VALUES (?, ?, ?, 'auto_format', ?)
                            """,
                            (mid, tid, now, now),
                        )
                        if cur.rowcount > 0:
                            touched_format_tags.add(tid)

                    if not self._format_backfill_done:
                        self._maybe_backfill_format_tags_once(
                            conn, media_root, now, format_tag_cache, touched_format_tags
                        )

                    if touched_format_tags:
                        ph_ft = ",".join("?" for _ in touched_format_tags)
                        conn.execute(
                            f"UPDATE tags SET updated_at = ? WHERE id IN ({ph_ft})",
                            (now, *touched_format_tags),
                        )

                    if thumbs_to_delete or (now_mono - self._last_orphan_cleanup_at) >= _ORPHAN_CLEANUP_INTERVAL:
                        referenced_thumbs = {
                            row[0]
                            for row in conn.execute(
                                """
                                SELECT thumb_file FROM media_items WHERE thumb_file IS NOT NULL
                                UNION
                                SELECT thumb_file FROM trash_items WHERE thumb_file IS NOT NULL
                                """
                            ).fetchall()
                        }

            if thumbs_to_delete and referenced_thumbs is not None:
                for thumb_name in set(thumbs_to_delete):
                    if thumb_name not in referenced_thumbs:
                        safe_unlink(self.config.thumbs_dir / thumb_name)

            if (
                has_db_changes
                and referenced_thumbs is not None
                and self.config.thumbs_dir.is_dir()
                and (now_mono - self._last_orphan_cleanup_at) >= _ORPHAN_CLEANUP_INTERVAL
            ):
                self._last_orphan_cleanup_at = now_mono
                cutoff = time.time() - 10.0
                for entry in self.config.thumbs_dir.iterdir():
                    if not entry.is_file() or entry.name.startswith(".") or entry.suffix.lower() != ".webp":
                        continue
                    if entry.name not in referenced_thumbs:
                        try:
                            if entry.stat().st_mtime < cutoff:
                                entry.unlink(missing_ok=True)
                        except OSError:
                            pass

            self._last_dir_sig = self._compute_dir_signature(media_root)
            self._last_sync_at = time.monotonic()
