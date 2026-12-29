from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from app.db import UNTAGGED_ID
from app.infra.media_codec import prepare_sample_collage_b64
from app.services.ai_prompts import (
    SYSTEM_PROFILE_PROMPT,
    build_draft_rule_schema,
    resolve_prompt,
    salvage_draft_rule_fields,
)
from app.services.wd_tagger import compute_wd_anchor

if TYPE_CHECKING:
    from app.services.ai_classifier import AIClassifierService

logger = logging.getLogger("para")


class AIRuleStudioService:
    """標籤規則工作室子服務：標準正／反樣本指紋提煉、特徵卡學習、AI 草擬規則與 5 張試測乾跑。"""

    def __init__(self, classifier: AIClassifierService) -> None:
        self._clf = classifier

    @property
    def config(self) -> Any:
        return self._clf.config

    @property
    def db(self) -> Any:
        return self._clf.db

    @property
    def media(self) -> Any:
        return self._clf.media

    @property
    def runtime(self) -> Any:
        return self._clf.runtime

    @property
    def wd_tagger(self) -> Any:
        return self._clf.wd_tagger

    def update_tag_prompt(self, tag_id: str, prompt_text: str) -> dict[str, Any]:
        return self.media.update_tag(tag_id, ai_prompt=prompt_text)

    def update_tag_profile_manual(self, tag_id: str, profile_text: str) -> dict[str, Any]:
        if tag_id == UNTAGGED_ID:
            raise ValueError("無法設定「無標籤」的特徵卡")
        cleaned = re.sub(r"\s+", " ", (profile_text or "").strip())[:500]
        now = time.time()
        locked = 1 if cleaned else 0
        with self.db.session() as conn:
            cur = conn.execute(
                """
                UPDATE tags
                SET ai_profile = ?, ai_profile_updated_at = ?, ai_profile_locked = ?, updated_at = ?
                WHERE id = ?
                """,
                (cleaned, now, locked, now, tag_id),
            )
            if cur.rowcount == 0:
                raise ValueError("找不到指定的標籤")
            return self.media.get_tag_dict(conn, tag_id)

    def learn_single_tag_profile(self, tag_id: str, force: bool = False) -> bool:
        with self.db.read() as conn:
            tag_row = conn.execute("SELECT * FROM tags WHERE id = ?", (tag_id,)).fetchone()
            if not tag_row or tag_id == UNTAGGED_ID:
                return False
            if not force and int(tag_row["ai_profile_locked"] or 0) == 1:
                return False
            # 優先抽「人工標記」的純淨範例圖，避免 AI 用自己亂貼的圖越學越歪
            sample_rows = conn.execute(
                """
                SELECT m.* FROM media_items m
                JOIN media_tags mt ON mt.media_id = m.id
                WHERE mt.tag_id = ?
                ORDER BY
                    (CASE WHEN mt.source = 'manual' THEN 0 ELSE 1 END) ASC,
                    (CASE WHEN m.kind = 'image' THEN 0 ELSE 1 END) ASC,
                    m.mtime DESC
                LIMIT 6
                """,
                (tag_id,),
            ).fetchall()
            total_in_tag = int(
                conn.execute("SELECT COUNT(*) FROM media_tags WHERE tag_id = ?", (tag_id,)).fetchone()[0]
            )

        if not sample_rows:
            return False

        media_root = self.config.media_root
        records: list[dict[str, Any]] = []
        for r in sample_rows:
            abs_path = (media_root / r["rel_path"]).resolve()
            if abs_path.is_file():
                d = dict(r)
                d["abs_path"] = abs_path
                records.append(d)

        collage_b64 = prepare_sample_collage_b64(records)
        if not collage_b64:
            return False

        tag_name = str(tag_row["name"])
        user_focus = str(tag_row["ai_rule_include"] or tag_row["ai_prompt"] or "").strip()
        sample_count = min(4, len(records))
        focus_hint = f"\n使用者特別指定此標籤的判斷重點：「{user_focus}」，請圍繞此重點補充畫面共通特徵。" if user_focus else ""
        user_prompt = (
            f"這是標籤「{tag_name}」底下的 {sample_count} 張代表範例圖（多張時已拼為網格）。"
            f"請歸納這組圖片最關鍵的共通視覺特徵（畫風、人物外觀、服裝／裸露細節、動作互動、構圖主題），"
            f"寫成 60～130 字繁體中文特徵摘要。{focus_hint}"
        )
        payload = {
            "model": self.runtime.model_name,
            "stream": False,
            "think": False,
            "keep_alive": "3m",
            "options": {"temperature": 0.15, "num_ctx": 3072, "num_predict": 420},
            "messages": [
                {"role": "system", "content": SYSTEM_PROFILE_PROMPT},
                {"role": "user", "content": user_prompt, "images": [collage_b64]},
            ],
        }
        resp = self.runtime.chat(payload)
        raw_content = str((resp.get("message") or {}).get("content") or "").strip()
        summary = re.sub(r"\s+", " ", raw_content).strip("「」\"' ")[:320]
        if not summary:
            logger.warning("learn_single_tag_profile 模型回傳空白摘要 tag=%s (%s)", tag_id, tag_name)
            return False

        now = time.time()
        with self.db.session() as conn:
            conn.execute(
                """
                UPDATE tags
                SET ai_profile = ?, ai_profile_sample_count = ?,
                    ai_profile_updated_at = ?, ai_profile_locked = 0
                WHERE id = ?
                """,
                (summary, total_in_tag, now, tag_id),
            )
        return True

    def extract_wd_tags_for_media_ids(self, media_ids: list[str]) -> list[list[str]]:
        """優先取用已快取觀察卡內的 wd_tags，缺漏才跑一次 WD-Eva02，省時不重複掃描。"""
        if not media_ids:
            return []
        media_root = self.config.media_root
        with self.db.read() as conn:
            ph = ",".join("?" for _ in media_ids)
            rows = conn.execute(
                f"SELECT id, rel_path, kind, ai_caption_json FROM media_items WHERE id IN ({ph})",
                tuple(media_ids),
            ).fetchall()
        row_map = {str(r["id"]): r for r in rows}
        out: list[list[str]] = []
        for mid in media_ids:
            r = row_map.get(mid)
            if not r:
                continue
            tags_found: list[str] = []
            if r["ai_caption_json"]:
                try:
                    cap = json.loads(r["ai_caption_json"])
                    if isinstance(cap, dict):
                        wt = cap.get("wd_tags") or cap.get("tags_en") or []
                        if isinstance(wt, list):
                            tags_found = [str(x).strip() for x in wt if str(x).strip()]
                except Exception:
                    tags_found = []
            if not tags_found and self.wd_tagger is not None and r["kind"] == "image":
                abs_p = (media_root / r["rel_path"]).resolve()
                if abs_p.is_file():
                    res = self.wd_tagger.analyze_path(abs_p, "image", max_tags=36)
                    if isinstance(res, dict):
                        tags_found = [str(x).strip() for x in (res.get("general_tags") or []) if str(x).strip()]
            if tags_found:
                out.append(tags_found)
        return out

    def update_tag_samples(
        self,
        tag_id: str,
        pos_media_ids: list[str],
        neg_media_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """保存標籤的標準正／反樣本，並即時提煉 WD-Eva02 標準特徵指紋供起草與辨識預篩提速。"""
        if tag_id == UNTAGGED_ID:
            raise ValueError("無法為「無標籤」設定標準樣本")
        clean_pos: list[str] = []
        for x in pos_media_ids or []:
            s = str(x or "").strip()
            if s and s not in clean_pos:
                clean_pos.append(s)
        clean_pos = clean_pos[:6]

        clean_neg: list[str] = []
        for x in neg_media_ids or []:
            s = str(x or "").strip()
            if s and s not in clean_pos and s not in clean_neg:
                clean_neg.append(s)
        clean_neg = clean_neg[:4]

        all_ids = clean_pos + clean_neg
        valid_set: set[str] = set()
        if all_ids:
            with self.db.read() as conn:
                ph = ",".join("?" for _ in all_ids)
                valid_set = {
                    str(r["id"])
                    for r in conn.execute(f"SELECT id FROM media_items WHERE id IN ({ph})", tuple(all_ids)).fetchall()
                }
        clean_pos = [m for m in clean_pos if m in valid_set]
        clean_neg = [m for m in clean_neg if m in valid_set]

        pos_wd = self.extract_wd_tags_for_media_ids(clean_pos)
        neg_wd = self.extract_wd_tags_for_media_ids(clean_neg)
        anchor = compute_wd_anchor(pos_wd, neg_wd) if pos_wd else {}

        now = time.time()
        with self.db.session() as conn:
            cur = conn.execute(
                """
                UPDATE tags
                SET ai_sample_pos_ids = ?, ai_sample_neg_ids = ?, ai_wd_anchor_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(clean_pos),
                    json.dumps(clean_neg),
                    json.dumps(anchor, ensure_ascii=False),
                    now,
                    tag_id,
                ),
            )
            if cur.rowcount == 0:
                raise ValueError("找不到指定的標籤")
            return self.media.get_tag_dict(conn, tag_id)

    async def draft_tag_rule(
        self,
        tag_id: str,
        media_ids: list[str] | None = None,
        neg_media_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """AI 結合使用者挑好的標準樣本（正例＋反例 WD 差異指紋＋代表拼圖），起草高精準分類規則。"""
        with self.runtime.lock:
            if self.runtime.state["running"]:
                raise RuntimeError("目前已有 AI 作業執行中，請稍候或先停止")
            self.runtime.cancel_event.clear()
            self.runtime.state.update(
                {
                    "running": True,
                    "phase": "drafting_rule",
                    "job_kind": "draft_rule",
                    "current": 1,
                    "total": 1,
                    "current_label": "AI 正在分析標準樣本起草標籤規則…",
                    "last_error": None,
                    "last_started_at": time.time(),
                }
            )

        def _exec() -> dict[str, Any]:
            try:
                with self.db.read() as conn:
                    tag_row = conn.execute("SELECT * FROM tags WHERE id = ?", (tag_id,)).fetchone()
                    if not tag_row or tag_id == UNTAGGED_ID:
                        raise ValueError("找不到指定的標籤")

                    saved_pos: list[str] = []
                    saved_neg: list[str] = []
                    try:
                        saved_pos = json.loads(tag_row["ai_sample_pos_ids"] or "[]")
                    except Exception:
                        saved_pos = []
                    try:
                        saved_neg = json.loads(tag_row["ai_sample_neg_ids"] or "[]")
                    except Exception:
                        saved_neg = []

                    use_pos = [m.strip() for m in (media_ids or saved_pos) if str(m).strip()][:6]
                    use_neg = [
                        m.strip()
                        for m in (neg_media_ids if neg_media_ids is not None else saved_neg)
                        if str(m).strip()
                    ][:4]

                    if use_pos:
                        ph = ",".join("?" for _ in use_pos)
                        sample_rows = conn.execute(
                            f"SELECT * FROM media_items WHERE id IN ({ph})", tuple(use_pos)
                        ).fetchall()
                        smap = {str(r["id"]): r for r in sample_rows}
                        sample_rows = [smap[m] for m in use_pos if m in smap]
                    else:
                        sample_rows = conn.execute(
                            """
                            SELECT m.* FROM media_items m
                            JOIN media_tags mt ON mt.media_id = m.id
                            WHERE mt.tag_id = ?
                            ORDER BY
                                (CASE WHEN mt.source = 'manual' THEN 0 ELSE 1 END) ASC,
                                (CASE WHEN m.kind = 'image' THEN 0 ELSE 1 END) ASC,
                                m.mtime DESC
                            LIMIT 6
                            """,
                            (tag_id,),
                        ).fetchall()

                if not sample_rows:
                    raise ValueError("此標籤目前還沒有標準樣本或圖片，請先挑選 2～5 張標準樣本")

                media_root = self.config.media_root
                records: list[dict[str, Any]] = []
                for r in sample_rows:
                    abs_path = (media_root / r["rel_path"]).resolve()
                    if abs_path.is_file():
                        d = dict(r)
                        d["abs_path"] = abs_path
                        records.append(d)

                collage_b64 = prepare_sample_collage_b64(records)
                if not collage_b64:
                    raise ValueError("無法讀取標準樣本圖片畫面")

                pos_ids_actual = [str(r["id"]) for r in records]
                pos_wd = self.extract_wd_tags_for_media_ids(pos_ids_actual)
                neg_wd = self.extract_wd_tags_for_media_ids(use_neg)
                anchor = compute_wd_anchor(pos_wd, neg_wd) if pos_wd else {}
                if anchor or media_ids is not None or neg_media_ids is not None:
                    with self.db.session() as conn:
                        conn.execute(
                            """
                            UPDATE tags
                            SET ai_sample_pos_ids = ?, ai_sample_neg_ids = ?, ai_wd_anchor_json = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                json.dumps(pos_ids_actual if media_ids is not None or saved_pos else saved_pos),
                                json.dumps(use_neg),
                                json.dumps(anchor, ensure_ascii=False),
                                time.time(),
                                tag_id,
                            ),
                        )

                anchor_hint_lines: list[str] = []
                if anchor.get("core_tags"):
                    anchor_hint_lines.append(f"- 正樣本共同高頻視覺詞：{', '.join(anchor['core_tags'][:14])}")
                if anchor.get("contrast_tags"):
                    anchor_hint_lines.append(f"- 正樣本獨有區分特徵（反例無）：{', '.join(anchor['contrast_tags'][:10])}")
                if anchor.get("neg_tags"):
                    anchor_hint_lines.append(f"- 反例常見應排除詞：{', '.join(anchor['neg_tags'][:8])}")
                anchor_block = (
                    "\n\n【WD-Eva02 標準樣本數學交集與正反例差異分析（請優先參考並融入 include/exclude/notes）】\n"
                    + "\n".join(anchor_hint_lines)
                    if anchor_hint_lines
                    else ""
                )

                if self.runtime.cancel_event.is_set():
                    raise InterruptedError("已手動停止起草")
                self.runtime.ensure_ready()
                tag_name = str(tag_row["name"])
                payload = {
                    "model": self.runtime.model_name,
                    "stream": False,
                    "think": False,
                    "format": build_draft_rule_schema(),
                    "keep_alive": "2m",
                    "options": {"temperature": 0.2, "num_ctx": 3072, "num_predict": 768},
                    "messages": [
                        {"role": "system", "content": resolve_prompt(self.config, "draft_rule")},
                        {
                            "role": "user",
                            "content": (
                                f"這 {min(4, len(records))} 張圖是標籤「{tag_name}」的標準正樣本"
                                f"{f'（另已比對 {len(use_neg)} 張反例圖）' if use_neg else ''}，"
                                f"請幫我起草精準、具排除條件的分類規則 JSON。{anchor_block}"
                            ),
                            "images": [collage_b64],
                        },
                    ],
                }
                parsed, raw_text = self._clf.chat_json_with_retry(
                    payload,
                    non_empty_keys=("include",),
                    fallback_hint='請務必只回傳一個合法 JSON 物件，包含三個字串欄位：{"include": "...", "exclude": "...", "notes": "..."}。',
                )
                if not isinstance(parsed, dict) or not str(parsed.get("include") or "").strip():
                    salvaged = salvage_draft_rule_fields(raw_text)
                    if salvaged is not None:
                        parsed = salvaged
                if not isinstance(parsed, dict) or not str(parsed.get("include") or "").strip():
                    raise RuntimeError("AI 回傳格式異常，請重試")
                return {
                    "ok": True,
                    "tag_id": tag_id,
                    "sample_count": min(4, len(records)),
                    "neg_count": len(use_neg),
                    "wd_anchor": anchor,
                    "include": str(parsed.get("include") or "").strip()[:500],
                    "exclude": str(parsed.get("exclude") or "").strip()[:300],
                    "notes": str(parsed.get("notes") or "").strip()[:240],
                }
            finally:
                self.runtime.set_state(running=False, phase="idle", current_label="", last_finished_at=time.time())

        return await asyncio.to_thread(_exec)

    async def dry_run_tag_rule(
        self,
        tag_id: str,
        *,
        rule_include: str = "",
        rule_exclude: str = "",
        rule_notes: str = "",
        limit: int = 5,
    ) -> dict[str, Any]:
        """即時試跑最多 5 張圖測試單一標籤規則草稿準不準，不寫入資料庫。"""
        with self.runtime.lock:
            if self.runtime.state["running"]:
                raise RuntimeError("目前已有 AI 作業執行中，請稍候或先停止")
            self.runtime.cancel_event.clear()
            self.runtime.state.update(
                {
                    "running": True,
                    "phase": "dry_run",
                    "job_kind": "dry_run",
                    "current": 0,
                    "total": min(5, max(1, limit)),
                    "current_label": "正在試測標籤規則…",
                    "last_error": None,
                    "last_started_at": time.time(),
                }
            )

        def _exec() -> dict[str, Any]:
            try:
                safe_limit = min(6, max(1, int(limit)))
                with self.db.read() as conn:
                    tag_row = conn.execute("SELECT * FROM tags WHERE id = ?", (tag_id,)).fetchone()
                    if not tag_row or tag_id == UNTAGGED_ID:
                        raise ValueError("找不到指定的標籤")
                    pos_rows = conn.execute(
                        """
                        SELECT m.id FROM media_items m
                        JOIN media_tags mt ON mt.media_id = m.id
                        WHERE mt.tag_id = ? AND m.kind = 'image'
                        ORDER BY (CASE WHEN mt.source = 'manual' THEN 0 ELSE 1 END) ASC, m.mtime DESC
                        LIMIT 3
                        """,
                        (tag_id,),
                    ).fetchall()
                    pos_ids = [r["id"] for r in pos_rows]
                    neg_need = max(1, safe_limit - len(pos_ids))
                    if pos_ids:
                        ph = ",".join("?" for _ in pos_ids)
                        neg_rows = conn.execute(
                            f"""
                            SELECT m.id FROM media_items m
                            WHERE m.kind = 'image' AND m.id NOT IN ({ph})
                            ORDER BY (CASE WHEN m.ai_caption_json IS NOT NULL THEN 0 ELSE 1 END) ASC, m.mtime DESC
                            LIMIT ?
                            """,
                            (*pos_ids, neg_need),
                        ).fetchall()
                    else:
                        neg_rows = conn.execute(
                            """
                            SELECT m.id FROM media_items m
                            WHERE m.kind = 'image'
                            ORDER BY (CASE WHEN m.ai_caption_json IS NOT NULL THEN 0 ELSE 1 END) ASC, m.mtime DESC
                            LIMIT ?
                            """,
                            (safe_limit,),
                        ).fetchall()
                    sample_ids = (pos_ids + [r["id"] for r in neg_rows])[:safe_limit]

                if not sample_ids:
                    raise ValueError("圖庫中目前沒有可用於試測的圖片")

                if self.runtime.cancel_event.is_set():
                    raise InterruptedError("已手動停止試測")
                self.runtime.ensure_ready()
                mock_tag = {
                    "id": tag_id,
                    "name": str(tag_row["name"]),
                    "ai_prompt": "",
                    "ai_rule_include": rule_include,
                    "ai_rule_exclude": rule_exclude,
                    "ai_rule_notes": rule_notes,
                    "ai_profile": "",
                    "ai_group": "",
                    "ai_mutually_exclusive": 0,
                }
                results: list[dict[str, Any]] = []
                min_conf = self._clf.confidence_min
                for idx, mid in enumerate(sample_ids, start=1):
                    if self.runtime.cancel_event.is_set():
                        raise InterruptedError("已手動停止試測")
                    self.runtime.set_state(
                        current=idx,
                        total=len(sample_ids),
                        current_label=f"試測規則 ({idx}/{len(sample_ids)})",
                    )
                    obs = self._clf.get_or_create_observation(mid, keep_alive="2m")
                    if self.runtime.cancel_event.is_set():
                        raise InterruptedError("已手動停止試測")
                    if not obs:
                        continue
                    scored = self._clf.match_catalog_chunk_from_obs(obs, [mock_tag], keep_alive="2m")
                    hit = scored.get(tag_id)
                    results.append(
                        {
                            "media_id": mid,
                            "thumb_url": f"/api/media/{mid}/thumb",
                            "in_tag": mid in pos_ids,
                            "matched": hit is not None and hit[0] >= min_conf,
                            "confidence": round(hit[0], 2) if hit else 0.0,
                            "evidence": hit[2] if hit else "",
                            "summary_zh": str(obs.get("summary_zh") or ""),
                        }
                    )
                return {"ok": True, "tag_id": tag_id, "threshold": min_conf, "results": results}
            finally:
                self.runtime.set_state(running=False, phase="idle", current_label="", last_finished_at=time.time())

        return await asyncio.to_thread(_exec)
