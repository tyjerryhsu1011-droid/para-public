from __future__ import annotations

from contextlib import contextmanager
import json
import threading
import time
from typing import Any, Iterator

import httpx

from app.config import ConfigManager
from app.db import UNTAGGED_ID, Database
from app.infra.fs_utils import AUTO_FORMAT_TAG_NAMES_CF, is_ai_skip_tag_name
from app.infra.media_codec import (
    VLM_DETAIL_MAX_SIDE,
    prepare_media_image_b64,
    prepare_uploaded_image_b64,
)
from app.media import MediaService
from app.services.ai_game_engine import (
    TaggedStreamParser,
    build_engine_system_prompt,
    normalize_engine_config,
)
from app.services.ai_prompts import (
    build_story_alchemy_turn,
    format_injected_tag_features,
    resolve_prompt,
)
from app.services.ai_runtime import (
    OllamaRuntime,
    RepetitionLoopGuard,
    apply_anti_repeat_options,
    convert_messages_to_openai,
)
from app.services.wd_tagger import WDTaggerService, format_wd_hint_block


def _supports_think_param(model_name: str) -> bool:
    low = (model_name or "").lower()
    return any(k in low for k in ("qwen3", "qwen4", "deepseek-r1", "gemma-4", "gemma4"))


class AIChatAndExpandService:
    """主頁 AI 串流服務：結合指定圖片、人工詞條、手動劇情與互動變數引擎（共用 GPU 鎖，純記憶體零落盤）。"""

    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        media: MediaService,
        runtime: OllamaRuntime,
        wd_tagger: WDTaggerService | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.media = media
        self.runtime = runtime
        self.wd_tagger = wd_tagger

    def _resolve_writer_model(self, model_override: str | None = None) -> tuple[str, bool]:
        """解析目前應使用的模型，並回傳 (active_model, text_only_writer)。"""
        if self.runtime.provider == "openai_compat":
            cand = (model_override or "").strip()
            active = cand or self.runtime.openai_model_name
            return active, not self.runtime.openai_vision_enabled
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
        """讀取單張媒體已貼的內容標籤與規則（自動排除影片／GIF 格式標與免 AI 標）。"""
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

    def _stream_openai_compat(
        self,
        payload: dict[str, Any],
        stop_event: threading.Event | None,
        *,
        status_text: str = "模型處理中…",
    ) -> Iterator[dict[str, Any]]:
        self.runtime.ensure_ready()
        base_url = self.runtime.openai_base_url
        headers = self.runtime.openai_headers()

        for attempt in range(2):
            cur_payload = apply_anti_repeat_options(payload, strong=(attempt > 0))
            opts = cur_payload.get("options") or {}
            req_body: dict[str, Any] = {
                "model": str(cur_payload.get("model") or self.runtime.openai_model_name).strip(),
                "messages": convert_messages_to_openai(
                    list(cur_payload.get("messages") or []),
                    allow_images=self.runtime.openai_vision_enabled,
                ),
                "stream": True,
            }
            if opts.get("temperature") is not None:
                req_body["temperature"] = float(opts["temperature"])
            if opts.get("num_predict") is not None:
                req_body["max_tokens"] = int(opts["num_predict"])
            if opts.get("top_p") is not None:
                req_body["top_p"] = float(opts["top_p"])
            if opts.get("presence_penalty") is not None:
                req_body["presence_penalty"] = float(opts["presence_penalty"])

            yield {"type": "status", "text": status_text if attempt == 0 else "偵測到開頭復讀，自動重試中…"}
            if attempt > 0:
                yield {"type": "replace", "text": ""}

            guard = RepetitionLoopGuard()
            aborted_loop = False
            client = httpx.Client(timeout=httpx.Timeout(360.0, connect=10.0))
            self.runtime.register_active_stream(client)
            try:
                with client.stream("POST", f"{base_url}/chat/completions", headers=headers, json=req_body) as resp:
                    if resp.status_code != 200:
                        body = resp.read().decode("utf-8", errors="replace")[:300]
                        raise RuntimeError(f"OpenAI-compatible 回應錯誤 ({resp.status_code})：{body}")
                    for raw_line in resp.iter_lines():
                        if stop_event and stop_event.is_set():
                            return
                        if self.runtime.cancel_event.is_set():
                            return
                        line = (raw_line or "").strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            obj = json.loads(data_str)
                        except Exception:
                            continue
                        if obj.get("error"):
                            err = obj["error"]
                            msg = err.get("message") if isinstance(err, dict) else str(err)
                            raise RuntimeError(str(msg)[:260])
                        choices = obj.get("choices") or []
                        if not choices or not isinstance(choices[0], dict):
                            continue
                        delta = choices[0].get("delta") or {}
                        chunk = str(delta.get("content") or "")
                        if chunk:
                            if guard.feed(chunk):
                                aborted_loop = True
                                break
                            yield {"type": "delta", "text": chunk}
                        if choices[0].get("finish_reason") is not None:
                            break
            finally:
                self.runtime.unregister_active_stream(client)
                try:
                    client.close()
                except Exception:
                    pass

            if aborted_loop:
                clean = guard.clean_text()
                if attempt == 0 and len(clean) < 24 and not (stop_event and stop_event.is_set()):
                    continue
                yield {"type": "replace", "text": clean, "notice": "偵測到模型連續復讀，已自動煞車並修剪尾段"}
            yield {"type": "done"}
            return

    def _stream_ollama(
        self,
        payload: dict[str, Any],
        stop_event: threading.Event | None,
        *,
        status_text: str = "模型處理中…",
    ) -> Iterator[dict[str, Any]]:
        if self.runtime.chat_fn is None and self.runtime.provider == "openai_compat":
            yield from self._stream_openai_compat(payload, stop_event, status_text=status_text)
            return
        if self.runtime.chat_fn is None and not str(payload.get("model") or "").strip():
            raise RuntimeError("尚未設定 AI 模型，請先於「AI 中心」選擇模型或設定 OpenAI-compatible 端點")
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
            client = httpx.Client(timeout=httpx.Timeout(360.0, connect=10.0))
            self.runtime.register_active_stream(client)
            try:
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
            finally:
                self.runtime.unregister_active_stream(client)
                try:
                    client.close()
                except Exception:
                    pass

            if aborted_loop:
                clean = guard.clean_text()
                if attempt == 0 and len(clean) < 24 and not (stop_event and stop_event.is_set()):
                    continue
                yield {"type": "replace", "text": clean, "notice": "偵測到模型連續復讀，已自動煞車並修剪尾段"}
            yield {"type": "done"}
            return

    def stream_story_alchemy(
        self,
        *,
        messages: list[dict[str, Any]],
        tag_ids: list[str] | None = None,
        length: str = "medium",
        word_limit: int | None = None,
        media_id: str | None = None,
        image_base64: str | None = None,
        include_wd_hints: bool = True,
        system_prompt: str | None = None,
        model_override: str | None = None,
        engine: dict[str, Any] | None = None,
        engine_state: dict[str, Any] | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[dict[str, Any]]:
        """詞條＋圖片＋手動劇情＋互動引擎串流生成。"""
        active_model, text_only_writer = self._resolve_writer_model(model_override)
        selected_tags = self._load_tags_by_ids(tag_ids or [])
        injected_tags_block = format_injected_tag_features(selected_tags)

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
        ref_media_tags_block = ""
        ref_user_note = ""

        if media_id:
            rec = self.media.get_media_record(media_id)
            if not rec:
                raise ValueError("找不到指定的圖庫參考圖片")
            ref_user_note = str(rec.get("user_note") or "").strip()
            if include_wd_hints and self.wd_tagger is not None:
                wd_res = self.wd_tagger.analyze_path(rec["abs_path"], rec["kind"], max_tags=32)
                wd_hint = format_wd_hint_block(wd_res, max_tags=28)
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
            label="AI 生成中…",
            busy_message="目前已有 AI 作業執行中，請稍候完成或先停止後再執行",
        ):
            if system_prompt is not None:
                base_sys = str(system_prompt).replace("\r\n", "\n").strip()[:4500]
            else:
                base_sys = resolve_prompt(self.config, "story_alchemy")

            norm_engine = normalize_engine_config(engine)
            live_engine_state: dict[str, Any] = {}
            if norm_engine["enabled"]:
                base_sys, live_engine_state = build_engine_system_prompt(base_sys, norm_engine, engine_state)

            sys_parts = [p for p in (base_sys, injected_tags_block) if p]
            final_sys = "\n\n".join(sys_parts)

            visual_parts: list[str] = []
            if is_grid:
                visual_parts.append("（參考附圖為影片／動圖關鍵影格拼圖）")
            if ref_user_note:
                visual_parts.append(f"【人工看點備註】\n{ref_user_note}")
            if ref_media_tags_block:
                visual_parts.append(ref_media_tags_block)
            if wd_hint:
                visual_parts.append(wd_hint)
            visual_ctx = "\n\n".join(visual_parts)

            if clean_msgs and clean_msgs[-1]["role"] == "user":
                prev_turns = clean_msgs[:-1]
                cur_user_text = clean_msgs[-1]["content"]
            else:
                prev_turns = clean_msgs
                cur_user_text = ""

            is_first_turn = len(prev_turns) == 0
            safe_word_limit = max(50, min(3000, int(word_limit))) if word_limit and int(word_limit) > 0 else None
            final_user_text = build_story_alchemy_turn(
                user_instruction=cur_user_text,
                injected_tags_block="",
                visual_ctx=visual_ctx,
                length=length,
                word_limit=safe_word_limit,
                is_first_turn=is_first_turn,
            )
            cur_user_msg: dict[str, Any] = {"role": "user", "content": final_user_text}
            if attached_b64 and not text_only_writer:
                cur_user_msg["images"] = [attached_b64]

            full_messages: list[dict[str, Any]] = []
            if final_sys:
                full_messages.append({"role": "system", "content": final_sys})
            full_messages.extend(prev_turns)
            full_messages.append(cur_user_msg)

            len_cap_map = {"short": 750, "medium": 1350, "long": 2000}
            soft_predict = len_cap_map.get(str(length or "medium").lower(), 1350)
            if safe_word_limit:
                # 軟性限制不硬截斷，給足緩衝空間讓模型自然收束
                soft_predict = max(soft_predict, min(4096, int(safe_word_limit * 2.6)))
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
                    "num_predict": soft_predict,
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
                status_text=f"模型 {short_writer} 生成中{tag_note}…",
            )
            if not norm_engine["enabled"]:
                yield from raw_stream
                return

            parser = TaggedStreamParser(norm_engine, live_engine_state)
            for ev in raw_stream:
                etype = ev.get("type")
                if etype == "delta":
                    for pev in parser.feed(str(ev.get("text") or "")):
                        yield pev
                elif etype == "replace":
                    for pev in parser.reparse_replaced(str(ev.get("text") or ""), str(ev.get("notice") or "")):
                        yield pev
                elif etype == "done":
                    for pev in parser.flush():
                        yield pev
                    yield ev
                else:
                    yield ev
