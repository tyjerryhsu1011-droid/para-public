from __future__ import annotations

import json
import random
import re
from typing import Any

MAX_ENGINE_VARS = 16
MAX_END_STATUSES = 12
_KEY_CLEAN_RE = re.compile(r"[^a-zA-Z0-9_]")
_OPEN_TAG_RE = re.compile(r"<(thought|state|reply)>", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

VALID_VAR_TYPES = ("meter", "number", "text")


def _to_number(val: Any, fallback: float = 0.0) -> float:
    try:
        n = float(val)
        if n != n or n in (float("inf"), float("-inf")):
            return fallback
        return n
    except (TypeError, ValueError):
        return fallback


def _format_num(n: float) -> int | float:
    r = round(float(n), 2)
    return int(r) if r == int(r) else r


def _clamp(val: float, min_v: float | None, max_v: float | None) -> int | float:
    out = float(val)
    if min_v is not None and out < min_v:
        out = min_v
    if max_v is not None and out > max_v:
        out = max_v
    return _format_num(out)


def sanitize_var_key(raw: Any) -> str:
    s = _KEY_CLEAN_RE.sub("_", str(raw or "").strip())
    s = re.sub(r"_+", "_", s).strip("_")
    if s and s[0].isdigit():
        s = f"v_{s}"
    return s[:32]


def normalize_engine_config(raw: Any) -> dict[str, Any] | None:
    """正規化並驗證互動引擎設定；若結構無效則回傳 None。"""
    if not isinstance(raw, dict):
        return None
    enabled = bool(raw.get("enabled", False))
    append_format = bool(raw.get("append_format", True))
    include_thought = bool(raw.get("include_thought", True))

    raw_ends = raw.get("end_statuses")
    end_statuses: list[str] = []
    if isinstance(raw_ends, str):
        raw_ends = [x.strip() for x in re.split(r"[,，;\n]+", raw_ends) if x.strip()]
    if isinstance(raw_ends, list):
        seen_end: set[str] = set()
        for item in raw_ends:
            s = str(item or "").strip()[:32]
            if s and s not in seen_end:
                seen_end.add(s)
                end_statuses.append(s)
            if len(end_statuses) >= MAX_END_STATUSES:
                break

    raw_vars = raw.get("vars")
    vars_out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    if isinstance(raw_vars, list):
        for item in raw_vars:
            if not isinstance(item, dict):
                continue
            key = sanitize_var_key(item.get("key"))
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            vtype = str(item.get("type") or "number").strip().lower()
            if vtype not in VALID_VAR_TYPES:
                vtype = "number"
            label = str(item.get("label") or key).strip()[:24] or key
            secret = bool(item.get("secret", False))

            if vtype == "text":
                vars_out.append(
                    {
                        "key": key,
                        "label": label,
                        "type": "text",
                        "initial": str(item.get("initial") or "").strip()[:60],
                        "secret": secret,
                    }
                )
            else:
                min_raw = item.get("min")
                max_raw = item.get("max")
                min_v: float | None = _to_number(min_raw) if min_raw not in (None, "") else (0.0 if vtype == "meter" else None)
                max_v: float | None = _to_number(max_raw) if max_raw not in (None, "") else (100.0 if vtype == "meter" else None)
                if min_v is not None and max_v is not None and min_v > max_v:
                    min_v, max_v = max_v, min_v
                init_num = _clamp(_to_number(item.get("initial"), min_v if min_v is not None else 0.0), min_v, max_v)
                entry: dict[str, Any] = {
                    "key": key,
                    "label": label,
                    "type": vtype,
                    "initial": init_num,
                    "min": _format_num(min_v) if min_v is not None else None,
                    "max": _format_num(max_v) if max_v is not None else None,
                    "secret": secret,
                }
                rmin_raw = item.get("random_min")
                rmax_raw = item.get("random_max")
                if rmin_raw not in (None, "") and rmax_raw not in (None, ""):
                    rmin = _to_number(rmin_raw)
                    rmax = _to_number(rmax_raw)
                    if rmin > rmax:
                        rmin, rmax = rmax, rmin
                    entry["random_min"] = _format_num(rmin)
                    entry["random_max"] = _format_num(rmax)
                vars_out.append(entry)

            if len(vars_out) >= MAX_ENGINE_VARS:
                break

    return {
        "enabled": enabled,
        "append_format": append_format,
        "include_thought": include_thought,
        "end_statuses": end_statuses,
        "vars": vars_out,
    }


def _roll_initial_value(var: dict[str, Any], rng: random.Random) -> Any:
    if var["type"] == "text":
        return str(var.get("initial") or "")
    min_v = var.get("min")
    max_v = var.get("max")
    rmin = var.get("random_min")
    rmax = var.get("random_max")
    if rmin is not None and rmax is not None:
        if float(rmin).is_integer() and float(rmax).is_integer():
            rolled = float(rng.randint(int(rmin), int(rmax)))
        else:
            rolled = rng.uniform(float(rmin), float(rmax))
        return _clamp(rolled, min_v, max_v)
    return _clamp(_to_number(var.get("initial"), 0.0), min_v, max_v)


def _detect_end_status(engine_cfg: dict[str, Any], values: dict[str, Any], explicit_status: str = "") -> str:
    ends = engine_cfg.get("end_statuses") or []
    if not ends:
        return ""
    if explicit_status and explicit_status in ends:
        return explicit_status
    for var in engine_cfg.get("vars") or []:
        if var["type"] == "text":
            val = str(values.get(var["key"]) or "").strip()
            if val in ends:
                return val
    return ""


def init_engine_state(engine_cfg: dict[str, Any], rng: random.Random | None = None) -> dict[str, Any]:
    gen = rng or random.SystemRandom()
    values: dict[str, Any] = {}
    for var in engine_cfg.get("vars") or []:
        values[var["key"]] = _roll_initial_value(var, gen)
    end_status = _detect_end_status(engine_cfg, values)
    return {
        "values": values,
        "deltas": {},
        "ended": bool(end_status),
        "end_status": end_status,
        "turn": 0,
    }


def normalize_engine_state(engine_cfg: dict[str, Any], raw_state: Any) -> dict[str, Any]:
    if not isinstance(raw_state, dict) or not isinstance(raw_state.get("values"), dict):
        return init_engine_state(engine_cfg)
    raw_vals = raw_state["values"]
    gen = random.SystemRandom()
    values: dict[str, Any] = {}
    for var in engine_cfg.get("vars") or []:
        k = var["key"]
        if k not in raw_vals:
            values[k] = _roll_initial_value(var, gen)
        elif var["type"] == "text":
            values[k] = str(raw_vals.get(k) or "").strip()[:120]
        else:
            values[k] = _clamp(_to_number(raw_vals.get(k), _to_number(var.get("initial"), 0.0)), var.get("min"), var.get("max"))
    end_status = _detect_end_status(engine_cfg, values, str(raw_state.get("end_status") or "").strip())
    turn = max(0, int(_to_number(raw_state.get("turn"), 0)))
    return {
        "values": values,
        "deltas": {},
        "ended": bool(end_status),
        "end_status": end_status,
        "turn": turn,
    }


def apply_state_patch(
    engine_cfg: dict[str, Any],
    cur_state: dict[str, Any],
    patch: dict[str, Any] | None,
) -> dict[str, Any]:
    """套用模型輸出的 JSON 狀態補丁：優先由程式精算 `<key>_delta` 避免本機模型加減算錯。"""
    values = dict(cur_state.get("values") or {})
    deltas: dict[str, int | float] = {}
    explicit_end = ""

    if isinstance(patch, dict):
        if isinstance(patch.get("end_status"), str):
            explicit_end = patch["end_status"].strip()
        for var in engine_cfg.get("vars") or []:
            k = var["key"]
            vtype = var["type"]
            if vtype == "text":
                if k in patch and patch[k] is not None:
                    values[k] = str(patch[k]).strip()[:120]
                continue

            min_v = var.get("min")
            max_v = var.get("max")
            old_num = _to_number(values.get(k), _to_number(var.get("initial"), 0.0))
            delta_key = f"{k}_delta"
            if delta_key in patch and patch[delta_key] is not None:
                delta_val = _to_number(patch[delta_key], 0.0)
                new_num = _clamp(old_num + delta_val, min_v, max_v)
                actual_delta = _format_num(float(new_num) - old_num)
                values[k] = new_num
                if actual_delta != 0:
                    deltas[k] = actual_delta
            elif k in patch and patch[k] is not None:
                new_num = _clamp(_to_number(patch[k], old_num), min_v, max_v)
                actual_delta = _format_num(float(new_num) - old_num)
                values[k] = new_num
                if actual_delta != 0:
                    deltas[k] = actual_delta

    end_status = _detect_end_status(engine_cfg, values, explicit_end)
    return {
        "values": values,
        "deltas": deltas,
        "ended": bool(end_status),
        "end_status": end_status,
        "turn": int(cur_state.get("turn") or 0) + 1,
    }


def build_format_contract_block(engine_cfg: dict[str, Any]) -> str:
    """組裝清晰、嚴格的 `<thought>`／`<state>`／`<reply>` 輸出格式契約。"""
    vars_list = engine_cfg.get("vars") or []
    sample_state: dict[str, Any] = {}
    for var in vars_list:
        if var["type"] == "text":
            sample_state[var["key"]] = str(var.get("initial") or "進行中")
        else:
            sample_state[f"{var['key']}_delta"] = 0
    if not sample_state:
        sample_state = {"status": "進行中"}
    json_example = json.dumps(sample_state, ensure_ascii=False)
    include_thought = bool(engine_cfg.get("include_thought", True))
    end_list = engine_cfg.get("end_statuses") or []
    end_hint = f"\n- 觸發結束條件時，請將對應文字狀態欄位設為以下之一：{', '.join(end_list)}" if end_list else ""

    lines = ["【輸出格式契約（嚴格遵守標籤順序，標籤外不輸出多餘文字）】"]
    if include_thought:
        lines.append("<thought>\n先做簡短判定檢查：1) 本輪是否符合觸發條件？ 2) 各變數變化量為何？\n</thought>")
    lines.append(f"<state>\n{json_example}\n</state>")
    lines.append("<reply>\n在此輸出給玩家閱讀的正式劇情與台詞正文。\n</reply>")
    lines.append("數值規則：\n- 數值變數優先輸出 `<鍵名>_delta`（正負變化量，如 `+10` 或 `-5`），由程式負責精算與夾住上下限。")
    if end_hint:
        lines.append(end_hint.lstrip("\n"))
    return "\n".join(lines)


def render_prompt_with_engine(
    base_prompt: str,
    engine_cfg: dict[str, Any],
    state: dict[str, Any],
) -> str:
    """原地替換手寫框中已宣告的 `{鍵名}`，並附加當前黑板狀態與可選格式契約。"""
    values = state.get("values") or {}
    declared = {v["key"]: v for v in (engine_cfg.get("vars") or [])}

    def _sub_var(match: re.Match[str]) -> str:
        k = match.group(1)
        if k in declared:
            return str(values.get(k, ""))
        return match.group(0)

    rendered = re.sub(r"\{([a-zA-Z0-9_]+)\}", _sub_var, str(base_prompt or ""))
    sections = [rendered.strip()] if rendered.strip() else []

    if declared:
        state_lines = ["【當前系統狀態】"]
        for var in engine_cfg.get("vars") or []:
            k = var["key"]
            val = values.get(k, "")
            sec_tag = "（對玩家隱藏）" if var.get("secret") else ""
            if var["type"] == "meter":
                mn = var.get("min", 0)
                mx = var.get("max", 100)
                state_lines.append(f"- {var['label']}（{k}）：{val} / {mx}（範圍 {mn}~{mx}）{sec_tag}")
            elif var["type"] == "number":
                mn = var.get("min")
                mx = var.get("max")
                rng_txt = f"（範圍 {mn if mn is not None else '-∞'}~{mx if mx is not None else '+∞'}）" if (mn is not None or mx is not None) else ""
                state_lines.append(f"- {var['label']}（{k}）：{val}{rng_txt}{sec_tag}")
            else:
                state_lines.append(f"- {var['label']}（{k}）：{val}{sec_tag}")
        sections.append("\n".join(state_lines))

    if engine_cfg.get("append_format", True):
        sections.append(build_format_contract_block(engine_cfg))

    return "\n\n".join(sections)


def parse_state_json_block(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    fence = _JSON_FENCE_RE.search(text)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    candidate = text[start : end + 1]
    # 容錯修正尾隨逗號與顯式正號（如 +10）
    candidate = re.sub(r",\s*([}\]])", r"\1", candidate)
    candidate = re.sub(r":\s*\+(\d+(?:\.\d+)?)", r": \1", candidate)
    try:
        obj = json.loads(candidate)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


class TaggedStreamParser:
    """串流分離 `<thought>`、`<state>` 與 `<reply>`，含純 JSON 與純文字容錯降級（零吞字）。"""

    def __init__(self) -> None:
        self._buf: str = ""
        self._raw_all: list[str] = []
        self._mode: str = "idle"  # 'idle' | 'thought' | 'state' | 'reply'
        self._saw_any_tag: bool = False
        self._thought_parts: list[str] = []
        self._state_parts: list[str] = []
        self._reply_emitted: bool = False

    def _safe_prefix_len(self, text: str) -> int:
        lt = text.rfind("<")
        if lt < 0:
            return len(text)
        # 保留尾端可能尚未收完的標籤片段（最多 16 字元）
        if len(text) - lt <= 16:
            return lt
        return len(text)

    def feed(self, chunk: str) -> list[dict[str, Any]]:
        if not chunk:
            return []
        self._raw_all.append(chunk)
        self._buf += chunk
        events: list[dict[str, Any]] = []

        while self._buf:
            if self._mode == "idle":
                m = _OPEN_TAG_RE.search(self._buf)
                if not m:
                    # 還沒出現任何標籤時先保留在緩衝區，避免把純文字或純 JSON 提前丟失
                    if len(self._buf) > 2048 and not self._saw_any_tag:
                        # 極長無標籤輸出：確認非 JSON 後即時轉純文字串流
                        lead = self._buf.lstrip()
                        if lead and not lead.startswith("{") and not lead.startswith("```"):
                            safe = self._safe_prefix_len(self._buf)
                            if safe > 0:
                                txt = self._buf[:safe]
                                self._buf = self._buf[safe:]
                                self._reply_emitted = True
                                events.append({"type": "delta", "text": txt})
                    break
                tag = m.group(1).lower()
                self._saw_any_tag = True
                self._buf = self._buf[m.end() :]
                self._mode = tag
                events.append({"type": "engine_phase", "phase": tag})
                continue

            close_tag = f"</{self._mode}>"
            idx = self._buf.lower().find(close_tag)
            if self._mode == "reply":
                if idx >= 0:
                    piece = self._buf[:idx]
                    if piece:
                        self._reply_emitted = True
                        events.append({"type": "delta", "text": piece})
                    self._buf = self._buf[idx + len(close_tag) :]
                    self._mode = "idle"
                    continue
                safe = self._safe_prefix_len(self._buf)
                if safe > 0:
                    piece = self._buf[:safe]
                    self._buf = self._buf[safe:]
                    self._reply_emitted = True
                    events.append({"type": "delta", "text": piece})
                break

            if self._mode == "thought":
                if idx >= 0:
                    piece = self._buf[:idx]
                    if piece:
                        self._thought_parts.append(piece)
                    full_th = "".join(self._thought_parts).strip()
                    if full_th:
                        events.append({"type": "thought", "text": full_th})
                    self._buf = self._buf[idx + len(close_tag) :]
                    self._mode = "idle"
                    continue
                safe = self._safe_prefix_len(self._buf)
                if safe > 0:
                    self._thought_parts.append(self._buf[:safe])
                    self._buf = self._buf[safe:]
                break

            if self._mode == "state":
                if idx >= 0:
                    piece = self._buf[:idx]
                    if piece:
                        self._state_parts.append(piece)
                    raw_st = "".join(self._state_parts).strip()
                    patch = parse_state_json_block(raw_st)
                    events.append({"type": "state_json", "raw": raw_st, "patch": patch})
                    self._state_parts.clear()
                    self._buf = self._buf[idx + len(close_tag) :]
                    self._mode = "idle"
                    continue
                safe = self._safe_prefix_len(self._buf)
                if safe > 0:
                    self._state_parts.append(self._buf[:safe])
                    self._buf = self._buf[safe:]
                break

        return events

    def finalize(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if self._mode == "reply" and self._buf:
            self._reply_emitted = True
            events.append({"type": "delta", "text": self._buf})
            self._buf = ""
        elif self._mode == "thought":
            if self._buf:
                self._thought_parts.append(self._buf)
                self._buf = ""
            full_th = "".join(self._thought_parts).strip()
            if full_th:
                events.append({"type": "thought", "text": full_th})
        elif self._mode == "state":
            if self._buf:
                self._state_parts.append(self._buf)
                self._buf = ""
            raw_st = "".join(self._state_parts).strip()
            if raw_st:
                events.append({"type": "state_json", "raw": raw_st, "patch": parse_state_json_block(raw_st)})
        elif not self._saw_any_tag and not self._reply_emitted:
            full_raw = "".join(self._raw_all).strip()
            if full_raw:
                obj = parse_state_json_block(full_raw)
                if isinstance(obj, dict):
                    reply_text = ""
                    for k in ("reply", "text", "message", "content"):
                        if isinstance(obj.get(k), str) and obj[k].strip():
                            reply_text = obj[k].strip()
                            break
                    state_patch = {k: v for k, v in obj.items() if k not in ("reply", "text", "message", "content", "thought")}
                    if isinstance(obj.get("thought"), str) and obj["thought"].strip():
                        events.append({"type": "thought", "text": obj["thought"].strip()})
                    if state_patch:
                        events.append({"type": "state_json", "raw": full_raw, "patch": state_patch})
                    if reply_text:
                        self._reply_emitted = True
                        events.append({"type": "delta", "text": reply_text})
                    else:
                        self._reply_emitted = True
                        events.append({"type": "delta", "text": full_raw})
                else:
                    self._reply_emitted = True
                    events.append({"type": "delta", "text": full_raw})
        elif self._saw_any_tag and not self._reply_emitted and self._buf.strip():
            # 標籤已出現但缺少 <reply> 時，避免完全無字回覆
            events.append({"type": "delta", "text": self._buf.strip()})
            self._buf = ""
        self._mode = "idle"
        return events
