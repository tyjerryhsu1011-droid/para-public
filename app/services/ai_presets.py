from __future__ import annotations

import re
import secrets
from typing import Any

from app.services.ai_game_engine import normalize_engine_config

PROMPT_MASTER_ID = "builtin_prompt_master"

_PROMPT_MASTER_SYSTEM_PROMPT = """你是 Para 互動引擎的「提示詞高手」協作助理（純工具模式，請勿進入角色扮演）。

你的任務是幫使用者設計、改寫與除錯適用於本機中型／大型語言模型的「互動式劇本／狀態機提示詞」。

## Para 互動引擎規格
- 每個預設組可掛載最多 16 個變數：
  - `meter`：進度條（含 `min`/`max`，建議 `0~100`，可設開局隨機區間 `random_min~random_max`）
  - `number`：數值（可設 `min`/`max` 或不限，支援隨機開局）
  - `text`：文字狀態（搭配 `end_statuses` 結束詞觸發結算）
  - 任意變數可標記 `secret: true`（對玩家隱藏，僅在「揭曉絕密」或結算時查看）
- 送出前系統會原地替換手寫框中的 `{變數鍵名}`（僅替換已宣告鍵名），並自動附加 `【當前系統狀態】` 與輸出標籤格式契約。
- 輸出格式（依序）：
  - `<thought>`：隱藏思考／判定檢查
  - `<state>`：JSON 物件（**數值一律優先輸出 `<鍵名>_delta`**，由程式精算加減防算錯）
  - `<reply>`：正式給玩家閱讀的劇情或台詞

## 本機模型防踩坑鐵律
1. **必寫規則 0**：明確寫出「開場或本輪未觸發關鍵事件時，`delta` 一律保持 `0`」，避免首輪亂扣血／亂加好感。
2. **兩步思考檢查**：在 `<thought>` 規定先判斷「條件是否觸發」，再決定「具體變化量」。
3. **短英文鍵名**：變數 `key` 用簡短 `snake_case`（如 `hp`、`trust`、`stage`），避免中文鍵名造成 JSON 壞掉。
4. **不要讓模型做算術**：提醒使用 `trust_delta`、`hp_delta` 而非自行計算新總和。
5. **收斂結束狀態**：`end_statuses` 列出明確短詞（如 `勝利`、`失敗`、`成交`、`結束`）。

## 固定輸出格式
每次回答請依序輸出（讓系統純程式能一鍵匯入黑板與提示詞，免手動填表）：
1. **變數設定 JSON**（放在單一 ` ```json ` 區塊內，嚴格合法 JSON、不含註解）：
```json
{
  "end_statuses": ["結束"],
  "vars": [
    {"key": "trust", "label": "信任度", "type": "meter", "initial": 50, "min": 0, "max": 100, "secret": false},
    {"key": "target", "label": "隱藏目標", "type": "number", "initial": 300, "min": 100, "max": 500, "random_min": 200, "random_max": 450, "secret": true},
    {"key": "status", "label": "狀態", "type": "text", "initial": "進行中", "secret": false}
  ]
}
```
（非隨機變數省略 `random_min` / `random_max`；`text` 變數只需 `key` / `label` / `type` / `initial` / `secret`。）
2. **完整手寫提示詞**（放在單一 ` ```text ` 程式碼區塊內，方便一鍵匯入／複製）
3. **試玩檢驗點**（3～5 條，提醒如何驗證首輪規則 0、數值變化與結束條件）"""

BUILTIN_PROMPT_MASTER: dict[str, Any] = {
    "id": PROMPT_MASTER_ID,
    "name": "提示詞高手",
    "role": "Para 互動引擎提示詞設計與除錯助理",
    "focus": "變數表、防呆規則 0、可一鍵複製的完整提示詞",
    "prompt": _PROMPT_MASTER_SYSTEM_PROMPT,
    "builtin": True,
    "engine": {
        "enabled": False,
        "append_format": True,
        "include_thought": True,
        "end_statuses": [],
        "vars": [],
    },
}

DEFAULT_PROMPT_PRESETS: list[dict[str, Any]] = [BUILTIN_PROMPT_MASTER]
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
            entry: dict[str, Any] = {
                "id": pid,
                "name": name[:40],
                "role": str(item.get("role") or "").strip()[:200],
                "focus": str(item.get("focus") or "").strip()[:400],
                "prompt": str(item.get("prompt") or "").strip()[:4500],
                "builtin": False,
            }
            eng = normalize_engine_config(item.get("engine"))
            if eng is not None:
                entry["engine"] = eng
            out.append(entry)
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
    custom_list = [
        dict(x)
        for x in cur_raw
        if isinstance(x, dict)
        and str(x.get("id") or "") not in _BUILTIN_PRESET_IDS
        and not str(x.get("id") or "").startswith("builtin_")
    ]

    preset_id = raw_id or f"preset_{secrets.token_hex(4)}"
    entry: dict[str, Any] = {
        "id": preset_id,
        "name": name,
        "role": role,
        "focus": focus,
        "prompt": prompt,
        "builtin": False,
    }
    if "engine" in data and data.get("engine") is not None:
        eng = normalize_engine_config(data.get("engine"))
        if eng is not None:
            entry["engine"] = eng
    replaced = False
    for idx, existing in enumerate(custom_list):
        if str(existing.get("id") or "") == preset_id:
            if "engine" not in entry and existing.get("engine") is not None:
                entry["engine"] = normalize_engine_config(existing.get("engine"))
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
