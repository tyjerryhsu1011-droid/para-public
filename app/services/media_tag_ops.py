from __future__ import annotations

import json
import os
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable

from app.config import ConfigManager
from app.db import Database
from app.infra.fs_utils import ALL_MEDIA_EXTS, safe_unlink, sanitize_filename, unique_dest_path
from app.services.media_tags import MediaTagService
from app.services.tag_logic import load_media_wd_scores, rules_use_wd

_VIEW_THROTTLE_SECONDS = 1.5
_VIEW_FLUSH_BATCH_SIZE = 10
_VIEW_FLUSH_INTERVAL_SECONDS = 20.0


def load_tag_details_map(conn: Any, media_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for offset in range(0, len(media_ids), 500):
        chunk = media_ids[offset : offset + 500]
        ph = ",".join("?" for _ in chunk)
        mt_rows = conn.execute(
            f"""
            SELECT media_id, tag_id, source, confidence, evidence
            FROM media_tags
            WHERE media_id IN ({ph})
            ORDER BY created_at ASC
            """,
            tuple(chunk),
        ).fetchall()
        for mt in mt_rows:
            result.setdefault(mt["media_id"], []).append(
                {
                    "tag_id": mt["tag_id"],
                    "source": mt["source"] or "manual",
                    "confidence": mt["confidence"],
                    "evidence": mt["evidence"] or "",
                }
            )
    return result


def format_media_item(
    row: Any,
    tag_details: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    mid = row["id"]
    details = tag_details if tag_details is not None else []
    tag_ids = [d["tag_id"] for d in details]
    ai_entries = [d for d in details if d.get("source") == "ai"]
    ai_confs = [float(d["confidence"]) for d in ai_entries if d.get("confidence") is not None]
    keys = set(row.keys())
    ext = str(row["ext"] or "").lower()
    ai_summary = ""
    raw_cap = row["ai_caption_json"] if "ai_caption_json" in keys else None
    if raw_cap:
        try:
            cap = json.loads(raw_cap)
            if isinstance(cap, dict):
                ai_summary = str(cap.get("summary_zh") or "")
        except Exception:
            pass

    return {
        "id": mid,
        "kind": row["kind"],
        "ext": ext,
        "is_gif": ext == ".gif",
        "width": row["width"],
        "height": row["height"],
        "duration": row["duration"],
        "size": row["size"],
        "mtime": row["mtime"],
        "tag_ids": tag_ids,
        "tag_details": details,
        "has_ai_tags": bool(ai_entries),
        "ai_tag_count": len(ai_entries),
        "ai_min_confidence": min(ai_confs) if ai_confs else None,
        "reviewed_at": row["manual_reviewed_at"] if "manual_reviewed_at" in keys else None,
        "ai_last_status": row["ai_last_status"] if "ai_last_status" in keys else None,
        "ai_summary": ai_summary,
        "source_url": str(row["source_url"] or "") if "source_url" in keys else "",
        "user_note": str(row["user_note"] or "") if "user_note" in keys else "",
        "view_count": int(row["view_count"] or 0) if "view_count" in keys else 0,
        "last_viewed_at": row["last_viewed_at"] if "last_viewed_at" in keys else None,
        "thumb_url": f"/api/media/{mid}/thumb",
        "stream_url": f"/api/media/{mid}/file",
    }


class MediaTagOpsService:
    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        tag_svc: MediaTagService,
        sync_fn: Callable[[bool], None],
        ingest_fn: Callable[[list[str]], list[str]],
        logic_svc: Any | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.tag_svc = tag_svc
        self._sync_fn = sync_fn
        self._ingest_fn = ingest_fn
        self._logic_svc = logic_svc
        self._view_lock = threading.Lock()
        self._view_throttle: dict[str, float] = {}
        self._pending_views: dict[str, tuple[int, float]] = {}
        self._last_views_flush_at: float = time.monotonic()

    def apply_logic_in_tx(
        self,
        conn: Any,
        media_id: str,
        *,
        newly_added_ids: set[str],
        explicitly_removed_ids: set[str],
        now: float,
        rules: list[dict[str, Any]],
        tag_lookup: dict[str, dict[str, Any]],
        protected_ids: set[str],
    ) -> tuple[list[str], list[str]]:
        if not self._logic_svc or not rules:
            return [], []
        rows = conn.execute(
            "SELECT tag_id, source, confidence FROM media_tags WHERE media_id = ?",
            (media_id,),
        ).fetchall()
        cur_ids = {r["tag_id"] for r in rows}
        src_map = {r["tag_id"]: (r["source"] or "manual") for r in rows}
        conf_map = {r["tag_id"]: float(r["confidence"]) for r in rows if r["confidence"] is not None}
        wd_scores = load_media_wd_scores(conn, media_id) if rules_use_wd(rules) else None
        ev = self._logic_svc.evaluate_tag_set(
            cur_ids,
            rules=rules,
            mode="manual",
            newly_added_ids=newly_added_ids,
            explicitly_removed_ids=explicitly_removed_ids,
            source_map=src_map,
            confidence_map=conf_map,
            protected_ids=protected_ids,
            wd_scores=wd_scores,
        )
        added = ev["added_ids"]
        removed = ev["removed_ids"]
        for tid in added:
            conn.execute(
                "DELETE FROM media_tag_rejections WHERE media_id = ? AND tag_id = ?",
                (media_id, tid),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO media_tags
                    (media_id, tag_id, created_at, source, assigned_at)
                VALUES (?, ?, ?, 'manual', ?)
                """,
                (media_id, tid, now, now),
            )
        for tid in removed:
            if src_map.get(tid) == "ai":
                conn.execute(
                    "INSERT OR REPLACE INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                    (media_id, tid, now),
                )
            conn.execute(
                "DELETE FROM media_tags WHERE media_id = ? AND tag_id = ?",
                (media_id, tid),
            )
        added_names = [tag_lookup[t]["name"] for t in added if t in tag_lookup]
        removed_names = [tag_lookup[t]["name"] for t in removed if t in tag_lookup]
        return added_names, removed_names

    _apply_logic_in_tx = apply_logic_in_tx

    def _flush_pending_views_locked(self) -> int:
        if not self._pending_views:
            self._last_views_flush_at = time.monotonic()
            return 0
        updates = [
            (delta, ts, ts, mid)
            for mid, (delta, ts) in self._pending_views.items()
            if delta > 0
        ]
        if updates:
            with self.db.session() as conn:
                conn.executemany(
                    """
                    UPDATE media_items
                    SET view_count = COALESCE(view_count, 0) + ?,
                        last_viewed_at = CASE
                            WHEN last_viewed_at IS NULL OR last_viewed_at < ? THEN ?
                            ELSE last_viewed_at
                        END
                    WHERE id = ?
                    """,
                    updates,
                )
        self._pending_views.clear()
        self._last_views_flush_at = time.monotonic()
        return len(updates)

    def flush_pending_views(self) -> int:
        with self._view_lock:
            return self._flush_pending_views_locked()

    def clear_pending_views(self, media_ids: list[str]) -> None:
        if not media_ids:
            return
        with self._view_lock:
            for mid in media_ids:
                self._pending_views.pop(mid, None)
                self._view_throttle.pop(mid, None)

    def record_media_view(self, media_id: str) -> dict[str, Any]:
        now = time.time()
        now_mono = time.monotonic()
        # 在鎖內核對 DB 並計算 delta，避免與並發 flush 產生漏計或重複計算
        with self._view_lock:
            with self.db.read() as conn:
                row = conn.execute(
                    "SELECT COALESCE(view_count, 0) AS view_count, last_viewed_at FROM media_items WHERE id = ?",
                    (media_id,),
                ).fetchone()
            if not row:
                self._view_throttle.pop(media_id, None)
                self._pending_views.pop(media_id, None)
                raise ValueError("找不到指定的媒體檔案")

            db_view_count = int(row["view_count"] or 0)
            last_ts = self._view_throttle.get(media_id)
            throttled = last_ts is not None and (now - last_ts) < _VIEW_THROTTLE_SECONDS

            if throttled:
                pending_delta, pending_ts = self._pending_views.get(media_id, (0, 0.0))
                last_viewed_at = pending_ts if pending_ts > 0 else row["last_viewed_at"]
            else:
                if len(self._view_throttle) > 2000:
                    cutoff = now - 60.0
                    self._view_throttle = {k: v for k, v in self._view_throttle.items() if v >= cutoff}
                self._view_throttle[media_id] = now
                prev_delta, _ = self._pending_views.get(media_id, (0, 0.0))
                pending_delta = prev_delta + 1
                self._pending_views[media_id] = (pending_delta, now)
                last_viewed_at = now

            total_view_count = db_view_count + pending_delta
            if not throttled:
                total_pending_hits = sum(d for d, _ in self._pending_views.values())
                if (
                    len(self._pending_views) >= _VIEW_FLUSH_BATCH_SIZE
                    or total_pending_hits >= _VIEW_FLUSH_BATCH_SIZE
                    or (now_mono - self._last_views_flush_at) >= _VIEW_FLUSH_INTERVAL_SECONDS
                ):
                    self._flush_pending_views_locked()

        return {
            "ok": True,
            "id": media_id,
            "media_id": media_id,
            "view_count": total_view_count,
            "last_viewed_at": last_viewed_at,
        }

    def set_item_tags(
        self,
        media_id: str,
        tag_ids: list[str],
        *,
        tag_entries: list[dict[str, Any]] | None = None,
        reviewed_at: float | None = None,
        update_reviewed: bool = False,
        apply_logic: bool = True,
    ) -> dict[str, Any]:
        now = time.time()
        if tag_entries is not None:
            raw_ids = [str(e.get("tag_id") or "").strip() for e in tag_entries]
            valid_ids, _ = self.tag_svc.resolve_valid_tag_ids(raw_ids)
            entry_by_id = {str(e.get("tag_id") or "").strip(): e for e in tag_entries}
        else:
            valid_ids, _ = self.tag_svc.resolve_valid_tag_ids(tag_ids)
            entry_by_id = {}

        logic_added: list[str] = []
        logic_removed: list[str] = []

        with self.db.session() as conn:
            exists = conn.execute("SELECT 1 FROM media_items WHERE id = ?", (media_id,)).fetchone()
            if not exists:
                raise ValueError("找不到指定的媒體檔案")
            old_rows = conn.execute(
                "SELECT tag_id, source FROM media_tags WHERE media_id = ?", (media_id,)
            ).fetchall()
            old_map = {r["tag_id"]: (r["source"] or "manual") for r in old_rows}

            # 移除了原本的 AI 標籤時記入否決黑名單；手動加回則清除否決
            new_set = set(valid_ids)
            for old_tid, old_src in old_map.items():
                if old_src == "ai" and old_tid not in new_set:
                    conn.execute(
                        "INSERT OR REPLACE INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                        (media_id, old_tid, now),
                    )
            if valid_ids:
                ph_v = ",".join("?" for _ in valid_ids)
                conn.execute(
                    f"DELETE FROM media_tag_rejections WHERE media_id = ? AND tag_id IN ({ph_v})",
                    (media_id, *valid_ids),
                )

            conn.execute("DELETE FROM media_tags WHERE media_id = ?", (media_id,))
            for tid in valid_ids:
                e = entry_by_id.get(tid)
                if e is not None:
                    src = str(e.get("source") or "manual")
                    if src not in ("manual", "ai", "auto_format"):
                        src = "manual"
                    conf = e.get("confidence")
                    ev = str(e.get("evidence") or "")
                else:
                    # 保留原有格式標籤來源，其餘使用者顯式操作視為 manual
                    src = "auto_format" if old_map.get(tid) == "auto_format" else "manual"
                    conf = None
                    ev = ""
                conn.execute(
                    """
                    INSERT OR IGNORE INTO media_tags
                        (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (media_id, tid, now, src, conf, ev, now),
                )

            # 僅在一般手動儲存套用邏輯門；歷史快照還原 (tag_entries) 跳過以確保撤銷精準
            if apply_logic and tag_entries is None and self._logic_svc is not None:
                rules = self._logic_svc.list_rules_with_conn(conn, only_enabled=True)
                if rules:
                    tag_lookup = self._logic_svc.load_tag_lookup(conn)
                    protected = {tid for tid, info in tag_lookup.items() if info["is_format_tag"]}
                    newly_added = new_set - set(old_map.keys())
                    exp_removed = set(old_map.keys()) - new_set
                    logic_added, logic_removed = self.apply_logic_in_tx(
                        conn,
                        media_id,
                        newly_added_ids=newly_added,
                        explicitly_removed_ids=exp_removed,
                        now=now,
                        rules=rules,
                        tag_lookup=tag_lookup,
                        protected_ids=protected,
                    )

            if update_reviewed:
                conn.execute(
                    "UPDATE media_items SET manual_reviewed_at = ? WHERE id = ?",
                    (reviewed_at, media_id),
                )

            details = load_tag_details_map(conn, [media_id]).get(media_id, [])
            rev_row = conn.execute(
                "SELECT manual_reviewed_at FROM media_items WHERE id = ?", (media_id,)
            ).fetchone()
            final_rev = rev_row["manual_reviewed_at"] if rev_row else None

        return {
            "ok": True,
            "media_id": media_id,
            "tag_ids": [d["tag_id"] for d in details],
            "tag_details": details,
            "reviewed_at": final_rev,
            "logic_added_names": logic_added,
            "logic_removed_names": logic_removed,
        }

    def patch_item_tags(
        self,
        media_id: str,
        *,
        add_tag_ids: list[str] | None = None,
        remove_tag_ids: list[str] | None = None,
        confirm_ai_tag_ids: list[str] | None = None,
        confirm_all_ai: bool = False,
        strip_all_ai: bool = False,
        mark_reviewed: bool | None = None,
        apply_logic: bool = True,
    ) -> dict[str, Any]:
        add_ids, _ = self.tag_svc.resolve_valid_tag_ids(add_tag_ids or [])
        rem_ids, _ = self.tag_svc.resolve_valid_tag_ids(remove_tag_ids or [])
        conf_ids, _ = self.tag_svc.resolve_valid_tag_ids(confirm_ai_tag_ids or [])
        now = time.time()
        logic_added: list[str] = []
        logic_removed: list[str] = []

        with self.db.session() as conn:
            exists = conn.execute("SELECT 1 FROM media_items WHERE id = ?", (media_id,)).fetchone()
            if not exists:
                raise ValueError("找不到指定的媒體檔案")

            if strip_all_ai:
                ai_rows = conn.execute(
                    "SELECT tag_id FROM media_tags WHERE media_id = ? AND source = 'ai'",
                    (media_id,),
                ).fetchall()
                for r in ai_rows:
                    conn.execute(
                        "INSERT OR REPLACE INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                        (media_id, r["tag_id"], now),
                    )
                conn.execute("DELETE FROM media_tags WHERE media_id = ? AND source = 'ai'", (media_id,))

            for tid in rem_ids:
                row = conn.execute(
                    "SELECT source FROM media_tags WHERE media_id = ? AND tag_id = ?",
                    (media_id, tid),
                ).fetchone()
                if row and row["source"] == "ai":
                    conn.execute(
                        "INSERT OR REPLACE INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                        (media_id, tid, now),
                    )
                conn.execute(
                    "DELETE FROM media_tags WHERE media_id = ? AND tag_id = ?",
                    (media_id, tid),
                )

            if confirm_all_ai:
                conn.execute(
                    """
                    UPDATE media_tags
                    SET source = 'manual', confidence = NULL, assigned_at = ?
                    WHERE media_id = ? AND source = 'ai'
                    """,
                    (now, media_id),
                )
            elif conf_ids:
                ph = ",".join("?" for _ in conf_ids)
                conn.execute(
                    f"""
                    UPDATE media_tags
                    SET source = 'manual', confidence = NULL, assigned_at = ?
                    WHERE media_id = ? AND tag_id IN ({ph}) AND source = 'ai'
                    """,
                    (now, media_id, *conf_ids),
                )

            for tid in add_ids:
                conn.execute(
                    "DELETE FROM media_tag_rejections WHERE media_id = ? AND tag_id = ?",
                    (media_id, tid),
                )
                existing = conn.execute(
                    "SELECT source FROM media_tags WHERE media_id = ? AND tag_id = ?",
                    (media_id, tid),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO media_tags (media_id, tag_id, created_at, source, assigned_at)
                        VALUES (?, ?, ?, 'manual', ?)
                        """,
                        (media_id, tid, now, now),
                    )
                elif existing["source"] == "ai":
                    conn.execute(
                        "UPDATE media_tags SET source = 'manual', confidence = NULL, assigned_at = ? WHERE media_id = ? AND tag_id = ?",
                        (now, media_id, tid),
                    )

            if apply_logic and (add_ids or rem_ids) and self._logic_svc is not None:
                rules = self._logic_svc.list_rules_with_conn(conn, only_enabled=True)
                if rules:
                    tag_lookup = self._logic_svc.load_tag_lookup(conn)
                    protected = {tid for tid, info in tag_lookup.items() if info["is_format_tag"]}
                    logic_added, logic_removed = self.apply_logic_in_tx(
                        conn,
                        media_id,
                        newly_added_ids=set(add_ids),
                        explicitly_removed_ids=set(rem_ids),
                        now=now,
                        rules=rules,
                        tag_lookup=tag_lookup,
                        protected_ids=protected,
                    )

            if mark_reviewed is True:
                conn.execute("UPDATE media_items SET manual_reviewed_at = ? WHERE id = ?", (now, media_id))
            elif mark_reviewed is False:
                conn.execute("UPDATE media_items SET manual_reviewed_at = NULL WHERE id = ?", (media_id,))

            details = load_tag_details_map(conn, [media_id]).get(media_id, [])
            rev_row = conn.execute(
                "SELECT manual_reviewed_at FROM media_items WHERE id = ?", (media_id,)
            ).fetchone()
            final_rev = rev_row["manual_reviewed_at"] if rev_row else None

        return {
            "ok": True,
            "media_id": media_id,
            "tag_ids": [d["tag_id"] for d in details],
            "tag_details": details,
            "reviewed_at": final_rev,
            "logic_added_names": logic_added,
            "logic_removed_names": logic_removed,
        }

    def batch_update_tags(
        self,
        media_ids: list[str],
        add_tag_ids: list[str] | None = None,
        remove_tag_ids: list[str] | None = None,
        *,
        strip_all_ai: bool = False,
        strip_ai_tag_ids: list[str] | None = None,
        confirm_all_ai: bool = False,
        mark_reviewed: bool | None = None,
        source: str = "manual",
        confidence_map: dict[str, float] | None = None,
        evidence_map: dict[str, str] | None = None,
        apply_logic: bool = True,
    ) -> dict[str, Any]:
        clean_media = list(dict.fromkeys(str(m).strip() for m in media_ids if str(m).strip()))
        if not clean_media:
            return {
                "ok": True,
                "updated": 0,
                "affected_ids": [],
                "logic_added_names": [],
                "logic_removed_names": [],
                "item_tags_map": {},
            }
        add_ids, _ = self.tag_svc.resolve_valid_tag_ids(add_tag_ids or [])
        rem_ids, _ = self.tag_svc.resolve_valid_tag_ids(remove_tag_ids or [])
        strip_ids, _ = self.tag_svc.resolve_valid_tag_ids(strip_ai_tag_ids or [])
        now = time.time()
        safe_source = source if source in ("manual", "ai", "auto_format") else "manual"
        logic_added_set: list[str] = []
        logic_removed_set: list[str] = []

        with self.db.session() as conn:
            ph_m = ",".join("?" for _ in clean_media)
            existing_media = [
                r[0]
                for r in conn.execute(
                    f"SELECT id FROM media_items WHERE id IN ({ph_m})", tuple(clean_media)
                ).fetchall()
            ]
            run_logic = bool(
                apply_logic
                and safe_source == "manual"
                and (add_ids or rem_ids)
                and self._logic_svc is not None
            )
            rules = self._logic_svc.list_rules_with_conn(conn, only_enabled=True) if run_logic else []
            tag_lookup = self._logic_svc.load_tag_lookup(conn) if rules else {}
            protected = {tid for tid, info in tag_lookup.items() if info["is_format_tag"]} if rules else set()
            for mid in existing_media:
                if strip_all_ai:
                    ai_rows = conn.execute(
                        "SELECT tag_id FROM media_tags WHERE media_id = ? AND source = 'ai'", (mid,)
                    ).fetchall()
                    for r in ai_rows:
                        conn.execute(
                            "INSERT OR REPLACE INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                            (mid, r["tag_id"], now),
                        )
                    conn.execute("DELETE FROM media_tags WHERE media_id = ? AND source = 'ai'", (mid,))
                elif strip_ids:
                    for tid in strip_ids:
                        cur = conn.execute(
                            "DELETE FROM media_tags WHERE media_id = ? AND tag_id = ? AND source = 'ai'",
                            (mid, tid),
                        )
                        if cur.rowcount > 0:
                            conn.execute(
                                "INSERT OR REPLACE INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                                (mid, tid, now),
                            )

                if confirm_all_ai:
                    conn.execute(
                        "UPDATE media_tags SET source = 'manual', confidence = NULL, assigned_at = ? WHERE media_id = ? AND source = 'ai'",
                        (now, mid),
                    )

                for tid in add_ids:
                    if safe_source == "manual":
                        conn.execute(
                            "DELETE FROM media_tag_rejections WHERE media_id = ? AND tag_id = ?",
                            (mid, tid),
                        )
                    conf = confidence_map.get(tid) if confidence_map else None
                    ev = evidence_map.get(tid, "") if evidence_map else ""
                    existing = conn.execute(
                        "SELECT source FROM media_tags WHERE media_id = ? AND tag_id = ?",
                        (mid, tid),
                    ).fetchone()
                    if existing is None:
                        conn.execute(
                            """
                            INSERT INTO media_tags
                                (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (mid, tid, now, safe_source, conf, ev, now),
                        )
                    elif safe_source == "manual" and existing["source"] == "ai":
                        conn.execute(
                            "UPDATE media_tags SET source = 'manual', confidence = NULL, assigned_at = ? WHERE media_id = ? AND tag_id = ?",
                            (now, mid, tid),
                        )

                for tid in rem_ids:
                    if safe_source == "manual":
                        r_src = conn.execute(
                            "SELECT source FROM media_tags WHERE media_id = ? AND tag_id = ?",
                            (mid, tid),
                        ).fetchone()
                        if r_src and r_src["source"] == "ai":
                            conn.execute(
                                "INSERT OR REPLACE INTO media_tag_rejections (media_id, tag_id, rejected_at) VALUES (?, ?, ?)",
                                (mid, tid, now),
                            )
                    conn.execute(
                        "DELETE FROM media_tags WHERE media_id = ? AND tag_id = ?",
                        (mid, tid),
                    )

                if rules:
                    la, lr = self.apply_logic_in_tx(
                        conn,
                        mid,
                        newly_added_ids=set(add_ids),
                        explicitly_removed_ids=set(rem_ids),
                        now=now,
                        rules=rules,
                        tag_lookup=tag_lookup,
                        protected_ids=protected,
                    )
                    for nm in la:
                        if nm not in logic_added_set:
                            logic_added_set.append(nm)
                    for nm in lr:
                        if nm not in logic_removed_set:
                            logic_removed_set.append(nm)

                if mark_reviewed is True:
                    conn.execute("UPDATE media_items SET manual_reviewed_at = ? WHERE id = ?", (now, mid))
                elif mark_reviewed is False:
                    conn.execute("UPDATE media_items SET manual_reviewed_at = NULL WHERE id = ?", (mid,))

            details_map = load_tag_details_map(conn, existing_media) if existing_media else {}

        item_tags_map = {
            mid: {
                "tag_ids": [d["tag_id"] for d in details_map.get(mid, [])],
                "tag_details": details_map.get(mid, []),
            }
            for mid in existing_media
        }
        return {
            "ok": True,
            "updated": len(existing_media),
            "added": len(add_ids),
            "removed": len(rem_ids),
            "affected_ids": existing_media,
            "logic_added_names": logic_added_set,
            "logic_removed_names": logic_removed_set,
            "item_tags_map": item_tags_map,
        }

    def batch_restore_tags(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """單一交易原子復原多筆圖片的標籤快照（含來源／信心值／證據與審核時間），杜絕逐筆請求中斷只救一半。"""
        if not items:
            return {"ok": True, "restored": 0, "item_tags_map": {}}
        now = time.time()
        deduped: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in items:
            mid = str(raw.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            deduped.append(raw)
        if not deduped:
            return {"ok": True, "restored": 0, "item_tags_map": {}}

        req_mids = [str(r["id"]).strip() for r in deduped]
        restored_ids: list[str] = []

        with self.db.session() as conn:
            existing_tags = {str(r[0]) for r in conn.execute("SELECT id FROM tags").fetchall()}
            existing_media: set[str] = set()
            for offset in range(0, len(req_mids), 400):
                chunk = req_mids[offset : offset + 400]
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT id FROM media_items WHERE id IN ({ph})", tuple(chunk)
                ).fetchall():
                    existing_media.add(str(r[0]))

            rev_updates: list[tuple[Any, str]] = []
            for raw in deduped:
                mid = str(raw["id"]).strip()
                if mid not in existing_media:
                    continue
                entries = raw.get("tag_details")
                conn.execute("DELETE FROM media_tags WHERE media_id = ?", (mid,))
                insert_rows: list[tuple[Any, ...]] = []
                valid_tag_ids: list[str] = []

                if isinstance(entries, list):
                    used_tids: set[str] = set()
                    for e in entries:
                        tid = str(e.get("tag_id") or "").strip()
                        if not tid or tid in used_tids or tid not in existing_tags:
                            continue
                        used_tids.add(tid)
                        src = str(e.get("source") or "manual")
                        if src not in ("manual", "ai", "auto_format"):
                            src = "manual"
                        insert_rows.append(
                            (mid, tid, now, src, e.get("confidence"), str(e.get("evidence") or ""), now)
                        )
                        valid_tag_ids.append(tid)
                else:
                    used_tids = set()
                    for tid_raw in raw.get("tag_ids") or []:
                        tid = str(tid_raw).strip()
                        if not tid or tid in used_tids or tid not in existing_tags:
                            continue
                        used_tids.add(tid)
                        insert_rows.append((mid, tid, now, "manual", None, "", now))
                        valid_tag_ids.append(tid)

                if insert_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO media_tags
                            (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        insert_rows,
                    )
                    ph_v = ",".join("?" for _ in valid_tag_ids)
                    conn.execute(
                        f"DELETE FROM media_tag_rejections WHERE media_id = ? AND tag_id IN ({ph_v})",
                        (mid, *valid_tag_ids),
                    )
                rev_updates.append((raw.get("reviewed_at"), mid))
                restored_ids.append(mid)

            if rev_updates:
                conn.executemany(
                    "UPDATE media_items SET manual_reviewed_at = ? WHERE id = ?",
                    rev_updates,
                )

            details_map = load_tag_details_map(conn, restored_ids) if restored_ids else {}
            rev_map: dict[str, Any] = {}
            for offset in range(0, len(restored_ids), 400):
                chunk = restored_ids[offset : offset + 400]
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT id, manual_reviewed_at FROM media_items WHERE id IN ({ph})", tuple(chunk)
                ).fetchall():
                    rev_map[str(r["id"])] = r["manual_reviewed_at"]

        item_tags_map = {
            mid: {
                "tag_ids": [d["tag_id"] for d in details_map.get(mid, [])],
                "tag_details": details_map.get(mid, []),
                "reviewed_at": rev_map.get(mid),
            }
            for mid in restored_ids
        }
        return {"ok": True, "restored": len(restored_ids), "item_tags_map": item_tags_map}

    def update_media_note(self, media_id: str, note: str) -> dict[str, Any]:
        clean = str(note or "").replace("\r\n", "\n").strip()[:500]
        with self.db.session() as conn:
            row = conn.execute("SELECT id FROM media_items WHERE id = ?", (media_id,)).fetchone()
            if not row:
                raise ValueError("找不到指定的媒體項目")
            conn.execute("UPDATE media_items SET user_note = ? WHERE id = ?", (clean, media_id))
        return {"ok": True, "media_id": media_id, "user_note": clean}

    def save_uploaded_path(
        self,
        filename: str,
        src_path: Path,
        tag_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        safe_name = sanitize_filename(filename)
        ext = Path(safe_name).suffix.lower()
        if ext not in ALL_MEDIA_EXTS:
            raise ValueError(f"不支援的檔案格式：{ext or '未知'}")
        src = Path(src_path)
        if not src.is_file() or src.stat().st_size <= 0:
            raise ValueError("檔案內容為空")

        media_root = self.config.media_root
        if not media_root.exists():
            media_root.mkdir(parents=True, exist_ok=True)
        dest = unique_dest_path(media_root, safe_name)
        # 同分割區 .para_tmp -> media_root 走 O(1) rename，避免雙倍寫盤
        shutil.move(str(src), str(dest))

        rel = dest.resolve().relative_to(media_root.resolve()).as_posix()
        ingested = self._ingest_fn([rel])
        if not ingested:
            self._sync_fn(True)
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM media_items WHERE rel_path = ?", (rel,)).fetchone()
        if not row:
            raise ValueError("上傳後無法索引該檔案")

        if tag_ids:
            self.batch_update_tags([row["id"]], add_tag_ids=tag_ids, remove_tag_ids=[])
        with self.db.read() as conn:
            details = load_tag_details_map(conn, [row["id"]]).get(row["id"], [])
        return format_media_item(row, details)

    def save_uploaded_file(
        self,
        filename: str,
        data: bytes,
        tag_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        safe_name = sanitize_filename(filename)
        ext = Path(safe_name).suffix.lower()
        if ext not in ALL_MEDIA_EXTS:
            raise ValueError(f"不支援的檔案格式：{ext or '未知'}")
        if not data:
            raise ValueError("檔案內容為空")

        tmp_dir = self.config.media_root / ".para_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = tmp_dir / f"up_{secrets.token_hex(6)}{ext}"
        try:
            tmp.write_bytes(data)
            return self.save_uploaded_path(safe_name, tmp, tag_ids=tag_ids)
        finally:
            safe_unlink(tmp)
