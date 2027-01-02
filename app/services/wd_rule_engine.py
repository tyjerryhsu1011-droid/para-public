from __future__ import annotations

import json
import threading
import time
from collections import Counter, defaultdict
from typing import Any

from app.config import ConfigManager
from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import AUTO_FORMAT_TAG_NAMES_CF, is_ai_skip_tag_name
from app.media import MediaService
from app.services.tag_logic import rules_use_wd
from app.services.wd_noise import (
    is_wd_tag_ignored,
    merge_wd_noise_filter,
    normalize_wd_noise_filter,
)
from app.services.wd_rules_core import (
    evaluate_wd_rule,
    extract_tag_scores_map,
    is_active_wd_rule,
    normalize_wd_rule,
)
from app.services.wd_tagger import WDTaggerService

__all__ = [
    "WDRuleEngine",
    "evaluate_wd_rule",
    "extract_tag_scores_map",
    "is_active_wd_rule",
    "normalize_wd_rule",
]

# 單次掃描保存至 DB 的寬鬆門檻（0.22），讓使用者日後調整門檻免重跑 ONNX
_WD_STORE_THRESHOLD = 0.22
_WD_STORE_MAX_TAGS = 80
_CAMIE_STORE_MAX_TAGS = 360
_WD_BATCH_COMMIT_SIZE = 12


class WDRuleEngine:
    """全庫 WD-Eva02 詞條萃取、標籤特徵統計對照與純程式碼毫秒級自動分類引擎（零 VRAM、免開大型視覺模型）。"""

    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        media: MediaService,
        wd_tagger: WDTaggerService,
        logic_svc: Any | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.media = media
        self.wd_tagger = wd_tagger
        self.logic_svc = logic_svc if logic_svc is not None else getattr(media, "logic_svc", None)
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._worker: threading.Thread | None = None
        self.job_state: dict[str, Any] = {
            "running": False,
            "current": 0,
            "total": 0,
            "extracted_count": 0,
            "error_count": 0,
            "current_label": "",
            "last_summary": "",
            "last_error": None,
            "last_started_at": None,
            "last_finished_at": None,
        }

    def get_status(self) -> dict[str, Any]:
        # 先讀背景執行狀態再查 DB，避免萃取剛完成卻讀到完成前的舊計數
        with self._lock:
            snap = dict(self.job_state)
        with self.db.read() as conn:
            total_images = int(
                conn.execute(
                    "SELECT COUNT(*) FROM media_items WHERE kind = 'image' AND LOWER(ext) != '.gif'"
                ).fetchone()[0]
            )
            scanned_images = int(
                conn.execute(
                    "SELECT COUNT(*) FROM media_items WHERE kind = 'image' AND LOWER(ext) != '.gif' AND wd_tags_json IS NOT NULL"
                ).fetchone()[0]
            )
            tag_rows = conn.execute(
                "SELECT wd_rule_json FROM tags WHERE id != ?", (UNTAGGED_ID,)
            ).fetchall()
        tags_with_wd_rules = 0
        for r in tag_rows:
            try:
                rule = json.loads(r["wd_rule_json"] or "{}")
            except Exception:
                rule = {}
            if is_active_wd_rule(rule):
                tags_with_wd_rules += 1
        snap.update(
            {
                "total_images": total_images,
                "scanned_images": scanned_images,
                "unscanned_images": max(0, total_images - scanned_images),
                "tags_with_wd_rules": tags_with_wd_rules,
                "wd_enabled": self.wd_tagger.enabled,
                "wd_ready": self.wd_tagger.is_ready(),
                "wd_engine": self.wd_tagger.get_active_engine_info(),
                "wd_engines": self.wd_tagger.list_available_engines(),
                "noise_filter": self.get_noise_filter(),
            }
        )
        return snap

    def get_noise_filter(self) -> dict[str, Any]:
        return normalize_wd_noise_filter(self.config.get("ai_wd_noise_filter"))

    def update_noise_filter(self, patch: dict[str, Any]) -> dict[str, Any]:
        merged = merge_wd_noise_filter(self.config.get("ai_wd_noise_filter"), patch)
        self.config.update({"ai_wd_noise_filter": merged})
        return merged

    def list_library_wd_tags(
        self,
        *,
        min_score: float | None = None,
        limit: int = 600,
    ) -> dict[str, Any]:
        try:
            default_sc = float(self.config.get("ai_wd_threshold", 0.35))
        except Exception:
            default_sc = 0.35
        thr = max(0.05, min(0.95, float(min_score) if min_score is not None else default_sc))
        max_items = max(20, min(1200, int(limit)))

        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT wd_tags_json FROM media_items WHERE wd_tags_json IS NOT NULL"
            ).fetchall()

        counts: Counter[str] = Counter()
        scanned_images = 0
        for row in rows:
            raw = row["wd_tags_json"]
            if not raw:
                continue
            try:
                wd_obj = json.loads(raw)
            except Exception:
                continue
            scanned_images += 1
            scores = extract_tag_scores_map(wd_obj)
            for tag_name, sc in scores.items():
                if sc >= thr:
                    counts[tag_name] += 1

        noise_filter = self.get_noise_filter()
        ignored_set = set(noise_filter.get("ignored_tags") or [])
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:max_items]
        tags = [
            {
                "tag": tag_name,
                "count": int(cnt),
                "ignored": is_wd_tag_ignored(tag_name, noise_filter, ignored_set=ignored_set),
            }
            for tag_name, cnt in ranked
        ]
        return {
            "scanned_images": scanned_images,
            "min_score": round(thr, 2),
            "total_unique": len(counts),
            "tags": tags,
        }

    def _store_max_tags(self) -> int:
        info = self.wd_tagger.get_active_engine_info()
        return _CAMIE_STORE_MAX_TAGS if info.get("arch") == "camie_v2" else _WD_STORE_MAX_TAGS

    def _collect_watch_tags(self) -> set[str]:
        # 收集現有規則／邏輯門已選用的 general 詞條，掃描時強制寫入其真實分數以利低門檻檢視
        watch: set[str] = set()
        with self.db.read() as conn:
            t_rows = conn.execute("SELECT wd_rule_json FROM tags WHERE id != ?", (UNTAGGED_ID,)).fetchall()
            logic_svc = self.logic_svc if self.logic_svc is not None else getattr(self.media, "logic_svc", None)
            logic_rules = logic_svc.list_rules_with_conn(conn, only_enabled=True) if logic_svc is not None else []
        for r in t_rows:
            try:
                rule = json.loads(r["wd_rule_json"] or "{}")
            except Exception:
                continue
            if not isinstance(rule, dict):
                continue
            for key in ("must", "any", "not"):
                for tok in (rule.get(key) or []):
                    low = str(tok or "").strip().casefold()
                    if low and not low.startswith(("char:", "rating:")):
                        watch.add(low)
        for lr in logic_rules:
            for key in ("wd_must", "wd_any", "wd_not"):
                for tok in (lr.get(key) or []):
                    low = str(tok or "").strip().casefold()
                    if low and not low.startswith(("char:", "rating:")):
                        watch.add(low)
        return watch

    def extract_single_media(
        self,
        media_id: str,
        *,
        force: bool = False,
        ignore_enabled_flag: bool = False,
    ) -> dict[str, Any] | None:
        """讀取或即時萃取單張靜態圖的 WD-Eva02 特徵詞條並寫回資料庫快取。"""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT id, rel_path, kind, ext, wd_tags_json FROM media_items WHERE id = ?",
                (media_id,),
            ).fetchone()
        if not row or row["kind"] != "image" or str(row["ext"] or "").lower() == ".gif":
            return None
        if not force and row["wd_tags_json"]:
            try:
                cached = json.loads(row["wd_tags_json"])
                if isinstance(cached, dict) and (cached.get("scored_tags") or cached.get("general_tags")):
                    return cached
            except Exception:
                pass

        abs_path = (self.config.media_root / row["rel_path"]).resolve()
        if not abs_path.is_file():
            return None
        res = self.wd_tagger.analyze_path(
            abs_path,
            "image",
            max_tags=self._store_max_tags(),
            threshold_override=_WD_STORE_THRESHOLD,
            ignore_enabled_flag=ignore_enabled_flag,
            watch_tags=self._collect_watch_tags(),
        )
        if not isinstance(res, dict):
            return None

        now = time.time()
        payload_str = json.dumps(res, ensure_ascii=False)
        with self.db.session() as conn:
            conn.execute(
                "UPDATE media_items SET wd_tags_json = ?, wd_scanned_at = ? WHERE id = ?",
                (payload_str, now, media_id),
            )
        return res

    def start_extract_job(
        self,
        *,
        force: bool = False,
        media_ids: list[str] | None = None,
        tag_id: str | None = None,
        auto_apply_rules: bool = False,
        apply_media_ids: list[str] | None = None,
        apply_tag_ids: list[str] | None = None,
    ) -> bool:
        """啟動背景 CPU 全庫（或指定圖片）WD-Eva02 特徵詞條萃取，不佔 GPU 且分批寫盤保護 SSD。"""
        if not self.wd_tagger.is_ready():
            raise ValueError("WD-Eva02 本地模型尚未就緒，請確認模型檔存在")
        with self._lock:
            if self.job_state["running"]:
                return False
            self._cancel_event.clear()
            self.job_state.update(
                {
                    "running": True,
                    "current": 0,
                    "total": 0,
                    "extracted_count": 0,
                    "error_count": 0,
                    "current_label": "正在準備掃描清單…",
                    "last_error": None,
                    "last_started_at": time.time(),
                }
            )

        # 使用者主動啟動詞條萃取時順手確保 WD-Eva02 外掛為啟用狀態
        if not self.wd_tagger.enabled:
            self.config.update({"ai_wd_enabled": True})

        def _worker() -> None:
            try:
                with self.db.read() as conn:
                    if media_ids:
                        clean = [str(m).strip() for m in media_ids if str(m).strip()]
                        if not clean:
                            rows = []
                        else:
                            ph = ",".join("?" for _ in clean)
                            rows = conn.execute(
                                f"""
                                SELECT id, rel_path FROM media_items
                                WHERE id IN ({ph}) AND kind = 'image' AND LOWER(ext) != '.gif'
                                ORDER BY mtime DESC
                                """,
                                tuple(clean),
                            ).fetchall()
                    elif tag_id:
                        clean_tid = str(tag_id).strip()
                        if force:
                            rows = conn.execute(
                                """
                                SELECT m.id, m.rel_path FROM media_items m
                                JOIN media_tags mt ON mt.media_id = m.id
                                WHERE mt.tag_id = ? AND m.kind = 'image' AND LOWER(m.ext) != '.gif'
                                ORDER BY m.mtime DESC
                                """,
                                (clean_tid,),
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                """
                                SELECT m.id, m.rel_path FROM media_items m
                                JOIN media_tags mt ON mt.media_id = m.id
                                WHERE mt.tag_id = ? AND m.kind = 'image' AND LOWER(m.ext) != '.gif' AND m.wd_tags_json IS NULL
                                ORDER BY m.mtime DESC
                                """,
                                (clean_tid,),
                            ).fetchall()
                    elif force:
                        rows = conn.execute(
                            """
                            SELECT id, rel_path FROM media_items
                            WHERE kind = 'image' AND LOWER(ext) != '.gif'
                            ORDER BY mtime DESC
                            """
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            """
                            SELECT id, rel_path FROM media_items
                            WHERE kind = 'image' AND LOWER(ext) != '.gif' AND wd_tags_json IS NULL
                            ORDER BY mtime DESC
                            """
                        ).fetchall()

                total = len(rows)
                with self._lock:
                    self.job_state["total"] = total
                    self.job_state["current_label"] = (
                        f"正在萃取 WD 特徵詞條 (0/{total})…" if total else "全庫圖片均已完成詞條萃取"
                    )

                extracted = 0
                errors = 0
                skipped_deleted = 0
                pending_writes: list[tuple[str, float, str]] = []
                media_root = self.config.media_root

                def _is_still_in_db(media_id: str) -> bool:
                    with self.db.read() as c:
                        return c.execute("SELECT 1 FROM media_items WHERE id = ?", (media_id,)).fetchone() is not None

                def _flush() -> None:
                    if not pending_writes:
                        return
                    with self.db.session() as conn:
                        conn.executemany(
                            "UPDATE media_items SET wd_tags_json = ?, wd_scanned_at = ? WHERE id = ?",
                            pending_writes,
                        )
                    pending_writes.clear()

                max_tags_cap = self._store_max_tags()
                watch_tags = self._collect_watch_tags()
                for idx, r in enumerate(rows, start=1):
                    if self._cancel_event.is_set():
                        break
                    mid = str(r["id"])
                    abs_path = (media_root / r["rel_path"]).resolve()
                    if not abs_path.is_file():
                        if _is_still_in_db(mid):
                            errors += 1
                        else:
                            skipped_deleted += 1
                    else:
                        res = self.wd_tagger.analyze_path(
                            abs_path,
                            "image",
                            max_tags=max_tags_cap,
                            threshold_override=_WD_STORE_THRESHOLD,
                            ignore_enabled_flag=True,
                            watch_tags=watch_tags,
                        )
                        if isinstance(res, dict):
                            pending_writes.append((json.dumps(res, ensure_ascii=False), time.time(), mid))
                            extracted += 1
                        elif _is_still_in_db(mid):
                            errors += 1
                        else:
                            skipped_deleted += 1

                    if len(pending_writes) >= _WD_BATCH_COMMIT_SIZE:
                        _flush()

                    with self._lock:
                        self.job_state["current"] = idx
                        self.job_state["extracted_count"] = extracted
                        self.job_state["error_count"] = errors
                        self.job_state["current_label"] = f"正在萃取 WD 特徵詞條 ({idx}/{total})"

                _flush()

                applied_note = ""
                if auto_apply_rules and not self._cancel_event.is_set():
                    target_apply = (
                        apply_media_ids
                        if apply_media_ids is not None
                        else ([str(r["id"]) for r in rows] if media_ids else None)
                    )
                    app_res = self.apply_wd_rules(
                        tag_ids=apply_tag_ids,
                        media_ids=target_apply,
                        only_untagged=False,
                        dry_run=False,
                    )
                    if app_res.get("updated_media", 0) > 0:
                        applied_note = f" · 新貼 {app_res['added_links']} 標（{app_res['updated_media']} 張）"

                cancelled = self._cancel_event.is_set()
                summary = (
                    f"已中止萃取（已存 {extracted}/{total} 張）"
                    if cancelled
                    else (
                        f"已完成萃取 {extracted} 張圖片特徵詞條"
                        + (f"（略過已刪 {skipped_deleted}）" if skipped_deleted else "")
                        + (f"（失敗 {errors}）" if errors else "")
                        + applied_note
                    )
                )
                with self._lock:
                    if not cancelled:
                        self.job_state["current"] = total
                    self.job_state["last_summary"] = summary
            except Exception as exc:
                with self._lock:
                    self.job_state["last_error"] = str(exc)[:240]
                    self.job_state["last_summary"] = f"WD 詞條萃取失敗：{str(exc)[:180]}"
            finally:
                with self._lock:
                    self.job_state["running"] = False
                    self.job_state["current_label"] = ""
                    self.job_state["last_finished_at"] = time.time()

        t = threading.Thread(target=_worker, daemon=True)
        with self._lock:
            self._worker = t
        t.start()
        return True

    def cancel_extract_job(self) -> bool:
        with self._lock:
            if not self.job_state["running"]:
                return False
            self._cancel_event.set()
            return True

    def analyze_media(
        self,
        *,
        media_ids: list[str] | None = None,
        only_untagged: bool = False,
        tag_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """手動分析入口：未萃取先非同步補掃後自動套規則，全已萃取則同步毫秒級完成。"""
        with self.db.read() as conn:
            skip_ids = {
                str(r["media_id"])
                for r in conn.execute(
                    """
                    SELECT DISTINCT mt.media_id
                    FROM media_tags mt
                    JOIN tags t ON t.id = mt.tag_id
                    WHERE COALESCE(t.ai_skip_media, 0) = 1
                    """
                ).fetchall()
            }
            sql = "SELECT id, wd_tags_json FROM media_items WHERE kind = 'image' AND LOWER(ext) != '.gif'"
            params: list[Any] = []
            if media_ids:
                clean_ids = list(dict.fromkeys(str(m).strip() for m in media_ids if str(m).strip()))
                if not clean_ids:
                    rows = []
                else:
                    ph = ",".join("?" for _ in clean_ids)
                    sql += f" AND id IN ({ph})"
                    params.extend(clean_ids)
                    if only_untagged:
                        sql += " AND NOT EXISTS (SELECT 1 FROM media_tags mt WHERE mt.media_id = media_items.id)"
                    rows = conn.execute(sql, params).fetchall()
            else:
                if only_untagged:
                    sql += " AND NOT EXISTS (SELECT 1 FROM media_tags mt WHERE mt.media_id = media_items.id)"
                rows = conn.execute(sql, params).fetchall()

        target_ids = [str(r["id"]) for r in rows if str(r["id"]) not in skip_ids]
        unscanned_ids = [
            str(r["id"])
            for r in rows
            if str(r["id"]) not in skip_ids and r["wd_tags_json"] is None
        ]

        if not target_ids:
            return {
                "ok": True,
                "mode": "sync",
                "total": 0,
                "unscanned": 0,
                "result": {"updated_media": 0, "added_links": 0, "removed_links": 0},
                "status": self.get_status(),
            }

        if unscanned_ids:
            started = self.start_extract_job(
                force=False,
                media_ids=unscanned_ids,
                auto_apply_rules=True,
                apply_media_ids=target_ids,
                apply_tag_ids=tag_ids,
            )
            if not started:
                raise RuntimeError("WD-Eva02 分析作業正在執行中")
            return {
                "ok": True,
                "mode": "async",
                "total": len(target_ids),
                "unscanned": len(unscanned_ids),
                "status": self.get_status(),
            }

        res = self.apply_wd_rules(
            tag_ids=tag_ids,
            media_ids=target_ids,
            only_untagged=only_untagged,
            dry_run=False,
        )
        return {
            "ok": True,
            "mode": "sync",
            "total": len(target_ids),
            "unscanned": 0,
            "result": res,
            "status": self.get_status(),
        }

    def get_media_wd_tags(self, media_id: str) -> dict[str, Any]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT id, wd_tags_json, wd_scanned_at FROM media_items WHERE id = ?",
                (media_id,),
            ).fetchone()
        if not row:
            raise ValueError("找不到指定的圖片")
        parsed: dict[str, Any] = {}
        if row["wd_tags_json"]:
            try:
                obj = json.loads(row["wd_tags_json"])
                if isinstance(obj, dict):
                    parsed = obj
            except Exception:
                parsed = {}
        scores = extract_tag_scores_map(parsed)
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        noise_filter = self.get_noise_filter()
        ignored_set = frozenset(noise_filter.get("ignored_tags") or [])
        return {
            "media_id": media_id,
            "scanned": bool(parsed),
            "engine": str(parsed.get("engine") or ("wd_v3" if parsed else "")),
            "wd_scanned_at": row["wd_scanned_at"],
            "rating": parsed.get("rating", ""),
            "characters": parsed.get("characters", []),
            "tags": [
                {
                    "tag": k,
                    "score": round(v, 3),
                    "ignored": is_wd_tag_ignored(k, noise_filter, ignored_set=ignored_set),
                }
                for k, v in ranked
            ],
        }

    def update_tag_wd_rule(self, tag_id: str, rule_payload: dict[str, Any]) -> dict[str, Any]:
        if tag_id == UNTAGGED_ID:
            raise ValueError("無法為「無標籤」設定純碼規則")
        norm = normalize_wd_rule(rule_payload)
        now = time.time()
        with self.db.session() as conn:
            cur = conn.execute(
                "UPDATE tags SET wd_rule_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(norm, ensure_ascii=False), now, tag_id),
            )
            if cur.rowcount == 0:
                raise ValueError("找不到指定的標籤")
            return self.media.get_tag_dict(conn, tag_id)

    def _load_scanned_library_scores(self) -> tuple[dict[str, dict[str, float]], int, set[str]]:
        """單次快速讀取全庫已萃取靜態圖的 WD 分數表、總靜態圖數與 AI免辨識 媒體集合。"""
        with self.db.read() as conn:
            total_static = int(
                conn.execute(
                    "SELECT COUNT(*) FROM media_items WHERE kind = 'image' AND LOWER(ext) != '.gif'"
                ).fetchone()[0]
            )
            rows = conn.execute(
                """
                SELECT id, wd_tags_json FROM media_items
                WHERE kind = 'image' AND LOWER(ext) != '.gif' AND wd_tags_json IS NOT NULL
                ORDER BY mtime DESC
                """
            ).fetchall()
            skip_rows = conn.execute(
                """
                SELECT DISTINCT mt.media_id
                FROM media_tags mt
                JOIN tags t ON t.id = mt.tag_id
                WHERE COALESCE(t.ai_skip_media, 0) = 1
                """
            ).fetchall()
        skip_ids = {str(r["media_id"]) for r in skip_rows}
        scores_by_mid: dict[str, dict[str, float]] = {}
        for r in rows:
            try:
                obj = json.loads(r["wd_tags_json"])
            except Exception:
                continue
            sc = extract_tag_scores_map(obj)
            if sc:
                scores_by_mid[str(r["id"])] = sc
        return scores_by_mid, total_static, skip_ids

    def get_tag_wd_stats(
        self,
        tag_id: str,
        *,
        min_score: float | None = None,
        limit: int = 160,
    ) -> dict[str, Any]:
        """計算某標籤內所有圖片的 WD 特徵出現率 vs 庫外對照率與區分度，供使用者一鍵勾選必備／任一／排除詞條。"""
        if tag_id == UNTAGGED_ID:
            raise ValueError("請選擇具體標籤進行特徵統計")

        with self.db.read() as conn:
            tag_row = conn.execute("SELECT * FROM tags WHERE id = ?", (tag_id,)).fetchone()
            if not tag_row:
                raise ValueError("找不到指定的標籤")
            tag_media_rows = conn.execute(
                """
                SELECT mt.media_id, mt.source
                FROM media_tags mt
                JOIN media_items m ON m.id = mt.media_id
                WHERE mt.tag_id = ? AND m.kind = 'image' AND LOWER(m.ext) != '.gif'
                """,
                (tag_id,),
            ).fetchall()

        try:
            saved_rule = normalize_wd_rule(json.loads(tag_row["wd_rule_json"] or "{}"))
        except Exception:
            saved_rule = normalize_wd_rule({})
        eff_min = round(max(0.05, min(0.85, float(min_score if min_score is not None else saved_rule["min_score"]))), 2)

        scores_by_mid, total_static, _skip_ids = self._load_scanned_library_scores()
        tag_all_ids = {str(r["media_id"]) for r in tag_media_rows}
        in_scanned_ids = [mid for mid in scores_by_mid if mid in tag_all_ids]
        out_scanned_ids = [mid for mid in scores_by_mid if mid not in tag_all_ids]

        in_total = len(in_scanned_ids)
        out_total = len(out_scanned_ids)

        in_counts: Counter[str] = Counter()
        in_score_sums: defaultdict[str, float] = defaultdict(float)
        for mid in in_scanned_ids:
            for feat, sc in scores_by_mid[mid].items():
                if sc >= eff_min:
                    in_counts[feat] += 1
                    in_score_sums[feat] += sc

        out_counts: Counter[str] = Counter()
        for mid in out_scanned_ids:
            for feat, sc in scores_by_mid[mid].items():
                if sc >= eff_min:
                    out_counts[feat] += 1

        must_set = set(saved_rule["must"])
        any_set = set(saved_rule["any"])
        not_set = set(saved_rule["not"])
        noise_filter = self.get_noise_filter()
        ignored_set = frozenset(noise_filter.get("ignored_tags") or [])
        filtered_out_count = 0
        all_candidates = set(in_counts.keys()) | must_set | any_set | not_set

        features: list[dict[str, Any]] = []
        for feat in all_candidates:
            role = "must" if feat in must_set else ("any" if feat in any_set else ("not" if feat in not_set else ""))
            # 已選入目前規則的詞條永遠保留顯示，其餘依全域降噪過濾，讓低頻特徵詞往前浮出 Top limit
            if not role and is_wd_tag_ignored(feat, noise_filter, ignored_set=ignored_set):
                filtered_out_count += 1
                continue
            ic = in_counts.get(feat, 0)
            oc = out_counts.get(feat, 0)
            in_rate = (ic / float(in_total)) if in_total > 0 else 0.0
            out_rate = (oc / float(out_total)) if out_total > 0 else 0.0
            diff = in_rate - out_rate
            lift = in_rate / max(out_rate, 0.008)
            avg_sc = (in_score_sums[feat] / float(ic)) if ic > 0 else 0.0
            features.append(
                {
                    "tag": feat,
                    "in_count": ic,
                    "in_total": in_total,
                    "in_rate": round(in_rate, 4),
                    "out_count": oc,
                    "out_total": out_total,
                    "out_rate": round(out_rate, 4),
                    "diff": round(diff, 4),
                    "lift": round(min(99.9, lift), 2),
                    "avg_score": round(avg_sc, 3),
                    "role": role,
                }
            )

        # 預設按「區分度 diff」由高到低排序，把專屬高頻特徵排到最前、全庫泛用噪音自然沉底
        features.sort(key=lambda x: (-x["diff"], -x["in_rate"], -x["in_count"], x["tag"]))
        selected_extra = [f for f in features[limit:] if f["role"]]
        features = features[:limit] + selected_extra

        return {
            "tag_id": tag_id,
            "tag_name": str(tag_row["name"]),
            "min_score": eff_min,
            "total_static_images": total_static,
            "scanned_images": len(scores_by_mid),
            "tag_total_images": len(tag_all_ids),
            "tag_scanned_images": in_total,
            "out_scanned_images": out_total,
            "wd_rule": saved_rule,
            "noise_filter": noise_filter,
            "filtered_out_count": filtered_out_count,
            "features": features,
        }

    def preview_wd_rule(
        self,
        tag_id: str,
        rule_payload: dict[str, Any],
        *,
        preview_limit: int = 24,
    ) -> dict[str, Any]:
        """純程式碼毫秒級即時試算：計算既有圖召回率、庫外新命中縮圖清單與建議排除詞。"""
        if tag_id == UNTAGGED_ID:
            raise ValueError("請選擇具體標籤進行純碼試算")
        norm = normalize_wd_rule(rule_payload)
        active = is_active_wd_rule(norm)
        min_sc = float(norm["min_score"])

        with self.db.read() as conn:
            tag_row = conn.execute("SELECT id, name FROM tags WHERE id = ?", (tag_id,)).fetchone()
            if not tag_row:
                raise ValueError("找不到指定的標籤")
            tag_media_ids = {
                str(r["media_id"])
                for r in conn.execute("SELECT media_id FROM media_tags WHERE tag_id = ?", (tag_id,)).fetchall()
            }
            rejected_ids = {
                str(r["media_id"])
                for r in conn.execute("SELECT media_id FROM media_tag_rejections WHERE tag_id = ?", (tag_id,)).fetchall()
            }

        scores_by_mid, _total_static, skip_ids = self._load_scanned_library_scores()
        sample_cap = max(1, min(48, int(preview_limit)))
        in_total = 0
        in_matched = 0
        new_matches: list[dict[str, Any]] = []
        missed_samples: list[dict[str, Any]] = []
        missed_media_ids: list[str] = []
        skipped_shield = 0

        # 統計新命中圖的高頻詞 vs 標籤內圖，用來自動推薦可能的「誤判排除詞」
        new_match_feat_counts: Counter[str] = Counter()
        in_feat_counts: Counter[str] = Counter()

        for mid, sc_map in scores_by_mid.items():
            is_in = mid in tag_media_ids
            if is_in:
                in_total += 1
                for f, v in sc_map.items():
                    if v >= min_sc:
                        in_feat_counts[f] += 1
            if not active:
                continue
            hit, conf, matched_feats = evaluate_wd_rule(sc_map, norm)
            if is_in:
                if hit:
                    in_matched += 1
                else:
                    missed_media_ids.append(mid)
                    if len(missed_samples) < sample_cap:
                        top_t = [k for k, v in sorted(sc_map.items(), key=lambda kv: -kv[1]) if v >= min_sc][:10]
                        missed_samples.append(
                            {"media_id": mid, "thumb_url": f"/api/media/{mid}/thumb", "top_tags": top_t}
                        )
            elif hit:
                if mid in skip_ids:
                    skipped_shield += 1
                    continue
                if mid in rejected_ids:
                    continue
                for f, v in sc_map.items():
                    if v >= min_sc:
                        new_match_feat_counts[f] += 1
                top_t = [k for k, v in sorted(sc_map.items(), key=lambda kv: -kv[1]) if v >= min_sc][:10]
                new_matches.append(
                    {
                        "media_id": mid,
                        "thumb_url": f"/api/media/{mid}/thumb",
                        "confidence": conf,
                        "matched_tags": matched_feats,
                        "top_tags": top_t,
                    }
                )

        new_matches.sort(key=lambda x: -x["confidence"])
        exclude_hints: list[dict[str, Any]] = []
        n_new = len(new_matches)
        if n_new > 0:
            rule_used = set(norm["must"]) | set(norm["any"]) | set(norm["not"])
            noise_filter = self.get_noise_filter()
            ignored_set = frozenset(noise_filter.get("ignored_tags") or [])
            for f, cnt in new_match_feat_counts.items():
                if f in rule_used or cnt < max(1, int(n_new * 0.25)):
                    continue
                if is_wd_tag_ignored(f, noise_filter, ignored_set=ignored_set):
                    continue
                new_r = cnt / float(n_new)
                in_r = (in_feat_counts.get(f, 0) / float(in_total)) if in_total > 0 else 0.0
                if new_r - in_r >= 0.20:
                    exclude_hints.append(
                        {
                            "tag": f,
                            "new_count": cnt,
                            "new_rate": round(new_r, 3),
                            "in_rate": round(in_r, 3),
                        }
                    )
            exclude_hints.sort(key=lambda x: -(x["new_rate"] - x["in_rate"]))

        return {
            "tag_id": tag_id,
            "active": active,
            "wd_rule": norm,
            "in_tag_total": in_total,
            "in_tag_matched": in_matched,
            "in_tag_recall": round((in_matched / float(in_total)), 4) if in_total > 0 else 0.0,
            "new_match_count": n_new,
            "skipped_shield_count": skipped_shield,
            "new_match_samples": new_matches[:sample_cap],
            "missed_samples": missed_samples,
            "missed_media_ids": missed_media_ids,
            "exclude_hints": exclude_hints[:12],
        }

    def apply_wd_rules(
        self,
        *,
        tag_ids: list[str] | None = None,
        media_ids: list[str] | None = None,
        only_untagged: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self._apply_wd_rules_impl(
            tag_ids=tag_ids,
            media_ids=media_ids,
            only_untagged=only_untagged,
            dry_run=dry_run,
        )

    def _apply_wd_rules_impl(
        self,
        *,
        tag_ids: list[str] | None = None,
        media_ids: list[str] | None = None,
        only_untagged: bool = False,
        dry_run: bool = False,
        preloaded_scores: dict[str, dict[str, float]] | None = None,
        extra_wd_writes: list[tuple[str, float, str]] | None = None,
    ) -> dict[str, Any]:
        """純程式碼毫秒級全庫自動貼標（零大模型）：嚴格保護手動標、跳過 AI免辨識 與否決黑名單，並自動聯動標籤邏輯門。"""
        with self.db.read() as conn:
            t_rows = conn.execute(
                """
                SELECT id, name, ai_enabled, ai_skip_media, wd_rule_json
                FROM tags
                WHERE id != ?
                """,
                (UNTAGGED_ID,),
            ).fetchall()

        target_tag_set = {str(x).strip() for x in (tag_ids or []) if str(x).strip()}
        active_tags: list[dict[str, Any]] = []
        for r in t_rows:
            tid = str(r["id"])
            name = str(r["name"] or "").strip()
            if not name or name.casefold() in AUTO_FORMAT_TAG_NAMES_CF:
                continue
            if int(r["ai_skip_media"] or 0) == 1 or is_ai_skip_tag_name(name):
                continue
            if int(r["ai_enabled"] or 0) == 0:
                continue
            if target_tag_set and tid not in target_tag_set:
                continue
            try:
                rule = normalize_wd_rule(json.loads(r["wd_rule_json"] or "{}"))
            except Exception:
                continue
            if not is_active_wd_rule(rule):
                continue
            active_tags.append(
                {
                    "id": tid,
                    "name": name,
                    "wd_rule": rule,
                }
            )

        wd_writes = list(extra_wd_writes or [])
        if not active_tags:
            if not dry_run and wd_writes:
                with self.db.session() as conn:
                    conn.executemany(
                        "UPDATE media_items SET wd_tags_json = ?, wd_scanned_at = ? WHERE id = ?",
                        wd_writes,
                    )
            return {
                "ok": True,
                "dry_run": dry_run,
                "active_rules_count": 0,
                "evaluated_media": 0,
                "updated_media": 0,
                "added_links": 0,
                "removed_links": 0,
            }

        media_filter = {str(m).strip() for m in (media_ids or []) if str(m).strip()}
        if preloaded_scores is not None:
            scores_by_mid = preloaded_scores
            with self.db.read() as conn:
                skip_ids = {
                    str(r["media_id"])
                    for r in conn.execute(
                        """
                        SELECT DISTINCT mt.media_id
                        FROM media_tags mt
                        JOIN tags t ON t.id = mt.tag_id
                        WHERE COALESCE(t.ai_skip_media, 0) = 1
                        """
                    ).fetchall()
                }
        else:
            scores_by_mid, _total_static, skip_ids = self._load_scanned_library_scores()

        candidate_mids = [
            mid for mid in scores_by_mid
            if mid not in skip_ids and (not media_filter or mid in media_filter)
        ]

        with self.db.read() as conn:
            existing_links: defaultdict[str, dict[str, str]] = defaultdict(dict)
            for r in conn.execute("SELECT media_id, tag_id, source FROM media_tags").fetchall():
                existing_links[str(r["media_id"])][str(r["tag_id"])] = str(r["source"] or "manual")

            rejections: defaultdict[str, set[str]] = defaultdict(set)
            for r in conn.execute("SELECT media_id, tag_id FROM media_tag_rejections").fetchall():
                rejections[str(r["media_id"])].add(str(r["tag_id"]))

            logic_svc = self.logic_svc if self.logic_svc is not None else getattr(self.media, "logic_svc", None)
            logic_rules = logic_svc.list_rules_with_conn(conn, only_enabled=True) if logic_svc is not None else []
            tag_lookup = logic_svc.load_tag_lookup(conn) if (logic_svc is not None and logic_rules) else {}

        now = time.time()
        to_insert: list[tuple[str, str, float, float, str, float]] = []
        to_remove: list[tuple[str, str]] = []
        updated_media = 0
        evaluated_media = 0

        for mid in candidate_mids:
            cur_map = existing_links.get(mid, {})
            if only_untagged and cur_map:
                continue
            evaluated_media += 1
            sc_map = scores_by_mid[mid]
            rej_set = rejections.get(mid, set())

            new_ai: dict[str, tuple[float, str, str]] = {}
            for t in active_tags:
                tid = t["id"]
                if tid in rej_set or cur_map.get(tid) == "manual":
                    continue
                hit, conf, matched_feats = evaluate_wd_rule(sc_map, t["wd_rule"])
                if hit:
                    new_ai[tid] = (conf, t["name"], f"純碼特徵命中：{', '.join(matched_feats[:6])}")

            # 套用標籤邏輯門（保護既有手動標與格式標；若邏輯門含 WD 詞條條件亦直接評估）
            removed_ai_ids: set[str] = set()
            if logic_svc is not None and logic_rules and (new_ai or rules_use_wd(logic_rules)):
                protected_ids = {tid for tid, info in tag_lookup.items() if info["is_format_tag"]} | {
                    tid for tid, src in cur_map.items() if src != "ai"
                }
                combined = set(cur_map.keys()) | set(new_ai.keys())
                src_map = dict(cur_map)
                conf_map: dict[str, float] = {}
                for tid, (conf, _nm, _ev) in new_ai.items():
                    src_map.setdefault(tid, "ai")
                    conf_map[tid] = conf
                ev_logic = logic_svc.evaluate_tag_set(
                    combined,
                    rules=logic_rules,
                    mode="ai",
                    source_map=src_map,
                    confidence_map=conf_map,
                    protected_ids=protected_ids,
                    wd_scores=sc_map,
                )
                final_ids = ev_logic["final_ids"]
                new_ai = {tid: val for tid, val in new_ai.items() if tid in final_ids}
                for rem_tid in ev_logic["removed_ids"]:
                    if cur_map.get(rem_tid) == "ai":
                        removed_ai_ids.add(rem_tid)
                for add_tid in ev_logic["added_ids"]:
                    if add_tid in new_ai or add_tid in cur_map or add_tid in rej_set:
                        continue
                    tinfo = tag_lookup.get(add_tid)
                    if not tinfo or tinfo["is_format_tag"]:
                        continue
                    inferred_conf = round(max((c for c in conf_map.values()), default=0.8), 3)
                    new_ai[add_tid] = (inferred_conf, tinfo["name"], "純碼特徵＋邏輯門聯動")

            media_changed = False
            for tid, (conf, _nm, ev) in new_ai.items():
                if tid not in cur_map:
                    to_insert.append((mid, tid, now, conf, ev, now))
                    media_changed = True
            for rem_tid in removed_ai_ids:
                to_remove.append((mid, rem_tid))
                media_changed = True
            if media_changed:
                updated_media += 1

        if not dry_run and (wd_writes or to_insert or to_remove):
            with self.db.session() as conn:
                if wd_writes:
                    conn.executemany(
                        "UPDATE media_items SET wd_tags_json = ?, wd_scanned_at = ? WHERE id = ?",
                        wd_writes,
                    )
                if to_remove:
                    conn.executemany(
                        "DELETE FROM media_tags WHERE media_id = ? AND tag_id = ? AND source = 'ai'",
                        to_remove,
                    )
                if to_insert:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO media_tags
                            (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                        VALUES (?, ?, ?, 'ai', ?, ?, ?)
                        """,
                        to_insert,
                    )

        return {
            "ok": True,
            "dry_run": dry_run,
            "active_rules_count": len(active_tags),
            "evaluated_media": evaluated_media,
            "updated_media": updated_media,
            "added_links": len(to_insert),
            "removed_links": len(to_remove),
        }
