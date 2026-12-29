from __future__ import annotations

import json
import re
import secrets
import time
from typing import Any, Callable

from app.config import ConfigManager
from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import (
    AUTO_FORMAT_TAG_NAMES_CF,
    is_ai_skip_tag_name,
    safe_unlink,
    sanitize_tag_name,
)


def compose_compat_prompt(include: str, exclude: str, notes: str) -> str:
    """將三欄結構化規則合成向下相容的 ai_prompt 摘要（供 Android APK 與舊介面讀取）。"""
    parts: list[str] = []
    inc = (include or "").strip()
    exc = (exclude or "").strip()
    nts = (notes or "").strip()
    if inc:
        parts.append(inc)
    if exc:
        parts.append(f"排除：{exc}")
    if nts:
        parts.append(f"關鍵詞：{nts}")
    return "\n".join(parts)[:800]


class MediaTagService:
    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        sync_fn: Callable[[bool], None],
        evict_cover_cache: Callable[[str], None] | None = None,
        logic_svc: Any | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self._sync_fn = sync_fn
        self._evict_cover_cache = evict_cover_cache
        self._logic_svc = logic_svc

    def format_tag(
        self,
        tag_row: Any,
        stats: dict[str, Any] | None,
        valid_cover_media_ids: set[str],
    ) -> dict[str, Any]:
        tag_id = tag_row["id"]
        name = "無標籤" if tag_id == UNTAGGED_ID else tag_row["name"]
        image_count = int(stats["image_count"]) if stats else 0
        video_count = int(stats["video_count"]) if stats else 0
        ai_count = int(stats.get("ai_count", 0)) if stats else 0
        manual_count = int(stats.get("manual_count", 0)) if stats else 0
        count = image_count + video_count

        cover_mode = tag_row["cover_mode"]
        cover_file = tag_row["cover_file"]
        cover_media_id = tag_row["cover_media_id"]

        has_custom_file = bool(
            cover_mode == "file"
            and cover_file
            and (self.config.covers_dir / cover_file).is_file()
        )
        has_custom_media = bool(
            cover_mode == "media"
            and cover_media_id
            and cover_media_id in valid_cover_media_ids
        )
        has_custom_cover = has_custom_file or has_custom_media

        cover_version = int(tag_row["cover_version"] or 1)
        cover_url = (
            f"/api/tags/{tag_id}/cover?v={cover_version}"
            if (has_custom_cover or count > 0)
            else None
        )

        max_mtime = stats["max_mtime"] if stats else None
        updated_at = float(tag_row["updated_at"])
        if max_mtime is not None and float(max_mtime) > updated_at:
            updated_at = float(max_mtime)

        keys = set(tag_row.keys())
        ai_prompt = str(tag_row["ai_prompt"] or "") if "ai_prompt" in keys else ""
        ai_rule_include = str(tag_row["ai_rule_include"] or "") if "ai_rule_include" in keys else ""
        ai_rule_exclude = str(tag_row["ai_rule_exclude"] or "") if "ai_rule_exclude" in keys else ""
        ai_rule_notes = str(tag_row["ai_rule_notes"] or "") if "ai_rule_notes" in keys else ""
        ai_profile = str(tag_row["ai_profile"] or "") if "ai_profile" in keys else ""
        is_format_tag = name.strip().casefold() in AUTO_FORMAT_TAG_NAMES_CF
        ai_skip_raw = bool(tag_row["ai_skip_media"]) if "ai_skip_media" in keys else False
        ai_skip_media = (not is_format_tag) and (ai_skip_raw or is_ai_skip_tag_name(name))
        ai_enabled_raw = bool(tag_row["ai_enabled"]) if "ai_enabled" in keys else True
        ai_enabled = False if (is_format_tag or ai_skip_media) else ai_enabled_raw

        def _parse_str_list(raw_val: Any) -> list[str]:
            if not raw_val:
                return []
            try:
                arr = json.loads(raw_val)
                return [str(x).strip() for x in arr if str(x).strip()] if isinstance(arr, list) else []
            except Exception:
                return []

        def _parse_obj(raw_val: Any) -> dict[str, Any]:
            if not raw_val:
                return {}
            try:
                obj = json.loads(raw_val)
                return obj if isinstance(obj, dict) else {}
            except Exception:
                return {}

        sample_pos_ids = _parse_str_list(tag_row["ai_sample_pos_ids"]) if "ai_sample_pos_ids" in keys else []
        sample_neg_ids = _parse_str_list(tag_row["ai_sample_neg_ids"]) if "ai_sample_neg_ids" in keys else []
        wd_anchor = _parse_obj(tag_row["ai_wd_anchor_json"]) if "ai_wd_anchor_json" in keys else {}
        wd_rule = _parse_obj(tag_row["wd_rule_json"]) if "wd_rule_json" in keys else {}
        has_wd_rule = bool(
            wd_rule.get("enabled", True)
            and (bool(wd_rule.get("must")) or bool(wd_rule.get("any")))
        )

        return {
            "id": tag_id,
            "name": name,
            "count": count,
            "image_count": image_count,
            "video_count": video_count,
            "ai_count": ai_count,
            "manual_count": manual_count,
            "has_custom_cover": has_custom_cover,
            "cover_url": cover_url,
            "focal_x": float(tag_row["focal_x"]),
            "focal_y": float(tag_row["focal_y"]),
            "pinned": bool(tag_row["pinned"]) if "pinned" in keys else False,
            "sort_order": int(tag_row["sort_order"] or 0) if "sort_order" in keys else 0,
            "ai_enabled": ai_enabled,
            "ai_skip_media": ai_skip_media,
            "is_format_tag": is_format_tag,
            "ai_prompt": ai_prompt,
            "ai_rule_include": ai_rule_include,
            "ai_rule_exclude": ai_rule_exclude,
            "ai_rule_notes": ai_rule_notes,
            "ai_group": str(tag_row["ai_group"] or "") if "ai_group" in keys else "",
            "ai_mutually_exclusive": bool(tag_row["ai_mutually_exclusive"]) if "ai_mutually_exclusive" in keys else False,
            "has_prompt": bool(ai_prompt.strip() or ai_rule_include.strip() or ai_rule_exclude.strip() or ai_rule_notes.strip()),
            "ai_profile": ai_profile,
            "has_profile": bool(ai_profile.strip()),
            "ai_profile_updated_at": float(tag_row["ai_profile_updated_at"] or 0.0) if "ai_profile_updated_at" in keys else 0.0,
            "ai_profile_locked": bool(tag_row["ai_profile_locked"]) if "ai_profile_locked" in keys else False,
            "ai_sample_pos_ids": sample_pos_ids,
            "ai_sample_neg_ids": sample_neg_ids,
            "ai_wd_anchor": wd_anchor,
            "wd_rule": wd_rule,
            "has_wd_rule": has_wd_rule,
            "updated_at": updated_at,
        }

    def get_tag_dict(self, conn: Any, tag_id: str) -> dict[str, Any]:
        tag_row = conn.execute("SELECT * FROM tags WHERE id = ?", (tag_id,)).fetchone()
        if not tag_row:
            raise ValueError("找不到指定的標籤")

        if tag_id == UNTAGGED_ID:
            stats_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN m.kind = 'image' THEN 1 ELSE 0 END) AS image_count,
                    SUM(CASE WHEN m.kind = 'video' THEN 1 ELSE 0 END) AS video_count,
                    0 AS ai_count,
                    0 AS manual_count,
                    MAX(m.mtime) AS max_mtime
                FROM media_items m
                WHERE NOT EXISTS (SELECT 1 FROM media_tags mt WHERE mt.media_id = m.id)
                """
            ).fetchone()
        else:
            stats_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN m.kind = 'image' THEN 1 ELSE 0 END) AS image_count,
                    SUM(CASE WHEN m.kind = 'video' THEN 1 ELSE 0 END) AS video_count,
                    SUM(CASE WHEN mt.source = 'ai' THEN 1 ELSE 0 END) AS ai_count,
                    SUM(CASE WHEN mt.source = 'manual' THEN 1 ELSE 0 END) AS manual_count,
                    MAX(m.mtime) AS max_mtime
                FROM media_items m
                JOIN media_tags mt ON mt.media_id = m.id
                WHERE mt.tag_id = ?
                """,
                (tag_id,),
            ).fetchone()

        stats = {
            "image_count": stats_row["image_count"] or 0,
            "video_count": stats_row["video_count"] or 0,
            "ai_count": stats_row["ai_count"] or 0,
            "manual_count": stats_row["manual_count"] or 0,
            "max_mtime": stats_row["max_mtime"],
        }
        valid_media_ids: set[str] = set()
        if tag_row["cover_mode"] == "media" and tag_row["cover_media_id"]:
            exists = conn.execute(
                "SELECT 1 FROM media_items WHERE id = ?", (tag_row["cover_media_id"],)
            ).fetchone()
            if exists:
                valid_media_ids.add(tag_row["cover_media_id"])
        return self.format_tag(tag_row, stats, valid_media_ids)

    def get_tags_dicts_batch(self, conn: Any, tag_ids: list[str]) -> list[dict[str, Any]]:
        if not tag_ids:
            return []
        ph = ",".join("?" for _ in tag_ids)
        rows = conn.execute(f"SELECT * FROM tags WHERE id IN ({ph})", tuple(tag_ids)).fetchall()
        by_id = {r["id"]: r for r in rows}
        stat_rows = conn.execute(
            f"""
            SELECT
                mt.tag_id AS tag_id,
                SUM(CASE WHEN m.kind = 'image' THEN 1 ELSE 0 END) AS image_count,
                SUM(CASE WHEN m.kind = 'video' THEN 1 ELSE 0 END) AS video_count,
                SUM(CASE WHEN mt.source = 'ai' THEN 1 ELSE 0 END) AS ai_count,
                SUM(CASE WHEN mt.source = 'manual' THEN 1 ELSE 0 END) AS manual_count,
                MAX(m.mtime) AS max_mtime
            FROM media_tags mt
            JOIN media_items m ON m.id = mt.media_id
            WHERE mt.tag_id IN ({ph})
            GROUP BY mt.tag_id
            """,
            tuple(tag_ids),
        ).fetchall()
        stats_map = {
            r["tag_id"]: {
                "image_count": r["image_count"] or 0,
                "video_count": r["video_count"] or 0,
                "ai_count": r["ai_count"] or 0,
                "manual_count": r["manual_count"] or 0,
                "max_mtime": r["max_mtime"],
            }
            for r in stat_rows
        }
        cover_ids = [
            r["cover_media_id"]
            for r in rows
            if r["cover_mode"] == "media" and r["cover_media_id"]
        ]
        valid_cover_ids: set[str] = set()
        if cover_ids:
            cph = ",".join("?" for _ in cover_ids)
            valid_cover_ids = {
                r[0]
                for r in conn.execute(
                    f"SELECT id FROM media_items WHERE id IN ({cph})", tuple(cover_ids)
                ).fetchall()
            }
        out: list[dict[str, Any]] = []
        for tid in tag_ids:
            r = by_id.get(tid)
            if r is not None:
                out.append(self.format_tag(r, stats_map.get(tid), valid_cover_ids))
        return out

    def list_tags(self, force_sync: bool = False) -> dict[str, Any]:
        self._sync_fn(force_sync)
        with self.db.read() as conn:
            tag_rows = conn.execute("SELECT * FROM tags").fetchall()
            tag_stat_rows = conn.execute(
                """
                SELECT
                    mt.tag_id AS tag_id,
                    SUM(CASE WHEN m.kind = 'image' THEN 1 ELSE 0 END) AS image_count,
                    SUM(CASE WHEN m.kind = 'video' THEN 1 ELSE 0 END) AS video_count,
                    SUM(CASE WHEN mt.source = 'ai' THEN 1 ELSE 0 END) AS ai_count,
                    SUM(CASE WHEN mt.source = 'manual' THEN 1 ELSE 0 END) AS manual_count,
                    MAX(m.mtime) AS max_mtime
                FROM media_tags mt
                JOIN media_items m ON m.id = mt.media_id
                GROUP BY mt.tag_id
                """
            ).fetchall()
            untagged_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN m.kind = 'image' THEN 1 ELSE 0 END) AS image_count,
                    SUM(CASE WHEN m.kind = 'video' THEN 1 ELSE 0 END) AS video_count,
                    MAX(m.mtime) AS max_mtime
                FROM media_items m
                WHERE NOT EXISTS (SELECT 1 FROM media_tags mt WHERE mt.media_id = m.id)
                """
            ).fetchone()
            total_count = int(conn.execute("SELECT COUNT(*) FROM media_items").fetchone()[0])
            ai_pending_review_count = int(
                conn.execute("SELECT COUNT(DISTINCT media_id) FROM media_tags WHERE source = 'ai'").fetchone()[0]
            )
            unreviewed_count = int(
                conn.execute("SELECT COUNT(*) FROM media_items WHERE manual_reviewed_at IS NULL").fetchone()[0]
            )
            untagged_ai_skipped_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM media_items m
                    WHERE m.ai_last_status = 'no_match'
                      AND m.kind = 'image'
                      AND LOWER(m.ext) != '.gif'
                      AND NOT EXISTS (SELECT 1 FROM media_tags mt WHERE mt.media_id = m.id)
                    """
                ).fetchone()[0]
            )
            logic_rules_count = int(
                conn.execute("SELECT COUNT(*) FROM tag_logic_rules WHERE enabled = 1").fetchone()[0]
            )
            # 僅查詢有設定 cover_media_id 的幾筆 ID，消除 O(N) 全表掃描
            cover_media_ids = [
                r["cover_media_id"]
                for r in tag_rows
                if r["cover_mode"] == "media" and r["cover_media_id"]
            ]
            valid_cover_ids: set[str] = set()
            if cover_media_ids:
                ph = ",".join("?" for _ in cover_media_ids)
                valid_cover_ids = {
                    row[0]
                    for row in conn.execute(
                        f"SELECT id FROM media_items WHERE id IN ({ph})", tuple(cover_media_ids)
                    ).fetchall()
                }

        stats_map: dict[str, dict[str, Any]] = {
            UNTAGGED_ID: {
                "image_count": untagged_row["image_count"] or 0,
                "video_count": untagged_row["video_count"] or 0,
                "ai_count": 0,
                "manual_count": 0,
                "max_mtime": untagged_row["max_mtime"],
            }
        }
        for r in tag_stat_rows:
            stats_map[r["tag_id"]] = {
                "image_count": r["image_count"] or 0,
                "video_count": r["video_count"] or 0,
                "ai_count": r["ai_count"] or 0,
                "manual_count": r["manual_count"] or 0,
                "max_mtime": r["max_mtime"],
            }

        untagged_dict: dict[str, Any] | None = None
        regular: list[dict[str, Any]] = []
        for row in tag_rows:
            formatted = self.format_tag(row, stats_map.get(row["id"]), valid_cover_ids)
            if row["id"] == UNTAGGED_ID:
                untagged_dict = formatted
            else:
                regular.append(formatted)

        # 穩定排序：釘選優先 → 自訂順序 → 格式標籤置後 → 項目多到少/名稱，避免打標時標籤位置亂跳
        regular.sort(
            key=lambda t: (
                0 if t["pinned"] else 1,
                1 if t["is_format_tag"] else 0,
                t["sort_order"] if t["sort_order"] > 0 else 999999,
                t["name"].lower(),
                t["name"],
            )
        )
        if untagged_dict is None:
            untagged_dict = {
                "id": UNTAGGED_ID,
                "name": "無標籤",
                "count": 0,
                "image_count": 0,
                "video_count": 0,
                "ai_count": 0,
                "manual_count": 0,
                "has_custom_cover": False,
                "cover_url": None,
                "focal_x": 50.0,
                "focal_y": 50.0,
                "updated_at": time.time(),
            }
        return {
            "untagged": untagged_dict,
            "total_count": total_count,
            "ai_pending_review_count": ai_pending_review_count,
            "unreviewed_count": unreviewed_count,
            "untagged_ai_skipped_count": untagged_ai_skipped_count,
            "logic_rules_count": logic_rules_count,
            "tags": regular,
        }

    def create_tag(self, name: str) -> dict[str, Any]:
        clean_name = sanitize_tag_name(name)
        now = time.time()
        is_fmt = clean_name.casefold() in AUTO_FORMAT_TAG_NAMES_CF
        is_skip = (not is_fmt) and is_ai_skip_tag_name(clean_name)
        with self.db.session() as conn:
            existing = conn.execute(
                "SELECT id FROM tags WHERE name = ? COLLATE NOCASE AND id != ?",
                (clean_name, UNTAGGED_ID),
            ).fetchone()
            if existing:
                raise ValueError(f"標籤「{clean_name}」已存在")
            tag_id = f"tag_{secrets.token_hex(4)}"
            conn.execute(
                """
                INSERT INTO tags
                    (id, name, cover_mode, focal_x, focal_y, cover_version, ai_enabled, ai_skip_media, created_at, updated_at)
                VALUES (?, ?, 'auto', 50.0, 50.0, 1, ?, ?, ?, ?)
                """,
                (tag_id, clean_name, 0 if (is_fmt or is_skip) else 1, 1 if is_skip else 0, now, now),
            )
            return self.get_tag_dict(conn, tag_id)

    def rename_tag(self, tag_id: str, new_name: str) -> dict[str, Any]:
        return self.update_tag(tag_id, name=new_name)

    def update_tag(
        self,
        tag_id: str,
        *,
        name: str | None = None,
        pinned: bool | None = None,
        sort_order: int | None = None,
        ai_enabled: bool | None = None,
        ai_skip_media: bool | None = None,
        ai_prompt: str | None = None,
        ai_rule_include: str | None = None,
        ai_rule_exclude: str | None = None,
        ai_rule_notes: str | None = None,
        ai_group: str | None = None,
        ai_mutually_exclusive: bool | None = None,
    ) -> dict[str, Any]:
        if tag_id == UNTAGGED_ID:
            raise ValueError("無法修改「無標籤」系統區")
        now = time.time()
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM tags WHERE id = ?", (tag_id,)).fetchone()
            if not row:
                raise ValueError("找不到指定的標籤")

            updates: dict[str, Any] = {"updated_at": now}
            if name is not None:
                clean_name = sanitize_tag_name(name)
                conflict = conn.execute(
                    "SELECT id FROM tags WHERE name = ? COLLATE NOCASE AND id != ?",
                    (clean_name, tag_id),
                ).fetchone()
                if conflict:
                    raise ValueError(f"標籤「{clean_name}」已存在")
                updates["name"] = clean_name
            if pinned is not None:
                updates["pinned"] = 1 if pinned else 0
            if sort_order is not None:
                updates["sort_order"] = max(0, int(sort_order))
            if ai_enabled is not None:
                updates["ai_enabled"] = 1 if ai_enabled else 0
            if ai_skip_media is not None:
                updates["ai_skip_media"] = 1 if ai_skip_media else 0
                if ai_skip_media:
                    # 屏蔽標籤本身不應被 AI 自動貼到圖片上
                    updates["ai_enabled"] = 0
            if ai_group is not None:
                updates["ai_group"] = re.sub(r"\s+", " ", ai_group.strip())[:32]
            if ai_mutually_exclusive is not None:
                updates["ai_mutually_exclusive"] = 1 if ai_mutually_exclusive else 0

            # 結構化規則與相容 ai_prompt 雙向同步
            has_structured = any(x is not None for x in (ai_rule_include, ai_rule_exclude, ai_rule_notes))
            if has_structured:
                inc = (
                    ai_rule_include
                    if ai_rule_include is not None
                    else str(row["ai_rule_include"] or "")
                ).replace("\r\n", "\n").strip()[:500]
                exc = (
                    ai_rule_exclude
                    if ai_rule_exclude is not None
                    else str(row["ai_rule_exclude"] or "")
                ).replace("\r\n", "\n").strip()[:300]
                nts = (
                    ai_rule_notes
                    if ai_rule_notes is not None
                    else str(row["ai_rule_notes"] or "")
                ).replace("\r\n", "\n").strip()[:240]
                updates["ai_rule_include"] = inc
                updates["ai_rule_exclude"] = exc
                updates["ai_rule_notes"] = nts
                updates["ai_prompt"] = compose_compat_prompt(inc, exc, nts)
            elif ai_prompt is not None:
                cleaned = ai_prompt.replace("\r\n", "\n").strip()[:800]
                updates["ai_prompt"] = cleaned
                updates["ai_rule_include"] = cleaned[:500]
                if not cleaned:
                    updates["ai_rule_exclude"] = ""
                    updates["ai_rule_notes"] = ""

            cols = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE tags SET {cols} WHERE id = ?", (*updates.values(), tag_id))
            return self.get_tag_dict(conn, tag_id)

    def reorder_tags(self, orders: list[dict[str, Any]]) -> dict[str, Any]:
        if not orders:
            return {"ok": True, "updated": 0}
        updated = 0
        with self.db.session() as conn:
            for item in orders:
                tid = str(item.get("id") or "").strip()
                if not tid or tid == UNTAGGED_ID:
                    continue
                so = max(0, int(item.get("sort_order", 0)))
                if "pinned" in item and item["pinned"] is not None:
                    pin = 1 if item["pinned"] else 0
                    cur = conn.execute(
                        "UPDATE tags SET sort_order = ?, pinned = ? WHERE id = ?",
                        (so, pin, tid),
                    )
                else:
                    cur = conn.execute("UPDATE tags SET sort_order = ? WHERE id = ?", (so, tid))
                updated += int(cur.rowcount > 0)
        return {"ok": True, "updated": updated}

    def merge_tags(
        self,
        source_tag_ids: list[str],
        target_tag_id: str,
        append_prompt: bool = False,
    ) -> dict[str, Any]:
        """將多個來源標籤合併進目標標籤（人工標記優先覆蓋 AI 標記，絕不刪任何圖影原檔）。"""
        if not target_tag_id or target_tag_id == UNTAGGED_ID:
            raise ValueError("目標標籤無效")
        sources = [
            s.strip()
            for s in dict.fromkeys(source_tag_ids)
            if s and s.strip() and s.strip() != UNTAGGED_ID and s.strip() != target_tag_id
        ]
        if not sources:
            raise ValueError("請至少選擇一個不同於目標的來源標籤")

        cover_files_to_unlink: list[str] = []
        moved_links = 0
        now = time.time()

        with self.db.session() as conn:
            target = conn.execute("SELECT * FROM tags WHERE id = ?", (target_tag_id,)).fetchone()
            if not target:
                raise ValueError("找不到目標標籤")
            ph = ",".join("?" for _ in sources)
            src_rows = conn.execute(f"SELECT * FROM tags WHERE id IN ({ph})", tuple(sources)).fetchall()
            if not src_rows:
                raise ValueError("找不到來源標籤")

            valid_src_ids = [r["id"] for r in src_rows]
            for r in src_rows:
                if r["cover_file"]:
                    cover_files_to_unlink.append(r["cover_file"])

            src_ph = ",".join("?" for _ in valid_src_ids)
            links = conn.execute(
                f"SELECT media_id, created_at, source, confidence, evidence, assigned_at FROM media_tags WHERE tag_id IN ({src_ph})",
                tuple(valid_src_ids),
            ).fetchall()

            for lk in links:
                existing = conn.execute(
                    "SELECT source FROM media_tags WHERE media_id = ? AND tag_id = ?",
                    (lk["media_id"], target_tag_id),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO media_tags (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            lk["media_id"],
                            target_tag_id,
                            lk["created_at"],
                            lk["source"],
                            lk["confidence"],
                            lk["evidence"],
                            lk["assigned_at"] or lk["created_at"],
                        ),
                    )
                    moved_links += 1
                elif existing["source"] == "ai" and lk["source"] == "manual":
                    # 衝突時人工標記優先勝出
                    conn.execute(
                        "UPDATE media_tags SET source = 'manual', confidence = NULL, evidence = '' WHERE media_id = ? AND tag_id = ?",
                        (lk["media_id"], target_tag_id),
                    )

            if append_prompt:
                extra_inc = [str(r["ai_rule_include"] or r["ai_prompt"] or "").strip() for r in src_rows]
                extra_inc = [x for x in extra_inc if x]
                if extra_inc:
                    cur_inc = str(target["ai_rule_include"] or target["ai_prompt"] or "").strip()
                    merged_inc = "\n".join([x for x in [cur_inc, *extra_inc] if x])[:500]
                    merged_prompt = compose_compat_prompt(
                        merged_inc,
                        str(target["ai_rule_exclude"] or ""),
                        str(target["ai_rule_notes"] or ""),
                    )
                    conn.execute(
                        "UPDATE tags SET ai_rule_include = ?, ai_prompt = ?, updated_at = ? WHERE id = ?",
                        (merged_inc, merged_prompt, now, target_tag_id),
                    )
            else:
                conn.execute("UPDATE tags SET updated_at = ? WHERE id = ?", (now, target_tag_id))

            if self._logic_svc is not None:
                self._logic_svc.rewrite_for_merged_tags(conn, valid_src_ids, target_tag_id)
            conn.execute(f"DELETE FROM tags WHERE id IN ({src_ph})", tuple(valid_src_ids))
            target_dict = self.get_tag_dict(conn, target_tag_id)

        for cf in cover_files_to_unlink:
            safe_unlink(self.config.covers_dir / cf)
        if self._evict_cover_cache:
            for sid in valid_src_ids:
                self._evict_cover_cache(sid)
        return {
            "ok": True,
            "merged_count": len(valid_src_ids),
            "moved_links": moved_links,
            "target": target_dict,
        }

    def clear_tag_ai_links(self, tag_id: str) -> dict[str, Any]:
        if tag_id == UNTAGGED_ID:
            raise ValueError("無法針對無標籤區執行此操作")
        with self.db.session() as conn:
            cur = conn.execute(
                "DELETE FROM media_tags WHERE tag_id = ? AND source = 'ai'",
                (tag_id,),
            )
            removed = int(cur.rowcount)
        return {"ok": True, "tag_id": tag_id, "removed_count": removed}

    def confirm_tag_ai_links(self, tag_id: str) -> dict[str, Any]:
        if tag_id == UNTAGGED_ID:
            raise ValueError("無法針對無標籤區執行此操作")
        now = time.time()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                UPDATE media_tags
                SET source = 'manual', confidence = NULL, assigned_at = ?
                WHERE tag_id = ? AND source = 'ai'
                """,
                (now, tag_id),
            )
            confirmed = int(cur.rowcount)
        return {"ok": True, "tag_id": tag_id, "confirmed_count": confirmed}

    def clear_all_ai_links(self, reset_scanned: bool = True) -> dict[str, Any]:
        with self.db.session() as conn:
            cur = conn.execute("DELETE FROM media_tags WHERE source = 'ai'")
            removed = int(cur.rowcount)
            if reset_scanned:
                conn.execute("UPDATE media_items SET ai_scanned_at = NULL, ai_last_status = NULL")
        return {"ok": True, "removed_count": removed, "reset_scanned": bool(reset_scanned)}

    def clear_prompts_batch(
        self,
        tag_ids: list[str] | None = None,
        clear_all: bool = False,
        clear_profiles: bool = True,
    ) -> dict[str, Any]:
        """批次清空舊標籤規則提示詞（預設連同舊 AI 特徵卡一併清除，杜絕污染殘留）。"""
        now = time.time()
        with self.db.session() as conn:
            if clear_all:
                where = "id != ?"
                params: list[Any] = [UNTAGGED_ID]
            else:
                clean = [t.strip() for t in (tag_ids or []) if t and t.strip() != UNTAGGED_ID]
                if not clean:
                    return {"ok": True, "cleared": 0}
                ph = ",".join("?" for _ in clean)
                where = f"id IN ({ph}) AND id != ?"
                params = [*clean, UNTAGGED_ID]

            if clear_profiles:
                cur = conn.execute(
                    f"""
                    UPDATE tags
                    SET ai_prompt = '', ai_rule_include = '', ai_rule_exclude = '', ai_rule_notes = '',
                        ai_profile = '', ai_profile_sample_count = 0, ai_profile_updated_at = 0,
                        ai_profile_locked = 0, updated_at = ?
                    WHERE {where}
                    """,
                    (now, *params),
                )
            else:
                cur = conn.execute(
                    f"""
                    UPDATE tags
                    SET ai_prompt = '', ai_rule_include = '', ai_rule_exclude = '', ai_rule_notes = '',
                        updated_at = ?
                    WHERE {where}
                    """,
                    (now, *params),
                )
            cleared = int(cur.rowcount)
        return {"ok": True, "cleared": cleared, "cleared_profiles": bool(clear_profiles)}

    def delete_tag(self, tag_id: str) -> dict[str, Any]:
        if tag_id == UNTAGGED_ID:
            raise ValueError("無法刪除「無標籤」")
        cover_file: str | None = None
        with self.db.session() as conn:
            row = conn.execute("SELECT id, cover_file FROM tags WHERE id = ?", (tag_id,)).fetchone()
            if not row:
                raise ValueError("找不到指定的標籤")
            cover_file = row["cover_file"]
            affected = conn.execute(
                "SELECT COUNT(*) FROM media_tags WHERE tag_id = ?", (tag_id,)
            ).fetchone()[0]
            if self._logic_svc is not None:
                self._logic_svc.cleanup_for_deleted_tag(conn, tag_id)
            conn.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
        if cover_file:
            safe_unlink(self.config.covers_dir / cover_file)
        if self._evict_cover_cache:
            self._evict_cover_cache(tag_id)
        return {"ok": True, "untagged_links": int(affected)}

    def resolve_valid_tag_ids(self, tag_ids: list[str] | None) -> tuple[list[str], list[str]]:
        if not tag_ids:
            return [], []
        dedup = list(dict.fromkeys(str(t).strip() for t in tag_ids if str(t).strip() and t != UNTAGGED_ID))
        if not dedup:
            return [], []
        placeholders = ",".join("?" for _ in dedup)
        with self.db.read() as conn:
            rows = conn.execute(
                f"SELECT id, name FROM tags WHERE id IN ({placeholders}) AND id != ?",
                (*dedup, UNTAGGED_ID),
            ).fetchall()
        by_id = {r["id"]: r["name"] for r in rows}
        valid_ids = [tid for tid in dedup if tid in by_id]
        valid_names = [by_id[tid] for tid in valid_ids]
        return valid_ids, valid_names
