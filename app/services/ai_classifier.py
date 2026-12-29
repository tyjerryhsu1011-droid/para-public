from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Callable

from app.config import ConfigManager
from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import AUTO_FORMAT_TAG_NAMES_CF, is_ai_skip_tag_name
from app.infra.media_codec import VLM_CLASSIFY_MAX_SIDE, prepare_media_image_b64
from app.media import MediaService
from app.services.ai_observation import AIObservationService, STAGE2_BATCH_SIZE
from app.services.ai_prompts import (
    LEADING_NUM_RE,
    SYSTEM_CHAT_PROMPT,
    SYSTEM_STORY_ALCHEMY_PROMPT,
    build_classify_schema,
    extract_chat_json_object,
    extract_json_object,
    format_tag_rule_line,
    parse_few_shot_samples,
    resolve_prompt,
)
from app.services.ai_rule_studio import AIRuleStudioService
from app.services.ai_runtime import OllamaRuntime, apply_anti_repeat_options
from app.services.wd_rules_core import (
    evaluate_wd_rule,
    extract_tag_scores_map,
    is_active_wd_rule,
)
from app.services.wd_tagger import (
    WDTaggerService,
    format_wd_hint_block,
    score_tags_against_anchor,
)

if TYPE_CHECKING:
    from app.services.wd_rule_engine import WDRuleEngine

logger = logging.getLogger("para")

_AUTO_FAIL_COOLDOWN_SEC = 600.0
_STAGE2_BATCH_SIZE = STAGE2_BATCH_SIZE
_UNRULED_CONF_PENALTY = 0.08
# 刻意排除影片／GIF（動態影格難分準且已掛自動格式標籤），僅對無標籤靜態圖自動分類
_AUTO_UNTAGGED_WHERE = (
    "m.kind = 'image' AND LOWER(m.ext) != '.gif'"
    " AND NOT EXISTS (SELECT 1 FROM media_tags mt WHERE mt.media_id = m.id)"
)
# 任何掛上「AI免辨識（ai_skip_media=1）」標籤的項目，一律不參與任何 AI 辨識或補標
_NOT_AI_SKIPPED_SQL = (
    "NOT EXISTS ("
    "SELECT 1 FROM media_tags mt_sk JOIN tags t_sk ON t_sk.id = mt_sk.tag_id "
    "WHERE mt_sk.media_id = m.id AND COALESCE(t_sk.ai_skip_media, 0) = 1"
    ")"
)


class AIClassifierService:
    """新一代兩階段解耦本地視覺分類引擎（672px 客觀觀察卡 + 分批嚴格規則核對 + 否決與人工保護）。"""

    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        media: MediaService,
        runtime: OllamaRuntime,
        wd_tagger: WDTaggerService | None = None,
        wd_engine: WDRuleEngine | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.media = media
        self.runtime = runtime
        self.wd_tagger = wd_tagger
        self.wd_engine = wd_engine
        self.observation = AIObservationService(
            config,
            db,
            media,
            runtime,
            wd_tagger=wd_tagger,
            chat_json_fn=self.chat_json_with_retry,
        )
        self.rule_studio = AIRuleStudioService(self)
        self._worker_thread: threading.Thread | None = None
        self._last_auto_fail_at: float = 0.0

    @property
    def auto_enabled(self) -> bool:
        return bool(self.config.get("ai_enabled", True))

    @property
    def auto_threshold(self) -> int:
        return max(0, int(self.config.get("ai_auto_threshold", 40)))

    @property
    def confidence_min(self) -> float:
        return max(0.0, min(1.0, float(self.config.get("ai_confidence_min", 0.75))))

    @property
    def max_tags_per_item(self) -> int:
        return max(1, min(15, int(self.config.get("ai_max_tags_per_item", 3))))

    @property
    def two_stage_enabled(self) -> bool:
        return bool(self.config.get("ai_two_stage", True))

    @property
    def only_ruled_tags(self) -> bool:
        return bool(self.config.get("ai_only_ruled_tags", False))

    @property
    def wd_fast_pass_enabled(self) -> bool:
        return bool(self.config.get("ai_wd_fast_pass", False))

    def get_counts(self) -> dict[str, int]:
        with self.db.read() as conn:
            pending = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) FROM media_items m
                    WHERE m.ai_scanned_at IS NULL
                      AND m.manual_reviewed_at IS NULL
                      AND {_AUTO_UNTAGGED_WHERE}
                    """
                ).fetchone()[0]
            )
            total_untagged = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM media_items m
                    WHERE NOT EXISTS (SELECT 1 FROM media_tags mt WHERE mt.media_id = m.id)
                    """
                ).fetchone()[0]
            )
            ai_pending_review = int(
                conn.execute("SELECT COUNT(DISTINCT media_id) FROM media_tags WHERE source = 'ai'").fetchone()[0]
            )
            tags_total = int(
                conn.execute("SELECT COUNT(*) FROM tags WHERE id != ?", (UNTAGGED_ID,)).fetchone()[0]
            )
            tags_with_profile = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tags WHERE id != ? AND TRIM(COALESCE(ai_profile, '')) != ''",
                    (UNTAGGED_ID,),
                ).fetchone()[0]
            )
            tags_with_rules = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM tags
                    WHERE id != ?
                      AND (TRIM(COALESCE(ai_prompt, '')) != ''
                           OR TRIM(COALESCE(ai_rule_include, '')) != ''
                           OR TRIM(COALESCE(ai_rule_exclude, '')) != '')
                    """,
                    (UNTAGGED_ID,),
                ).fetchone()[0]
            )
            cached_captions = int(
                conn.execute("SELECT COUNT(*) FROM media_items WHERE ai_caption_json IS NOT NULL").fetchone()[0]
            )
        return {
            "pending_untagged": pending,
            "total_untagged": total_untagged,
            "ai_pending_review": ai_pending_review,
            "tags_total": tags_total,
            "tags_with_profile": tags_with_profile,
            "tags_with_rules": tags_with_rules,
            "cached_captions": cached_captions,
        }

    def get_status(self, include_health: bool = False) -> dict[str, Any]:
        # 先快照執行狀態再查 DB，避免作業恰於查詢間隙結束導致狀態與計數不一致（TOCTOU）
        snap = self.runtime.snapshot_state()
        counts = self.get_counts()
        snap.update(counts)
        snap["auto_enabled"] = self.auto_enabled
        snap["auto_threshold"] = self.auto_threshold
        snap["model"] = self.runtime.model_name
        snap["expand_model"] = self.runtime.expand_model_name
        snap["wd_enabled"] = bool(self.wd_tagger and self.wd_tagger.enabled)
        snap["wd_ready"] = bool(self.wd_tagger and self.wd_tagger.is_ready())
        snap["chat_default_system_prompt"] = SYSTEM_CHAT_PROMPT
        snap["chat_system_prompt"] = resolve_prompt(self.config, "chat")
        snap["story_default_system_prompt"] = SYSTEM_STORY_ALCHEMY_PROMPT
        snap["story_system_prompt"] = resolve_prompt(self.config, "story_alchemy")
        snap["writing_few_shot_count"] = len(parse_few_shot_samples(resolve_prompt(self.config, "writing_few_shot")))
        snap["all_installed_models"] = self.runtime.list_installed_models(vision_only=False)
        snap["backup_download"] = self.runtime.get_backup_download_status()
        snap["ollama_url"] = self.runtime.ollama_url
        snap["confidence_min"] = self.confidence_min
        snap["max_tags_per_item"] = self.max_tags_per_item
        snap["two_stage"] = self.two_stage_enabled
        snap["only_ruled_tags"] = self.only_ruled_tags
        if include_health:
            snap["health"] = self.runtime.check_health()
        return snap

    # ── 標籤規則與特徵卡管理（委派給 AIRuleStudioService） ────────

    def update_tag_prompt(self, tag_id: str, prompt_text: str) -> dict[str, Any]:
        return self.rule_studio.update_tag_prompt(tag_id, prompt_text)

    def update_tag_profile_manual(self, tag_id: str, profile_text: str) -> dict[str, Any]:
        return self.rule_studio.update_tag_profile_manual(tag_id, profile_text)

    def _learn_single_tag_profile(self, tag_id: str, force: bool = False) -> bool:
        return self.rule_studio.learn_single_tag_profile(tag_id, force=force)

    def _extract_wd_tags_for_media_ids(self, media_ids: list[str]) -> list[list[str]]:
        return self.rule_studio.extract_wd_tags_for_media_ids(media_ids)

    def update_tag_samples(
        self,
        tag_id: str,
        pos_media_ids: list[str],
        neg_media_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.rule_studio.update_tag_samples(tag_id, pos_media_ids, neg_media_ids=neg_media_ids)

    def chat_json_with_retry(
        self,
        payload: dict[str, Any],
        *,
        non_empty_keys: tuple[str, ...] = (),
        fallback_hint: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        """呼叫 Ollama 並容錯解析結構化 JSON；若首次因冷啟動或嚴格 Schema 語法卡殼，自動熱重試 1 次。"""

        def _usable(obj: dict[str, Any] | None) -> bool:
            if not isinstance(obj, dict):
                return False
            if not non_empty_keys:
                return True
            return any(bool(str(obj.get(k) or "").strip()) for k in non_empty_keys)

        resp = self.runtime.chat(payload)
        parsed, raw_text = extract_chat_json_object(resp)
        if _usable(parsed) and not resp.get("repetition_aborted"):
            return parsed, raw_text

        if self.runtime.cancel_event.is_set():
            return parsed, raw_text

        # 自動熱重試 1 次：放寬嚴格 Schema 為標準 JSON 模式、加強防復讀並降溫
        retry_payload = apply_anti_repeat_options(payload, strong=True)
        retry_payload["format"] = "json"
        retry_opts = dict(retry_payload.get("options") or {})
        retry_opts["temperature"] = min(0.1, float(retry_opts.get("temperature", 0.1)))
        retry_opts.setdefault("num_predict", 768)
        retry_payload["options"] = retry_opts
        if fallback_hint and isinstance(payload.get("messages"), list):
            msgs = [dict(m) for m in payload["messages"]]
            if msgs:
                msgs[-1]["content"] = f"{msgs[-1].get('content', '')}\n\n{fallback_hint}"
            retry_payload["messages"] = msgs

        resp2 = self.runtime.chat(retry_payload)
        parsed2, raw_text2 = extract_chat_json_object(resp2)
        if _usable(parsed2):
            return parsed2, raw_text2
        return (parsed2 if isinstance(parsed2, dict) else parsed), (raw_text2 or raw_text)

    _chat_json_with_retry = chat_json_with_retry

    async def draft_tag_rule(
        self,
        tag_id: str,
        media_ids: list[str] | None = None,
        neg_media_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return await self.rule_studio.draft_tag_rule(tag_id, media_ids=media_ids, neg_media_ids=neg_media_ids)

    async def dry_run_tag_rule(
        self,
        tag_id: str,
        *,
        rule_include: str = "",
        rule_exclude: str = "",
        rule_notes: str = "",
        limit: int = 5,
    ) -> dict[str, Any]:
        return await self.rule_studio.dry_run_tag_rule(
            tag_id,
            rule_include=rule_include,
            rule_exclude=rule_exclude,
            rule_notes=rule_notes,
            limit=limit,
        )

    # ── 標籤目錄載入與分批（委派 AIObservationService） ────────

    def is_media_ai_skipped(self, media_id: str) -> bool:
        return self.observation.is_media_ai_skipped(media_id)

    _is_media_ai_skipped = is_media_ai_skipped

    def load_tag_catalog(self) -> list[dict[str, Any]]:
        return self.observation.load_tag_catalog(only_ruled=self.only_ruled_tags)

    _load_tag_catalog = load_tag_catalog

    def chunk_catalog(
        self,
        catalog: list[dict[str, Any]],
        batch_size: int = _STAGE2_BATCH_SIZE,
    ) -> list[list[dict[str, Any]]]:
        return self.observation.chunk_catalog(catalog, batch_size=batch_size)

    _chunk_catalog = chunk_catalog

    # ── Stage 1：客觀視覺觀察卡 ─────────────────────────────────

    def get_or_create_observation(
        self,
        media_id: str,
        *,
        keep_alive: str = "4m",
        refresh_caption: bool = False,
        preloaded_img: tuple[str | None, bool] | None = None,
        persist: bool = True,
    ) -> dict[str, Any] | None:
        obs, _is_new = self.observation.get_or_load_observation(
            media_id,
            keep_alive=keep_alive,
            refresh_caption=refresh_caption,
            preloaded_img=preloaded_img,
            persist=persist,
        )
        return obs

    _get_or_create_observation = get_or_create_observation

    # ── Stage 2：分批嚴格規則核對（純文字、零截斷）──────────────────

    def _parse_matched_tags(
        self,
        raw_text: str,
        chunk: list[dict[str, Any]],
    ) -> dict[str, tuple[float, str, str]]:
        """解析模型輸出的 matched_tags → {tag_id: (confidence, canonical_name, evidence)}。"""
        parsed = extract_json_object(raw_text)
        raw_matches = parsed.get("matched_tags", []) if isinstance(parsed, dict) else []
        if not isinstance(raw_matches, list):
            return {}

        lookup_by_norm: dict[str, tuple[str, str, bool]] = {}
        for t in chunk:
            cname = str(t["name"]).strip()
            lookup_by_norm[cname.casefold()] = (t["id"], cname, bool(t.get("_has_rule")))

        scored: dict[str, tuple[float, str, str]] = {}
        min_conf = self.confidence_min
        for entry in raw_matches:
            if not isinstance(entry, dict):
                continue
            raw_name = LEADING_NUM_RE.sub("", str(entry.get("tag") or "")).strip().strip("【】[]\"' ")
            if not raw_name:
                continue
            try:
                conf = float(entry.get("confidence", 0.0))
                if conf > 1.0 and conf <= 100.0:
                    conf = conf / 100.0
            except (TypeError, ValueError):
                conf = 0.0
            matched = lookup_by_norm.get(raw_name.casefold())
            if not matched:
                continue
            tid, canonical_name, has_rule = matched
            # 未寫明確規則的標籤提高門檻，壓低盲猜誤標率
            eff_min = min_conf if has_rule else min(0.95, min_conf + _UNRULED_CONF_PENALTY)
            if conf < eff_min:
                continue
            evidence = str(entry.get("evidence") or "").strip()[:160]
            prev = scored.get(tid)
            if prev is None or conf > prev[0]:
                scored[tid] = (round(conf, 3), canonical_name, evidence)
        return scored

    def match_catalog_chunk_from_obs(
        self,
        obs: dict[str, Any],
        chunk: list[dict[str, Any]],
        *,
        keep_alive: str = "4m",
    ) -> dict[str, tuple[float, str, str]]:
        lines: list[str] = []
        enum_names: list[str] = []
        for t in chunk:
            enum_names.append(str(t["name"]).strip())
            line, _ = format_tag_rule_line(t)
            lines.append(line)

        tags_en = obs.get("tags_en")
        en_str = ", ".join(str(x) for x in tags_en[:36]) if isinstance(tags_en, list) else str(tags_en or "")
        wd_tags = obs.get("wd_tags") if isinstance(obs.get("wd_tags"), list) else []
        wd_chars = obs.get("wd_characters") if isinstance(obs.get("wd_characters"), list) else []
        wd_extra = ""
        if wd_tags or wd_chars or obs.get("wd_rating"):
            parts = []
            if obs.get("wd_rating"):
                parts.append(f"尺度={obs.get('wd_rating')}")
            if wd_chars:
                parts.append(f"角色={', '.join(str(c) for c in wd_chars[:4])}")
            if wd_tags:
                parts.append(f"專業詞={', '.join(str(t) for t in wd_tags[:32])}")
            wd_extra = f"\n- WD-Eva02 專業標註：{'；'.join(parts)}"
        obs_lines = [
            "【客觀視覺觀察報告】",
            f"- 畫風：{obs.get('style', '')}",
            f"- 角色與特徵：{obs.get('subjects', '')}",
        ]
        if obs.get("expression"):
            obs_lines.append(f"- 表情神態：{obs.get('expression')}")
        obs_lines.append(f"- 服裝與裸露：{obs.get('clothing', '')}")
        if obs.get("body_state"):
            obs_lines.append(f"- 身體與部位狀態：{obs.get('body_state')}")
        obs_lines.append(f"- 姿勢動作：{obs.get('pose_action', '')}")
        if obs.get("camera_scene"):
            obs_lines.append(f"- 視角場景：{obs.get('camera_scene')}")
        obs_lines.append(f"- 英文特徵詞：{en_str}{wd_extra}")
        obs_lines.append(f"- 摘要：{obs.get('summary_zh', '')}")
        obs_text = "\n".join(obs_lines)
        user_prompt = (
            f"{obs_text}\n\n"
            f"【本批候選標籤規則（共 {len(chunk)} 個，寧缺勿濫，證據不足請回傳空陣列）】\n"
            + "\n".join(lines)
        )
        payload = {
            "model": self.runtime.model_name,
            "stream": False,
            "think": False,
            "format": build_classify_schema(enum_names),
            "keep_alive": keep_alive,
            "options": {"temperature": 0.05, "num_ctx": 3072, "num_predict": 768},
            "messages": [
                {"role": "system", "content": resolve_prompt(self.config, "stage2_match")},
                {"role": "user", "content": user_prompt},
            ],
        }
        resp = self.runtime.chat(payload)
        parsed_obj, raw_text = extract_chat_json_object(resp)
        if isinstance(parsed_obj, dict):
            raw_text = json.dumps(parsed_obj, ensure_ascii=False)
        return self._parse_matched_tags(raw_text, chunk)

    _match_catalog_chunk_from_obs = match_catalog_chunk_from_obs

    def _classify_direct_single_pass(
        self,
        rec: dict[str, Any],
        catalog: list[dict[str, Any]],
        *,
        keep_alive: str = "3m",
        preloaded_img: tuple[str | None, bool] | None = None,
    ) -> dict[str, tuple[float, str, str]] | None:
        if preloaded_img is not None:
            img_b64, is_grid = preloaded_img
        else:
            img_b64, is_grid = prepare_media_image_b64(
                rec["abs_path"],
                rec["kind"],
                duration=rec.get("duration"),
                max_side=VLM_CLASSIFY_MAX_SIDE,
            )
        if not img_b64:
            return None

        all_scored: dict[str, tuple[float, str, str]] = {}
        wd_res = (
            self.wd_tagger.analyze_path(rec["abs_path"], rec["kind"])
            if self.wd_tagger is not None
            else None
        )
        wd_hint = format_wd_hint_block(wd_res)
        wd_block = f"\n{wd_hint}\n" if wd_hint else ""
        media_hint = (
            "這是影片或動圖的關鍵影格拼圖，請綜合所有影格判斷。"
            if is_grid
            else "這是一張單獨圖片。"
        )
        for chunk in self._chunk_catalog(catalog, batch_size=24):
            lines: list[str] = []
            enum_names: list[str] = []
            for t in chunk:
                enum_names.append(str(t["name"]).strip())
                line, _ = format_tag_rule_line(t)
                lines.append(line)
            user_prompt = (
                f"{media_hint}{wd_block}\n"
                f"請先簡述畫面特徵，再從下方【既有標籤清單】中嚴格選出明確符合的標籤（最多 {self.max_tags_per_item} 個）：\n"
                + "\n".join(lines)
            )
            payload = {
                "model": self.runtime.model_name,
                "stream": False,
                "think": False,
                "format": build_classify_schema(enum_names),
                "keep_alive": keep_alive,
                "options": {"temperature": 0.1, "num_ctx": 3072, "num_predict": 768},
                "messages": [
                    {"role": "system", "content": resolve_prompt(self.config, "direct_classify")},
                    {"role": "user", "content": user_prompt, "images": [img_b64]},
                ],
            }
            resp = self.runtime.chat(payload)
            parsed_obj, raw_text = extract_chat_json_object(resp)
            if isinstance(parsed_obj, dict):
                raw_text = json.dumps(parsed_obj, ensure_ascii=False)
            chunk_scored = self._parse_matched_tags(raw_text, chunk)
            for tid, val in chunk_scored.items():
                prev = all_scored.get(tid)
                if prev is None or val[0] > prev[0]:
                    all_scored[tid] = val
        return all_scored

    def _classify_single_media(
        self,
        media_id: str,
        catalog: list[dict[str, Any]],
        *,
        keep_alive: str = "4m",
        refresh_caption: bool = False,
        preloaded_img: tuple[str | None, bool] | None = None,
    ) -> dict[str, Any]:
        rec = self.media.get_media_record(media_id)
        if not rec:
            return {"status": "missing", "matched_tag_ids": [], "matched_tag_names": []}
        if self._is_media_ai_skipped(media_id):
            return {
                "status": "skipped",
                "skipped_reason": "ai_skip_tag",
                "matched_tag_ids": [],
                "matched_tag_names": [],
            }
        if not catalog:
            return {"status": "no_tags", "matched_tag_ids": [], "matched_tag_names": []}

        # 載入此圖的人工否決黑名單與既有非 AI 標籤（既有手動標籤必保留且不佔新 AI 貼標名額）
        with self.db.read() as conn:
            rejected_ids = {
                r[0]
                for r in conn.execute(
                    "SELECT tag_id FROM media_tag_rejections WHERE media_id = ?", (media_id,)
                ).fetchall()
            }
            existing_fixed_ids = {
                r[0]
                for r in conn.execute(
                    "SELECT tag_id FROM media_tags WHERE media_id = ? AND source != 'ai'", (media_id,)
                ).fetchall()
            }

        eff_catalog = [t for t in catalog if t["id"] not in rejected_ids]
        if not eff_catalog:
            with self.db.session() as conn:
                conn.execute(
                    "UPDATE media_items SET ai_scanned_at = ?, ai_last_status = 'no_match' WHERE id = ?",
                    (time.time(), media_id),
                )
            return {"status": "no_match", "matched_tag_ids": [], "matched_tag_names": []}

        obs: dict[str, Any] | None = None
        obs_is_new = False

        if self.two_stage_enabled:
            # 第 0 層純程式碼直判：凡使用者已勾選純碼 WD 特徵規則的標籤，直接用 WD 分數表毫秒級精準判定，免開大型視覺模型
            scored: dict[str, tuple[float, str, str]] = {}
            fast_pass_on = self.wd_fast_pass_enabled
            has_any_wd_rule = any(is_active_wd_rule(t.get("wd_rule")) for t in eff_catalog)
            pre_wd_obj: dict[str, Any] | None = None
            pre_wd_tags: list[str] = []
            pre_wd_scores: dict[str, float] = {}

            if (has_any_wd_rule or fast_pass_on) and rec["kind"] == "image":
                if self.wd_engine is not None:
                    pre_wd_obj = self.wd_engine.extract_single_media(media_id, force=False, ignore_enabled_flag=False)
                elif self.wd_tagger is not None:
                    pre_wd_obj = self.wd_tagger.analyze_path(rec["abs_path"], rec["kind"], max_tags=40)
                if isinstance(pre_wd_obj, dict):
                    pre_wd_tags = [str(x) for x in (pre_wd_obj.get("general_tags") or []) if x]
                    pre_wd_scores = extract_tag_scores_map(pre_wd_obj)

            remaining_for_llm: list[dict[str, Any]] = []
            if pre_wd_scores or pre_wd_tags:
                for t in eff_catalog:
                    if is_active_wd_rule(t.get("wd_rule")) and pre_wd_scores:
                        hit, conf, matched_feats = evaluate_wd_rule(pre_wd_scores, t.get("wd_rule"))
                        if hit:
                            scored[t["id"]] = (
                                conf,
                                str(t["name"]).strip(),
                                f"純碼特徵命中：{', '.join(matched_feats[:6])}",
                            )
                        # 已明訂純碼規則的標籤不再浪費大型視覺模型重複判讀
                        continue
                    if fast_pass_on and pre_wd_tags:
                        sc = score_tags_against_anchor(pre_wd_tags, t.get("ai_wd_anchor"))
                        if sc["fast_pass"]:
                            scored[t["id"]] = (
                                round(min(0.95, 0.78 + sc["ratio"] * 0.17), 3),
                                str(t["name"]).strip(),
                                f"標準樣本指紋高吻合：{', '.join(sc['hits'][:4])}",
                            )
                            continue
                        if sc["can_skip"]:
                            continue
                    remaining_for_llm.append(t)
            else:
                remaining_for_llm = eff_catalog

            if remaining_for_llm:
                # 延後至 Stage 2 結束再與標籤結果合併單交易落盤，減半 SSD commit
                obs, obs_is_new = self.observation.get_or_load_observation(
                    media_id,
                    keep_alive=keep_alive,
                    refresh_caption=refresh_caption,
                    preloaded_img=preloaded_img,
                    persist=False,
                )
                if not obs:
                    with self.db.session() as conn:
                        conn.execute(
                            "UPDATE media_items SET ai_scanned_at = ?, ai_last_status = 'error' WHERE id = ?",
                            (time.time(), media_id),
                        )
                    return {"status": "error", "matched_tag_ids": [], "matched_tag_names": [], "error": "無法讀取媒體畫面"}

                try:
                    # 智慧標準樣本預篩：用觀察卡內的 WD 標籤過濾「已建明確指紋但 0 重合」的標籤，大幅減少 Stage 2 批次提速
                    obs_wd_tags = obs.get("wd_tags") if isinstance(obs.get("wd_tags"), list) else []
                    stage2_candidates: list[dict[str, Any]] = []
                    for t in remaining_for_llm:
                        if obs_wd_tags:
                            sc = score_tags_against_anchor(obs_wd_tags, t.get("ai_wd_anchor"))
                            if fast_pass_on and sc["fast_pass"]:
                                scored[t["id"]] = (
                                    round(min(0.95, 0.78 + sc["ratio"] * 0.17), 3),
                                    str(t["name"]).strip(),
                                    f"標準樣本指紋高吻合：{', '.join(sc['hits'][:4])}",
                                )
                                continue
                            if sc["can_skip"]:
                                continue
                        stage2_candidates.append(t)

                    for chunk in self._chunk_catalog(stage2_candidates, batch_size=_STAGE2_BATCH_SIZE):
                        if self.runtime.cancel_event.is_set():
                            raise InterruptedError("使用者已取消")
                        part = self._match_catalog_chunk_from_obs(obs, chunk, keep_alive=keep_alive)
                        for tid, val in part.items():
                            prev = scored.get(tid)
                            if prev is None or val[0] > prev[0]:
                                scored[tid] = val
                except BaseException:
                    # 中途取消或例外時立即補存剛生成的觀察卡，避免昂貴 VLM 推理成果遺失
                    if obs is not None and obs_is_new:
                        self.observation.persist_observation(media_id, obs)
                    raise
        else:
            res_map = self._classify_direct_single_pass(
                rec,
                eff_catalog,
                keep_alive=keep_alive,
                preloaded_img=preloaded_img,
            )
            if res_map is None:
                with self.db.session() as conn:
                    conn.execute(
                        "UPDATE media_items SET ai_scanned_at = ?, ai_last_status = 'error' WHERE id = ?",
                        (time.time(), media_id),
                    )
                return {"status": "error", "matched_tag_ids": [], "matched_tag_names": [], "error": "無法讀取媒體畫面"}
            scored = res_map

        try:
            # 同分組互斥過濾（ai_mutually_exclusive = 1 時每組僅保留最高分 1 個）
            tag_meta = {t["id"]: t for t in eff_catalog}
            best_in_exclusive_group: dict[str, tuple[str, float]] = {}
            for tid, (conf, _name, _ev) in scored.items():
                tm = tag_meta.get(tid)
                if tm and int(tm.get("ai_mutually_exclusive") or 0) == 1:
                    g = str(tm.get("ai_group") or "").strip()
                    if g:
                        prev_g = best_in_exclusive_group.get(g)
                        if prev_g is None or conf > prev_g[1]:
                            best_in_exclusive_group[g] = (tid, conf)

            filtered_items: list[tuple[str, tuple[float, str, str]]] = []
            for tid, val in scored.items():
                tm = tag_meta.get(tid)
                if tm and int(tm.get("ai_mutually_exclusive") or 0) == 1:
                    g = str(tm.get("ai_group") or "").strip()
                    if g and best_in_exclusive_group.get(g, (tid, 0.0))[0] != tid:
                        continue
                filtered_items.append((tid, val))

            # 排除已由人工貼妥的標籤，讓 max_tags_per_item 全部配額用於補齊其他缺少的特徵標籤
            new_candidates = [(tid, val) for tid, val in filtered_items if tid not in existing_fixed_ids]
            ranked = sorted(new_candidates, key=lambda kv: (-kv[1][0], kv[1][1]))[: self.max_tags_per_item]

            # 套用使用者自訂標籤邏輯門（有 A 就有 B、有 B 則無 C、A 與 B 互斥），並嚴格保護既有手動標與否決黑名單
            logic_svc = getattr(self.media, "logic_svc", None)
            if logic_svc is not None:
                with self.db.read() as conn:
                    logic_rules = logic_svc.list_rules_with_conn(conn, only_enabled=True)
                    if logic_rules:
                        tag_lookup = logic_svc.load_tag_lookup(conn)
                        fixed_rows = conn.execute(
                            "SELECT tag_id, source FROM media_tags WHERE media_id = ? AND source != 'ai'",
                            (media_id,),
                        ).fetchall()
                        fixed_map = {r["tag_id"]: (r["source"] or "manual") for r in fixed_rows}
                        protected_ids = {tid for tid, info in tag_lookup.items() if info["is_format_tag"]} | {
                            tid for tid, src in fixed_map.items() if src == "manual"
                        }
                        ai_info_map = {tid: val for tid, val in ranked}
                        combined = set(fixed_map.keys()) | set(ai_info_map.keys())
                        src_map = dict(fixed_map)
                        conf_map: dict[str, float] = {}
                        for tid, (conf, _cname, _ev) in ai_info_map.items():
                            src_map.setdefault(tid, "ai")
                            conf_map[tid] = conf
                        ev_logic = logic_svc.evaluate_tag_set(
                            combined,
                            rules=logic_rules,
                            mode="ai",
                            source_map=src_map,
                            confidence_map=conf_map,
                            protected_ids=protected_ids,
                        )
                        final_set = ev_logic["final_ids"]
                        next_ranked: list[tuple[str, tuple[float, str, str]]] = [
                            (tid, val) for tid, val in ranked if tid in final_set
                        ]
                        existing_ranked_ids = {tid for tid, _ in next_ranked}
                        for added_tid in ev_logic["added_ids"]:
                            if added_tid in existing_ranked_ids or added_tid in fixed_map or added_tid in rejected_ids:
                                continue
                            tinfo = tag_lookup.get(added_tid)
                            if not tinfo or tinfo["is_format_tag"]:
                                continue
                            inferred_conf = round(max((c for c in conf_map.values()), default=self.confidence_min), 3)
                            next_ranked.append((added_tid, (inferred_conf, tinfo["name"], "由標籤邏輯門自動聯動")))
                        ranked = next_ranked
        except BaseException:
            if obs is not None and obs_is_new:
                self.observation.persist_observation(media_id, obs)
            raise

        matched_ids = [tid for tid, _ in ranked]
        matched_names = [info[1] for _, info in ranked]

        now = time.time()
        status = "tagged" if matched_ids else "no_match"

        # 合併為單一 SQLite 交易寫入（砍半 SSD 寫入次數）：同時寫入新觀察卡、AI 標籤與掃描時間
        with self.db.session() as conn:
            conn.execute("DELETE FROM media_tags WHERE media_id = ? AND source = 'ai'", (media_id,))
            for tid, (conf, _cname, ev) in ranked:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO media_tags
                        (media_id, tag_id, created_at, source, confidence, evidence, assigned_at)
                    VALUES (?, ?, ?, 'ai', ?, ?, ?)
                    """,
                    (media_id, tid, now, conf, ev, now),
                )
            if obs is not None and obs_is_new:
                conn.execute(
                    """
                    UPDATE media_items
                    SET ai_scanned_at = ?, ai_last_status = ?,
                        ai_caption_json = ?, ai_caption_at = ?, ai_caption_model = ?
                    WHERE id = ?
                    """,
                    (
                        now,
                        status,
                        json.dumps(obs, ensure_ascii=False),
                        now,
                        self.runtime.model_name,
                        media_id,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE media_items SET ai_scanned_at = ?, ai_last_status = ? WHERE id = ?",
                    (now, status, media_id),
                )

        return {
            "status": status,
            "matched_tag_ids": matched_ids,
            "matched_tag_names": matched_names,
        }

    # ── 批次排程、CPU/GPU 預載流水線與取消 ────────────────────────

    def _start_worker(self, job_kind: str, target_fn: Callable[[], None]) -> bool:
        with self.runtime.lock:
            if self.runtime.state["running"]:
                return False
            self.runtime.cancel_event.clear()
            self.runtime.state.update(
                {
                    "running": True,
                    "phase": "starting_ollama",
                    "job_kind": job_kind,
                    "current": 0,
                    "total": 0,
                    "tagged_count": 0,
                    "no_match_count": 0,
                    "error_count": 0,
                    "current_label": "正在喚醒本地 AI 模型…",
                    "last_error": None,
                    "last_started_at": time.time(),
                }
            )
            t = threading.Thread(target=self._run_wrapper, args=(job_kind, target_fn), daemon=True)
            self._worker_thread = t
            t.start()
            return True

    def _run_wrapper(self, job_kind: str, target_fn: Callable[[], None]) -> None:
        try:
            self.runtime.ensure_ready()
            target_fn()
        except InterruptedError:
            self.runtime.set_state(last_summary="已停止目前 AI 作業")
        except Exception as exc:
            err = str(exc)[:300] or "AI 執行失敗"
            if job_kind == "auto_untagged":
                self._last_auto_fail_at = time.monotonic()
            self.runtime.set_state(last_error=err, last_summary=f"執行失敗：{err}")
        finally:
            self.runtime.set_state(phase="unloading", current_label="釋放顯存中…")
            self.runtime.unload_model()
            self.runtime.set_state(
                running=False,
                phase="idle",
                current_label="",
                last_finished_at=time.time(),
            )

    def cancel_current_job(self) -> bool:
        with self.runtime.lock:
            if not self.runtime.state["running"]:
                return False
            self.runtime.state["current_label"] = "正在立即中止模型推論…"
        # 在 lock 外關閉進行中的 Ollama HTTP 串流，避免死鎖並讓 GPU 立即停工
        self.runtime.request_cancel()
        return True

    def clear_cached_captions(self) -> int:
        """清除所有已快取的視覺觀察卡，讓修改完看圖指引後的重跑使用最新指引。"""
        with self.db.session() as conn:
            cur = conn.execute(
                "UPDATE media_items SET ai_caption_json = NULL, ai_caption_at = NULL, ai_caption_model = NULL WHERE ai_caption_json IS NOT NULL"
            )
            return int(cur.rowcount)

    def stop(self) -> None:
        self.runtime.request_cancel()
        worker = self._worker_thread
        if worker and worker.is_alive():
            worker.join(timeout=5.0)
        if self.wd_tagger is not None:
            self.wd_tagger.unload()
        self.runtime.stop()

    def maybe_schedule_auto_run(self) -> bool:
        if not self.auto_enabled or self.auto_threshold <= 0:
            return False
        with self.runtime.lock:
            if self.runtime.state["running"]:
                return False
            if self._last_auto_fail_at and (time.monotonic() - self._last_auto_fail_at) < _AUTO_FAIL_COOLDOWN_SEC:
                return False
        counts = self.get_counts()
        if counts["tags_total"] <= 0:
            return False
        if counts["pending_untagged"] < self.auto_threshold:
            return False
        return self.start_untagged_job(include_scanned=False, job_kind="auto_untagged")

    def start_untagged_job(
        self,
        include_scanned: bool = False,
        job_kind: str = "manual_untagged",
        include_reviewed: bool = False,
    ) -> bool:
        def _run() -> None:
            self.media.sync_library(force=False)
            rev_clause = "" if include_reviewed else " AND m.manual_reviewed_at IS NULL"
            with self.db.read() as conn:
                if include_scanned:
                    rows = conn.execute(
                        f"""
                        SELECT m.id FROM media_items m
                        WHERE {_AUTO_UNTAGGED_WHERE}{rev_clause}
                        ORDER BY m.mtime DESC
                        """
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"""
                        SELECT m.id FROM media_items m
                        WHERE m.ai_scanned_at IS NULL
                          AND {_AUTO_UNTAGGED_WHERE}{rev_clause}
                        ORDER BY m.mtime DESC
                        """
                    ).fetchall()
                    if not rows and job_kind == "manual_untagged":
                        rows = conn.execute(
                            f"""
                            SELECT m.id FROM media_items m
                            WHERE {_AUTO_UNTAGGED_WHERE}{rev_clause}
                            ORDER BY m.mtime DESC
                            """
                        ).fetchall()
            media_ids = [r["id"] for r in rows]
            if not media_ids:
                self.runtime.set_state(last_summary="目前沒有需要整理的待分類項目")
                return
            self._run_tagging_batch(media_ids)

        return self._start_worker(job_kind, _run)

    def start_media_job(self, media_ids: list[str], refresh_caption: bool = False) -> bool:
        clean_ids = list(dict.fromkeys(str(m).strip() for m in media_ids if str(m).strip()))
        if not clean_ids:
            raise ValueError("請先選擇要辨識的項目")

        def _run() -> None:
            self._run_tagging_batch(clean_ids, refresh_caption=refresh_caption)

        return self._start_worker("selected_media", _run)

    def _query_tagged_rescan_ids(
        self,
        *,
        tag_ids: list[str] | None = None,
        max_existing_tags: int = 0,
        include_reviewed: bool = True,
    ) -> tuple[list[str], int]:
        """查詢可進行 AI 補標／重辨識的「已有標籤靜態圖片」ID 清單，並回傳被 AI免辨識 屏蔽的件數。"""
        clean_tids = [str(t).strip() for t in (tag_ids or []) if str(t).strip() and str(t).strip() != UNTAGGED_ID]
        max_tags = max(0, int(max_existing_tags or 0))
        with self.db.read() as conn:
            # 找出系統格式標（影片/GIF）與 AI免辨識屏蔽標 ID，計數特徵標籤時排除格式標
            all_tag_rows = conn.execute(
                "SELECT id, name, COALESCE(ai_skip_media, 0) AS ai_skip_media FROM tags WHERE id != ?",
                (UNTAGGED_ID,),
            ).fetchall()
            fmt_ids = {
                str(r["id"]) for r in all_tag_rows if str(r["name"] or "").strip().casefold() in AUTO_FORMAT_TAG_NAMES_CF
            }
            skip_ids = {
                str(r["id"])
                for r in all_tag_rows
                if int(r["ai_skip_media"] or 0) == 1 or is_ai_skip_tag_name(str(r["name"] or ""))
            }
            target_tids = [t for t in clean_tids if t not in fmt_ids and t not in skip_ids]

            rev_clause = "" if include_reviewed else " AND m.manual_reviewed_at IS NULL"
            params: list[Any] = []
            if target_tids:
                ph = ",".join("?" for _ in target_tids)
                scope_clause = f"AND EXISTS (SELECT 1 FROM media_tags mt_in WHERE mt_in.media_id = m.id AND mt_in.tag_id IN ({ph}))"
                params.extend(target_tids)
            else:
                scope_clause = "AND EXISTS (SELECT 1 FROM media_tags mt_any WHERE mt_any.media_id = m.id)"

            cand_rows = conn.execute(
                f"""
                SELECT m.id FROM media_items m
                WHERE m.kind = 'image'
                  AND LOWER(m.ext) != '.gif'
                  {rev_clause}
                  {scope_clause}
                ORDER BY m.mtime DESC
                """,
                tuple(params),
            ).fetchall()
            cand_ids = [str(r["id"]) for r in cand_rows]
            if not cand_ids:
                return [], 0

            # 一次查出候選媒體所有標籤關聯，精確過濾屏蔽標籤與特徵數量上限
            cph = ",".join("?" for _ in cand_ids)
            link_rows = conn.execute(
                f"SELECT media_id, tag_id FROM media_tags WHERE media_id IN ({cph})",
                tuple(cand_ids),
            ).fetchall()
            tags_by_mid: dict[str, set[str]] = {}
            for lr in link_rows:
                tags_by_mid.setdefault(str(lr["media_id"]), set()).add(str(lr["tag_id"]))

            eligible: list[str] = []
            excluded_skip = 0
            for mid in cand_ids:
                tset = tags_by_mid.get(mid, set())
                if tset & skip_ids:
                    excluded_skip += 1
                    continue
                feature_tags = tset - fmt_ids
                if not feature_tags:
                    continue
                if max_tags > 0 and len(feature_tags) > max_tags:
                    continue
                eligible.append(mid)
            return eligible, excluded_skip

    def preview_tagged_rescan(
        self,
        *,
        tag_ids: list[str] | None = None,
        max_existing_tags: int = 0,
        include_reviewed: bool = True,
    ) -> dict[str, int]:
        eligible, excluded_skip = self._query_tagged_rescan_ids(
            tag_ids=tag_ids,
            max_existing_tags=max_existing_tags,
            include_reviewed=include_reviewed,
        )
        return {"eligible_count": len(eligible), "excluded_skip_count": excluded_skip}

    def start_tagged_job(
        self,
        *,
        tag_ids: list[str] | None = None,
        max_existing_tags: int = 0,
        include_reviewed: bool = True,
        refresh_caption: bool = False,
    ) -> bool:
        """對既有已打標籤（特別是手動僅單特徵分類）的靜態圖進行 AI 補標辨識，嚴格保留手動標並自動排除 AI免辨識。"""
        def _run() -> None:
            self.media.sync_library(force=False)
            media_ids, excluded_skip = self._query_tagged_rescan_ids(
                tag_ids=tag_ids,
                max_existing_tags=max_existing_tags,
                include_reviewed=include_reviewed,
            )
            if not media_ids:
                msg = "目前條件下沒有可補標辨識的圖片"
                if excluded_skip:
                    msg += f"（已自動略過 {excluded_skip} 張「AI免辨識」）"
                self.runtime.set_state(last_summary=msg)
                return
            self._run_tagging_batch(media_ids, refresh_caption=refresh_caption)

        return self._start_worker("tagged_rescan", _run)

    def start_reclassify_cached_job(self) -> bool:
        """修改完標籤提示詞後，直接復用已有觀察卡高速重分類未人工鎖定的靜態圖片（自動排除 AI免辨識）。"""
        def _run() -> None:
            with self.db.read() as conn:
                rows = conn.execute(
                    f"""
                    SELECT m.id FROM media_items m
                    WHERE m.ai_caption_json IS NOT NULL
                      AND m.manual_reviewed_at IS NULL
                      AND m.kind = 'image'
                      AND LOWER(m.ext) != '.gif'
                      AND {_NOT_AI_SKIPPED_SQL}
                    ORDER BY m.mtime DESC
                    """
                ).fetchall()
            media_ids = [r["id"] for r in rows]
            if not media_ids:
                self.runtime.set_state(last_summary="目前沒有可快速重算的觀察卡，請先執行未分類整理")
                return
            self._run_tagging_batch(media_ids, refresh_caption=False)

        return self._start_worker("reclassify_cached", _run)

    def start_learn_profiles_job(self, tag_ids: list[str] | None = None, force: bool = True) -> bool:
        def _run() -> None:
            with self.db.read() as conn:
                if tag_ids:
                    clean = [t for t in dict.fromkeys(tag_ids) if t and t != UNTAGGED_ID]
                    if not clean:
                        rows = []
                    else:
                        ph = ",".join("?" for _ in clean)
                        rows = conn.execute(
                            f"SELECT id, name FROM tags WHERE id IN ({ph}) AND id != ?",
                            (*clean, UNTAGGED_ID),
                        ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT t.id, t.name FROM tags t
                        WHERE t.id != ?
                          AND COALESCE(t.ai_enabled, 1) = 1
                          AND EXISTS (SELECT 1 FROM media_tags mt WHERE mt.tag_id = t.id)
                        ORDER BY t.updated_at DESC
                        """,
                        (UNTAGGED_ID,),
                    ).fetchall()

            rows = [r for r in rows if str(r["name"] or "").strip().casefold() not in AUTO_FORMAT_TAG_NAMES_CF]
            if not rows:
                self.runtime.set_state(last_summary="找不到需要由 AI 學習特徵的標籤")
                return

            done = 0
            failed = 0
            total = len(rows)
            for idx, r in enumerate(rows, start=1):
                if self.runtime.cancel_event.is_set():
                    raise InterruptedError("使用者已取消")
                self.runtime.set_state(
                    phase="learning_profiles",
                    current=idx,
                    total=total,
                    current_label=f"學習特徵 ({idx}/{total})：{r['name']}",
                )
                try:
                    if self._learn_single_tag_profile(r["id"], force=force):
                        done += 1
                    else:
                        failed += 1
                except InterruptedError:
                    raise
                except Exception as exc:
                    failed += 1
                    logger.warning("標籤特徵卡學習失敗 tag=%s (%s): %s", r["id"], r["name"], exc)
                    self.runtime.set_state(last_error=f"學習特徵「{r['name']}」失敗：{str(exc)[:180]}")
            self.runtime.set_state(
                tagged_count=done,
                error_count=failed,
                last_summary=f"已更新 {done} 個標籤的視覺特徵卡" + (f"（略過 {failed} 個）" if failed else ""),
            )

        return self._start_worker("learn_profiles", _run)

    def _preload_media_b64(self, media_id: str, refresh_caption: bool) -> tuple[str | None, bool] | None:
        rec = self.media.get_media_record(media_id)
        if not rec:
            return None
        if self.two_stage_enabled and not refresh_caption and rec.get("ai_caption_json"):
            return None  # 已有觀察卡快取，免解圖
        return prepare_media_image_b64(
            rec["abs_path"],
            rec["kind"],
            duration=rec.get("duration"),
            max_side=VLM_CLASSIFY_MAX_SIDE,
        )

    def _run_tagging_batch(self, media_ids: list[str], refresh_caption: bool = False) -> None:
        # 徹底廢除背景偷跑自動學 ai_profile，杜絕錯標正回饋污染！
        catalog = self._load_tag_catalog()
        if not catalog:
            self.runtime.set_state(last_summary="請先啟用或建立至少一個可分類標籤（並建議填寫規則）")
            return

        total = len(media_ids)
        tagged = 0
        no_match = 0
        skipped = 0
        errors = 0
        consecutive_errors = 0

        # 單項 CPU 背景預載器：GPU 推理第 N 張時同步預解第 N+1 張縮圖/影格
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="para-ai-prep") as prep_pool:
            next_future: Future[tuple[str | None, bool] | None] | None = (
                prep_pool.submit(self._preload_media_b64, media_ids[0], refresh_caption) if media_ids else None
            )
            for idx, mid in enumerate(media_ids, start=1):
                if self.runtime.cancel_event.is_set():
                    raise InterruptedError("使用者已取消")

                preloaded: tuple[str | None, bool] | None = None
                if next_future is not None:
                    try:
                        preloaded = next_future.result(timeout=30.0)
                    except Exception:
                        preloaded = None

                if idx < total:
                    next_future = prep_pool.submit(self._preload_media_b64, media_ids[idx], refresh_caption)
                else:
                    next_future = None

                self.runtime.set_state(
                    phase="tagging",
                    current=idx,
                    total=total,
                    tagged_count=tagged,
                    no_match_count=no_match,
                    error_count=errors,
                    current_label=f"辨識貼標中 ({idx}/{total})",
                )
                try:
                    res = self._classify_single_media(
                        mid,
                        catalog,
                        keep_alive="5m",
                        refresh_caption=refresh_caption,
                        preloaded_img=preloaded,
                    )
                    st = res.get("status")
                    if st == "tagged":
                        tagged += 1
                        consecutive_errors = 0
                    elif st == "no_match":
                        no_match += 1
                        consecutive_errors = 0
                    elif st == "skipped":
                        skipped += 1
                        consecutive_errors = 0
                    else:
                        errors += 1
                except InterruptedError:
                    raise
                except Exception as exc:
                    errors += 1
                    consecutive_errors += 1
                    self.runtime.set_state(last_error=str(exc)[:260])
                    if consecutive_errors >= 3 or "not found" in str(exc).lower():
                        raise RuntimeError(f"模型呼叫連續失敗：{str(exc)[:200]}") from exc
                    with self.db.session() as conn:
                        conn.execute(
                            "UPDATE media_items SET ai_scanned_at = ?, ai_last_status = 'error' WHERE id = ?",
                            (time.time(), mid),
                        )
                self.runtime.set_state(tagged_count=tagged, no_match_count=no_match, error_count=errors)

        summary = f"完成 {total} 項：成功貼標 {tagged} 項"
        if no_match:
            summary += f"，無符合標籤 {no_match} 項"
        if skipped:
            summary += f"，略過免辨識 {skipped} 項"
        if errors:
            summary += f"，失敗 {errors} 項"
        self.runtime.set_state(last_summary=summary)

    async def tag_single_item_now(self, media_id: str, refresh_caption: bool = False) -> dict[str, Any]:
        with self.runtime.lock:
            if self.runtime.state["running"]:
                raise RuntimeError("目前已有 AI 整理作業正在執行，請稍候完成或停止後再試")
            self.runtime.cancel_event.clear()
            self.runtime.state.update(
                {
                    "running": True,
                    "phase": "tagging",
                    "job_kind": "single_item",
                    "current": 1,
                    "total": 1,
                    "current_label": "單項 AI 辨識中…",
                    "last_error": None,
                    "last_started_at": time.time(),
                }
            )

        def _exec() -> dict[str, Any]:
            try:
                if self._is_media_ai_skipped(media_id):
                    res: dict[str, Any] = {
                        "status": "skipped",
                        "skipped_reason": "ai_skip_tag",
                        "matched_tag_ids": [],
                        "matched_tag_names": [],
                    }
                else:
                    self.runtime.ensure_ready()
                    catalog = self._load_tag_catalog()
                    if not catalog:
                        raise ValueError("尚未建立或啟用任何可分類標籤")
                    res = self._classify_single_media(
                        media_id,
                        catalog,
                        keep_alive="90s",
                        refresh_caption=refresh_caption,
                    )
                with self.db.read() as conn:
                    mt_rows = conn.execute(
                        "SELECT tag_id, source, confidence, evidence FROM media_tags WHERE media_id = ? ORDER BY created_at ASC",
                        (media_id,),
                    ).fetchall()
                res["tag_ids"] = [r["tag_id"] for r in mt_rows]
                res["tag_details"] = [
                    {
                        "tag_id": r["tag_id"],
                        "source": r["source"] or "manual",
                        "confidence": r["confidence"],
                        "evidence": r["evidence"] or "",
                    }
                    for r in mt_rows
                ]
                return res
            finally:
                self.runtime.set_state(
                    running=False,
                    phase="idle",
                    current_label="",
                    last_finished_at=time.time(),
                )

        return await asyncio.to_thread(_exec)
