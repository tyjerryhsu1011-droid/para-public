from __future__ import annotations

import json
import re
from typing import Any

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
LEADING_NUM_RE = re.compile(r"^\s*\d+\s*[\.、\)\]]\s*")


def build_observation_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "style": {"type": "string"},
            "subjects": {"type": "string"},
            "expression": {"type": "string"},
            "clothing": {"type": "string"},
            "body_state": {"type": "string"},
            "pose_action": {"type": "string"},
            "camera_scene": {"type": "string"},
            "tags_en": {"type": "array", "items": {"type": "string"}},
            "summary_zh": {"type": "string"},
        },
        # camera_scene 不列入必填，方便使用者指示捨棄背景
        "required": ["style", "subjects", "expression", "clothing", "body_state", "pose_action", "tags_en", "summary_zh"],
    }


def build_classify_schema(tag_names: list[str]) -> dict[str, Any]:
    tag_prop: dict[str, Any] = {"type": "string"}
    if tag_names:
        tag_prop["enum"] = tag_names
    return {
        "type": "object",
        "properties": {
            "scene_summary": {"type": "string"},
            "matched_tags": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "tag": tag_prop,
                        "evidence": {"type": "string"},
                        "confidence": {"type": "number"},
                    },
                    "required": ["tag", "confidence"],
                },
            },
        },
        "required": ["scene_summary", "matched_tags"],
    }


def build_draft_rule_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "include": {"type": "string"},
            "exclude": {"type": "string"},
            "notes": {"type": "string"},
        },
        "required": ["include", "exclude", "notes"],
    }


def _try_loads_dict(cand: str) -> dict[str, Any] | None:
    s = (cand or "").strip()
    if not s:
        return None
    for variant in (s, TRAILING_COMMA_RE.sub(r"\1", s)):
        try:
            obj = json.loads(variant, strict=False)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    # 先剔除 <think> 區塊避免思考過程的大括號干擾
    cleaned = THINK_TAG_RE.sub("", text).strip()
    candidates = [cleaned, text] if cleaned and cleaned != text else [text]

    decoder = json.JSONDecoder(strict=False)
    for src in candidates:
        direct = _try_loads_dict(src)
        if direct is not None:
            return direct
        m = JSON_FENCE_RE.search(src)
        if m:
            fenced = _try_loads_dict(m.group(1))
            if fenced is not None:
                return fenced

        best: dict[str, Any] | None = None
        pos = 0
        while True:
            idx = src.find("{", pos)
            if idx == -1:
                break
            pos = idx + 1
            try:
                obj, _end = decoder.raw_decode(src[idx:])
                if isinstance(obj, dict) and (best is None or len(obj) > len(best)):
                    best = obj
            except Exception:
                last_r = src.rfind("}")
                if last_r > idx:
                    repaired = _try_loads_dict(src[idx : last_r + 1])
                    if repaired is not None and (best is None or len(repaired) > len(best)):
                        best = repaired
        if best is not None:
            return best
    return None


def extract_chat_json_object(resp: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str]:
    msg = (resp or {}).get("message") or {}
    content = str(msg.get("content") or "")
    thinking = str(msg.get("thinking") or "")
    parsed = extract_json_object(content)
    if isinstance(parsed, dict):
        return parsed, content
    if thinking.strip():
        # 部分推理模型會誤將 JSON 輸出到 thinking 欄位
        parsed_t = extract_json_object(thinking)
        if isinstance(parsed_t, dict):
            return parsed_t, thinking
    return None, content or thinking


def salvage_draft_rule_fields(raw_text: str) -> dict[str, str] | None:
    text = THINK_TAG_RE.sub("", str(raw_text or "")).strip()
    if not text:
        return None
    out = {"include": "", "exclude": "", "notes": ""}
    # 搶救截斷 JSON 字串欄位
    for key in ("include", "exclude", "notes"):
        m = re.search(rf'"{key}"\s*:\s*"((?:\\.|[^"\\])*)"?', text, re.DOTALL)
        if m:
            val = m.group(1).replace('\\"', '"').replace("\\n", " ").strip()
            out[key] = re.sub(r"\s+", " ", val)
    if out["include"]:
        return out

    # 模型退回純文字條列時改抓中文標題欄位
    label_map = (
        ("include", r"(?:看什麼|必備特徵|include)\s*[：:]\s*([^\n]+)"),
        ("exclude", r"(?:排除什麼|排除條件|exclude)\s*[：:]\s*([^\n]+)"),
        ("notes", r"(?:補充(?:詞彙|關鍵詞)?|notes)\s*[：:]\s*([^\n]+)"),
    )
    for key, pat in label_map:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            out[key] = m.group(1).strip(" \t-•*")
    return out if out["include"] else None
