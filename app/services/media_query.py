from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any, Callable

from app.config import ConfigManager
from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import is_within
from app.infra.media_codec import THUMB_VERSION_TAG, probe_image_dimensions
from app.services.media_tag_ops import (
    MediaTagOpsService,
    format_media_item,
    load_tag_details_map,
)
from app.services.media_tags import MediaTagService
from app.services.wd_rules_core import extract_tag_scores_map

__all__ = [
    "MediaQueryService",
    "MediaTagOpsService",
    "format_media_item",
    "load_tag_details_map",
]


class MediaQueryService:
    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        tag_svc: MediaTagService,
        sync_fn: Callable[[bool], None],
        ingest_fn: Callable[[list[str]], list[str]],
        prewarm_fn: Callable[[list[str]], None],
        logic_svc: Any | None = None,
        tag_ops: MediaTagOpsService | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.tag_svc = tag_svc
        self._sync_fn = sync_fn
        self._ingest_fn = ingest_fn
        self._prewarm_fn = prewarm_fn
        self._logic_svc = logic_svc
        self.tag_ops = tag_ops or MediaTagOpsService(
            config,
            db,
            tag_svc,
            sync_fn=sync_fn,
            ingest_fn=ingest_fn,
            logic_svc=logic_svc,
        )

    def _apply_logic_in_tx(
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
        return self.tag_ops.apply_logic_in_tx(
            conn,
            media_id,
            newly_added_ids=newly_added_ids,
            explicitly_removed_ids=explicitly_removed_ids,
            now=now,
            rules=rules,
            tag_lookup=tag_lookup,
            protected_ids=protected_ids,
        )

    def format_item(
        self,
        row: Any,
        tag_details: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return format_media_item(row, tag_details)

    def _load_tag_details_map(self, conn: Any, media_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        return load_tag_details_map(conn, media_ids)

    def get_items_by_ids(self, media_ids: list[str]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        ordered: list[str] = []
        for mid in media_ids:
            s = str(mid or "").strip()
            if s and s not in seen:
                seen.add(s)
                ordered.append(s)
        if not ordered:
            return []
        ordered = ordered[:100]
        self.tag_ops.flush_pending_views()
        ph = ",".join("?" for _ in ordered)
        with self.db.read() as conn:
            rows = conn.execute(f"SELECT * FROM media_items WHERE id IN ({ph})", tuple(ordered)).fetchall()
            if not rows:
                return []
            row_map = {r["id"]: r for r in rows}
            present_ids = [mid for mid in ordered if mid in row_map]
            details_map = load_tag_details_map(conn, present_ids)
        return [format_media_item(row_map[mid], details_map.get(mid, [])) for mid in present_ids]

    def get_media_record(self, media_id: str) -> dict[str, Any] | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM media_items WHERE id = ?", (media_id,)).fetchone()
        if not row:
            return None
        media_root = self.config.media_root
        abs_path = (media_root / row["rel_path"]).resolve()
        if not is_within(abs_path, media_root) or not abs_path.is_file():
            return None
        data = dict(row)
        data["abs_path"] = abs_path
        return data

    def query_media(
        self,
        tag_ids: list[str] | None = None,
        untagged: bool = False,
        match: str = "all",
        sort: str = "newest",
        media_type: str = "all",
        ai_filter: str = "all",
        exclude_tag_ids: list[str] | None = None,
        wd_tags: list[str] | None = None,
        wd_min_score: float | None = None,
        seed: int | None = None,
        force_sync: bool = False,
    ) -> dict[str, Any]:
        self._sync_fn(force_sync)
        self.tag_ops.flush_pending_views()
        clean_tags = list(
            dict.fromkeys(t.strip() for t in (tag_ids or []) if t.strip() and t.strip() != UNTAGGED_ID)
        )
        clean_exclude = list(
            dict.fromkeys(t.strip() for t in (exclude_tag_ids or []) if t.strip() and t.strip() != UNTAGGED_ID)
        )
        clean_wd_tags = list(
            dict.fromkeys(str(t or "").strip().casefold() for t in (wd_tags or []) if str(t or "").strip())
        )[:24]
        try:
            default_wd_sc = float(self.config.get("ai_wd_threshold", 0.35))
        except Exception:
            default_wd_sc = 0.35
        wd_threshold = (
            max(0.05, min(0.95, float(wd_min_score)))
            if wd_min_score is not None
            else max(0.05, min(0.95, default_wd_sc))
        )
        match_mode = "any" if match == "any" else "all"
        ai_f = (ai_filter or "all").strip().lower()

        with self.db.read() as conn:
            selected_tags: list[dict[str, Any]] = []
            if untagged:
                selected_tags = [self.tag_svc.get_tag_dict(conn, UNTAGGED_ID)]
                sql = """
                    SELECT m.* FROM media_items m
                    WHERE NOT EXISTS (SELECT 1 FROM media_tags mt WHERE mt.media_id = m.id)
                """
                params: list[Any] = []
            elif clean_tags:
                selected_tags = self.tag_svc.get_tags_dicts_batch(conn, clean_tags)
                clean_tags = [t["id"] for t in selected_tags]
                if not clean_tags:
                    return {"selected_tags": [], "untagged": False, "match": match_mode, "items": []}
                placeholders = ",".join("?" for _ in clean_tags)
                source_clause = " AND source = 'ai'" if ai_f == "ai_pending_in_tag" else ""
                if match_mode == "all":
                    sql = f"""
                        SELECT m.* FROM media_items m
                        WHERE m.id IN (
                            SELECT media_id FROM media_tags
                            WHERE tag_id IN ({placeholders}){source_clause}
                            GROUP BY media_id
                            HAVING COUNT(DISTINCT tag_id) = ?
                        )
                    """
                    params = [*clean_tags, len(clean_tags)]
                else:
                    sql = f"""
                        SELECT DISTINCT m.* FROM media_items m
                        JOIN media_tags mt ON mt.media_id = m.id
                        WHERE mt.tag_id IN ({placeholders}){' AND mt.source = \'ai\'' if ai_f == 'ai_pending_in_tag' else ''}
                    """
                    params = [*clean_tags]
            else:
                sql = "SELECT m.* FROM media_items m WHERE 1=1"
                params = []

            if clean_exclude:
                ex_ph = ",".join("?" for _ in clean_exclude)
                sql += f"""
                    AND NOT EXISTS (
                        SELECT 1 FROM media_tags mte
                        WHERE mte.media_id = m.id AND mte.tag_id IN ({ex_ph})
                    )
                """
                params.extend(clean_exclude)

            mtype = (media_type or "all").strip().lower()
            if mtype == "image":
                sql += " AND m.kind = 'image'"
            elif mtype == "static":
                sql += " AND m.kind = 'image' AND LOWER(m.ext) != '.gif'"
            elif mtype == "gif":
                sql += " AND LOWER(m.ext) = '.gif'"
            elif mtype == "video":
                sql += " AND m.kind = 'video'"

            if ai_f == "ai_pending":
                sql += " AND EXISTS (SELECT 1 FROM media_tags mta WHERE mta.media_id = m.id AND mta.source = 'ai')"
            elif ai_f == "unreviewed":
                sql += " AND m.manual_reviewed_at IS NULL"
            elif ai_f == "reviewed":
                sql += " AND m.manual_reviewed_at IS NOT NULL"
            elif ai_f == "ai_skipped":
                sql += " AND m.ai_last_status = 'no_match'"

            if clean_wd_tags:
                sql += " AND m.wd_tags_json IS NOT NULL"

            if sort == "oldest":
                sql += " ORDER BY m.mtime ASC, m.id ASC"
            elif sort == "hot":
                sql += (
                    " ORDER BY (CASE WHEN COALESCE(m.view_count, 0) > 0 "
                    "THEN (m.view_count * 100.0) / (1.0 + MAX(0.0, (? - COALESCE(m.last_viewed_at, m.mtime)) / 1209600.0)) "
                    "ELSE 0.0 END) DESC, m.mtime DESC, m.id ASC"
                )
                params.append(time.time())
            else:
                sql += " ORDER BY m.mtime DESC, m.id ASC"

            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            if clean_wd_tags and rows:
                filtered_rows: list[dict[str, Any]] = []
                for row in rows:
                    raw_wd = row.get("wd_tags_json")
                    if not raw_wd:
                        continue
                    try:
                        wd_obj = json.loads(raw_wd)
                    except Exception:
                        continue
                    scores = extract_tag_scores_map(wd_obj)
                    if match_mode == "any":
                        ok = any(scores.get(t, 0.0) >= wd_threshold for t in clean_wd_tags)
                    else:
                        ok = all(scores.get(t, 0.0) >= wd_threshold for t in clean_wd_tags)
                    if ok:
                        filtered_rows.append(row)
                rows = filtered_rows
            details_by_media = load_tag_details_map(conn, [r["id"] for r in rows]) if rows else {}

        media_root = self.config.media_root
        probed_updates: list[tuple[int, int, str]] = []
        probe_budget = 80
        for row in rows:
            if probe_budget <= 0:
                break
            if row["kind"] == "image" and (row["width"] is None or row["height"] is None):
                abs_path = (media_root / row["rel_path"]).resolve()
                if is_within(abs_path, media_root) and abs_path.is_file():
                    dims = probe_image_dimensions(abs_path)
                    probe_budget -= 1
                    if dims:
                        row["width"], row["height"] = dims
                        probed_updates.append((dims[0], dims[1], row["id"]))

        if probed_updates:
            with self.db.session() as conn:
                conn.executemany(
                    "UPDATE media_items SET width = ?, height = ? WHERE id = ?",
                    probed_updates,
                )

        items = [format_media_item(r, details_by_media.get(r["id"], [])) for r in rows]

        if sort == "random":
            items.sort(key=lambda x: x["id"])
            if seed is not None:
                random.Random(seed).shuffle(items)
            else:
                random.shuffle(items)
        elif sort == "ai_low_conf":
            items.sort(
                key=lambda x: (
                    0 if x["has_ai_tags"] else 1,
                    x["ai_min_confidence"] if x["ai_min_confidence"] is not None else 2.0,
                    -float(x["mtime"]),
                )
            )
        elif sort == "tag_count_asc":
            items.sort(key=lambda x: (len(x["tag_ids"]), -float(x["mtime"])))

        prewarm_ids = [
            r["id"]
            for r in rows[:20]
            if not (r["thumb_file"] and THUMB_VERSION_TAG in r["thumb_file"])
        ]
        if prewarm_ids:
            self._prewarm_fn(prewarm_ids)

        return {
            "selected_tags": selected_tags,
            "wd_tags": clean_wd_tags,
            "untagged": untagged,
            "match": match_mode,
            "items": items,
        }

    def record_media_view(self, media_id: str) -> dict[str, Any]:
        return self.tag_ops.record_media_view(media_id)

    def flush_pending_views(self) -> int:
        return self.tag_ops.flush_pending_views()

    def clear_pending_views(self, media_ids: list[str]) -> None:
        self.tag_ops.clear_pending_views(media_ids)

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
        return self.tag_ops.set_item_tags(
            media_id,
            tag_ids,
            tag_entries=tag_entries,
            reviewed_at=reviewed_at,
            update_reviewed=update_reviewed,
            apply_logic=apply_logic,
        )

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
        return self.tag_ops.patch_item_tags(
            media_id,
            add_tag_ids=add_tag_ids,
            remove_tag_ids=remove_tag_ids,
            confirm_ai_tag_ids=confirm_ai_tag_ids,
            confirm_all_ai=confirm_all_ai,
            strip_all_ai=strip_all_ai,
            mark_reviewed=mark_reviewed,
            apply_logic=apply_logic,
        )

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
        return self.tag_ops.batch_update_tags(
            media_ids,
            add_tag_ids=add_tag_ids,
            remove_tag_ids=remove_tag_ids,
            strip_all_ai=strip_all_ai,
            strip_ai_tag_ids=strip_ai_tag_ids,
            confirm_all_ai=confirm_all_ai,
            mark_reviewed=mark_reviewed,
            source=source,
            confidence_map=confidence_map,
            evidence_map=evidence_map,
            apply_logic=apply_logic,
        )

    def save_uploaded_path(
        self,
        filename: str,
        src_path: Path,
        tag_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.tag_ops.save_uploaded_path(filename, src_path, tag_ids=tag_ids)

    def save_uploaded_file(
        self,
        filename: str,
        data: bytes,
        tag_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.tag_ops.save_uploaded_file(filename, data, tag_ids=tag_ids)
