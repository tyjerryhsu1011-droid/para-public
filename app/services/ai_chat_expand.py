from __future__ import annotations

from contextlib import contextmanager
import json
import re
import threading
import time
from typing import Any, Iterator

import httpx

from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import AUTO_FORMAT_TAG_NAMES_CF, is_ai_skip_tag_name
from app.infra.media_codec import (
    VLM_DETAIL_MAX_SIDE,
    crop_focus_region_pil,
    prepare_focus_crop_b64,
    prepare_media_image_b64,
    prepare_uploaded_image_b64,
)
from app.media import MediaService
from app.services.ai_classifier import AIClassifierService
from app.services.ai_game_engine import (
    TaggedStreamParser,
    apply_state_patch,
    normalize_engine_config,
    normalize_engine_state,
    render_prompt_with_engine,
)
from app.services.ai_prompts import (
    SYSTEM_CHAT_PROMPT,
    build_expand_messages,
    build_few_shot_messages,
    build_polish_deai_user_prompt,
    build_story_alchemy_turn,
    format_injected_tag_features,
    format_tag_rule_line,
    resolve_prompt,
)
from app.services.ai_runtime import OllamaRuntime, RepetitionLoopGuard, apply_anti_repeat_options
from app.services.wd_tagger import WDTaggerService, format_wd_hint_block

VALID_EXPAND_MODES = {"story_expand", "detail_zh", "prompt_pack"}


def _supports_think_param(model_name: str) -> bool:
    low = (model_name or "").lower()
    return any(k in low for k in ("qwen3", "qwen4", "deepseek-r1", "gemma-4", "gemma4"))


def _describe_focus_region(fx: float, fy: float) -> str:
    x = max(0.0, min(100.0, float(fx)))
    y = max(0.0, min(100.0, float(fy)))
    horiz = "左側" if x < 35 else ("右側" if x > 65 else "中央")
    vert = "上方" if y < 35 else ("下方" if y > 65 else "中段")
    pos = "正中央" if (horiz == "中央" and vert == "中段") else f"{vert}{horiz}"
    return f"焦點座標：畫面{pos}（橫向 {round(x)}%、縱向 {round(y)}%）。"


class AIChatAndExpandService:
    """無審查視覺對話與『看圖＋關鍵字』純文字一鍵擴寫服務（共用 GPU 鎖，預設零落盤）。"""

    def __init__(
        self,
        db: Database,
        media: MediaService,
        runtime: OllamaRuntime,
        classifier: AIClassifierService,
        wd_tagger: WDTaggerService | None = None,
    ) -> None:
        self.db = db
        self.media = media
        self.runtime = runtime
        self.classifier = classifier
        self.wd_tagger = wd_tagger

    def _resolve_writer_model(self, model_override: str | None = None) -> tuple[str, bool]:
        """解析目前應使用的文字寫手模型，並回傳 (active_model, text_only_writer)。"""
        cand = (model_override or "").strip()
        if cand and (cand == self.runtime.model_name or self.runtime.is_model_installed(cand)):
            active = cand
        else:
            exp = self.runtime.expand_model_name
            if exp and exp != self.runtime.model_name and self.runtime.is_model_installed(exp):
                active = exp
            else:
                active = self.runtime.model_name
        is_text_only = (active != self.runtime.model_name) and not self.runtime.is_vision_model(active)
        return active, is_text_only

    def _load_tags_by_ids(self, tag_ids: list[str]) -> list[dict[str, Any]]:
        clean_ids: list[str] = []
        seen: set[str] = set()
        for tid in tag_ids or []:
            s = str(tid or "").strip()
            if s and s != UNTAGGED_ID and s not in seen:
                seen.add(s)
                clean_ids.append(s)
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        with self.db.read() as conn:
            rows = conn.execute(
                f"""
                SELECT id, name, ai_prompt, ai_rule_include, ai_rule_exclude, ai_rule_notes, ai_skip_media
                FROM tags
                WHERE id IN ({placeholders})
                """,
                clean_ids,
            ).fetchall()
        by_id = {str(r["id"]): dict(r) for r in rows}
        return [by_id[tid] for tid in clean_ids if tid in by_id]

    def _load_media_tags_for_writing(self, media_id: str) -> list[dict[str, Any]]:
        """讀取單張媒體已貼的內容標籤與規則（自動排除影片／GIF 格式標與 AI免辨識）。"""
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT t.id, t.name, t.ai_prompt, t.ai_rule_include, t.ai_rule_exclude,
                       t.ai_rule_notes, t.ai_skip_media, mt.source
                FROM media_tags mt
                JOIN tags t ON t.id = mt.tag_id
                WHERE mt.media_id = ? AND t.id != ?
                ORDER BY (CASE WHEN mt.source = 'manual' THEN 0 ELSE 1 END) ASC, t.sort_order ASC, t.name ASC
                """,
                (media_id, UNTAGGED_ID),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            name = str(r["name"] or "").strip()
            if not name or name.casefold() in AUTO_FORMAT_TAG_NAMES_CF:
                continue
            if int(r["ai_skip_media"] or 0) == 1 or is_ai_skip_tag_name(name):
                continue
            out.append(dict(r))
        return out

    @staticmethod
    def _format_obs_summary(obs: dict[str, Any] | None) -> str:
        if not isinstance(obs, dict) or not obs.get("summary_zh"):
            return ""
        lines = ["【參考畫面視覺摘要】"]
        if obs.get("subjects"):
            lines.append(f"- 角色：{obs.get('subjects')}")
        if obs.get("expression"):
            lines.append(f"- 表情神態：{obs.get('expression')}")
        if obs.get("clothing"):
            lines.append(f"- 服裝與裸露：{obs.get('clothing')}")
        if obs.get("body_state"):
            lines.append(f"- 身體與部位狀態：{obs.get('body_state')}")
        if obs.get("pose_action"):
            lines.append(f"- 姿勢與動作：{obs.get('pose_action')}")
        lines.append(f"- 整體描述：{obs.get('summary_zh', '')}")
        return "\n".join(lines)

    @contextmanager
    def _acquire_stream_job(
        self,
        *,
        phase: str,
        job_kind: str,
        label: str,
        busy_message: str,
    ) -> Iterator[None]:
        with self.runtime.lock:
            if self.runtime.state["running"]:
                raise RuntimeError(busy_message)
            self.runtime.cancel_event.clear()
            self.runtime.state.update(
                {
                    "running": True,
                    "phase": phase,
                    "job_kind": job_kind,
                    "current": 0,
                    "total": 0,
                    "current_label": label,
                    "last_error": None,
                    "last_started_at": time.time(),
                }
            )
        try:
            yield
        finally:
            self.runtime.set_state(
                running=False,
                phase="idle",
                current_label="",
                last_finished_at=time.time(),
            )

    def _build_chat_system_prompt(self, include_tags: bool, custom_prompt: str | None = None) -> str:
        if custom_prompt is not None:
            base = str(custom_prompt).replace("\r\n", "\n").strip()[:4000]
        else:
            base = resolve_prompt(self.classifier.config, "chat")

        if not include_tags:
            return base
        catalog = self.classifier.load_tag_catalog()
        if not catalog:
            return base
        lines: list[str] = []
        for t in catalog[:60]:
            line, _ = format_tag_rule_line(t)
            lines.append(line[:200])
        tag_block = "【使用者目前在 Para 中建立的標籤清單（可供參考對照或協助撰寫規則）】\n" + "\n".join(lines)
        return f"{base}\n\n{tag_block}" if base else tag_block

    def _stream_ollama(
        self,
        payload: dict[str, Any],
        stop_event: threading.Event | None,
        *,
        status_text: str = "模型看圖構思中…",
    ) -> Iterator[dict[str, Any]]:
        if self.runtime.chat_fn is None and not str(payload.get("model") or "").strip():
            raise RuntimeError("尚未設定 AI 模型，請先安裝 Ollama 並於「AI 中心」選擇模型")
        for attempt in range(2):
            cur_payload = apply_anti_repeat_options(payload, strong=(attempt > 0))
            guard = RepetitionLoopGuard()

            if self.runtime.chat_fn is not None:
                resp = self.runtime.chat_fn(cur_payload)
                text = str((resp.get("message") or {}).get("content") or "")
                if text and guard.feed(text):
                    clean = guard.clean_text()
                    if attempt == 0 and len(clean) < 24:
                        yield {"type": "status", "text": "偵測到開頭復讀，自動加強抑制並重寫中…"}
                        continue
                    if clean:
                        yield {"type": "replace", "text": clean, "notice": "偵測到模型連續復讀，已自動煞車並修剪尾段"}
                    yield {"type": "done"}
                    return
                if text:
                    yield {"type": "delta", "text": text}
                yield {"type": "done"}
                return

            if attempt == 0:
                if not self.runtime.is_reachable_fast():
                    yield {"type": "status", "text": "正在載入本機模型（大模型首次約 15–50 秒，可安全退出背景續跑）…"}
                self.runtime.ensure_ready()
                yield {"type": "status", "text": status_text}
            else:
                yield {"type": "replace", "text": ""}
                yield {"type": "status", "text": "偵測到開頭復讀，自動加強抑制並重寫中…"}

            aborted_loop = False
            with httpx.Client(timeout=httpx.Timeout(360.0, connect=10.0)) as client:
                with client.stream("POST", f"{self.runtime.ollama_url}/api/chat", json=cur_payload) as resp:
                    if resp.status_code != 200:
                        body = resp.read().decode("utf-8", errors="replace")[:300]
                        raise RuntimeError(f"Ollama 回應錯誤 ({resp.status_code})：{body}")
                    for line in resp.iter_lines():
                        if stop_event and stop_event.is_set():
                            return
                        if self.runtime.cancel_event.is_set():
                            return
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if obj.get("error"):
                            raise RuntimeError(str(obj["error"])[:260])
                        chunk = str((obj.get("message") or {}).get("content") or "")
                        if chunk:
                            if guard.feed(chunk):
                                aborted_loop = True
                                break
                            yield {"type": "delta", "text": chunk}
                        if obj.get("done"):
                            break

            if aborted_loop:
                clean = guard.clean_text()
                if attempt == 0 and len(clean) < 24 and not (stop_event and stop_event.is_set()):
                    continue
                yield {"type": "replace", "text": clean, "notice": "偵測到模型連續復讀，已自動煞車並修剪尾段"}
            yield {"type": "done"}
            return

    def stream_chat(
        self,
        messages: list[dict[str, Any]],
        media_id: str | None = None,
        image_base64: str | None = None,
        include_tags: bool = False,
        include_wd_hints: bool = True,
        system_prompt: str | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[dict[str, Any]]:
        clean_msgs: list[dict[str, Any]] = []
        for m in (messages or [])[-16:]:
            role = str(m.get("role") or "").strip().lower()
            if role not in ("user", "assistant"):
                continue
            content = str(m.get("content") or "").replace("\r\n", "\n").strip()[:3000]
            if not content and role == "assistant":
                continue
            clean_msgs.append({"role": role, "content": content})

        attached_b64: str | None = None
        is_grid = False
        wd_res: dict[str, Any] | None = None
        if media_id:
            rec = self.media.get_media_record(media_id)
            if not rec:
                raise ValueError("找不到指定的圖庫項目")
            attached_b64, is_grid = prepare_media_image_b64(
                rec["abs_path"],
                rec["kind"],
                duration=rec.get("duration"),
                max_side=VLM_DETAIL_MAX_SIDE,
            )
            if not attached_b64:
                raise ValueError("無法讀取該圖影的畫面")
            if include_wd_hints and self.wd_tagger is not None:
                wd_res = self.wd_tagger.analyze_path(rec["abs_path"], rec["kind"])
        elif image_base64:
            attached_b64 = prepare_uploaded_image_b64(image_base64, max_side=VLM_DETAIL_MAX_SIDE)
            if include_wd_hints and attached_b64 and self.wd_tagger is not None:
                wd_res = self.wd_tagger.analyze_base64(attached_b64)

        if not clean_msgs or clean_msgs[-1]["role"] != "user":
            if attached_b64:
                clean_msgs.append({"role": "user", "content": "請依附圖輸出畫面觀察與對應關鍵詞。"})
            else:
                raise ValueError("請輸入想詢問的內容")
        elif not clean_msgs[-1]["content"]:
            if attached_b64:
                clean_msgs[-1]["content"] = "請依附圖輸出畫面觀察與對應關鍵詞。"
            else:
                raise ValueError("請輸入想詢問的內容")

        if attached_b64:
            prefix_parts: list[str] = []
            if is_grid:
                prefix_parts.append("（附圖為影片／動圖的關鍵影格拼圖）")
            wd_hint = format_wd_hint_block(wd_res)
            if wd_hint:
                prefix_parts.append(
                    f"{wd_hint}\n（以上為標註器參考詞，請對照實際附圖使用。）"
                )
            if prefix_parts:
                clean_msgs[-1]["content"] = "\n".join(prefix_parts) + "\n\n" + clean_msgs[-1]["content"]
            clean_msgs[-1]["images"] = [attached_b64]

        with self._acquire_stream_job(
            phase="chatting",
            job_kind="chat",
            label="AI 視覺對話回覆中…",
            busy_message="目前已有 AI 作業執行中，請稍候完成或先停止後再對話",
        ):
            final_sys = self._build_chat_system_prompt(
                include_tags=include_tags,
                custom_prompt=system_prompt,
            )
            full_messages: list[dict[str, Any]] = []
            if final_sys:
                full_messages.append({"role": "system", "content": final_sys})
            full_messages.extend(clean_msgs)
            payload: dict[str, Any] = {
                "model": self.runtime.model_name,
                "stream": True,
                "keep_alive": "2m",
                "options": {"temperature": 0.45, "num_ctx": 4096, "num_predict": 1600},
                "messages": full_messages,
            }
            if _supports_think_param(self.runtime.model_name):
                payload["think"] = False
            yield from self._stream_ollama(payload, stop_event)

    def stream_expand_media(
        self,
        media_id: str,
        *,
        mode: str = "story_expand",
        keywords: str = "",
        length: str = "medium",
        prev_text: str = "",
        focus_x: float | None = None,
        focus_y: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[dict[str, Any]]:
        """看圖＋關鍵字＋手動視覺焦點即時串流純文字擴寫（支援 WD-Eva02 特徵小抄與專精純文字寫手接力）。"""
        safe_mode = mode if mode in VALID_EXPAND_MODES else "story_expand"
        rec = self.media.get_media_record(media_id)
        if not rec:
            raise ValueError("找不到指定的圖庫項目")

        has_focus = focus_x is not None and focus_y is not None
        focus_hint_parts: list[str] = []
        focus_crop_b64: str | None = None
        if has_focus:
            focus_hint_parts.append(_describe_focus_region(float(focus_x), float(focus_y)))
            if rec["kind"] == "image":
                crop_im = crop_focus_region_pil(rec["abs_path"], float(focus_x), float(focus_y))
                if crop_im is not None:
                    if self.wd_tagger is not None and self.wd_tagger.is_ready():
                        crop_wd = self.wd_tagger.analyze_pil(crop_im, max_tags=18)
                        if isinstance(crop_wd, dict) and crop_wd.get("general_tags"):
                            focus_hint_parts.append(
                                f"該焦點局部放大細節標籤：{', '.join(crop_wd['general_tags'][:16])}"
                            )
                    focus_crop_b64 = prepare_focus_crop_b64(rec["abs_path"], float(focus_x), float(focus_y))
        focus_hint = "\n".join(focus_hint_parts)

        active_model, text_only_writer = self._resolve_writer_model()
        media_tags = self._load_media_tags_for_writing(media_id)
        media_tags_block = format_injected_tag_features(
            media_tags,
            heading="【本圖已確認標籤特徵】",
        )

        # 1. 讀取既有觀察卡快取（零成本）並先跑 0.2s WD-Eva02 專業標註小抄
        cached_obs: dict[str, Any] | None = None
        if rec.get("ai_caption_json"):
            try:
                obj = json.loads(rec["ai_caption_json"])
                if isinstance(obj, dict) and obj.get("summary_zh"):
                    cached_obs = obj
            except Exception:
                cached_obs = None

        wd_res = (
            self.wd_tagger.analyze_path(rec["abs_path"], rec["kind"], max_tags=40)
            if self.wd_tagger is not None
            else None
        )
        wd_hint = format_wd_hint_block(wd_res, max_tags=36)

        img_b64: str | None = None
        is_grid = False
        if not text_only_writer:
            img_b64, is_grid = prepare_media_image_b64(
                rec["abs_path"],
                rec["kind"],
                duration=rec.get("duration"),
                max_side=VLM_DETAIL_MAX_SIDE,
            )
            if not img_b64:
                raise ValueError("無法讀取該圖影的畫面")

        with self._acquire_stream_job(
            phase="expanding",
            job_kind="expand",
            label="AI 文字擴寫中…",
            busy_message="目前已有 AI 作業執行中，請稍候完成或先停止後再擴寫",
        ):
            # 純文字專精寫手模式下：若既無 WD 小抄（例如影片／關掉 WD）也無觀察卡快取，先請視覺模型看圖建立一次觀察卡
            if text_only_writer and not wd_hint and not cached_obs:
                yield {"type": "status", "text": "先由視覺模型擷取畫面細節（完成後快取供重複秒寫）…"}
                self.runtime.ensure_ready()
                cached_obs = self.classifier.get_or_create_observation(media_id, keep_alive="30s")
                if not cached_obs:
                    raise ValueError("無法擷取這項媒體的畫面細節，請確認視覺模型正常或改回視覺直寫")

            expand_key_map = {
                "story_expand": "expand_story",
                "detail_zh": "expand_detail",
                "prompt_pack": "expand_prompt_pack",
            }
            custom_exp_sys = resolve_prompt(self.classifier.config, expand_key_map.get(safe_mode, "expand_story"))

            sys_prompt, user_prompt, temp = build_expand_messages(
                mode=safe_mode,
                keywords=keywords,
                length=length,
                prev_text=prev_text,
                is_grid=is_grid,
                wd_hint_block=wd_hint,
                obs=cached_obs,
                media_tags_block=media_tags_block,
                text_only_writer=text_only_writer,
                custom_system_prompt=custom_exp_sys,
                focus_hint=focus_hint,
            )

            user_msg: dict[str, Any] = {"role": "user", "content": user_prompt}
            if not text_only_writer and img_b64:
                imgs = [img_b64]
                if focus_crop_b64:
                    imgs.append(focus_crop_b64)
                    user_msg["content"] = (
                        "（第一張為全圖，第二張為使用者點選的局部焦點放大特寫）\n" + user_msg["content"]
                    )
                user_msg["images"] = imgs

            few_shot_msgs = (
                build_few_shot_messages(resolve_prompt(self.classifier.config, "writing_few_shot"))
                if safe_mode == "story_expand"
                else []
            )
            full_messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
            if few_shot_msgs:
                full_messages.extend(few_shot_msgs)
            full_messages.append(user_msg)

            len_cap_map = {"short": 650, "medium": 1250, "long": 1900}
            has_rich_ctx = bool(few_shot_msgs or media_tags_block)
            opts: dict[str, Any] = {
                "temperature": temp,
                "num_ctx": 5120 if has_rich_ctx else (4096 if text_only_writer else 3072),
                "num_predict": len_cap_map.get(str(length or "medium").lower(), 1250),
            }
            if safe_mode == "story_expand":
                # 開啟高溫 + Min-P + 放寬 Top-P 減少 AI 罐頭語氣
                opts["min_p"] = 0.06
                opts["top_p"] = 1.0
                opts["repeat_penalty"] = 1.12
                opts["presence_penalty"] = 0.30
                opts["repeat_last_n"] = 160
            elif text_only_writer:
                opts["repeat_penalty"] = 1.12
                opts["min_p"] = 0.05

            payload = {
                "model": active_model,
                "stream": True,
                "keep_alive": "2m",
                "options": opts,
                "messages": full_messages,
            }
            if _supports_think_param(active_model):
                payload["think"] = False

            short_writer = active_model.split("/")[-1]
            st_msg = (
                f"專精寫手（{short_writer}）依據標籤與畫面細節撰寫中…"
                if text_only_writer
                else "視覺模型看圖撰寫中…"
            )
            yield from self._stream_ollama(payload, stop_event, status_text=st_msg)

    def stream_story_alchemy(
        self,
        *,
        messages: list[dict[str, Any]],
        tag_ids: list[str] | None = None,
        length: str = "medium",
        media_id: str | None = None,
        image_base64: str | None = None,
        include_wd_hints: bool = True,
        system_prompt: str | None = None,
        model_override: str | None = None,
        engine: dict[str, Any] | None = None,
        engine_state: dict[str, Any] | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[dict[str, Any]]:
        """詞條注入劇情煉丹：支援選配互動狀態黑板引擎、人工定稿標籤規則、Few-Shot 範文多輪串流生成。"""
        active_model, text_only_writer = self._resolve_writer_model(model_override)
        selected_tags = self._load_tags_by_ids(tag_ids or [])
        injected_tags_block = format_injected_tag_features(selected_tags)
        engine_cfg = normalize_engine_config(engine)
        engine_active = bool(engine_cfg and engine_cfg.get("enabled"))
        cur_engine_state = normalize_engine_state(engine_cfg, engine_state) if (engine_active and engine_cfg) else None

        clean_msgs: list[dict[str, Any]] = []
        for m in (messages or [])[-16:]:
            role = str(m.get("role") or "").strip().lower()
            if role not in ("user", "assistant"):
                continue
            content = str(m.get("content") or "").replace("\r\n", "\n").strip()[:3500]
            if not content and role == "assistant":
                continue
            clean_msgs.append({"role": role, "content": content})

        if not selected_tags and not clean_msgs and not media_id and not image_base64:
            raise ValueError("請至少選擇 1 個特徵詞條，或輸入想生成的方向")

        attached_b64: str | None = None
        is_grid = False
        wd_hint = ""
        cached_obs: dict[str, Any] | None = None
        ref_media_tags_block = ""

        if media_id:
            rec = self.media.get_media_record(media_id)
            if not rec:
                raise ValueError("找不到指定的圖庫參考圖片")
            if rec.get("ai_caption_json"):
                try:
                    obj = json.loads(rec["ai_caption_json"])
                    if isinstance(obj, dict) and obj.get("summary_zh"):
                        cached_obs = obj
                except Exception:
                    cached_obs = None
            if include_wd_hints and self.wd_tagger is not None:
                wd_res = self.wd_tagger.analyze_path(rec["abs_path"], rec["kind"], max_tags=32)
                wd_hint = format_wd_hint_block(wd_res, max_tags=28)
            # 若圖庫圖片本身已貼有未在此次勾選的標籤，也補充為參考特徵
            picked_ids = {t["id"] for t in selected_tags}
            extra_mtags = [t for t in self._load_media_tags_for_writing(media_id) if t["id"] not in picked_ids]
            if extra_mtags:
                ref_media_tags_block = format_injected_tag_features(
                    extra_mtags,
                    heading="【附圖本身既有標籤參考】",
                )
            if not text_only_writer:
                attached_b64, is_grid = prepare_media_image_b64(
                    rec["abs_path"],
                    rec["kind"],
                    duration=rec.get("duration"),
                    max_side=VLM_DETAIL_MAX_SIDE,
                )
        elif image_base64:
            b64 = prepare_uploaded_image_b64(image_base64, max_side=VLM_DETAIL_MAX_SIDE)
            if b64:
                if include_wd_hints and self.wd_tagger is not None:
                    wd_res = self.wd_tagger.analyze_base64(b64)
                    wd_hint = format_wd_hint_block(wd_res, max_tags=28)
                if not text_only_writer:
                    attached_b64 = b64

        with self._acquire_stream_job(
            phase="alchemy",
            job_kind="story_alchemy",
            label="劇情煉丹生成中…",
            busy_message="目前已有 AI 作業執行中，請稍候完成或先停止後再煉丹",
        ):
            if media_id and text_only_writer and not wd_hint and not cached_obs:
                yield {"type": "status", "text": "先擷取參考圖畫面細節（完成後自動快取）…"}
                self.runtime.ensure_ready()
                cached_obs = self.classifier.get_or_create_observation(media_id, keep_alive="30s")

            if system_prompt is not None:
                base_sys = str(system_prompt).replace("\r\n", "\n").strip()[:4500]
            else:
                base_sys = resolve_prompt(self.classifier.config, "story_alchemy")

            # 將選中詞條規則直接掛在系統指令底部，確保多輪續寫或中途增減詞條時全程零偏移
            sys_parts = [p for p in (base_sys, injected_tags_block) if p]
            final_sys = "\n\n".join(sys_parts)
            if engine_active and engine_cfg and cur_engine_state is not None:
                final_sys = render_prompt_with_engine(final_sys, engine_cfg, cur_engine_state)

            visual_parts: list[str] = []
            if is_grid:
                visual_parts.append("（參考附圖為影片／動圖關鍵影格拼圖）")
            if ref_media_tags_block:
                visual_parts.append(ref_media_tags_block)
            if wd_hint:
                visual_parts.append(wd_hint)
            obs_txt = self._format_obs_summary(cached_obs)
            if obs_txt:
                visual_parts.append(obs_txt)
            visual_ctx = "\n\n".join(visual_parts)

            if clean_msgs and clean_msgs[-1]["role"] == "user":
                prev_turns = clean_msgs[:-1]
                cur_user_text = clean_msgs[-1]["content"]
            else:
                prev_turns = clean_msgs
                cur_user_text = ""

            is_first_turn = len(prev_turns) == 0
            final_user_text = build_story_alchemy_turn(
                user_instruction=cur_user_text,
                injected_tags_block="",
                visual_ctx=visual_ctx,
                length=length,
                is_first_turn=is_first_turn,
            )
            cur_user_msg: dict[str, Any] = {"role": "user", "content": final_user_text}
            if attached_b64 and not text_only_writer:
                cur_user_msg["images"] = [attached_b64]

            few_shot_msgs = build_few_shot_messages(resolve_prompt(self.classifier.config, "writing_few_shot"))
            full_messages: list[dict[str, Any]] = []
            if final_sys:
                full_messages.append({"role": "system", "content": final_sys})
            if few_shot_msgs:
                full_messages.extend(few_shot_msgs)
            full_messages.extend(prev_turns)
            full_messages.append(cur_user_msg)

            len_cap_map = {"short": 750, "medium": 1350, "long": 2000}
            payload: dict[str, Any] = {
                "model": active_model,
                "stream": True,
                "keep_alive": "2m",
                "options": {
                    "temperature": 0.90 if is_first_turn else 0.92,
                    "min_p": 0.06,
                    "top_p": 1.0,
                    "repeat_penalty": 1.12,
                    "presence_penalty": 0.30,
                    "repeat_last_n": 160,
                    "num_ctx": 5120,
                    "num_predict": len_cap_map.get(str(length or "medium").lower(), 1350),
                },
                "messages": full_messages,
            }
            if _supports_think_param(active_model):
                payload["think"] = False

            short_writer = active_model.split("/")[-1]
            tag_note = f"（已注入 {len(selected_tags)} 條特徵）" if selected_tags else ""
            raw_stream = self._stream_ollama(
                payload,
                stop_event,
                status_text=f"寫手 {short_writer} 劇情煉丹中{tag_note}…",
            )
            if not (engine_active and engine_cfg and cur_engine_state is not None):
                yield from raw_stream
                return

            # 先送出開局／當前已正規化之狀態（確保首輪隨機骰值立即可見）
            yield {"type": "state", "state": cur_engine_state}
            parser = TaggedStreamParser()
            state_updated = False

            def _translate(events: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
                nonlocal cur_engine_state, state_updated
                for parsed_ev in events:
                    ptype = parsed_ev.get("type")
                    if ptype == "state_json":
                        cur_engine_state = apply_state_patch(engine_cfg, cur_engine_state, parsed_ev.get("patch"))
                        state_updated = True
                        yield {"type": "state", "state": cur_engine_state}
                    else:
                        yield parsed_ev

            for ev in raw_stream:
                etype = ev.get("type")
                if etype == "delta":
                    yield from _translate(parser.feed(str(ev.get("text") or "")))
                elif etype == "replace":
                    # 觸發復讀煞車修剪時重新解析完整文字，確保只顯示正式台詞且不遺失狀態更新
                    rep_parser = TaggedStreamParser()
                    rep_events = rep_parser.feed(str(ev.get("text") or "")) + rep_parser.finalize()
                    rep_reply_parts: list[str] = []
                    for r_ev in rep_events:
                        rt = r_ev.get("type")
                        if rt == "delta":
                            rep_reply_parts.append(str(r_ev.get("text") or ""))
                        elif rt == "state_json":
                            cur_engine_state = apply_state_patch(engine_cfg, cur_engine_state, r_ev.get("patch"))
                            state_updated = True
                            yield {"type": "state", "state": cur_engine_state}
                        elif rt == "thought":
                            yield r_ev
                    rep_ev: dict[str, Any] = {"type": "replace", "text": "".join(rep_reply_parts)}
                    if ev.get("notice"):
                        rep_ev["notice"] = ev["notice"]
                    yield rep_ev
                elif etype == "done":
                    yield from _translate(parser.finalize())
                    if not state_updated:
                        cur_engine_state = {**cur_engine_state, "deltas": {}, "turn": int(cur_engine_state.get("turn") or 0) + 1}
                        yield {"type": "state", "state": cur_engine_state}
                    yield ev
                else:
                    yield ev

    def stream_polish_text(
        self,
        *,
        text: str,
        tag_ids: list[str] | None = None,
        model_override: str | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[dict[str, Any]]:
        """獨立乾淨上下文去味精修：砍掉 AI 罐頭詞、排比癖與總結腔，保留全部尺度與詞條特徵。"""
        clean_src = (text or "").strip()
        if len(clean_src) < 12:
            raise ValueError("待精修文字過短，無法進行去味改寫")

        active_model, _ = self._resolve_writer_model(model_override)
        selected_tags = self._load_tags_by_ids(tag_ids or [])
        tag_names = [str(t.get("name") or "") for t in selected_tags]

        with self._acquire_stream_job(
            phase="polishing",
            job_kind="polish_deai",
            label="去味精修改寫中…",
            busy_message="目前已有 AI 作業執行中，請稍候完成或先停止後再精修",
        ):
            sys_p = resolve_prompt(self.classifier.config, "polish_deai")
            user_p = build_polish_deai_user_prompt(clean_src, tag_names)
            few_shot_msgs = build_few_shot_messages(resolve_prompt(self.classifier.config, "writing_few_shot"))
            full_messages: list[dict[str, Any]] = [{"role": "system", "content": sys_p}]
            if few_shot_msgs:
                # 去味精修時帶入最多 1 段目標文風範文當語感基準，避免上下文過重
                full_messages.extend(few_shot_msgs[:2])
            full_messages.append({"role": "user", "content": user_p})

            payload: dict[str, Any] = {
                "model": active_model,
                "stream": True,
                "keep_alive": "2m",
                "options": {
                    "temperature": 0.82,
                    "min_p": 0.06,
                    "top_p": 1.0,
                    "repeat_penalty": 1.12,
                    "presence_penalty": 0.28,
                    "repeat_last_n": 160,
                    "num_ctx": 4096,
                    "num_predict": min(2200, max(900, int(len(clean_src) * 2.2))),
                },
                "messages": full_messages,
            }
            if _supports_think_param(active_model):
                payload["think"] = False

            short_writer = active_model.split("/")[-1]
            yield from self._stream_ollama(
                payload,
                stop_event,
                status_text=f"去味精修中（{short_writer} · 全新乾淨上下文）…",
            )

    # ── 可選釘選保存（僅使用者主動點「保存」時才寫入 DB，刪圖自動連帶抹除）──

    def list_expansions(self, media_id: str) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT media_id, mode, raw_text, sections_json, updated_at FROM media_expansions WHERE media_id = ? ORDER BY updated_at DESC",
                (media_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                sec = json.loads(r["sections_json"] or "{}")
            except Exception:
                sec = {}
            out.append(
                {
                    "media_id": r["media_id"],
                    "mode": r["mode"],
                    "raw_text": r["raw_text"],
                    "keywords": str(sec.get("keywords") or "") if isinstance(sec, dict) else "",
                    "updated_at": r["updated_at"],
                }
            )
        return out

    def save_expansion(self, media_id: str, mode: str, raw_text: str, keywords: str = "") -> dict[str, Any]:
        safe_mode = mode if mode in VALID_EXPAND_MODES else "story_expand"
        text = (raw_text or "").strip()[:12000]
        if not text:
            raise ValueError("擴寫內容不可為空")
        now = time.time()
        meta = json.dumps({"keywords": re.sub(r"\s+", " ", (keywords or "").strip())[:300]}, ensure_ascii=False)
        with self.db.session() as conn:
            exists = conn.execute("SELECT 1 FROM media_items WHERE id = ?", (media_id,)).fetchone()
            if not exists:
                raise ValueError("找不到指定的圖庫項目")
            conn.execute(
                """
                INSERT INTO media_expansions (media_id, mode, raw_text, sections_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(media_id, mode) DO UPDATE SET
                    raw_text = excluded.raw_text,
                    sections_json = excluded.sections_json,
                    updated_at = excluded.updated_at
                """,
                (media_id, safe_mode, text, meta, now),
            )
        return {"ok": True, "media_id": media_id, "mode": safe_mode, "updated_at": now}

    def delete_expansion(self, media_id: str, mode: str) -> bool:
        with self.db.session() as conn:
            cur = conn.execute(
                "DELETE FROM media_expansions WHERE media_id = ? AND mode = ?",
                (media_id, mode),
            )
            return cur.rowcount > 0
