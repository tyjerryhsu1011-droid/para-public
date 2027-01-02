from __future__ import annotations

import json
import random
import re
from typing import Any

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_VALID_VAR_TYPES = {"meter", "number", "text"}
_VAR_KEY_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,31}$")
_OPEN_TAG_RE = re.compile(r"<(thought|think|state|reply)>", re.IGNORECASE)


def _try_loads_dict(cand: str) -> dict[str, Any] | None:
    s = (cand or "").strip()
    if not s:
        return None
    for variant in (s, _TRAILING_COMMA_RE.sub(r"\1", s)):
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
    cleaned = _THINK_TAG_RE.sub("", text).strip()
    candidates = [cleaned, text] if cleaned and cleaned != text else [text]
    decoder = json.JSONDecoder(strict=False)
    for src in candidates:
        direct = _try_loads_dict(src)
        if direct is not None:
            return direct
        m = _JSON_FENCE_RE.search(src)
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


def _to_number(val: Any, default: float = 0.0) -> int | float:
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return int(val) if float(val).is_integer() else round(float(val), 2)
    try:
        s = str(val).strip()
        if not s:
            return int(default) if float(default).is_integer() else default
        f = float(s)
        return int(f) if f.is_integer() else round(f, 2)
    except Exception:
        return int(default) if float(default).is_integer() else default


def _to_opt_number(val: Any) -> int | float | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return None
    try:
        f = float(val)
        return int(f) if f.is_integer() else round(f, 2)
    except Exception:
        return None


def default_engine_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "enable_thought": True,
        "auto_format_prompt": True,
        "vars": [],
        "end_statuses": ["DEAL", "KICK_OUT", "END"],
    }


def normalize_engine_config(raw: Any) -> dict[str, Any]:
    base = default_engine_config()
    if not isinstance(raw, dict):
        return base

    enabled = bool(raw.get("enabled", False))
    enable_thought = bool(raw.get("enable_thought", True))
    auto_format_prompt = bool(raw.get("auto_format_prompt", True))

    clean_vars: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    raw_vars = raw.get("vars")
    if isinstance(raw_vars, list):
        for item in raw_vars:
            if not isinstance(item, dict) or len(clean_vars) >= 16:
                continue
            key = str(item.get("key") or "").strip()
            if not key or not _VAR_KEY_RE.match(key) or key in seen_keys:
                continue
            seen_keys.add(key)
            vtype = str(item.get("type") or "text").strip().lower()
            if vtype not in _VALID_VAR_TYPES:
                vtype = "text"
            label = str(item.get("label") or key).strip()[:24] or key
            secret = bool(item.get("secret", False))

            entry: dict[str, Any] = {
                "key": key,
                "label": label,
                "type": vtype,
                "secret": secret,
            }
            if vtype == "text":
                entry["initial"] = str(item.get("initial") or "").strip()[:120]
            else:
                vmin = _to_opt_number(item.get("min"))
                vmax = _to_opt_number(item.get("max"))
                if vtype == "meter":
                    if vmin is None:
                        vmin = 0
                    if vmax is None:
                        vmax = 100
                if vmin is not None and vmax is not None and vmin > vmax:
                    vmin, vmax = vmax, vmin
                rmin = _to_opt_number(item.get("random_min"))
                rmax = _to_opt_number(item.get("random_max"))
                if rmin is not None and rmax is not None and rmin > rmax:
                    rmin, rmax = rmax, rmin
                init_val = _to_number(item.get("initial"), 100 if vtype == "meter" else 0)
                if vmin is not None and init_val < vmin:
                    init_val = vmin
                if vmax is not None and init_val > vmax:
                    init_val = vmax
                entry["initial"] = init_val
                if vmin is not None:
                    entry["min"] = vmin
                if vmax is not None:
                    entry["max"] = vmax
                if rmin is not None and rmax is not None:
                    entry["random_min"] = rmin
                    entry["random_max"] = rmax
            clean_vars.append(entry)

    raw_ends = raw.get("end_statuses")
    end_statuses: list[str] = []
    if isinstance(raw_ends, str):
        raw_ends = [x.strip() for x in re.split(r"[,，\s]+", raw_ends) if x.strip()]
    if isinstance(raw_ends, list):
        for s in raw_ends:
            tok = str(s or "").strip()[:32]
            if tok and tok not in end_statuses:
                end_statuses.append(tok)
            if len(end_statuses) >= 8:
                break

    return {
        "enabled": enabled,
        "enable_thought": enable_thought,
        "auto_format_prompt": auto_format_prompt,
        "vars": clean_vars,
        "end_statuses": end_statuses,
    }


def roll_initial_state(engine: dict[str, Any]) -> dict[str, Any]:
    norm = normalize_engine_config(engine)
    out: dict[str, Any] = {}
    for v in norm["vars"]:
        key = v["key"]
        if v["type"] == "text":
            out[key] = str(v.get("initial") or "")
        else:
            rmin = v.get("random_min")
            rmax = v.get("random_max")
            if rmin is not None and rmax is not None:
                lo, hi = int(round(float(rmin))), int(round(float(rmax)))
                val: int | float = random.randint(min(lo, hi), max(lo, hi))
            else:
                val = _to_number(v.get("initial"), 0)
            out[key] = _clamp_var(v, val)
    return out


def _clamp_var(v: dict[str, Any], val: int | float) -> int | float:
    num = _to_number(val, 0)
    if v.get("min") is not None and num < v["min"]:
        num = v["min"]
    if v.get("max") is not None and num > v["max"]:
        num = v["max"]
    return num


def resolve_live_state(engine: dict[str, Any], raw_state: dict[str, Any] | None) -> dict[str, Any]:
    norm = normalize_engine_config(engine)
    src = raw_state if isinstance(raw_state, dict) else {}
    out: dict[str, Any] = {}
    for v in norm["vars"]:
        key = v["key"]
        if key in src and src[key] is not None:
            if v["type"] == "text":
                out[key] = str(src[key]).strip()[:120]
            else:
                out[key] = _clamp_var(v, src[key])
        else:
            out[key] = v.get("initial", "" if v["type"] == "text" else 0)
    return out


def build_state_block(engine: dict[str, Any], live_state: dict[str, Any]) -> str:
    norm = normalize_engine_config(engine)
    if not norm["vars"]:
        return ""
    lines = ["【當前系統狀態（由系統每輪更新，請嚴格依據以下數值判斷）】"]
    for v in norm["vars"]:
        key = v["key"]
        val = live_state.get(key, v.get("initial", ""))
        suffix = f" / {v['max']}" if v["type"] == "meter" and v.get("max") is not None else ""
        secret_note = "（絕密，嚴禁向使用者透露具體數值）" if v.get("secret") else ""
        lines.append(f"- {v['label']}（{key}）：{val}{suffix}{secret_note}")
    return "\n".join(lines)


def build_format_contract_block(engine: dict[str, Any]) -> str:
    norm = normalize_engine_config(engine)
    has_thought = bool(norm["enable_thought"])
    vars_list = norm["vars"]
    has_vars = len(vars_list) > 0
    if not has_thought and not has_vars:
        return ""

    parts = ["【管線輸出格式（嚴格依序輸出以下標籤區塊，不要在區塊外多加文字）】"]
    if has_thought:
        parts.append(
            "<thought>\n"
            "（隱藏思維小抄：先依規則核對數值、做計算與決定本輪策略；此區塊不會直接顯示給使用者）\n"
            "</thought>"
        )
    if has_vars:
        sample_pairs: list[str] = []
        legend: list[str] = []
        for v in vars_list:
            key = v["key"]
            if v["type"] == "text":
                sample_pairs.append(f'"{key}": "{v.get("initial") or "值"}"')
                legend.append(f"{key}（文字）")
            elif v["type"] == "meter":
                sample_pairs.append(f'"{key}_delta": 0')
                legend.append(f"{key}_delta（增減量，系統自動計算並限於 {v.get('min', 0)}~{v.get('max', 100)}；或填 {key} 直接設定）")
            else:
                sample_pairs.append(f'"{key}": {v.get("initial", 0)}')
                legend.append(f"{key}（新數值）或 {key}_delta（增減量）")
        parts.append("<state>\n{" + ", ".join(sample_pairs) + "}\n</state>")
        parts.append("state 欄位僅需填入本輪有變動的鍵（合法 JSON）：" + "；".join(legend) + "。")
    parts.append(
        "<reply>\n"
        "寫給使用者的正式回覆正文（自然輸出，不需 JSON 跳脫）。\n"
        "</reply>"
    )
    return "\n".join(parts)


def substitute_prompt_placeholders(prompt_text: str, engine: dict[str, Any], live_state: dict[str, Any]) -> str:
    if not prompt_text:
        return ""
    norm = normalize_engine_config(engine)
    if not norm["vars"]:
        return prompt_text
    out = prompt_text
    # 僅替換已宣告的變數鍵，避免誤傷提示詞內其他大括號或 JSON 範例
    for v in norm["vars"]:
        key = v["key"]
        val = str(live_state.get(key, v.get("initial", "")))
        out = out.replace("{" + key + "}", val)
    return out


def build_engine_system_prompt(
    base_prompt: str,
    engine: dict[str, Any],
    raw_state: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    norm = normalize_engine_config(engine)
    live_state = resolve_live_state(norm, raw_state)
    if not norm["enabled"]:
        return base_prompt, live_state

    rendered_base = substitute_prompt_placeholders(base_prompt, norm, live_state)
    sections = [s for s in (rendered_base.strip(), build_state_block(norm, live_state)) if s]
    if norm["auto_format_prompt"]:
        fmt_block = build_format_contract_block(norm)
        if fmt_block:
            sections.append(fmt_block)
    return "\n\n".join(sections), live_state


def apply_state_patch(
    engine: dict[str, Any],
    current_state: dict[str, Any],
    patch: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], bool]:
    norm = normalize_engine_config(engine)
    next_state = resolve_live_state(norm, current_state)
    changes: dict[str, dict[str, Any]] = {}
    if isinstance(patch, dict):
        var_map = {v["key"]: v for v in norm["vars"]}
        # 先處理絕對值，再套用 _delta，確保同時出現時不互相覆寫錯亂
        for key, v in var_map.items():
            prev_val = next_state.get(key)
            updated = False
            new_val = prev_val
            if key in patch and patch[key] is not None:
                if v["type"] == "text":
                    cand = str(patch[key]).strip()[:120]
                    if cand:
                        new_val = cand
                        updated = True
                else:
                    new_val = _clamp_var(v, patch[key])
                    updated = True
            delta_key = f"{key}_delta"
            if v["type"] != "text" and delta_key in patch and patch[delta_key] is not None:
                delta_val = _to_number(patch[delta_key], 0)
                base_num = _to_number(new_val if updated else prev_val, 0)
                new_val = _clamp_var(v, base_num + delta_val)
                updated = True

            if updated and new_val != prev_val:
                next_state[key] = new_val
                chg: dict[str, Any] = {"prev": prev_val, "next": new_val}
                if v["type"] != "text":
                    diff = round(float(new_val) - float(_to_number(prev_val, 0)), 2)
                    chg["delta"] = int(diff) if diff.is_integer() else diff
                changes[key] = chg

    end_set = {s.casefold() for s in norm["end_statuses"]}
    ended = False
    if end_set:
        for v in norm["vars"]:
            if v["type"] == "text":
                cur_txt = str(next_state.get(v["key"], "")).strip().casefold()
                if cur_txt and cur_txt in end_set:
                    ended = True
                    break
    return next_state, changes, ended


class TaggedStreamParser:
    """容錯分段串流解析器：即時分離 <thought>、<state>、<reply> 並支援純文字與純 JSON 自動降級。"""

    def __init__(self, engine: dict[str, Any], live_state: dict[str, Any]) -> None:
        self.engine = normalize_engine_config(engine)
        self.state = resolve_live_state(self.engine, live_state)
        self._mode = "PRE"  # PRE | IN_THOUGHT | IN_STATE | BETWEEN | IN_REPLY | PLAIN | RAW_JSON | DONE
        self._close_tag = ""
        self._buf = ""
        self._thought_parts: list[str] = []
        self._state_parts: list[str] = []
        self._raw_json_parts: list[str] = []
        self._reply_parts: list[str] = []
        self._sent_phase: str = ""
        self._state_emitted = False

    def _emit_phase(self, phase: str) -> list[dict[str, Any]]:
        if self._sent_phase == phase:
            return []
        self._sent_phase = phase
        return [{"type": "engine_phase", "phase": phase}]

    def _apply_state_raw(self, raw_json: str) -> list[dict[str, Any]]:
        parsed = extract_json_object(raw_json)
        if not isinstance(parsed, dict):
            return []
        self.state, changes, ended = apply_state_patch(self.engine, self.state, parsed)
        self._state_emitted = True
        return [{"type": "state", "state": dict(self.state), "changes": changes, "ended": ended}]

    def feed(self, chunk: str) -> list[dict[str, Any]]:
        if not chunk or self._mode == "DONE":
            return []
        events: list[dict[str, Any]] = []
        if self._mode == "PLAIN":
            self._reply_parts.append(chunk)
            return [{"type": "delta", "text": chunk}]
        if self._mode == "RAW_JSON":
            self._raw_json_parts.append(chunk)
            return []

        self._buf += chunk
        while self._buf:
            if self._mode in ("PRE", "BETWEEN"):
                stripped = self._buf.lstrip()
                if not stripped:
                    break
                if self._mode == "PRE" and (stripped.startswith("{") or stripped.startswith("```json")):
                    self._mode = "RAW_JSON"
                    self._raw_json_parts.append(self._buf)
                    self._buf = ""
                    events.extend(self._emit_phase("thinking"))
                    break
                m = _OPEN_TAG_RE.match(stripped)
                if m:
                    tag = m.group(1).lower()
                    self._buf = stripped[m.end() :]
                    if tag in ("thought", "think"):
                        self._mode = "IN_THOUGHT"
                        self._close_tag = f"</{tag}>"
                        events.extend(self._emit_phase("thinking"))
                    elif tag == "state":
                        self._mode = "IN_STATE"
                        self._close_tag = "</state>"
                        events.extend(self._emit_phase("updating"))
                    else:
                        self._mode = "IN_REPLY"
                        self._close_tag = "</reply>"
                        self._buf = self._buf.lstrip("\r\n")
                    continue
                # 若開頭像未完整標籤（如 "<th"），等下一個 chunk 再判定
                if stripped.startswith("<") and len(stripped) < 12 and ">" not in stripped:
                    break
                # 模型略過 <reply> 直接寫正文：平滑降級串流輸出，不吞字
                if self._mode == "BETWEEN" or len(stripped) >= 12 or not stripped.startswith("<"):
                    self._mode = "PLAIN"
                    text = stripped
                    self._buf = ""
                    self._reply_parts.append(text)
                    events.append({"type": "delta", "text": text})
                    break
                break

            if self._mode in ("IN_THOUGHT", "IN_STATE"):
                low = self._buf.lower()
                idx = low.find(self._close_tag)
                if idx >= 0:
                    seg = self._buf[:idx]
                    self._buf = self._buf[idx + len(self._close_tag) :]
                    if self._mode == "IN_THOUGHT":
                        self._thought_parts.append(seg)
                        thought_txt = "".join(self._thought_parts).strip()
                        if thought_txt:
                            events.append({"type": "thought", "text": thought_txt})
                    else:
                        self._state_parts.append(seg)
                        events.extend(self._apply_state_raw("".join(self._state_parts)))
                    self._mode = "BETWEEN"
                    continue
                keep = len(self._close_tag)
                if len(self._buf) > keep:
                    head = self._buf[:-keep]
                    self._buf = self._buf[-keep:]
                    if self._mode == "IN_THOUGHT":
                        self._thought_parts.append(head)
                    else:
                        self._state_parts.append(head)
                break

            if self._mode == "IN_REPLY":
                low = self._buf.lower()
                idx = low.find(self._close_tag)
                if idx >= 0:
                    seg = self._buf[:idx].rstrip("\r\n")
                    self._buf = ""
                    if seg:
                        self._reply_parts.append(seg)
                        events.append({"type": "delta", "text": seg})
                    self._mode = "DONE"
                    break
                keep = len(self._close_tag)
                if len(self._buf) > keep:
                    head = self._buf[:-keep]
                    self._buf = self._buf[-keep:]
                    self._reply_parts.append(head)
                    events.append({"type": "delta", "text": head})
                break
        return events

    def flush(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if self._mode == "RAW_JSON":
            raw = "".join(self._raw_json_parts).strip()
            parsed = extract_json_object(raw)
            if isinstance(parsed, dict):
                thought_val = str(parsed.get("thought") or "").strip()
                if thought_val:
                    events.append({"type": "thought", "text": thought_val})
                if self.engine["vars"]:
                    self.state, changes, ended = apply_state_patch(self.engine, self.state, parsed)
                    self._state_emitted = True
                    events.append({"type": "state", "state": dict(self.state), "changes": changes, "ended": ended})
                reply_val = str(parsed.get("reply") or "").strip()
                if reply_val:
                    self._reply_parts.append(reply_val)
                    events.append({"type": "delta", "text": reply_val})
                elif raw and not thought_val:
                    self._reply_parts.append(raw)
                    events.append({"type": "delta", "text": raw})
            elif raw:
                self._reply_parts.append(raw)
                events.append({"type": "delta", "text": raw})
            self._mode = "DONE"
            return events

        rem = self._buf
        self._buf = ""
        if not rem:
            return events
        if self._mode == "IN_THOUGHT":
            self._thought_parts.append(rem)
            thought_txt = "".join(self._thought_parts).strip()
            if thought_txt:
                events.append({"type": "thought", "text": thought_txt})
        elif self._mode == "IN_STATE":
            self._state_parts.append(rem)
            events.extend(self._apply_state_raw("".join(self._state_parts)))
        elif self._mode in ("IN_REPLY", "PRE", "BETWEEN", "PLAIN"):
            text = rem.strip() if self._mode in ("PRE", "BETWEEN") else rem.rstrip("\r\n")
            if text:
                self._reply_parts.append(text)
                events.append({"type": "delta", "text": text})
        self._mode = "DONE"
        return events

    def reparse_replaced(self, full_text: str, notice: str = "") -> list[dict[str, Any]]:
        """復讀煞車觸發 replace 時重新解析整段文字，避免原始標籤漏出。"""
        fresh = TaggedStreamParser(self.engine, self.state)
        evs = fresh.feed(full_text)
        evs.extend(fresh.flush())
        out: list[dict[str, Any]] = []
        reply_chunks: list[str] = []
        for ev in evs:
            if ev.get("type") == "delta":
                reply_chunks.append(str(ev.get("text") or ""))
            elif ev.get("type") in ("thought", "state"):
                out.append(ev)
        self.state = fresh.state
        rep_ev: dict[str, Any] = {"type": "replace", "text": "".join(reply_chunks)}
        if notice:
            rep_ev["notice"] = notice
        out.append(rep_ev)
        return out
