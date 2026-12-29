from __future__ import annotations

import io
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageOps

from app.config import ConfigManager
from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import clamp_focal, is_within, safe_unlink
from app.infra.media_codec import (
    COVER_MAX_WIDTH,
    THUMB_MAX_WIDTH,
    THUMB_QUALITY,
    THUMB_VERSION_TAG,
    extract_video_frame_webp,
    render_blur_preview_webp,
    save_pil_webp_atomic,
)


_FAILED_THUMB_TTL_SEC = 120.0
_FAILED_THUMB_MAX_ENTRIES = 2000
_THUMB_FLUSH_BATCH_SIZE = 10


class ThumbMemCache:
    """純記憶體位元組級 LRU 快取（預設 64 MB），兼顧 0 磁碟寫入霧化衍生與秒級回傳。"""

    def __init__(self, max_bytes: int = 64 * 1024 * 1024) -> None:
        self._max_bytes = max_bytes
        self._total_bytes = 0
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()

    def get(self, key: tuple[Any, ...]) -> bytes | None:
        with self._lock:
            val = self._items.get(key)
            if val is not None:
                self._items.move_to_end(key)
            return val

    def put(self, key: tuple[Any, ...], data: bytes) -> None:
        size = len(data)
        if size <= 0 or size > self._max_bytes // 4:
            return
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._total_bytes -= len(old)
            self._items[key] = data
            self._total_bytes += size
            while self._total_bytes > self._max_bytes and self._items:
                _, evicted = self._items.popitem(last=False)
                self._total_bytes -= len(evicted)

    def evict_id(self, target_id: str) -> None:
        with self._lock:
            victim_keys = [k for k in self._items if len(k) > 1 and k[1] == target_id]
            for k in victim_keys:
                evicted = self._items.pop(k, None)
                if evicted is not None:
                    self._total_bytes -= len(evicted)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._total_bytes = 0


class MediaThumbService:
    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        get_media_record: Callable[[str], dict[str, Any] | None],
        get_tag_dict: Callable[[Any, str], dict[str, Any]],
        get_collection_dict: Callable[[Any, str], dict[str, Any]] | None = None,
        get_collection_auto_media_id: Callable[[Any, Any], str | None] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self._get_media_record = get_media_record
        self._get_tag_dict = get_tag_dict
        self._get_collection_dict = get_collection_dict
        self._get_collection_auto_media_id = get_collection_auto_media_id
        self.mem_cache = ThumbMemCache(max_bytes=64 * 1024 * 1024)
        self._thumb_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="para-thumb")
        self._warming_ids: set[str] = set()
        self._warm_lock = threading.Lock()
        self._failed_lock = threading.Lock()
        self._failed_thumbs: dict[tuple[str, int], float] = {}
        self._pending_thumb_lock = threading.RLock()
        self._pending_thumb_updates: dict[str, tuple[int | None, int | None, float | None, str]] = {}
        self._inflight_guard = threading.Lock()
        self._inflight_locks: dict[str, tuple[threading.Lock, int]] = {}

    def _is_thumb_failed(self, media_id: str, mtime_key: int) -> bool:
        now = time.monotonic()
        key = (media_id, mtime_key)
        with self._failed_lock:
            exp = self._failed_thumbs.get(key)
            if exp is None:
                return False
            if now < exp:
                return True
            self._failed_thumbs.pop(key, None)
            return False

    def _mark_thumb_failed(self, media_id: str, mtime_key: int) -> None:
        now = time.monotonic()
        with self._failed_lock:
            if len(self._failed_thumbs) >= _FAILED_THUMB_MAX_ENTRIES:
                self._failed_thumbs = {k: v for k, v in self._failed_thumbs.items() if v > now}
                if len(self._failed_thumbs) >= _FAILED_THUMB_MAX_ENTRIES:
                    excess = len(self._failed_thumbs) - _FAILED_THUMB_MAX_ENTRIES + 1
                    for k, _ in sorted(self._failed_thumbs.items(), key=lambda kv: kv[1])[:excess]:
                        self._failed_thumbs.pop(k, None)
            self._failed_thumbs[(media_id, mtime_key)] = now + _FAILED_THUMB_TTL_SEC

    def _queue_pending_thumb_update(
        self,
        media_id: str,
        width: int | None,
        height: int | None,
        duration: float | None,
        thumb_file: str,
    ) -> None:
        with self._pending_thumb_lock:
            self._pending_thumb_updates[media_id] = (width, height, duration, thumb_file)
            if len(self._pending_thumb_updates) >= _THUMB_FLUSH_BATCH_SIZE:
                self.flush_pending_thumbs()

    def flush_pending_thumbs(self) -> int:
        with self._pending_thumb_lock:
            if not self._pending_thumb_updates:
                return 0
            rows = [
                (w, h, dur, tf, mid)
                for mid, (w, h, dur, tf) in self._pending_thumb_updates.items()
            ]
            with self.db.session() as conn:
                conn.executemany(
                    """
                    UPDATE media_items
                    SET width = COALESCE(?, width),
                        height = COALESCE(?, height),
                        duration = COALESCE(?, duration),
                        thumb_file = ?
                    WHERE id = ?
                    """,
                    rows,
                )
            self._pending_thumb_updates.clear()
            return len(rows)

    def shutdown(self) -> None:
        self.mem_cache.clear()
        try:
            self._thumb_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        try:
            self.flush_pending_thumbs()
        except Exception:
            pass

    def schedule_prewarm(self, media_ids: list[str]) -> None:
        targets: list[str] = []
        with self._warm_lock:
            for mid in media_ids:
                if mid not in self._warming_ids:
                    self._warming_ids.add(mid)
                    targets.append(mid)
        if not targets:
            return

        batch_lock = threading.Lock()
        remaining = len(targets)

        def _on_batch_item_done() -> None:
            nonlocal remaining
            should_flush = False
            with batch_lock:
                remaining -= 1
                if remaining <= 0:
                    should_flush = True
            if should_flush:
                try:
                    self.flush_pending_thumbs()
                except Exception:
                    pass

        for mid in targets:
            def _job(target_id: str) -> None:
                try:
                    self.ensure_thumbnail(target_id, defer_db_update=True)
                except Exception:
                    pass
                finally:
                    with self._warm_lock:
                        self._warming_ids.discard(target_id)
                    _on_batch_item_done()

            try:
                self._thumb_pool.submit(_job, mid)
            except RuntimeError:
                with self._warm_lock:
                    self._warming_ids.discard(mid)
                _on_batch_item_done()

    def ensure_thumbnail(self, media_id: str, *, defer_db_update: bool = False) -> Path | None:
        # 依 media_id 串行化產生縮圖，避免預熱執行緒與前景請求同時重複解碼/覆寫 SSD
        with self._inflight_guard:
            entry = self._inflight_locks.get(media_id)
            if entry is None:
                item_lock = threading.Lock()
                self._inflight_locks[media_id] = (item_lock, 1)
            else:
                item_lock = entry[0]
                self._inflight_locks[media_id] = (item_lock, entry[1] + 1)
        try:
            with item_lock:
                return self._ensure_thumbnail_locked(media_id, defer_db_update=defer_db_update)
        finally:
            with self._inflight_guard:
                cur = self._inflight_locks.get(media_id)
                if cur is not None:
                    if cur[1] <= 1:
                        self._inflight_locks.pop(media_id, None)
                    else:
                        self._inflight_locks[media_id] = (cur[0], cur[1] - 1)

    def _ensure_thumbnail_locked(self, media_id: str, *, defer_db_update: bool = False) -> Path | None:
        rec = self._get_media_record(media_id)
        if not rec:
            return None

        mtime_key = int(rec["mtime"] or 0)
        if self._is_thumb_failed(media_id, mtime_key):
            return None

        expected_name = f"{media_id}_{mtime_key}_{THUMB_VERSION_TAG}.webp"
        thumb_path = self.config.thumbs_dir / expected_name

        if rec["thumb_file"] == expected_name and thumb_path.is_file():
            return thumb_path
        if thumb_path.is_file():
            if defer_db_update:
                self._queue_pending_thumb_update(media_id, None, None, None, expected_name)
            else:
                with self._pending_thumb_lock:
                    self._pending_thumb_updates.pop(media_id, None)
                with self.db.session() as conn:
                    conn.execute(
                        "UPDATE media_items SET thumb_file = ? WHERE id = ?",
                        (expected_name, media_id),
                    )
            return thumb_path

        self.config.thumbs_dir.mkdir(parents=True, exist_ok=True)
        old_thumb = rec["thumb_file"]
        src_path: Path = rec["abs_path"]

        try:
            if rec["kind"] == "image":
                with Image.open(src_path) as raw_img:
                    orig_w, orig_h = raw_img.size
                    orient = raw_img.getexif().get(274)
                    if orient in (5, 6, 7, 8):
                        orig_w, orig_h = orig_h, orig_w
                    if raw_img.format == "JPEG" and max(raw_img.size) > THUMB_MAX_WIDTH * 2:
                        raw_img.draft("RGB", (THUMB_MAX_WIDTH * 2, THUMB_MAX_WIDTH * 2))
                    transposed = ImageOps.exif_transpose(raw_img)
                    save_pil_webp_atomic(
                        transposed,
                        thumb_path,
                        max_width=THUMB_MAX_WIDTH,
                        quality=THUMB_QUALITY,
                    )
                if defer_db_update:
                    self._queue_pending_thumb_update(media_id, orig_w, orig_h, None, expected_name)
                else:
                    with self._pending_thumb_lock:
                        self._pending_thumb_updates.pop(media_id, None)
                    with self.db.session() as conn:
                        conn.execute(
                            "UPDATE media_items SET width = ?, height = ?, thumb_file = ? WHERE id = ?",
                            (orig_w, orig_h, expected_name, media_id),
                        )
            else:
                ok, vid_w, vid_h, vid_dur = extract_video_frame_webp(
                    src_path=src_path,
                    dest_webp=thumb_path,
                    max_width=THUMB_MAX_WIDTH,
                    timestamp_sec=1.0,
                    quality=THUMB_QUALITY,
                    fallback_zero=True,
                )
                if not ok:
                    self._mark_thumb_failed(media_id, mtime_key)
                    return None
                if defer_db_update:
                    self._queue_pending_thumb_update(media_id, vid_w, vid_h, vid_dur, expected_name)
                else:
                    with self._pending_thumb_lock:
                        self._pending_thumb_updates.pop(media_id, None)
                    with self.db.session() as conn:
                        conn.execute(
                            """
                            UPDATE media_items
                            SET width = COALESCE(?, width),
                                height = COALESCE(?, height),
                                duration = COALESCE(?, duration),
                                thumb_file = ?
                            WHERE id = ?
                            """,
                            (vid_w, vid_h, vid_dur, expected_name, media_id),
                        )
        except Exception:
            self._mark_thumb_failed(media_id, mtime_key)
            return None

        if old_thumb and old_thumb != expected_name:
            self.unlink_thumb_if_unused(old_thumb)
        if not thumb_path.is_file():
            self._mark_thumb_failed(media_id, mtime_key)
            return None
        return thumb_path

    def get_thumbnail_bytes(
        self,
        media_id: str,
        mode: str | None = None,
        blur_level: str | None = None,
    ) -> tuple[bytes, str] | None:
        eff_mode = (mode or str(self.config.get("thumb_preview_mode", "blur"))).strip().lower()
        if eff_mode not in ("blur", "clear"):
            eff_mode = "blur"
        eff_level = (blur_level or str(self.config.get("thumb_blur_level", "medium"))).strip().lower()
        if eff_level not in ("light", "medium", "strong"):
            eff_level = "medium"

        with self.db.read() as conn:
            row = conn.execute(
                "SELECT mtime, thumb_file FROM media_items WHERE id = ?",
                (media_id,),
            ).fetchone()
        if not row:
            return None

        mtime_key = int(row["mtime"] or 0)
        if self._is_thumb_failed(media_id, mtime_key):
            return None
        cache_key = ("m", media_id, mtime_key, eff_mode, eff_level if eff_mode == "blur" else "")
        cached = self.mem_cache.get(cache_key)
        if cached is not None:
            return cached, "image/webp"

        thumb_path = self.ensure_thumbnail(media_id)
        if not thumb_path or not thumb_path.is_file():
            return None

        if eff_mode == "blur":
            data = render_blur_preview_webp(thumb_path, level=eff_level)
            if not data:
                data = thumb_path.read_bytes()
        else:
            data = thumb_path.read_bytes()

        self.mem_cache.put(cache_key, data)
        return data, "image/webp"

    def get_thumbnails_batch_bytes(
        self,
        media_ids: list[str],
        mode: str | None = None,
        blur_level: str | None = None,
    ) -> list[tuple[str, bytes]]:
        clean_ids = list(dict.fromkeys(str(m).strip() for m in media_ids if str(m).strip()))[:32]
        if not clean_ids:
            return []

        def _fetch(mid: str) -> tuple[str, bytes] | None:
            res = self.get_thumbnail_bytes(mid, mode=mode, blur_level=blur_level)
            if res is None:
                return None
            return mid, res[0]

        if len(clean_ids) <= 2:
            out = [_fetch(mid) for mid in clean_ids]
            return [x for x in out if x is not None]

        futures = [self._thumb_pool.submit(_fetch, mid) for mid in clean_ids]
        results: list[tuple[str, bytes]] = []
        for f in futures:
            try:
                item = f.result(timeout=20.0)
                if item is not None:
                    results.append(item)
            except Exception:
                continue
        return results

    def unlink_thumb_if_unused(self, thumb_name: str) -> None:
        with self.db.read() as conn:
            used = conn.execute(
                """
                SELECT 1 FROM media_items WHERE thumb_file = ?
                UNION
                SELECT 1 FROM trash_items WHERE thumb_file = ?
                LIMIT 1
                """,
                (thumb_name, thumb_name),
            ).fetchone()
        if not used:
            safe_unlink(self.config.thumbs_dir / thumb_name)

    def get_tag_cover_path(self, tag_id: str) -> Path | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM tags WHERE id = ?", (tag_id,)).fetchone()
            if not row:
                return None

            if row["cover_mode"] == "file" and row["cover_file"]:
                cover_path = (self.config.covers_dir / row["cover_file"]).resolve()
                if is_within(cover_path, self.config.covers_dir) and cover_path.is_file():
                    return cover_path

            cover_media_id = row["cover_media_id"] if row["cover_mode"] == "media" else None
            if tag_id == UNTAGGED_ID:
                fallback_row = conn.execute(
                    """
                    SELECT m.id FROM media_items m
                    WHERE NOT EXISTS (SELECT 1 FROM media_tags mt WHERE mt.media_id = m.id)
                    ORDER BY m.mtime DESC, m.id ASC LIMIT 1
                    """
                ).fetchone()
            else:
                fallback_row = conn.execute(
                    """
                    SELECT m.id FROM media_items m
                    JOIN media_tags mt ON mt.media_id = m.id
                    WHERE mt.tag_id = ?
                    ORDER BY m.mtime DESC, m.id ASC LIMIT 1
                    """,
                    (tag_id,),
                ).fetchone()

        if cover_media_id:
            thumb = self.ensure_thumbnail(cover_media_id)
            if thumb and thumb.is_file():
                return thumb
        if fallback_row:
            return self.ensure_thumbnail(fallback_row["id"])
        return None

    def _cover_target_meta(self, kind: str) -> tuple[str, Callable[[Any, str], dict[str, Any]], str]:
        if kind == "collection":
            if self._get_collection_dict is None:
                raise RuntimeError("集合封面服務尚未初始化")
            return "tag_collections", self._get_collection_dict, "找不到指定的集合"
        return "tags", self._get_tag_dict, "找不到指定的標籤"

    def _render_cover_bytes(
        self,
        cache_prefix: str,
        target_id: str,
        path: Path | None,
        mode: str | None = None,
        blur_level: str | None = None,
    ) -> tuple[bytes, str] | None:
        if not path or not path.is_file():
            return None
        eff_mode = (mode or "clear").strip().lower()
        if eff_mode != "blur":
            return path.read_bytes(), "image/webp" if path.suffix.lower() == ".webp" else "application/octet-stream"

        eff_level = (blur_level or str(self.config.get("thumb_blur_level", "medium"))).strip().lower()
        if eff_level not in ("light", "medium", "strong"):
            eff_level = "medium"
        try:
            st_ns = path.stat().st_mtime_ns
        except OSError:
            st_ns = 0
        cache_key = (cache_prefix, target_id, path.name, st_ns, "blur", eff_level)
        cached = self.mem_cache.get(cache_key)
        if cached is not None:
            return cached, "image/webp"
        data = render_blur_preview_webp(path, level=eff_level)
        if not data:
            return path.read_bytes(), "image/webp"
        self.mem_cache.put(cache_key, data)
        return data, "image/webp"

    def get_tag_cover_bytes(
        self,
        tag_id: str,
        mode: str | None = None,
        blur_level: str | None = None,
    ) -> tuple[bytes, str] | None:
        return self._render_cover_bytes("c", tag_id, self.get_tag_cover_path(tag_id), mode=mode, blur_level=blur_level)

    def get_collection_cover_path(self, col_id: str) -> Path | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM tag_collections WHERE id = ?", (col_id,)).fetchone()
            if not row:
                return None

            if row["cover_mode"] == "file" and row["cover_file"]:
                cover_path = (self.config.covers_dir / row["cover_file"]).resolve()
                if is_within(cover_path, self.config.covers_dir) and cover_path.is_file():
                    return cover_path

            cover_media_id = row["cover_media_id"] if row["cover_mode"] == "media" else None
            fallback_media_id = (
                self._get_collection_auto_media_id(conn, row)
                if self._get_collection_auto_media_id
                else None
            )

        if cover_media_id:
            thumb = self.ensure_thumbnail(cover_media_id)
            if thumb and thumb.is_file():
                return thumb
        if fallback_media_id:
            return self.ensure_thumbnail(fallback_media_id)
        return None

    def get_collection_cover_bytes(
        self,
        col_id: str,
        mode: str | None = None,
        blur_level: str | None = None,
    ) -> tuple[bytes, str] | None:
        return self._render_cover_bytes(
            "cc", col_id, self.get_collection_cover_path(col_id), mode=mode, blur_level=blur_level
        )

    def _set_cover_from_media(
        self,
        kind: str,
        target_id: str,
        media_id: str,
        focal_x: float = 50.0,
        focal_y: float = 50.0,
    ) -> dict[str, Any]:
        table, get_dict_fn, not_found = self._cover_target_meta(kind)
        rec = self._get_media_record(media_id)
        if not rec:
            raise ValueError("找不到指定的媒體檔案")
        fx = clamp_focal(focal_x)
        fy = clamp_focal(focal_y)

        old_cover_file: str | None = None
        with self.db.session() as conn:
            row = conn.execute(f"SELECT cover_file FROM {table} WHERE id = ?", (target_id,)).fetchone()
            if not row:
                raise ValueError(not_found)
            old_cover_file = row["cover_file"]
            conn.execute(
                f"""
                UPDATE {table}
                SET cover_mode = 'media', cover_media_id = ?, cover_file = NULL,
                    focal_x = ?, focal_y = ?, cover_version = cover_version + 1, updated_at = ?
                WHERE id = ?
                """,
                (media_id, fx, fy, time.time(), target_id),
            )
            result = get_dict_fn(conn, target_id)

        self.mem_cache.evict_id(target_id)
        if old_cover_file:
            safe_unlink(self.config.covers_dir / old_cover_file)
        return result

    def _set_cover_from_video_frame(
        self,
        kind: str,
        target_id: str,
        media_id: str,
        timestamp_sec: float,
        focal_x: float = 50.0,
        focal_y: float = 50.0,
    ) -> dict[str, Any]:
        table, get_dict_fn, not_found = self._cover_target_meta(kind)
        rec = self._get_media_record(media_id)
        if not rec:
            raise ValueError("找不到指定的影片檔案")
        if rec["kind"] != "video":
            raise ValueError("指定的媒體不是影片")

        with self.db.read() as conn:
            row = conn.execute(f"SELECT cover_file FROM {table} WHERE id = ?", (target_id,)).fetchone()
            if not row:
                raise ValueError(not_found)
            old_cover_file = row["cover_file"]

        new_cover_name = f"{target_id}_{int(time.time() * 1000)}.webp"
        dest_cover = self.config.covers_dir / new_cover_name
        ok, _, _, _ = extract_video_frame_webp(
            src_path=rec["abs_path"],
            dest_webp=dest_cover,
            max_width=COVER_MAX_WIDTH,
            timestamp_sec=max(0.0, float(timestamp_sec)),
            quality=86,
            fallback_zero=True,
        )
        if not ok or not dest_cover.is_file():
            raise RuntimeError("無法從影片擷取封面影格，請確認 ffmpeg 可用且影片未損毀")

        fx = clamp_focal(focal_x)
        fy = clamp_focal(focal_y)
        with self.db.session() as conn:
            conn.execute(
                f"""
                UPDATE {table}
                SET cover_mode = 'file', cover_media_id = NULL, cover_file = ?,
                    focal_x = ?, focal_y = ?, cover_version = cover_version + 1, updated_at = ?
                WHERE id = ?
                """,
                (new_cover_name, fx, fy, time.time(), target_id),
            )
            result = get_dict_fn(conn, target_id)

        self.mem_cache.evict_id(target_id)
        if old_cover_file and old_cover_file != new_cover_name:
            safe_unlink(self.config.covers_dir / old_cover_file)
        return result

    def _set_cover_from_upload(
        self,
        kind: str,
        target_id: str,
        data: bytes,
        focal_x: float = 50.0,
        focal_y: float = 50.0,
    ) -> dict[str, Any]:
        table, get_dict_fn, not_found = self._cover_target_meta(kind)
        if not data:
            raise ValueError("上傳的圖片內容為空")
        with self.db.read() as conn:
            row = conn.execute(f"SELECT cover_file FROM {table} WHERE id = ?", (target_id,)).fetchone()
            if not row:
                raise ValueError(not_found)
            old_cover_file = row["cover_file"]

        new_cover_name = f"{target_id}_{int(time.time() * 1000)}.webp"
        dest_cover = self.config.covers_dir / new_cover_name
        try:
            with Image.open(io.BytesIO(data)) as raw_img:
                transposed = ImageOps.exif_transpose(raw_img)
                save_pil_webp_atomic(transposed, dest_cover, max_width=COVER_MAX_WIDTH, quality=86)
        except Exception as exc:
            safe_unlink(dest_cover)
            raise ValueError("無法解析上傳的封面圖片") from exc

        fx = clamp_focal(focal_x)
        fy = clamp_focal(focal_y)
        with self.db.session() as conn:
            conn.execute(
                f"""
                UPDATE {table}
                SET cover_mode = 'file', cover_media_id = NULL, cover_file = ?,
                    focal_x = ?, focal_y = ?, cover_version = cover_version + 1, updated_at = ?
                WHERE id = ?
                """,
                (new_cover_name, fx, fy, time.time(), target_id),
            )
            result = get_dict_fn(conn, target_id)

        self.mem_cache.evict_id(target_id)
        if old_cover_file and old_cover_file != new_cover_name:
            safe_unlink(self.config.covers_dir / old_cover_file)
        return result

    def _update_cover_focal(self, kind: str, target_id: str, focal_x: float, focal_y: float) -> dict[str, Any]:
        table, get_dict_fn, not_found = self._cover_target_meta(kind)
        fx = clamp_focal(focal_x)
        fy = clamp_focal(focal_y)
        with self.db.session() as conn:
            cur = conn.execute(
                f"UPDATE {table} SET focal_x = ?, focal_y = ?, updated_at = ? WHERE id = ?",
                (fx, fy, time.time(), target_id),
            )
            if cur.rowcount == 0:
                raise ValueError(not_found)
            return get_dict_fn(conn, target_id)

    def _reset_cover(self, kind: str, target_id: str) -> dict[str, Any]:
        table, get_dict_fn, not_found = self._cover_target_meta(kind)
        old_cover_file: str | None = None
        with self.db.session() as conn:
            row = conn.execute(f"SELECT cover_file FROM {table} WHERE id = ?", (target_id,)).fetchone()
            if not row:
                raise ValueError(not_found)
            old_cover_file = row["cover_file"]
            conn.execute(
                f"""
                UPDATE {table}
                SET cover_mode = 'auto', cover_media_id = NULL, cover_file = NULL,
                    focal_x = 50.0, focal_y = 50.0, cover_version = cover_version + 1, updated_at = ?
                WHERE id = ?
                """,
                (time.time(), target_id),
            )
            result = get_dict_fn(conn, target_id)
        self.mem_cache.evict_id(target_id)
        if old_cover_file:
            safe_unlink(self.config.covers_dir / old_cover_file)
        return result

    def set_tag_cover_from_media(
        self, tag_id: str, media_id: str, focal_x: float = 50.0, focal_y: float = 50.0
    ) -> dict[str, Any]:
        return self._set_cover_from_media("tag", tag_id, media_id, focal_x, focal_y)

    def set_tag_cover_from_video_frame(
        self, tag_id: str, media_id: str, timestamp_sec: float, focal_x: float = 50.0, focal_y: float = 50.0
    ) -> dict[str, Any]:
        return self._set_cover_from_video_frame("tag", tag_id, media_id, timestamp_sec, focal_x, focal_y)

    def set_tag_cover_from_upload(
        self, tag_id: str, data: bytes, focal_x: float = 50.0, focal_y: float = 50.0
    ) -> dict[str, Any]:
        return self._set_cover_from_upload("tag", tag_id, data, focal_x, focal_y)

    def update_tag_cover_focal(self, tag_id: str, focal_x: float, focal_y: float) -> dict[str, Any]:
        return self._update_cover_focal("tag", tag_id, focal_x, focal_y)

    def reset_tag_cover(self, tag_id: str) -> dict[str, Any]:
        return self._reset_cover("tag", tag_id)

    def set_collection_cover_from_media(
        self, col_id: str, media_id: str, focal_x: float = 50.0, focal_y: float = 50.0
    ) -> dict[str, Any]:
        return self._set_cover_from_media("collection", col_id, media_id, focal_x, focal_y)

    def set_collection_cover_from_video_frame(
        self, col_id: str, media_id: str, timestamp_sec: float, focal_x: float = 50.0, focal_y: float = 50.0
    ) -> dict[str, Any]:
        return self._set_cover_from_video_frame("collection", col_id, media_id, timestamp_sec, focal_x, focal_y)

    def set_collection_cover_from_upload(
        self, col_id: str, data: bytes, focal_x: float = 50.0, focal_y: float = 50.0
    ) -> dict[str, Any]:
        return self._set_cover_from_upload("collection", col_id, data, focal_x, focal_y)

    def update_collection_cover_focal(self, col_id: str, focal_x: float, focal_y: float) -> dict[str, Any]:
        return self._update_cover_focal("collection", col_id, focal_x, focal_y)

    def reset_collection_cover(self, col_id: str) -> dict[str, Any]:
        return self._reset_cover("collection", col_id)
