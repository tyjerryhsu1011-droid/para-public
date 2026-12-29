from __future__ import annotations

import json
import time
from typing import Any, Callable

from app.config import ConfigManager
from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import AUTO_FORMAT_TAG_NAMES_CF, is_ai_skip_tag_name
from app.infra.media_codec import VLM_CLASSIFY_MAX_SIDE, prepare_media_image_b64
from app.media import MediaService
from app.services.ai_prompts import (
    build_observation_schema,
    format_tag_rule_line,
    resolve_prompt,
)
from app.services.ai_runtime import OllamaRuntime
from app.services.wd_rules_core import is_active_wd_rule, normalize_wd_rule
from app.services.wd_tagger import WDTaggerService, format_wd_hint_block

STAGE2_BATCH_SIZE = 12


def is_media_ai_skipped(db: Database, media_id: str) -> bool:
    with db.read() as conn:
        rows = conn.execute(
            """
            SELECT t.name, COALESCE(t.ai_skip_media, 0) AS ai_skip_media
            FROM media_tags mt
            JOIN tags t ON t.id = mt.tag_id
            WHERE mt.media_id = ?
            """,
            (media_id,),
        ).fetchall()
    for r in rows:
        if int(r["ai_skip_media"] or 0) == 1 or is_ai_skip_tag_name(str(r["name"] or "")):
            return True
    return False


def load_tag_catalog(db: Database, *, only_ruled: bool = False) -> list[dict[str, Any]]:
    with db.read() as conn:
        rows = conn.execute(
            """
            SELECT id, name,
                   COALESCE(ai_enabled, 1) AS ai_enabled,
                   COALESCE(ai_skip_media, 0) AS ai_skip_media,
                   COALESCE(ai_prompt, '') AS ai_prompt,
                   COALESCE(ai_rule_include, '') AS ai_rule_include,
                   COALESCE(ai_rule_exclude, '') AS ai_rule_exclude,
                   COALESCE(ai_rule_notes, '') AS ai_rule_notes,
                   COALESCE(ai_group, '') AS ai_group,
                   COALESCE(ai_mutually_exclusive, 0) AS ai_mutually_exclusive,
                   COALESCE(ai_profile, '') AS ai_profile,
                   COALESCE(ai_wd_anchor_json, '{}') AS ai_wd_anchor_json,
                   COALESCE(wd_rule_json, '{}') AS wd_rule_json
            FROM tags
            WHERE id != ?
            ORDER BY COALESCE(ai_group, '') COLLATE NOCASE ASC, name COLLATE NOCASE ASC
            """,
            (UNTAGGED_ID,),
        ).fetchall()

    catalog: list[dict[str, Any]] = []
    for r in rows:
        name = str(r["name"] or "").strip()
        if not name or name.casefold() in AUTO_FORMAT_TAG_NAMES_CF:
            continue
        if int(r["ai_skip_media"] or 0) == 1 or is_ai_skip_tag_name(name):
            continue
        if not int(r["ai_enabled"] or 0):
            continue
        d = dict(r)
        try:
            anc_obj = json.loads(d.get("ai_wd_anchor_json") or "{}")
            d["ai_wd_anchor"] = anc_obj if isinstance(anc_obj, dict) else {}
        except Exception:
            d["ai_wd_anchor"] = {}
        try:
            wdr_obj = json.loads(d.get("wd_rule_json") or "{}")
            d["wd_rule"] = normalize_wd_rule(wdr_obj)
        except Exception:
            d["wd_rule"] = normalize_wd_rule({})
        _, has_text_rule = format_tag_rule_line(d)
        has_rule = has_text_rule or is_active_wd_rule(d["wd_rule"])
        d["_has_rule"] = has_rule
        if only_ruled and not has_rule:
            continue
        catalog.append(d)
    return catalog


def chunk_catalog(catalog: list[dict[str, Any]], batch_size: int = STAGE2_BATCH_SIZE) -> list[list[dict[str, Any]]]:
    # 同分組標籤聚類於同一批，避免互斥判斷被切斷
    grouped: dict[str, list[dict[str, Any]]] = {}
    ungrouped: list[dict[str, Any]] = []
    for t in catalog:
        g = str(t.get("ai_group") or "").strip()
        if g:
            grouped.setdefault(g, []).append(t)
        else:
            ungrouped.append(t)

    chunks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for items in grouped.values():
        if len(items) > batch_size:
            if cur:
                chunks.append(cur)
                cur = []
            for i in range(0, len(items), batch_size):
                chunks.append(items[i : i + batch_size])
        elif len(cur) + len(items) > batch_size:
            chunks.append(cur)
            cur = list(items)
        else:
            cur.extend(items)
    for item in ungrouped:
        if len(cur) >= batch_size:
            chunks.append(cur)
            cur = []
        cur.append(item)
    if cur:
        chunks.append(cur)
    return chunks


def persist_observation(
    db: Database,
    media_id: str,
    obs: dict[str, Any],
    model_name: str,
    now: float | None = None,
) -> None:
    ts = time.time() if now is None else now
    with db.session() as conn:
        conn.execute(
            """
            UPDATE media_items
            SET ai_caption_json = ?, ai_caption_at = ?, ai_caption_model = ?
            WHERE id = ?
            """,
            (json.dumps(obs, ensure_ascii=False), ts, model_name, media_id),
        )


class AIObservationService:
    """Stage 1 視覺觀察卡建立／快取與標籤目錄分批服務。"""

    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        media: MediaService,
        runtime: OllamaRuntime,
        *,
        wd_tagger: WDTaggerService | None = None,
        chat_json_fn: Callable[..., tuple[dict[str, Any] | None, str]],
    ) -> None:
        self.config = config
        self.db = db
        self.media = media
        self.runtime = runtime
        self.wd_tagger = wd_tagger
        self._chat_json_fn = chat_json_fn

    def is_media_ai_skipped(self, media_id: str) -> bool:
        return is_media_ai_skipped(self.db, media_id)

    def load_tag_catalog(self, *, only_ruled: bool = False) -> list[dict[str, Any]]:
        return load_tag_catalog(self.db, only_ruled=only_ruled)

    def chunk_catalog(self, catalog: list[dict[str, Any]], batch_size: int = STAGE2_BATCH_SIZE) -> list[list[dict[str, Any]]]:
        return chunk_catalog(catalog, batch_size=batch_size)

    def persist_observation(self, media_id: str, obs: dict[str, Any], now: float | None = None) -> None:
        persist_observation(self.db, media_id, obs, self.runtime.model_name, now=now)

    def get_or_load_observation(
        self,
        media_id: str,
        *,
        keep_alive: str = "4m",
        refresh_caption: bool = False,
        preloaded_img: tuple[str | None, bool] | None = None,
        persist: bool = True,
    ) -> tuple[dict[str, Any] | None, bool]:
        rec = self.media.get_media_record(media_id)
        if not rec:
            return None, False

        if not refresh_caption and rec.get("ai_caption_json"):
            try:
                cached = json.loads(rec["ai_caption_json"])
                if isinstance(cached, dict) and cached.get("summary_zh"):
                    return cached, False
            except Exception:
                pass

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
            return None, False

        wd_res = (
            self.wd_tagger.analyze_path(rec["abs_path"], rec["kind"])
            if self.wd_tagger is not None
            else None
        )
        wd_hint = format_wd_hint_block(wd_res)
        wd_prefix = (
            f"\n\n{wd_hint}\n（以上為二次元／NSFW 專業標註器提供的輔助參考，請對照實際圖片確認、修正並補充細節。）"
            if wd_hint
            else ""
        )

        media_hint = (
            "這是影片或動圖的關鍵影格拼圖，請綜合所有影格記錄最明顯的畫面事實。"
            if is_grid
            else "這是一張單獨圖片。"
        )
        payload = {
            "model": self.runtime.model_name,
            "stream": False,
            "think": False,
            "format": build_observation_schema(),
            "keep_alive": keep_alive,
            # 統一 num_ctx=3072，防止 Ollama 切換任務時反覆重載大模型
            "options": {"temperature": 0.1, "num_ctx": 3072, "num_predict": 1024},
            "messages": [
                {"role": "system", "content": resolve_prompt(self.config, "observe")},
                {
                    "role": "user",
                    "content": (
                        f"{media_hint}請嚴格依照系統指引填寫這張畫面的視覺觀察卡 JSON"
                        f"（角色與特徵、表情神態、服裝裸露、身體外觀與部位狀態、姿勢動作、英文特徵詞與摘要）。{wd_prefix}"
                    ),
                    "images": [img_b64],
                },
            ],
        }
        parsed, _raw_obs = self._chat_json_fn(payload, non_empty_keys=("summary_zh",))
        if not isinstance(parsed, dict):
            return None, False

        if isinstance(wd_res, dict):
            parsed["wd_rating"] = wd_res.get("rating", "")
            parsed["wd_characters"] = wd_res.get("characters", [])
            parsed["wd_tags"] = wd_res.get("general_tags", [])
            orig_en = parsed.get("tags_en") if isinstance(parsed.get("tags_en"), list) else []
            merged_en: list[str] = []
            seen_en: set[str] = set()
            for item in [*orig_en, *(wd_res.get("general_tags") or [])]:
                s = str(item or "").strip()
                if s and s.casefold() not in seen_en:
                    seen_en.add(s.casefold())
                    merged_en.append(s)
            parsed["tags_en"] = merged_en[:40]

        if persist:
            self.persist_observation(media_id, parsed)
            return parsed, False
        return parsed, True
