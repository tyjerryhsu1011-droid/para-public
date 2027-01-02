from __future__ import annotations

import json
import math
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageOps

from app.config import ConfigManager
from app.db import Database
from app.infra.fs_utils import is_within, safe_unlink, sanitize_filename, unique_dest_path
from app.infra.media_codec import (
    THUMB_MAX_WIDTH,
    THUMB_QUALITY,
    THUMB_VERSION_TAG,
    extract_video_frame_webp,
    save_pil_webp_atomic,
)


class MediaTrashService:
    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        sync_lock: threading.RLock,
        get_media_record: Callable[[str], dict[str, Any] | None],
        invalidate_sync: Callable[[], None],
        ingest_fn: Callable[[list[str]], list[str]],
        set_item_tags_fn: Callable[..., dict[str, Any]],
        unlink_thumb_fn: Callable[[str], None],
        evict_mem_cache: Callable[[str], None],
        clear_pending_views_fn: Callable[[list[str]], None] | None = None,
        flush_views_fn: Callable[[], int] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.sync_lock = sync_lock
        self._get_media_record = get_media_record
        self._invalidate_sync = invalidate_sync
        self._ingest_fn = ingest_fn
        self._set_item_tags_fn = set_item_tags_fn
        self._unlink_thumb_fn = unlink_thumb_fn
        self._evict_mem_cache = evict_mem_cache
        self._clear_pending_views_fn = clear_pending_views_fn
        self._flush_views_fn = flush_views_fn

    def trash_items_detailed(self, media_ids: list[str]) -> tuple[int, list[str]]:
        if not media_ids:
            return 0, []
        if self._flush_views_fn is not None:
            try:
                self._flush_views_fn()
            except Exception:
                pass
        self.config.trash_dir.mkdir(parents=True, exist_ok=True)
        retention_days = max(1, int(self.config.get("trash_retention_days", 7)))
        now = time.time()
        expires_at = now + retention_days * 86400
        trash_ids: list[str] = []
        deleted_ids: list[str] = []

        with self.sync_lock:
            for mid in list(dict.fromkeys(media_ids)):
                rec = self._get_media_record(mid)
                if not rec:
                    continue
                src_path: Path = rec["abs_path"]
                trash_id = f"t_{secrets.token_hex(6)}"
                trash_filename = f"{trash_id}{rec['ext']}"
                dest_trash = self.config.trash_dir / trash_filename

                try:
                    shutil.move(str(src_path), str(dest_trash))
                except OSError:
                    continue

                with self.db.session() as conn:
                    media_row = conn.execute("SELECT * FROM media_items WHERE id = ?", (mid,)).fetchone()
                    tag_rows = conn.execute(
                        """
                        SELECT mt.tag_id AS id, t.name, mt.source, mt.confidence, mt.evidence, mt.created_at, mt.assigned_at
                        FROM media_tags mt
                        JOIN tags t ON t.id = mt.tag_id
                        WHERE mt.media_id = ?
                        """,
                        (mid,),
                    ).fetchall()
                    rej_rows = conn.execute(
                        "SELECT tag_id, rejected_at FROM media_tag_rejections WHERE media_id = ?",
                        (mid,),
                    ).fetchall()
                    orig_tag_ids = [r["id"] for r in tag_rows]
                    orig_label = "、".join(r["name"] for r in tag_rows) if tag_rows else "無標籤"
                    meta_snapshot = {
                        "tag_entries": [
                            {
                                "tag_id": str(r["id"]),
                                "source": str(r["source"] or "manual"),
                                "confidence": r["confidence"],
                                "evidence": str(r["evidence"] or ""),
                                "created_at": r["created_at"],
                                "assigned_at": r["assigned_at"],
                            }
                            for r in tag_rows
                        ],
                        "rejections": [
                            {"tag_id": str(r["tag_id"]), "rejected_at": r["rejected_at"]}
                            for r in rej_rows
                        ],
                    }
                    if media_row is not None:
                        mkeys = set(media_row.keys())
                        for col in (
                            "user_note",
                            "source_url",
                            "view_count",
                            "last_viewed_at",
                            "manual_reviewed_at",
                            "ai_scanned_at",
                            "ai_last_status",
                            "ai_caption_json",
                            "ai_caption_at",
                            "ai_caption_model",
                            "wd_tags_json",
                            "wd_scanned_at",
                            "content_hash",
                            "width",
                            "height",
                            "duration",
                        ):
                            if col in mkeys:
                                meta_snapshot[col] = media_row[col]

                    conn.execute(
                        """
                        INSERT INTO trash_items
                            (id, trash_file, original_rel_path, original_category_name, original_tag_ids,
                             original_meta_json, original_filename, kind, ext, size, thumb_file, deleted_at, expires_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            trash_id,
                            trash_filename,
                            rec["rel_path"],
                            orig_label,
                            json.dumps(orig_tag_ids),
                            json.dumps(meta_snapshot, ensure_ascii=False),
                            src_path.name,
                            rec["kind"],
                            rec["ext"],
                            rec["size"],
                            rec["thumb_file"],
                            now,
                            expires_at,
                        ),
                    )
                    conn.execute("DELETE FROM media_items WHERE id = ?", (mid,))
                    conn.execute(
                        """
                        UPDATE tags
                        SET cover_mode = 'auto', cover_media_id = NULL,
                            cover_version = cover_version + 1, updated_at = ?
                        WHERE cover_media_id = ?
                        """,
                        (now, mid),
                    )
                self._evict_mem_cache(mid)
                deleted_ids.append(mid)
                trash_ids.append(trash_id)
            self._invalidate_sync()
        if deleted_ids and self._clear_pending_views_fn is not None:
            self._clear_pending_views_fn(deleted_ids)

        return len(trash_ids), trash_ids

    def trash_items(self, media_ids: list[str]) -> int:
        count, _ = self.trash_items_detailed(media_ids)
        return count

    def purge_expired_trash(self) -> int:
        now = time.time()
        with self.db.read() as rconn:
            expired = rconn.execute(
                "SELECT id, trash_file, thumb_file FROM trash_items WHERE expires_at <= ?",
                (now,),
            ).fetchall()
        if not expired:
            return 0
        exp_ids = [r["id"] for r in expired]
        with self.db.session() as conn:
            ph = ",".join("?" for _ in exp_ids)
            conn.execute(f"DELETE FROM trash_items WHERE id IN ({ph})", tuple(exp_ids))
        for row in expired:
            safe_unlink(self.config.trash_dir / row["trash_file"])
            if row["thumb_file"]:
                self._unlink_thumb_fn(row["thumb_file"])
        return len(expired)

    def list_trash(self) -> list[dict[str, Any]]:
        self.purge_expired_trash()
        now = time.time()
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM trash_items ORDER BY deleted_at DESC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            days_left = max(1, math.ceil((float(r["expires_at"]) - now) / 86400))
            out.append(
                {
                    "id": r["id"],
                    "kind": r["kind"],
                    "original_tags_label": r["original_category_name"] or "無標籤",
                    "deleted_at": r["deleted_at"],
                    "expires_at": r["expires_at"],
                    "days_left": days_left,
                    "thumb_url": f"/api/trash/{r['id']}/thumb",
                }
            )
        return out

    def get_trash_thumb_path(self, trash_id: str) -> Path | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM trash_items WHERE id = ?", (trash_id,)).fetchone()
        if not row:
            return None
        if row["thumb_file"]:
            p = self.config.thumbs_dir / row["thumb_file"]
            if p.is_file():
                return p
        src = self.config.trash_dir / row["trash_file"]
        if not src.is_file():
            return None
        thumb_name = f"tr_{trash_id}_{THUMB_VERSION_TAG}.webp"
        dest = self.config.thumbs_dir / thumb_name
        try:
            if row["kind"] == "image":
                with Image.open(src) as raw_img:
                    save_pil_webp_atomic(
                        ImageOps.exif_transpose(raw_img),
                        dest,
                        max_width=THUMB_MAX_WIDTH,
                        quality=THUMB_QUALITY,
                    )
            else:
                ok, _, _, _ = extract_video_frame_webp(
                    src_path=src,
                    dest_webp=dest,
                    max_width=THUMB_MAX_WIDTH,
                    timestamp_sec=1.0,
                    quality=THUMB_QUALITY,
                    fallback_zero=True,
                )
                if not ok:
                    return None
        except Exception:
            return None
        if dest.is_file():
            with self.db.session() as conn:
                conn.execute("UPDATE trash_items SET thumb_file = ? WHERE id = ?", (thumb_name, trash_id))
            return dest
        return None

    def restore_trash(self, trash_ids: list[str]) -> int:
        if not trash_ids:
            return 0
        media_root = self.config.media_root
        media_root.mkdir(parents=True, exist_ok=True)
        restored_records: list[tuple[str, list[str], dict[str, Any]]] = []

        with self.sync_lock:
            for tid in list(dict.fromkeys(trash_ids)):
                with self.db.read() as conn:
                    row = conn.execute("SELECT * FROM trash_items WHERE id = ?", (tid,)).fetchone()
                if not row:
                    continue
                src = self.config.trash_dir / row["trash_file"]
                if not src.is_file():
                    with self.db.session() as conn:
                        conn.execute("DELETE FROM trash_items WHERE id = ?", (tid,))
                    continue

                orig_rel = row["original_rel_path"] or row["original_filename"]
                orig_parent = (media_root / Path(orig_rel).parent).resolve()
                if not is_within(orig_parent, media_root):
                    orig_parent = media_root
                orig_parent.mkdir(parents=True, exist_ok=True)
                dest = unique_dest_path(orig_parent, sanitize_filename(row["original_filename"]))
                try:
                    shutil.move(str(src), str(dest))
                except OSError:
                    continue

                try:
                    orig_tags = json.loads(row["original_tag_ids"] or "[]")
                    if not isinstance(orig_tags, list):
                        orig_tags = []
                except Exception:
                    orig_tags = []

                meta_snap: dict[str, Any] = {}
                try:
                    raw_meta = row["original_meta_json"] if "original_meta_json" in row.keys() else "{}"
                    parsed_meta = json.loads(raw_meta or "{}")
                    if isinstance(parsed_meta, dict):
                        meta_snap = parsed_meta
                except Exception:
                    meta_snap = {}

                rel_restored = dest.resolve().relative_to(media_root).as_posix()
                restored_records.append((rel_restored, [str(x) for x in orig_tags], meta_snap))

                with self.db.session() as conn:
                    conn.execute("DELETE FROM trash_items WHERE id = ?", (tid,))

            if restored_records:
                self._ingest_fn([rel for rel, _, _ in restored_records])
                now = time.time()
                with self.db.session() as conn:
                    existing_tag_ids = {str(r[0]) for r in conn.execute("SELECT id FROM tags").fetchall()}
                    for rel_path, tag_ids, meta_snap in restored_records:
                        mrow = conn.execute(
                            "SELECT id FROM media_items WHERE rel_path = ?", (rel_path,)
                        ).fetchone()
                        if not mrow:
                            continue
                        mid = str(mrow["id"])

                        # 還原完整中繼資料（備註、來源網址、觀看次數、審核紀錄、AI/WD 快取）
                        if meta_snap:
                            conn.execute(
                                """
                                UPDATE media_items
                                SET user_note = ?,
                                    source_url = ?,
                                    view_count = ?,
                                    last_viewed_at = ?,
                                    manual_reviewed_at = ?,
                                    ai_scanned_at = ?,
                                    ai_last_status = ?,
                                    ai_caption_json = ?,
                                    ai_caption_at = ?,
                                    ai_caption_model = ?,
                                    wd_tags_json = ?,
                                    wd_scanned_at = ?,
                                    content_hash = COALESCE(?, content_hash),
                                    width = COALESCE(?, width),
                                    height = COALESCE(?, height),
                                    duration = COALESCE(?, duration)
                                WHERE id = ?
                                """,
                                (
                                    str(meta_snap.get("user_note") or ""),
                                    str(meta_snap.get("source_url") or ""),
                                    int(meta_snap.get("view_count") or 0),
                                    meta_snap.get("last_viewed_at"),
                                    meta_snap.get("manual_reviewed_at"),
                                    meta_snap.get("ai_scanned_at"),
                                    meta_snap.get("ai_last_status"),
                                    meta_snap.get("ai_caption_json"),
                                    meta_snap.get("ai_caption_at"),
                                    meta_snap.get("ai_caption_model"),
                                    meta_snap.get("wd_tags_json"),
                                    meta_snap.get("wd_scanned_at"),
                                    meta_snap.get("content_hash"),
                                    meta_snap.get("width"),
                                    meta_snap.get("height"),
                                    meta_snap.get("duration"),
                                    mid,
                                ),
                            )

                        # 還原標籤來源、信心值與證據（舊回收紀錄退回 original_tag_ids）
                        tag_entries = meta_snap.get("tag_entries") if isinstance(meta_snap.get("tag_entries"), list) else None
                        if tag_entries is not None:
                            for e in tag_entries:
                                tid_val = str(e.get("tag_id") or "")
                                if tid_val not in existing_tag_ids:
                                    continue
                                src_val = str(e.get("source") or "manual")
                                if src_val not in ("manual", "ai", "auto_format"):
                                    src_val = "manual"
                                conn.execute(
                                    """
                                    INSERT OR REPLACE INTO media_tags
                                        (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                                    VALUES (?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        mid,
                                        tid_val,
                                        e.get("created_at") or now,
                                        src_val,
                                        e.get("confidence"),
                                        str(e.get("evidence") or ""),
                                        e.get("assigned_at") or now,
                                    ),
                                )
                        elif tag_ids:
                            for tid_val in tag_ids:
                                if tid_val not in existing_tag_ids:
                                    continue
                                conn.execute(
                                    """
                                    INSERT OR IGNORE INTO media_tags
                                        (media_id, tag_id, created_at, source, assigned_at)
                                    VALUES (?, ?, ?, 'manual', ?)
                                    """,
                                    (mid, tid_val, now, now),
                                )

                        # 還原否決名單
                        rejections = meta_snap.get("rejections") if isinstance(meta_snap.get("rejections"), list) else []
                        for rej in rejections:
                            rtid = str(rej.get("tag_id") or "")
                            if rtid in existing_tag_ids:
                                conn.execute(
                                    "INSERT OR REPLACE INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                                    (mid, rtid, rej.get("rejected_at") or now),
                                )

        return len(restored_records)

    def purge_trash(self, trash_ids: list[str] | None = None, purge_all: bool = False) -> int:
        with self.db.session() as conn:
            if purge_all:
                rows = conn.execute("SELECT id, trash_file, thumb_file FROM trash_items").fetchall()
                conn.execute("DELETE FROM trash_items")
            else:
                ids = list(dict.fromkeys(trash_ids or []))
                if not ids:
                    return 0
                ph = ",".join("?" for _ in ids)
                rows = conn.execute(
                    f"SELECT id, trash_file, thumb_file FROM trash_items WHERE id IN ({ph})",
                    tuple(ids),
                ).fetchall()
                conn.execute(f"DELETE FROM trash_items WHERE id IN ({ph})", tuple(ids))

        for r in rows:
            safe_unlink(self.config.trash_dir / r["trash_file"])
            if r["thumb_file"]:
                self._unlink_thumb_fn(r["thumb_file"])
        return len(rows)
