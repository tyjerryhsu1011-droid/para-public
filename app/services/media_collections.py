from __future__ import annotations

import json
import secrets
import time
from typing import Any, Callable

from app.config import ConfigManager
from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import safe_unlink
from app.services.media_tags import MediaTagService

_VALID_MATCH_MODES = {"all", "any"}
_VALID_SORT_MODES = {"hot", "newest", "oldest", "random", "ai_low_conf", "tag_count_asc"}
_VALID_TYPE_FILTERS = {"all", "image", "static", "gif", "video"}


def _parse_id_list(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        arr = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    return list(dict.fromkeys(str(x).strip() for x in arr if str(x).strip() and str(x).strip() != UNTAGGED_ID))


def _clean_name(name: str) -> str:
    cleaned = str(name or "").strip()
    if not cleaned:
        raise ValueError("集合名稱不可為空")
    return cleaned[:40]


def _clean_match_mode(mode: str | None) -> str:
    val = str(mode or "all").strip().lower()
    return val if val in _VALID_MATCH_MODES else "all"


def _clean_sort_mode(mode: str | None) -> str:
    val = str(mode or "hot").strip().lower()
    return val if val in _VALID_SORT_MODES else "hot"


def _clean_type_filter(tfilter: str | None) -> str:
    val = str(tfilter or "all").strip().lower()
    return val if val in _VALID_TYPE_FILTERS else "all"


class MediaCollectionService:
    """主頁快捷標籤集合服務：動態計算符合數量、支援自訂封面與依集合排序自動封面。"""

    def __init__(
        self,
        db: Database,
        tag_svc: MediaTagService,
        config: ConfigManager | None = None,
        evict_cover_cache: Callable[[str], None] | None = None,
        flush_views_fn: Callable[[], int] | None = None,
    ) -> None:
        self.db = db
        self.tag_svc = tag_svc
        self.config = config or tag_svc.config
        self._evict_cover_cache = evict_cover_cache
        self._flush_views_fn = flush_views_fn

    def _compute_stats(
        self,
        conn: Any,
        *,
        had_raw_tags: bool,
        tag_ids: list[str],
        exclude_tag_ids: list[str],
        match_mode: str,
        sort_mode: str,
        type_filter: str,
        now_ts: float,
    ) -> tuple[int, str | None]:
        # 原設定含標籤但全部已被刪除時，回傳 0 筆以免誤變成全庫查詢
        if had_raw_tags and not tag_ids:
            return 0, None

        params: list[Any] = []
        if tag_ids:
            ph = ",".join("?" for _ in tag_ids)
            if match_mode == "all":
                where = f"""
                    m.id IN (
                        SELECT media_id FROM media_tags
                        WHERE tag_id IN ({ph})
                        GROUP BY media_id
                        HAVING COUNT(DISTINCT tag_id) = ?
                    )
                """
                params.extend(tag_ids)
                params.append(len(tag_ids))
            else:
                where = f"""
                    EXISTS (
                        SELECT 1 FROM media_tags mt
                        WHERE mt.media_id = m.id AND mt.tag_id IN ({ph})
                    )
                """
                params.extend(tag_ids)
        else:
            where = "1=1"

        if exclude_tag_ids:
            ex_ph = ",".join("?" for _ in exclude_tag_ids)
            where += f"""
                AND NOT EXISTS (
                    SELECT 1 FROM media_tags mte
                    WHERE mte.media_id = m.id AND mte.tag_id IN ({ex_ph})
                )
            """
            params.extend(exclude_tag_ids)

        if type_filter == "image":
            where += " AND m.kind = 'image'"
        elif type_filter == "static":
            where += " AND m.kind = 'image' AND LOWER(m.ext) != '.gif'"
        elif type_filter == "gif":
            where += " AND LOWER(m.ext) = '.gif'"
        elif type_filter == "video":
            where += " AND m.kind = 'video'"

        count_row = conn.execute(f"SELECT COUNT(*) FROM media_items m WHERE {where}", params).fetchone()
        count = int(count_row[0]) if count_row else 0
        if count == 0:
            return 0, None

        order_params = list(params)
        if sort_mode == "oldest":
            order_sql = "ORDER BY m.mtime ASC, m.id ASC"
        elif sort_mode == "hot":
            order_sql = (
                "ORDER BY (CASE WHEN COALESCE(m.view_count, 0) > 0 "
                "THEN (m.view_count * 100.0) / (1.0 + MAX(0.0, (? - COALESCE(m.last_viewed_at, m.mtime)) / 1209600.0)) "
                "ELSE 0.0 END) DESC, m.mtime DESC, m.id ASC"
            )
            order_params.append(now_ts)
        elif sort_mode == "tag_count_asc":
            order_sql = (
                "ORDER BY (SELECT COUNT(*) FROM media_tags mtc WHERE mtc.media_id = m.id) ASC, "
                "m.mtime DESC, m.id ASC"
            )
        else:
            order_sql = "ORDER BY m.mtime DESC, m.id ASC"

        first_row = conn.execute(
            f"SELECT m.id FROM media_items m WHERE {where} {order_sql} LIMIT 1",
            order_params,
        ).fetchone()
        return count, (str(first_row["id"]) if first_row else None)

    def get_auto_cover_media_id(self, conn: Any, row: Any) -> str | None:
        if self._flush_views_fn is not None:
            self._flush_views_fn()
        tag_name_map = self._load_tag_name_map(conn)
        raw_tag_ids = _parse_id_list(row["tag_ids_json"])
        raw_exclude_ids = _parse_id_list(row["exclude_tag_ids_json"])
        valid_tag_ids = [tid for tid in raw_tag_ids if tid in tag_name_map]
        valid_exclude_ids = [tid for tid in raw_exclude_ids if tid in tag_name_map]
        _, first_mid = self._compute_stats(
            conn,
            had_raw_tags=bool(raw_tag_ids),
            tag_ids=valid_tag_ids,
            exclude_tag_ids=valid_exclude_ids,
            match_mode=_clean_match_mode(row["match_mode"]),
            sort_mode=_clean_sort_mode(row["sort_mode"]),
            type_filter=_clean_type_filter(row["type_filter"]),
            now_ts=time.time(),
        )
        return first_mid

    def _format_row(
        self,
        conn: Any,
        row: Any,
        tag_name_map: dict[str, str],
        now_ts: float,
    ) -> dict[str, Any]:
        raw_tag_ids = _parse_id_list(row["tag_ids_json"])
        raw_exclude_ids = _parse_id_list(row["exclude_tag_ids_json"])
        valid_tag_ids = [tid for tid in raw_tag_ids if tid in tag_name_map]
        valid_exclude_ids = [tid for tid in raw_exclude_ids if tid in tag_name_map]
        match_mode = _clean_match_mode(row["match_mode"])
        sort_mode = _clean_sort_mode(row["sort_mode"])
        type_filter = _clean_type_filter(row["type_filter"])

        count, first_mid = self._compute_stats(
            conn,
            had_raw_tags=bool(raw_tag_ids),
            tag_ids=valid_tag_ids,
            exclude_tag_ids=valid_exclude_ids,
            match_mode=match_mode,
            sort_mode=sort_mode,
            type_filter=type_filter,
            now_ts=now_ts,
        )

        keys = set(row.keys())
        cover_mode = str(row["cover_mode"] or "auto") if "cover_mode" in keys else "auto"
        cover_file = row["cover_file"] if "cover_file" in keys else None
        cover_media_id = row["cover_media_id"] if "cover_media_id" in keys else None
        focal_x = float(row["focal_x"]) if ("focal_x" in keys and row["focal_x"] is not None) else 50.0
        focal_y = float(row["focal_y"]) if ("focal_y" in keys and row["focal_y"] is not None) else 50.0
        cover_version = int(row["cover_version"] or 1) if "cover_version" in keys else 1

        has_custom_file = bool(
            cover_mode == "file"
            and cover_file
            and (self.config.covers_dir / cover_file).is_file()
        )
        has_custom_media = False
        if cover_mode == "media" and cover_media_id:
            has_custom_media = bool(
                conn.execute("SELECT 1 FROM media_items WHERE id = ?", (cover_media_id,)).fetchone()
            )
        has_custom_cover = has_custom_file or has_custom_media

        if has_custom_cover:
            cover_url: str | None = f"/api/tags/collections/{row['id']}/cover?v={cover_version}"
        elif first_mid:
            cover_url = f"/api/media/{first_mid}/thumb"
        else:
            cover_url = None

        return {
            "id": row["id"],
            "name": row["name"],
            "is_collection": True,
            "tag_ids": valid_tag_ids,
            "exclude_tag_ids": valid_exclude_ids,
            "match_mode": match_mode,
            "sort_mode": sort_mode,
            "type_filter": type_filter,
            "sort_order": int(row["sort_order"] or 0),
            "count": count,
            "has_custom_cover": has_custom_cover,
            "cover_url": cover_url,
            "focal_x": focal_x,
            "focal_y": focal_y,
            "tag_names": [tag_name_map[tid] for tid in valid_tag_ids],
        }

    def get_collection_dict(self, conn: Any, col_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM tag_collections WHERE id = ?", (col_id,)).fetchone()
        if not row:
            raise ValueError("找不到指定的集合")
        tag_name_map = self._load_tag_name_map(conn)
        return self._format_row(conn, row, tag_name_map, time.time())

    def _load_tag_name_map(self, conn: Any) -> dict[str, str]:
        rows = conn.execute("SELECT id, name FROM tags WHERE id != ?", (UNTAGGED_ID,)).fetchall()
        return {str(r["id"]): str(r["name"]) for r in rows}

    def list_collections(self) -> list[dict[str, Any]]:
        if self._flush_views_fn is not None:
            self._flush_views_fn()
        now_ts = time.time()
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM tag_collections ORDER BY sort_order ASC, created_at ASC"
            ).fetchall()
            if not rows:
                return []
            tag_name_map = self._load_tag_name_map(conn)
            return [self._format_row(conn, r, tag_name_map, now_ts) for r in rows]

    def create_collection(
        self,
        name: str,
        tag_ids: list[str],
        exclude_tag_ids: list[str] | None = None,
        match_mode: str = "all",
        sort_mode: str = "hot",
        type_filter: str = "all",
    ) -> dict[str, Any]:
        clean_name = _clean_name(name)
        valid_tag_ids, _ = self.tag_svc.resolve_valid_tag_ids(tag_ids)
        valid_exclude_ids, _ = self.tag_svc.resolve_valid_tag_ids(exclude_tag_ids or [])
        if tag_ids and not valid_tag_ids:
            raise ValueError("所選標籤不存在或已刪除")
        mm = _clean_match_mode(match_mode)
        sm = _clean_sort_mode(sort_mode)
        tf = _clean_type_filter(type_filter)
        now = time.time()
        col_id = f"col_{secrets.token_hex(4)}"

        with self.db.session() as conn:
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) FROM tag_collections"
            ).fetchone()[0]
            sort_order = int(max_order or 0) + 1
            conn.execute(
                """
                INSERT INTO tag_collections
                    (id, name, tag_ids_json, exclude_tag_ids_json, match_mode, sort_mode, type_filter, sort_order, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    col_id,
                    clean_name,
                    json.dumps(valid_tag_ids, ensure_ascii=False),
                    json.dumps(valid_exclude_ids, ensure_ascii=False),
                    mm,
                    sm,
                    tf,
                    sort_order,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tag_collections WHERE id = ?", (col_id,)).fetchone()
            tag_name_map = self._load_tag_name_map(conn)
            return self._format_row(conn, row, tag_name_map, now)

    def update_collection(self, col_id: str, **kwargs: Any) -> dict[str, Any]:
        now = time.time()
        updates: dict[str, Any] = {"updated_at": now}

        if "name" in kwargs and kwargs["name"] is not None:
            updates["name"] = _clean_name(kwargs["name"])
        if "tag_ids" in kwargs and kwargs["tag_ids"] is not None:
            raw_ids = kwargs["tag_ids"]
            valid_ids, _ = self.tag_svc.resolve_valid_tag_ids(raw_ids)
            if raw_ids and not valid_ids:
                raise ValueError("所選標籤不存在或已刪除")
            updates["tag_ids_json"] = json.dumps(valid_ids, ensure_ascii=False)
        if "exclude_tag_ids" in kwargs and kwargs["exclude_tag_ids"] is not None:
            valid_ex, _ = self.tag_svc.resolve_valid_tag_ids(kwargs["exclude_tag_ids"])
            updates["exclude_tag_ids_json"] = json.dumps(valid_ex, ensure_ascii=False)
        if "match_mode" in kwargs and kwargs["match_mode"] is not None:
            updates["match_mode"] = _clean_match_mode(kwargs["match_mode"])
        if "sort_mode" in kwargs and kwargs["sort_mode"] is not None:
            updates["sort_mode"] = _clean_sort_mode(kwargs["sort_mode"])
        if "type_filter" in kwargs and kwargs["type_filter"] is not None:
            updates["type_filter"] = _clean_type_filter(kwargs["type_filter"])
        if "sort_order" in kwargs and kwargs["sort_order"] is not None:
            updates["sort_order"] = max(0, int(kwargs["sort_order"]))

        with self.db.session() as conn:
            exists = conn.execute("SELECT 1 FROM tag_collections WHERE id = ?", (col_id,)).fetchone()
            if not exists:
                raise ValueError("找不到指定的集合")
            cols = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE tag_collections SET {cols} WHERE id = ?", (*updates.values(), col_id))
            row = conn.execute("SELECT * FROM tag_collections WHERE id = ?", (col_id,)).fetchone()
            tag_name_map = self._load_tag_name_map(conn)
            return self._format_row(conn, row, tag_name_map, now)

    def delete_collection(self, col_id: str) -> dict[str, Any]:
        old_cover_file: str | None = None
        with self.db.session() as conn:
            row = conn.execute("SELECT cover_file FROM tag_collections WHERE id = ?", (col_id,)).fetchone()
            if not row:
                raise ValueError("找不到指定的集合")
            old_cover_file = row["cover_file"]
            conn.execute("DELETE FROM tag_collections WHERE id = ?", (col_id,))
        if self._evict_cover_cache:
            self._evict_cover_cache(col_id)
        if old_cover_file:
            safe_unlink(self.config.covers_dir / old_cover_file)
        return {"ok": True, "id": col_id}
