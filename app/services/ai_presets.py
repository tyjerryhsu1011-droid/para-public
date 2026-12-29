from __future__ import annotations

import re
import secrets
from typing import Any

# 預設組改由使用者自訂維護，不預填內建角色／文風模板
DEFAULT_PROMPT_PRESETS: list[dict[str, Any]] = []
_BUILTIN_PRESET_IDS: set[str] = {p["id"] for p in DEFAULT_PROMPT_PRESETS}


def _compose_preset_prompt(role: str, focus: str) -> str:
    parts: list[str] = []
    if role:
        parts.append(f"角色定位：{role}")
    if focus:
        parts.append(f"描寫聚焦：{focus}")
    return "\n".join(parts)


def list_prompt_presets(config: Any) -> list[dict[str, Any]]:
    out = [dict(p) for p in DEFAULT_PROMPT_PRESETS]
    raw = config.get("ai_prompt_presets", []) if config is not None else []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()
            name = str(item.get("name") or "").strip()
            if not pid or not name or pid in _BUILTIN_PRESET_IDS or pid.startswith("builtin_"):
                continue
            out.append(
                {
                    "id": pid,
                    "name": name[:40],
                    "role": str(item.get("role") or "").strip()[:200],
                    "focus": str(item.get("focus") or "").strip()[:400],
                    "prompt": str(item.get("prompt") or "").strip()[:4500],
                    "builtin": False,
                }
            )
    return out


def save_prompt_preset(config: Any, data: dict[str, Any]) -> dict[str, Any]:
    raw_id = str(data.get("id") or "").strip()
    if raw_id in _BUILTIN_PRESET_IDS or raw_id.startswith("builtin_"):
        raise ValueError("內建預設無法覆寫")
    name = str(data.get("name") or "").strip()[:40]
    if not name:
        raise ValueError("請輸入預設組名稱")
    role = str(data.get("role") or "").strip()[:200]
    focus = str(data.get("focus") or "").strip()[:400]
    prompt = str(data.get("prompt") or "").replace("\r\n", "\n").strip()[:4500]
    if not prompt:
        prompt = _compose_preset_prompt(role, focus)

    cur_raw = config.get("ai_prompt_presets", []) if config is not None else []
    custom_list = [dict(x) for x in cur_raw if isinstance(x, dict) and str(x.get("id") or "") not in _BUILTIN_PRESET_IDS]

    preset_id = raw_id or f"preset_{secrets.token_hex(4)}"
    entry = {
        "id": preset_id,
        "name": name,
        "role": role,
        "focus": focus,
        "prompt": prompt,
        "builtin": False,
    }
    replaced = False
    for idx, existing in enumerate(custom_list):
        if str(existing.get("id") or "") == preset_id:
            custom_list[idx] = entry
            replaced = True
            break
    if not replaced:
        custom_list.append(entry)

    config.update({"ai_prompt_presets": custom_list})
    return entry


def delete_prompt_preset(config: Any, preset_id: str) -> dict[str, Any]:
    pid = str(preset_id or "").strip()
    if not pid:
        raise ValueError("無效的預設組編號")
    if pid in _BUILTIN_PRESET_IDS or pid.startswith("builtin_"):
        raise ValueError("無法刪除內建預設")
    cur_raw = config.get("ai_prompt_presets", []) if config is not None else []
    custom_list = [dict(x) for x in cur_raw if isinstance(x, dict)]
    next_list = [x for x in custom_list if str(x.get("id") or "") != pid]
    if len(next_list) == len(custom_list):
        raise ValueError("找不到指定的預設組")
    config.update({"ai_prompt_presets": next_list})
    return {"ok": True, "id": pid}


def parse_few_shot_samples(raw_text: str) -> list[str]:
    cleaned = str(raw_text or "").replace("\r\n", "\n").strip()
    if not cleaned:
        return []
    parts = re.split(r"\n\s*-{3,}\s*\n|\n{3,}", cleaned)
    samples: list[str] = []
    for p in parts:
        seg = p.strip()
        if len(seg) >= 20:
            samples.append(seg[:1400])
        if len(samples) >= 3:
            break
    return samples


def build_few_shot_messages(raw_text: str) -> list[dict[str, str]]:
    samples = parse_few_shot_samples(raw_text)
    if not samples:
        return []
    cues = (
        "請依範文格式與語氣輸出一段正文。",
        "維持與範文一致的輸出格式與語氣，輸出一段正文。",
        "沿用相同格式與語氣，輸出一段正文。",
    )
    out: list[dict[str, str]] = []
    for idx, sample in enumerate(samples):
        out.append({"role": "user", "content": cues[idx % len(cues)]})
        out.append({"role": "assistant", "content": sample})
    return out


def append_writing_few_shot(config: Any, sample_text: str) -> tuple[int, str]:
    new_seg = str(sample_text or "").replace("\r\n", "\n").strip()[:1400]
    if len(new_seg) < 20:
        raise ValueError("範文內容過短（至少需 20 字）")
    cur_raw = config.get("ai_custom_prompts", {}) if config is not None else {}
    cur_map = dict(cur_raw) if isinstance(cur_raw, dict) else {}
    existing = parse_few_shot_samples(str(cur_map.get("writing_few_shot") or ""))
    # 相同開頭視同更新，避免重複堆疊
    existing = [s for s in existing if s[:80] != new_seg[:80]]
    existing.append(new_seg)
    while len(existing) > 3 or len("\n---\n".join(existing)) > 4200:
        if len(existing) <= 1:
            existing[0] = existing[0][:4000]
            break
        existing.pop(0)
    merged = "\n---\n".join(existing)
    if config is not None:
        cur_map["writing_few_shot"] = merged
        config.update({"ai_custom_prompts": cur_map})
    return len(existing), merged
