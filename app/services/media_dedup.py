from __future__ import annotations

import hashlib
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from app.config import ConfigManager
from app.db import Database
from app.infra.fs_utils import AUTO_FORMAT_TAG_NAMES_CF

_HASH_CHUNK_BYTES = 256 * 1024
_NUMBERED_COPY_RE = re.compile(r"_\d+$")


def compute_file_sha256(file_path: Path) -> str:
    """分塊串流計算 SHA-256（256KB chunk），避免大影片佔用記憶體。"""
    h = hashlib.sha256()
    with file_path.open("rb") as fp:
        while True:
            chunk = fp.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_numbered_copy_name(filename: str) -> bool:
    """判斷檔名是否帶有 unique_dest_path 產生的 _1、_2 編號副本後綴。"""
    stem = Path(str(filename or "")).stem
    return bool(_NUMBERED_COPY_RE.search(stem))


class MediaDedupService:
    """100% 位元組完全相同檔案之查重、下載前自動去重與安全清理服務（先比對 size 保護 SSD）。"""

    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        sync_lock: threading.RLock,
        trash_items_fn: Callable[[list[str]], tuple[int, list[str]]],
    ) -> None:
        self.config = config
        self.db = db
        self.sync_lock = sync_lock
        self._trash_items_fn = trash_items_fn

    def _resolve_abs(self, rel_path: str) -> Path:
        return (self.config.media_root / rel_path).resolve()

    def _ensure_hashes_for_rows(self, rows: list[Any]) -> tuple[dict[str, str], int]:
        """僅對缺少 content_hash 的候選檔案計算 SHA-256 並單批回寫快取。"""
        hash_map: dict[str, str] = {}
        to_persist: list[tuple[str, str]] = []
        hashed_now = 0

        for r in rows:
            mid = str(r["id"])
            cached = str(r["content_hash"] or "").strip()
            abs_p = self._resolve_abs(str(r["rel_path"]))
            if not abs_p.is_file():
                continue
            if cached:
                hash_map[mid] = cached
                continue
            try:
                digest = compute_file_sha256(abs_p)
            except OSError:
                continue
            hash_map[mid] = digest
            to_persist.append((digest, mid))
            hashed_now += 1

        if to_persist:
            with self.db.session() as conn:
                conn.executemany(
                    "UPDATE media_items SET content_hash = ? WHERE id = ?",
                    to_persist,
                )

        return hash_map, hashed_now

    def find_exact_duplicate_for_path(self, src_path: Path) -> tuple[str | None, str]:
        """下載落盤前先用 size 快速篩選，撞大小才算 SHA-256；未撞大小零磁碟讀取。"""
        try:
            size = int(src_path.stat().st_size)
        except OSError:
            return None, ""
        if size <= 0:
            return None, ""

        with self.db.read() as conn:
            candidates = conn.execute(
                """
                SELECT id, rel_path, content_hash
                FROM media_items
                WHERE size = ?
                ORDER BY created_at ASC, id ASC
                """,
                (size,),
            ).fetchall()

        if not candidates:
            return None, ""

        try:
            src_hash = compute_file_sha256(src_path)
        except OSError:
            return None, ""

        hash_map, _ = self._ensure_hashes_for_rows(candidates)
        for row in candidates:
            mid = str(row["id"])
            if hash_map.get(mid) == src_hash:
                return mid, src_hash
        return None, src_hash

    def scan_exact_duplicates(self) -> dict[str, Any]:
        """掃描全庫位元組 100% 完全相同之重複檔案群組（僅對同 size 候選計算 SHA-256）。"""
        with self.db.read() as conn:
            dup_sizes = [
                int(r[0])
                for r in conn.execute(
                    "SELECT size FROM media_items WHERE size > 0 GROUP BY size HAVING COUNT(*) > 1"
                ).fetchall()
            ]
            if not dup_sizes:
                return {
                    "ok": True,
                    "group_count": 0,
                    "total_items": 0,
                    "redundant_count": 0,
                    "reclaimable_bytes": 0,
                    "hashed_now": 0,
                    "groups": [],
                }

            candidates: list[Any] = []
            for offset in range(0, len(dup_sizes), 400):
                chunk = dup_sizes[offset : offset + 400]
                ph = ",".join("?" for _ in chunk)
                candidates.extend(
                    conn.execute(
                        f"""
                        SELECT id, rel_path, kind, ext, size, width, height, duration,
                               source_url, content_hash, created_at
                        FROM media_items
                        WHERE size IN ({ph})
                        ORDER BY created_at ASC, id ASC
                        """,
                        tuple(chunk),
                    ).fetchall()
                )

        hash_map, hashed_now = self._ensure_hashes_for_rows(candidates)

        buckets: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for r in candidates:
            mid = str(r["id"])
            digest = hash_map.get(mid)
            if not digest:
                continue
            key = (int(r["size"]), digest)
            buckets.setdefault(key, []).append(dict(r))

        dup_buckets = [(k, items) for k, items in buckets.items() if len(items) >= 2]
        if not dup_buckets:
            return {
                "ok": True,
                "group_count": 0,
                "total_items": 0,
                "redundant_count": 0,
                "reclaimable_bytes": 0,
                "hashed_now": hashed_now,
                "groups": [],
            }

        all_mids = [str(it["id"]) for _, items in dup_buckets for it in items]
        tags_by_mid: dict[str, list[dict[str, Any]]] = {}
        with self.db.read() as conn:
            for offset in range(0, len(all_mids), 400):
                chunk = all_mids[offset : offset + 400]
                ph = ",".join("?" for _ in chunk)
                trows = conn.execute(
                    f"""
                    SELECT mt.media_id, t.id AS tag_id, t.name AS tag_name, mt.source
                    FROM media_tags mt
                    JOIN tags t ON t.id = mt.tag_id
                    WHERE mt.media_id IN ({ph})
                    ORDER BY mt.created_at ASC
                    """,
                    tuple(chunk),
                ).fetchall()
                for tr in trows:
                    tags_by_mid.setdefault(str(tr["media_id"]), []).append(
                        {
                            "id": str(tr["tag_id"]),
                            "name": str(tr["tag_name"]),
                            "source": str(tr["source"] or "manual"),
                        }
                    )

        groups_out: list[dict[str, Any]] = []
        redundant_count = 0
        reclaimable_bytes = 0
        total_items = 0

        for (size, digest), items in dup_buckets:
            enriched: list[dict[str, Any]] = []
            for it in items:
                mid = str(it["id"])
                rel = str(it["rel_path"])
                fname = Path(rel).name
                tlist = tags_by_mid.get(mid, [])
                user_tags = [
                    t["name"]
                    for t in tlist
                    if t["name"].casefold() not in AUTO_FORMAT_TAG_NAMES_CF
                ]
                numbered = is_numbered_copy_name(fname)
                enriched.append(
                    {
                        "id": mid,
                        "filename": fname,
                        "rel_path": rel,
                        "kind": str(it["kind"]),
                        "ext": str(it["ext"] or ""),
                        "size": int(it["size"]),
                        "width": it["width"],
                        "height": it["height"],
                        "duration": it["duration"],
                        "source_url": str(it["source_url"] or ""),
                        "created_at": float(it["created_at"] or 0.0),
                        "thumb_url": f"/api/media/{mid}/thumb",
                        "tag_names": user_tags,
                        "all_tag_count": len(tlist),
                        "is_numbered_copy": numbered,
                    }
                )

            # 保留優先級：非 _1/_2 副本 > 標籤數較多 > 建立時間較早 > 檔名較短
            enriched.sort(
                key=lambda x: (
                    1 if x["is_numbered_copy"] else 0,
                    -len(x["tag_names"]),
                    x["created_at"],
                    len(x["filename"]),
                    x["id"],
                )
            )
            for idx, item in enumerate(enriched):
                item["recommended_keep"] = idx == 0
                item["recommended_delete"] = idx > 0

            red = len(enriched) - 1
            redundant_count += red
            reclaimable_bytes += red * size
            total_items += len(enriched)
            groups_out.append(
                {
                    "hash": digest,
                    "size": size,
                    "count": len(enriched),
                    "has_numbered_copy": any(x["is_numbered_copy"] for x in enriched),
                    "items": enriched,
                }
            )

        # 優先把含 _1/_2 副本與節省空間較大的群組排在前面，方便一眼處理
        groups_out.sort(
            key=lambda g: (
                0 if g["has_numbered_copy"] else 1,
                -(g["size"] * (g["count"] - 1)),
                g["hash"],
            )
        )

        return {
            "ok": True,
            "group_count": len(groups_out),
            "total_items": total_items,
            "redundant_count": redundant_count,
            "reclaimable_bytes": reclaimable_bytes,
            "hashed_now": hashed_now,
            "groups": groups_out,
        }

    def resolve_duplicates(
        self,
        groups: list[dict[str, Any]],
        *,
        merge_tags: bool = True,
    ) -> dict[str, Any]:
        """核對位元組雜湊一致後，合併副本標籤到保留原檔並將勾選副本安全移入回收區。"""
        if not groups:
            return {"ok": True, "deleted": 0, "merged_tags": 0, "kept_ids": [], "trash_ids": []}

        # 1. 收集請求內全部 ID 並核驗資料庫與 SHA-256，嚴防誤刪非相同檔案或刪光整組
        req_ids: set[str] = set()
        cleaned_groups: list[tuple[str, list[str]]] = []
        for g in groups:
            keep_id = str(g.get("keep_id") or "").strip()
            raw_dels = g.get("delete_ids") or []
            del_ids = [
                str(x).strip()
                for x in raw_dels
                if str(x).strip() and str(x).strip() != keep_id
            ]
            del_ids = list(dict.fromkeys(del_ids))
            if not keep_id or not del_ids:
                continue
            cleaned_groups.append((keep_id, del_ids))
            req_ids.add(keep_id)
            req_ids.update(del_ids)

        if not cleaned_groups:
            return {"ok": True, "deleted": 0, "merged_tags": 0, "kept_ids": [], "trash_ids": []}

        with self.db.read() as conn:
            id_list = list(req_ids)
            rows_by_id: dict[str, Any] = {}
            for offset in range(0, len(id_list), 400):
                chunk = id_list[offset : offset + 400]
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"""
                    SELECT id, rel_path, size, content_hash, source_url, user_note, wd_tags_json, wd_scanned_at
                    FROM media_items
                    WHERE id IN ({ph})
                    """,
                    tuple(chunk),
                ).fetchall():
                    rows_by_id[str(r["id"])] = r

        hash_map, _ = self._ensure_hashes_for_rows(list(rows_by_id.values()))

        verified_pairs: list[tuple[str, list[str]]] = []
        all_delete_ids: list[str] = []
        seen_delete: set[str] = set()
        keep_set: set[str] = {k for k, _ in cleaned_groups}

        for keep_id, del_ids in cleaned_groups:
            keep_row = rows_by_id.get(keep_id)
            keep_hash = hash_map.get(keep_id)
            if not keep_row or not keep_hash:
                continue
            keep_size = int(keep_row["size"])
            valid_dels: list[str] = []
            for did in del_ids:
                if did in keep_set or did in seen_delete:
                    continue
                drow = rows_by_id.get(did)
                if not drow:
                    continue
                if int(drow["size"]) != keep_size or hash_map.get(did) != keep_hash:
                    continue
                valid_dels.append(did)
                seen_delete.add(did)
                all_delete_ids.append(did)
            if valid_dels:
                verified_pairs.append((keep_id, valid_dels))

        if not all_delete_ids:
            return {"ok": True, "deleted": 0, "merged_tags": 0, "kept_ids": [], "trash_ids": []}

        # 2. 合併副本上的標籤、來源網址與已掃 WD 特徵到保留原檔（避免遺失既有整理成果）
        merged_tags = 0
        now = time.time()
        with self.db.session() as conn:
            for keep_id, del_ids in verified_pairs:
                ph = ",".join("?" for _ in del_ids)
                if merge_tags:
                    dup_tags = conn.execute(
                        f"""
                        SELECT tag_id, source, confidence, evidence
                        FROM media_tags
                        WHERE media_id IN ({ph})
                        ORDER BY CASE WHEN source = 'manual' THEN 0 ELSE 1 END, created_at ASC
                        """,
                        tuple(del_ids),
                    ).fetchall()
                    for dt in dup_tags:
                        tid = str(dt["tag_id"])
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO media_tags
                                (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                keep_id,
                                tid,
                                now,
                                str(dt["source"] or "manual"),
                                dt["confidence"],
                                str(dt["evidence"] or ""),
                                now,
                            ),
                        )
                        if cur.rowcount > 0:
                            merged_tags += 1
                            conn.execute(
                                "DELETE FROM media_tag_rejections WHERE media_id = ? AND tag_id = ?",
                                (keep_id, tid),
                            )

                # 若保留檔缺 source_url、user_note 或 wd_tags_json，順手從待刪副本無損繼承
                keep_r = rows_by_id[keep_id]
                if not str(keep_r["user_note"] or "").strip():
                    for did in del_ids:
                        unote = str(rows_by_id[did]["user_note"] or "").strip()
                        if unote:
                            conn.execute(
                                "UPDATE media_items SET user_note = ? WHERE id = ?",
                                (unote, keep_id),
                            )
                            break
                if not str(keep_r["source_url"] or "").strip():
                    for did in del_ids:
                        surl = str(rows_by_id[did]["source_url"] or "").strip()
                        if surl:
                            conn.execute(
                                "UPDATE media_items SET source_url = ? WHERE id = ?",
                                (surl, keep_id),
                            )
                            break
                if not keep_r["wd_tags_json"]:
                    for did in del_ids:
                        wj = rows_by_id[did]["wd_tags_json"]
                        if wj:
                            conn.execute(
                                "UPDATE media_items SET wd_tags_json = ?, wd_scanned_at = ? WHERE id = ?",
                                (wj, rows_by_id[did]["wd_scanned_at"] or now, keep_id),
                            )
                            break

        # 3. 安全移入回收區（可復原，絕不直接抹除磁碟檔案）
        trashed_count, trash_ids = self._trash_items_fn(all_delete_ids)
        return {
            "ok": True,
            "deleted": trashed_count,
            "merged_tags": merged_tags,
            "kept_ids": [k for k, _ in verified_pairs],
            "trash_ids": trash_ids,
        }
