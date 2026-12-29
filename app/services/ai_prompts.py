from __future__ import annotations

import json
import re
from typing import Any

from app.services.ai_json_parser import (
    JSON_FENCE_RE,
    LEADING_NUM_RE,
    THINK_TAG_RE,
    TRAILING_COMMA_RE,
    build_classify_schema,
    build_draft_rule_schema,
    build_observation_schema,
    extract_chat_json_object,
    extract_json_object,
    salvage_draft_rule_fields,
)
from app.services.ai_presets import (
    DEFAULT_PROMPT_PRESETS,
    append_writing_few_shot,
    build_few_shot_messages,
    delete_prompt_preset,
    list_prompt_presets,
    parse_few_shot_samples,
    save_prompt_preset,
)

__all__ = [
    "DEFAULT_PROMPT_PRESETS",
    "JSON_FENCE_RE",
    "LEADING_NUM_RE",
    "PROMPT_SPECS",
    "PROMPT_SPEC_MAP",
    "SYSTEM_CHAT_PROMPT",
    "SYSTEM_DIRECT_CLASSIFY_PROMPT",
    "SYSTEM_DRAFT_RULE_PROMPT",
    "SYSTEM_EXPAND_DETAIL_PROMPT",
    "SYSTEM_EXPAND_PROMPT_PACK_PROMPT",
    "SYSTEM_EXPAND_STORY_PROMPT",
    "SYSTEM_OBSERVE_PROMPT",
    "SYSTEM_POLISH_DEAI_PROMPT",
    "SYSTEM_PROFILE_PROMPT",
    "SYSTEM_STAGE2_MATCH_PROMPT",
    "SYSTEM_STORY_ALCHEMY_PROMPT",
    "THINK_TAG_RE",
    "TRAILING_COMMA_RE",
    "append_writing_few_shot",
    "build_classify_schema",
    "build_draft_rule_schema",
    "build_expand_messages",
    "build_few_shot_messages",
    "build_observation_schema",
    "build_polish_deai_user_prompt",
    "build_story_alchemy_turn",
    "delete_prompt_preset",
    "extract_chat_json_object",
    "extract_json_object",
    "format_injected_tag_features",
    "format_tag_rule_line",
    "get_custom_prompts_dict",
    "list_prompt_items",
    "list_prompt_presets",
    "parse_few_shot_samples",
    "resolve_prompt",
    "salvage_draft_rule_fields",
    "save_prompt_preset",
    "update_custom_prompts",
]

# 系統預設提示詞僅保留各管線必要輸出格式契約，文風與內容控制全交由使用者自訂
SYSTEM_OBSERVE_PROMPT = (
    "僅依指定 JSON Schema 輸出畫面可見資訊，不加額外說明。\n"
    "中文欄位（style、subjects、expression、body_state、clothing、pose_action、camera_scene、summary_zh）"
    "一律使用繁體中文，summary_zh 不可為空；tags_en 輸出對應英文 Danbooru 關鍵詞陣列。"
)

SYSTEM_STAGE2_MATCH_PROMPT = (
    "依提供的觀察報告與候選標籤規則，僅輸出符合指定 JSON Schema 的 JSON。\n"
    "1. tag 必須從 enum 原名挑選，不可自創或改名；無明確符合項時 matched_tags 回傳 []。\n"
    "2. 僅在符合【重點規則】且未觸發【排除條件】時選取。\n"
    "3. 每項須填寫 evidence（具體依據）與 confidence（0.0～1.0 把握度）。"
)

SYSTEM_DIRECT_CLASSIFY_PROMPT = (
    "依畫面內容與候選標籤規則，僅輸出符合指定 JSON Schema 的 JSON。\n"
    "1. scene_summary 以繁體中文簡述畫面。\n"
    "2. matched_tags 僅從 enum 原名挑選符合【重點規則】且未觸發【排除條件】的標籤，無符合項回傳 []。\n"
    "3. 每項須填寫 evidence（具體依據）與 confidence（0.0～1.0 把握度）。"
)

SYSTEM_PROFILE_PROMPT = (
    "僅輸出 60～130 字繁體中文純文字共通視覺特徵摘要，不加標題、前綴或額外說明。"
)

SYSTEM_DRAFT_RULE_PROMPT = (
    "僅輸出符合指定 JSON Schema 的 JSON 物件，包含三個字串欄位：\n"
    "- include：必備視覺條件（不可為空）\n"
    "- exclude：應排除的易混淆反例\n"
    "- notes：補充關鍵詞（逗號分隔）"
)

SYSTEM_CHAT_PROMPT = (
    "依使用者訊息、附圖與附帶資訊，直接以繁體中文輸出回覆正文，不加額外前綴或說明。"
)

SYSTEM_EXPAND_STORY_PROMPT = (
    "依提供的畫面資訊、標籤特徵與使用者方向，直接輸出繁體中文正文。\n"
    "僅輸出正文內容，不加標題、前言或額外說明；續寫時直接承接前文，不重複前文。"
)

SYSTEM_STORY_ALCHEMY_PROMPT = (
    "依使用者指令、注入詞條與附帶參考資訊，直接輸出繁體中文正文。\n"
    "僅輸出正文內容，不加標題、前言或額外說明；多輪續寫時直接承接上文，不重複前文。"
)

SYSTEM_POLISH_DEAI_PROMPT = (
    "直接改寫使用者提供的正文並輸出完整改寫後正文，保留原有事實與指定詞條特徵，不加標題、評論或修改說明。"
)

SYSTEM_EXPAND_DETAIL_PROMPT = (
    "依畫面與提供的資訊直接輸出繁體中文描述，不加前言或額外說明；結尾另起一行輸出「關鍵詞：」並以逗號列出關鍵詞。"
)

SYSTEM_EXPAND_PROMPT_PACK_PROMPT = (
    "依畫面與提供的資訊，直接按指定三段格式輸出（【中文情境描寫】、【英文自然語言描述】、【英文關鍵詞串】），不加前言或額外說明。"
)

# 全站可檢視與編輯的 AI 系統提示詞註冊表（單一來源，零隱藏黑箱）
PROMPT_SPECS: list[dict[str, Any]] = [
    {
        "key": "observe",
        "title": "視圖觀察指引",
        "group": "看圖與自動分圖",
        "desc": "Stage 1 視覺觀察卡 JSON Schema 輸出格式。",
        "default": SYSTEM_OBSERVE_PROMPT,
        "presets": [],
    },
    {
        "key": "stage2_match",
        "title": "兩階段核對指引",
        "group": "看圖與自動分圖",
        "desc": "Stage 2 標籤核對 JSON Schema 輸出格式。",
        "default": SYSTEM_STAGE2_MATCH_PROMPT,
        "presets": [],
    },
    {
        "key": "direct_classify",
        "title": "單階段分類指引",
        "group": "看圖與自動分圖",
        "desc": "單階段直接分類 JSON Schema 輸出格式。",
        "default": SYSTEM_DIRECT_CLASSIFY_PROMPT,
        "presets": [],
    },
    {
        "key": "story_alchemy",
        "title": "劇情煉丹指引",
        "group": "文字擴寫與劇情煉丹",
        "desc": "詞條煉丹純正文輸出格式（文風與指令可自由擴充）。",
        "default": SYSTEM_STORY_ALCHEMY_PROMPT,
        "presets": [],
    },
    {
        "key": "writing_few_shot",
        "title": "文風範文槽",
        "group": "文字擴寫與劇情煉丹",
        "desc": "最多 3 段範例，以 --- 分隔。",
        "default": "",
        "presets": [],
    },
    {
        "key": "expand_story",
        "title": "圖片擴寫指引",
        "group": "文字擴寫與劇情煉丹",
        "desc": "看圖擴寫純正文輸出格式（文風與指令可自由擴充）。",
        "default": SYSTEM_EXPAND_STORY_PROMPT,
        "presets": [],
    },
    {
        "key": "polish_deai",
        "title": "精修改寫指引",
        "group": "文字擴寫與劇情煉丹",
        "desc": "純正文改寫輸出格式。",
        "default": SYSTEM_POLISH_DEAI_PROMPT,
        "presets": [],
    },
    {
        "key": "expand_detail",
        "title": "畫面細描指引",
        "group": "文字擴寫與劇情煉丹",
        "desc": "描述正文＋結尾「關鍵詞：」輸出格式。",
        "default": SYSTEM_EXPAND_DETAIL_PROMPT,
        "presets": [],
    },
    {
        "key": "expand_prompt_pack",
        "title": "雙語關鍵詞指引",
        "group": "文字擴寫與劇情煉丹",
        "desc": "三段式雙語與關鍵詞輸出格式。",
        "default": SYSTEM_EXPAND_PROMPT_PACK_PROMPT,
        "presets": [],
    },
    {
        "key": "chat",
        "title": "對話系統指令",
        "group": "對話與輔助",
        "desc": "視覺對話基本輸出格式。",
        "default": SYSTEM_CHAT_PROMPT,
        "presets": [],
    },
    {
        "key": "draft_rule",
        "title": "草擬規則指引",
        "group": "對話與輔助",
        "desc": "標籤規則草擬 JSON Schema 輸出格式。",
        "default": SYSTEM_DRAFT_RULE_PROMPT,
        "presets": [],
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
    # 相容舊單獨欄位 ai_chat_system_prompt
    if "chat" not in out and config is not None:
        legacy_chat = str(config.get("ai_chat_system_prompt", "") or "").strip()
        if legacy_chat:
            out["chat"] = legacy_chat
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
                "presets": spec.get("presets") or [],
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
    cfg_patch: dict[str, Any] = {"ai_custom_prompts": cur}
    cfg_patch["ai_chat_system_prompt"] = cur.get("chat", "")
    config.update(cfg_patch)
    return list_prompt_items(config)


def format_injected_tag_features(tags: list[dict[str, Any]], *, heading: str | None = None) -> str:
    """將人工定稿的標籤詞條與規則整理成高密度特徵注入塊，供劇情煉丹與圖片擴寫活用。"""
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


def format_tag_rule_line(tag: dict[str, Any]) -> tuple[str, bool]:
    """將標籤規則整理成單行清晰條件，並回傳 (行字串, 是否具備明確規則)。"""
    name = str(tag["name"]).strip()
    inc = re.sub(r"\s+", " ", str(tag.get("ai_rule_include") or "").strip())
    exc = re.sub(r"\s+", " ", str(tag.get("ai_rule_exclude") or "").strip())
    nts = re.sub(r"\s+", " ", str(tag.get("ai_rule_notes") or "").strip())
    legacy_prompt = re.sub(r"\s+", " ", str(tag.get("ai_prompt") or "").strip())
    prof = re.sub(r"\s+", " ", str(tag.get("ai_profile") or "").strip())

    # 若結構化欄位未填但有相容 ai_prompt，直接採用 ai_prompt
    main_rule = inc or legacy_prompt
    parts: list[str] = []
    if main_rule:
        parts.append(f"【重點規則】{main_rule}")
    if exc:
        parts.append(f"【排除條件】{exc}")
    if nts:
        parts.append(f"【關鍵詞】{nts}")

    anchor = tag.get("ai_wd_anchor")
    if not isinstance(anchor, dict):
        raw_anc = tag.get("ai_wd_anchor_json")
        if raw_anc:
            try:
                anchor = json.loads(raw_anc)
            except Exception:
                anchor = {}
    if isinstance(anchor, dict):
        pos_anc = [str(x) for x in (anchor.get("contrast_tags") or anchor.get("core_tags") or []) if x][:10]
        neg_anc = [str(x) for x in (anchor.get("neg_tags") or []) if x][:6]
        if pos_anc:
            anc_s = ", ".join(pos_anc)
            if neg_anc:
                anc_s += f"（反例常見：{', '.join(neg_anc)}）"
            parts.append(f"【標準樣本指紋】{anc_s}")

    has_explicit_rule = bool(parts)
    # 僅在完全沒寫規則、且使用者手動保留過特徵卡時才參考 ai_profile，杜絕舊特徵卡稀釋人工規則
    if not has_explicit_rule and prof:
        parts.append(f"【參考特徵】{prof}")

    if parts:
        return f"- {name}：" + "｜".join(parts), has_explicit_rule
    return f"- {name}（無額外規則，僅在畫面極明確吻合標籤字面定義時才選）", False


def build_expand_messages(
    *,
    mode: str,
    keywords: str,
    length: str,
    prev_text: str,
    is_grid: bool,
    wd_hint_block: str = "",
    obs: dict[str, Any] | None = None,
    media_tags_block: str = "",
    text_only_writer: bool = False,
    custom_system_prompt: str | None = None,
    focus_hint: str = "",
) -> tuple[str, str, float]:
    """依擴寫模式組裝 (system_prompt, user_prompt, temperature)，支援視覺直寫與專精成人純文字寫手接力。"""
    kw = re.sub(r"\s+", " ", (keywords or "").strip())[:300]
    prev = (prev_text or "").strip()[-2000:]
    grid_hint = "（附圖為影片／動圖的關鍵影格拼圖）\n" if is_grid else ""

    len_map = {
        "short": "約 140～220 字",
        "medium": "約 300～450 字",
        "long": "約 520～720 字",
    }
    len_desc = len_map.get(length, len_map["medium"])

    # 組裝輔助視覺情報（本圖已貼人工標籤特徵 + WD-Eva02 專業小抄 + 既有觀察卡）
    visual_parts: list[str] = []
    if media_tags_block:
        visual_parts.append(media_tags_block)
    if wd_hint_block:
        visual_parts.append(wd_hint_block)
    if isinstance(obs, dict) and obs.get("summary_zh"):
        obs_lines = ["【畫面視覺觀察摘要】"]
        if obs.get("style"):
            obs_lines.append(f"- 畫風：{obs.get('style')}")
        if obs.get("subjects"):
            obs_lines.append(f"- 角色：{obs.get('subjects')}")
        if obs.get("expression"):
            obs_lines.append(f"- 表情神態：{obs.get('expression')}")
        if obs.get("clothing"):
            obs_lines.append(f"- 服裝與裸露：{obs.get('clothing')}")
        if obs.get("body_state"):
            obs_lines.append(f"- 身體外觀與部位狀態：{obs.get('body_state')}")
        if obs.get("pose_action"):
            obs_lines.append(f"- 姿勢與動作：{obs.get('pose_action')}")
        obs_lines.append(f"- 整體描述：{obs.get('summary_zh', '')}")
        visual_parts.append("\n".join(obs_lines))
    visual_ctx = ("\n\n".join(visual_parts) + "\n\n") if visual_parts else ""
    focus_block = f"【視覺焦點】\n{focus_hint.strip()}\n\n" if (focus_hint or "").strip() else ""
    custom_sys = (custom_system_prompt or "").strip()

    if text_only_writer:
        if mode == "detail_zh":
            sys_p = custom_sys or SYSTEM_EXPAND_DETAIL_PROMPT
            kw_part = f"\n補充方向：{kw}" if kw else ""
            user_p = (
                f"{focus_block}{visual_ctx}依上述資訊輸出繁體中文描述（{len_desc}）。"
                f"{kw_part}\n結尾另起一行列出「關鍵詞：」。"
            )
            return sys_p, user_p, 0.55

        if mode == "prompt_pack":
            sys_p = custom_sys or SYSTEM_EXPAND_PROMPT_PACK_PROMPT
            kw_part = f"\n補充方向：{kw}" if kw else ""
            user_p = (
                f"{focus_block}{visual_ctx}依上述資訊按順序輸出三個段落：\n"
                "【中文情境描寫】約 120～200 字繁體中文描述\n"
                "【英文自然語言描述】一段英文完整場景描述\n"
                "【英文關鍵詞串】20～30 個 Danbooru 風格英文逗號分隔詞"
                f"{kw_part}"
            )
            return sys_p, user_p, 0.45

        sys_p = custom_sys or SYSTEM_EXPAND_STORY_PROMPT
        if prev:
            kw_part = f"本段方向：{kw}\n" if kw else ""
            user_p = (
                f"{focus_block}{visual_ctx}以下是前文：\n---\n{prev}\n---\n"
                f"{kw_part}承接前文繼續輸出下一段（{len_desc}），直接輸出正文，不重複前文。"
            )
            return sys_p, user_p, 0.92

        kw_part = f"指定方向：{kw}\n" if kw else ""
        user_p = (
            f"{focus_block}{visual_ctx}{kw_part}"
            f"依系統指令與上述資訊直接輸出正文（{len_desc}）。"
        )
        return sys_p, user_p, 0.9

    # 原生視覺模型直寫模式（同步帶入人工標籤規則與 WD-Eva02 小抄）
    tag_prefix = f"{media_tags_block}\n\n" if media_tags_block else ""
    wd_prefix = f"{wd_hint_block}\n（以上為標註器參考詞，請對照實際圖片使用。）\n\n" if wd_hint_block else ""

    if mode == "detail_zh":
        sys_p = custom_sys or SYSTEM_EXPAND_DETAIL_PROMPT
        kw_part = f"\n補充方向：{kw}" if kw else ""
        user_p = (
            f"{grid_hint}{focus_block}{tag_prefix}{wd_prefix}依附圖與上述資訊輸出繁體中文描述（{len_desc}）。"
            f"{kw_part}\n結尾單獨一行列出「關鍵詞：」。"
        )
        return sys_p, user_p, 0.42

    if mode == "prompt_pack":
        sys_p = custom_sys or SYSTEM_EXPAND_PROMPT_PACK_PROMPT
        kw_part = f"\n補充方向：{kw}" if kw else ""
        user_p = (
            f"{grid_hint}{focus_block}{tag_prefix}{wd_prefix}依附圖按順序輸出三個段落：\n"
            "【中文情境描寫】約 100～180 字繁體中文描述\n"
            "【英文自然語言描述】一段英文完整場景描述\n"
            "【英文關鍵詞串】18～28 個 Danbooru 風格英文逗號分隔詞"
            f"{kw_part}"
        )
        return sys_p, user_p, 0.35

    sys_p = custom_sys or SYSTEM_EXPAND_STORY_PROMPT
    if prev:
        kw_part = f"本段方向：{kw}\n" if kw else ""
        user_p = (
            f"{grid_hint}{focus_block}{tag_prefix}{wd_prefix}以下是前文：\n---\n{prev}\n---\n"
            f"{kw_part}承接前文繼續輸出下一段（{len_desc}），直接輸出正文，不重複前文。"
        )
        return sys_p, user_p, 0.92

    kw_part = f"指定方向：{kw}\n" if kw else ""
    user_p = (
        f"{grid_hint}{focus_block}{tag_prefix}{wd_prefix}"
        f"{kw_part}依系統指令與附圖資訊直接輸出正文（{len_desc}）。"
    )
    return sys_p, user_p, 0.88


def build_story_alchemy_turn(
    *,
    user_instruction: str,
    injected_tags_block: str,
    visual_ctx: str = "",
    length: str = "medium",
    is_first_turn: bool = True,
) -> str:
    """組裝劇情煉丹單輪提示：將選中詞條規則與可選視覺參考乾淨注入。"""
    len_map = {
        "short": "約 160～240 字",
        "medium": "約 320～480 字",
        "long": "約 560～780 字",
    }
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


def build_polish_deai_user_prompt(raw_text: str, tag_names: list[str] | None = None) -> str:
    tag_note = ""
    clean_names = [str(n).strip() for n in (tag_names or []) if str(n).strip()]
    if clean_names:
        tag_note = f"（保留下列核心詞條特徵：{'、'.join(clean_names[:10])}）\n\n"
    return f"{tag_note}請改寫以下正文並直接輸出完整正文：\n---\n{raw_text.strip()[:5000]}\n---"
