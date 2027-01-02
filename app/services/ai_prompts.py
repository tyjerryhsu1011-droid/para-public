from __future__ import annotations

import re
from typing import Any

from app.services.ai_presets import (
    DEFAULT_PROMPT_PRESETS,
    delete_prompt_preset,
    list_prompt_presets,
    save_prompt_preset,
)

__all__ = [
    "DEFAULT_PROMPT_PRESETS",
    "PROMPT_SPECS",
    "PROMPT_SPEC_MAP",
    "SYSTEM_STORY_ALCHEMY_PROMPT",
    "build_story_alchemy_turn",
    "delete_prompt_preset",
    "format_injected_tag_features",
    "get_custom_prompts_dict",
    "list_prompt_items",
    "list_prompt_presets",
    "resolve_prompt",
    "save_prompt_preset",
    "update_custom_prompts",
]

# 系統預設提示詞僅保留必要輸出格式契約，文風與內容控制全交由使用者自訂
SYSTEM_STORY_ALCHEMY_PROMPT = (
    "依使用者指令、注入詞條與附帶參考資訊，直接輸出繁體中文正文。\n"
    "僅輸出正文內容，不加標題、前言或額外說明；多輪續寫時直接承接上文，不重複前文。"
)

PROMPT_SPECS: list[dict[str, Any]] = [
    {
        "key": "story_alchemy",
        "title": "預設前置提示詞",
        "group": "AI 對話與互動引擎",
        "desc": "主頁 AI 視窗的全域預設前置提示詞。",
        "default": SYSTEM_STORY_ALCHEMY_PROMPT,
    },
]
PROMPT_SPEC_MAP: dict[str, dict[str, Any]] = {p["key"]: p for p in PROMPT_SPECS}


def get_custom_prompts_dict(config: Any) -> dict[str, str]:
    raw = config.get("ai_custom_prompts", {}) if config is not None else {}
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in PROMPT_SPEC_MAP and isinstance(v, str):
                out[k] = v
    return out


def resolve_prompt(config: Any, key: str) -> str:
    spec = PROMPT_SPEC_MAP.get(key)
    default_text = str(spec["default"]) if spec else ""
    custom_map = get_custom_prompts_dict(config)
    if key in custom_map:
        val = custom_map[key].strip()
        if val:
            return val
    return default_text


def list_prompt_items(config: Any) -> list[dict[str, Any]]:
    custom_map = get_custom_prompts_dict(config)
    items: list[dict[str, Any]] = []
    for spec in PROMPT_SPECS:
        k = spec["key"]
        custom_val = custom_map.get(k, "").strip()
        is_custom = bool(custom_val) and custom_val != spec["default"].strip()
        items.append(
            {
                "key": k,
                "title": spec["title"],
                "group": spec["group"],
                "desc": spec["desc"],
                "default": spec["default"],
                "value": custom_val if custom_val else spec["default"],
                "is_custom": is_custom,
            }
        )
    return items


def update_custom_prompts(config: Any, patch: dict[str, str | None]) -> list[dict[str, Any]]:
    cur = get_custom_prompts_dict(config)
    for k, raw_v in (patch or {}).items():
        if k not in PROMPT_SPEC_MAP:
            continue
        if raw_v is None:
            cur.pop(k, None)
            continue
        cleaned = str(raw_v).replace("\r\n", "\n").strip()[:4500]
        if not cleaned or cleaned == PROMPT_SPEC_MAP[k]["default"].strip():
            cur.pop(k, None)
        else:
            cur[k] = cleaned
    config.update({"ai_custom_prompts": cur})
    return list_prompt_items(config)


def format_injected_tag_features(tags: list[dict[str, Any]], *, heading: str | None = None) -> str:
    """將人工定稿的標籤詞條與規則整理成高密度特徵注入塊。"""
    lines: list[str] = []
    for t in tags or []:
        name = str(t.get("name") or "").strip()
        if not name:
            continue
        inc = re.sub(r"\s+", " ", str(t.get("ai_rule_include") or t.get("ai_prompt") or "").strip())
        exc = re.sub(r"\s+", " ", str(t.get("ai_rule_exclude") or "").strip())
        nts = re.sub(r"\s+", " ", str(t.get("ai_rule_notes") or "").strip())
        segs: list[str] = []
        if inc:
            segs.append(f"核心特徵：{inc[:260]}")
        if nts:
            segs.append(f"相關細節詞：{nts[:160]}")
        if exc:
            segs.append(f"避開混淆：{exc[:140]}")
        if segs:
            lines.append(f"- 【{name}】" + "｜".join(segs))
        else:
            lines.append(f"- 【{name}】")
    if not lines:
        return ""
    title = heading or "【注入特徵詞條】"
    return title + "\n" + "\n".join(lines)


def build_story_alchemy_turn(
    *,
    user_instruction: str,
    injected_tags_block: str,
    visual_ctx: str = "",
    length: str = "medium",
    word_limit: int | None = None,
    is_first_turn: bool = True,
) -> str:
    """組裝單輪提示：將選中詞條規則與可選視覺參考乾淨注入。"""
    len_map = {
        "short": "約 160～240 字",
        "medium": "約 320～480 字",
        "long": "約 560～780 字",
    }
    safe_limit = int(word_limit) if word_limit and int(word_limit) >= 50 else 0
    if safe_limit > 0:
        len_desc = f"軟性篇幅建議：約 {safe_limit} 字上下，自然收束即可"
    else:
        len_desc = len_map.get(length, len_map["medium"])
    inst = (user_instruction or "").strip()

    parts: list[str] = []
    if is_first_turn and injected_tags_block:
        parts.append(injected_tags_block)
    if visual_ctx:
        parts.append(visual_ctx.strip())

    if inst:
        parts.append(f"【本輪指令（{len_desc}）】\n{inst}")
    elif is_first_turn:
        parts.append(f"依系統指令與提供資訊直接輸出正文（{len_desc}）。")
    else:
        parts.append(f"承接上文繼續輸出下一段（{len_desc}），直接輸出正文，不重複前文。")
    return "\n\n".join(parts)
